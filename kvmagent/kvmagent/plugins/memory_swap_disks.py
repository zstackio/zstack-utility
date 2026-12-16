"""The Host's swap disk for the disk-swap memory reclaim backend.

One local NVMe disk or partition is the Host's only swap. It is prepared once
(mkswap with a label, swapon with discard). The Agent verifies hardware identity
and swap signature before restoring it. Disks are vetted by the writeback backend probe;
this module adds the swap rules and keeps a record of the disk it prepared in
the Agent's operation directory.
"""

import json
import logging
import os
import re
import uuid

from kvmagent.plugins.memory_writeback_backends import probe_writeback_backends, _run_command

logger = logging.getLogger(__name__)

SWAP_LABEL = 'zstack-swap'
FSTAB = '/etc/fstab'
FSTAB_MARK = '# zstack memory swap disk'
# What swapoff must leave free after taking the swapped data back.
SWAPOFF_MARGIN_BYTES = 2 << 30
# A smaller disk adds no VM memory beyond what the Host keeps in reserve for disk swap.
MINIMUM_CAPACITY_BYTES = 100 << 30
NVME_DEVICE = re.compile(r'^/dev/nvme\d+n\d+(p\d+)?\Z')
SIGNATURE_REASON = 'EXISTING_FILESYSTEM_OR_PARTITION_SIGNATURE'
# /proc/swaps marks an enabled swap whose device node is gone.
DELETED_DEVICE = re.compile(r'(\\040| )\(deleted\)\Z')
KERNEL_SWAP_ERROR = re.compile(r'\[\s*(\d+\.\d+)\].*(?:Read|Write)-error on swap-device \((\d+:\d+):\d+\)')
KERNEL_VM_OOM_KILL = re.compile(
    r'\[\s*(\d+\.\d+)\].*oom-kill:.*task_memcg=[^,]*machine-qemu\\x2d\d+\\x2d([0-9a-f]{32})\.scope')
# A command that rewrites or reads back a whole disk may take minutes.
LONG_COMMAND_SECONDS = 3600


def _nvme_disk(device):
    return re.sub(r'^(/dev/nvme\d+n\d+)p\d+\Z', r'\1', str(device or ''))


def _same_disk(first, second):
    """Whether two NVMe devices are the same disk or a disk and one of its partitions."""
    return bool(first and second) and _nvme_disk(first) == _nvme_disk(second)


def _kernel_log(run):
    result = run(['dmesg'], timeout=10)
    return (result.get('stdout') or '').splitlines() if result.get('returncode') == 0 else None


def oom_killed_vms(run=None):
    """The VMs the kernel killed for lack of memory, as far back as its log goes; None when it cannot be read."""
    lines = _kernel_log(run or _run_command)
    if lines is None:
        return None
    return [{'vmUuid': match.group(2), 'time': match.group(1)}
            for match in (KERNEL_VM_OOM_KILL.search(line) for line in lines) if match]


class Rejected(Exception):
    def __init__(self, reason, details=None):
        Exception.__init__(self, reason)
        self.reason = reason
        self.details = details


class _LocalFiles(object):
    def read(self, path):
        with open(path, 'r') as stream:
            return stream.read()

    def write(self, path, text):
        temporary = '%s.tmp-%d' % (path, os.getpid())
        with open(temporary, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.exists(path):
            os.chmod(temporary, os.stat(path).st_mode & 0o7777)
        os.rename(temporary, path)
        # The record must outlive a power loss before the disk is changed: sync the renamed entry too.
        directory = os.open(os.path.dirname(path) or '.', os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def write_kernel(self, path, value):
        # procfs/sysfs attributes cannot be replaced by renaming a temporary file.
        with open(path, 'w') as stream:
            stream.write(value + '\n')

    def remove(self, path):
        try:
            os.remove(path)
        except OSError as exc:
            if exc.errno != 2:
                raise

    def listdir(self, path):
        return os.listdir(path)

    def realpath(self, path):
        if not os.path.exists(path):
            raise OSError(2, 'missing', path)
        return os.path.realpath(path)


class SwapDisks(object):
    # The change this Agent is running on a recorded disk; a record left by an interrupted one has none.
    _changes = {}

    def __init__(self, host_uuid, record_path, runner=None, filesystem=None, probe=None, writeback_device=None):
        self.host_uuid = host_uuid
        # The ZRAM writeback disk in the service configuration, kept for ZRAM even while it is drained.
        self.writeback_device = writeback_device
        self.record_path = record_path
        self.run = runner or _run_command
        self.files = filesystem or _LocalFiles()
        self.probe = probe or (lambda host_uuid: probe_writeback_backends(host_uuid))

    # ------------------------------------------------------------ observation

    def inventory(self):
        record = self._record()
        swaps = self._swaps()
        probe = self.probe(self.host_uuid) or {}
        disk = self._observe(record, swaps, probe) if record else None
        change = self._changes.get(self.record_path) if disk else None
        if change == 'prepare':
            disk['reasons'] = []
        elif change == 'disable':
            disk['reasons'] = [r for r in disk['reasons'] if r != 'SWAP_DISK_PREPARATION_INCOMPLETE']
            if 'usedBytes' not in disk and not disk['reasons']:
                disk['reasons'] = ['SWAP_DISK_NOT_ENABLED']
        if not record:
            status = 'NOT_CONFIGURED'
        elif change == 'prepare':
            status = 'PREPARING'
        else:
            status = 'ACTIVE' if not disk['reasons'] else 'FAULT'
        if status == 'ACTIVE':
            disk['tuning'] = self._tuning_state(record, disk['device'])
        backing = self._zram_backing_devices()
        candidates = [self._candidate(item, disk, backing, status, MINIMUM_CAPACITY_BYTES)
                      for item in probe.get('candidates') or []
                      if isinstance(item, dict) and item.get('type') == 'block']
        reasons = []
        if record:
            reasons.append('SWAP_DISK_ALREADY_CONFIGURED')
        others = sorted(device for device in swaps if not (disk and device == disk.get('device')))
        if others:
            reasons.append('OTHER_SWAP_ACTIVE')
        if not record and not any(c['state'] in ('AVAILABLE', 'NEEDS_OVERWRITE_CONFIRMATION') for c in candidates):
            reasons.append('NO_ELIGIBLE_SWAP_DISK_CANDIDATE')
        return {'hostUuid': self.host_uuid, 'status': status, 'swapDisk': disk, 'otherSwaps': others,
                'candidates': candidates, 'probeStatus': probe.get('status'), 'probeReasons': probe.get('reasons') or [],
                'canPrepare': not reasons, 'preparationReasons': reasons}

    def _candidate(self, item, disk, backing, status=None, minimum=0):
        stable = item.get('stableIdentity') or {}
        device = str(item.get('device') or '')
        reasons = [r for r in item.get('reasons') or [] if r != 'NEEDS_OFFLINE_PREPARATION']
        if not NVME_DEVICE.match(device):
            reasons.append('NOT_LOCAL_NVME_DEVICE')
        # zram claims its writeback disk without a sysfs holder, so the probe cannot see that use.
        if any(_same_disk(device, other) for other in backing):
            reasons.append('ZRAM_WRITEBACK_BACKEND')
        if self.writeback_device and _same_disk(device, self.writeback_device):
            reasons.append('WRITEBACK_BACKEND_CONFIGURED')
        if (item.get('capacityBytes') or 0) < minimum:
            reasons.append('CAPACITY_BELOW_MINIMUM')
        if disk and item.get('device') == disk.get('device'):
            state, reasons = status, list(disk['reasons'])
        elif not reasons:
            state = 'AVAILABLE'
        elif reasons == [SIGNATURE_REASON]:
            state = 'NEEDS_OVERWRITE_CONFIRMATION'
        else:
            state = 'INELIGIBLE'
        return {'id': item.get('identity'), 'device': item.get('device'), 'byIdPath': item.get('byIdPath') or '',
                'capacityBytes': item.get('capacityBytes'), 'model': item.get('model') or '',
                'serial': stable.get('serial') or '',
                'wwn': stable.get('wwn') or '', 'state': state, 'reasons': sorted(set(reasons))}

    def current(self):
        record = self._record()
        if not record:
            return None
        disk = self._observe(record, self._swaps())
        disk['changing'] = self.record_path in self._changes
        return disk

    def active_for_metrics(self):
        """Check our recorded swap without the full hardware inventory probe.

        Reads only the local record, /proc/swaps and the recorded disk: it needs no Host identity.
        """
        record = self._record()
        if not record:
            return None if self._has_unowned_disk_swap(self._swaps()) else False
        if record.get('stage') != 'ACTIVE':
            return None if self._has_unowned_disk_swap(self._swaps()) else False
        device = record.get('device')
        by_id = record.get('byIdPath') or device
        try:
            resolved = self.files.realpath(by_id)
        except (IOError, OSError):
            # The managed device can still be active even if its by-id link
            # disappeared.  Without resolving that identity, usage cannot be
            # attributed safely; do not report the backend as disabled.
            swaps = self._swaps()
            # A renamed NVMe device may still be the managed swap.
            return None if device in swaps or self._has_unowned_disk_swap(swaps) else False
        if device and resolved != device:
            return None
        if self.writeback_device and _same_disk(resolved, self.writeback_device):
            return None
        if any(_same_disk(resolved, backing) for backing in self._zram_backing_devices()):
            return None
        expected_uuid = record.get('uuid')
        if not expected_uuid or self._signature(resolved) != expected_uuid:
            return None
        swaps = self._swaps()
        if resolved not in swaps:
            return None if self._has_unowned_disk_swap(swaps) else False
        # Swap usage is host-wide. If another device is active, it cannot be
        # assigned solely to this managed disk from machine.slice counters.
        if any(other != resolved for other in swaps):
            return None
        return True

    @staticmethod
    def _has_unowned_disk_swap(swaps):
        # Only an unowned local NVMe swap could be a missing managed record.
        # A system swap partition on another device is not the product's
        # managed disk-swap backend and must not make that metric unknown.
        return any(NVME_DEVICE.match(device) for device in swaps)

    def _observe(self, record, swaps, probe=None):
        """Where the recorded disk is now and whether it is the enabled swap with our signature."""
        disk = dict((key, record.get(key)) for key in (
            'device', 'byIdPath', 'model', 'serial', 'wwn', 'capacityBytes', 'uuid', 'stage'))
        disk['reasons'] = []
        # The enabled disk went away: its swap fails until a reboot, even when the disk comes back.
        lost = any(name != record.get('device') and DELETED_DEVICE.sub('', name) == record.get('device') for name in swaps)
        if self._io_error_this_boot(record) or lost:
            disk['reasons'].append('SWAP_DISK_IO_ERROR')
        if record.get('stage') != 'ACTIVE':
            disk['reasons'].append('SWAP_DISK_PREPARATION_INCOMPLETE')
        try:
            device = self.files.realpath(record.get('byIdPath') or record.get('device'))
        except (IOError, OSError):
            disk['reasons'].insert(0, 'SWAP_DISK_NOT_FOUND')
            return disk
        disk['device'] = device
        if record.get('uuid') and self._signature(device) != record['uuid']:
            disk['reasons'].append('SWAP_DISK_SIGNATURE_MISMATCH')
        else:
            if probe is None:
                probe = self.probe(self.host_uuid) or {}
            candidate = self._matching_candidate(record, device, probe)
            if candidate is None:
                disk['reasons'].append('SWAP_DISK_IDENTITY_MISMATCH')
        if any(other != device for other in swaps):
            disk['reasons'].append('OTHER_SWAP_ACTIVE')
        if device in swaps:
            disk['usedBytes'] = swaps[device]
            if self._last_io_error(device) not in (None, self._known_io_error(record)):
                disk['reasons'].append('SWAP_DISK_IO_ERROR')
        elif not disk['reasons']:
            disk['reasons'].append('SWAP_DISK_NOT_ENABLED')
        disk['reasons'] = sorted(set(disk['reasons']))
        return disk

    def _last_io_error(self, device):
        """The kernel log time of the last swap error on this disk, or None without one.

        The kernel names a partition's disk, the partition itself on newer versions.
        """
        numbers = set()
        for name in (device, _nvme_disk(device)):
            try:
                numbers.add(self.files.read('/sys/class/block/%s/dev' % os.path.basename(name)).strip())
            except (IOError, OSError):
                pass
        matches = [KERNEL_SWAP_ERROR.search(line) for line in _kernel_log(self.run) or []]
        times = [match.group(1) for match in matches if match and match.group(2) in numbers]
        return times[-1] if times else None

    def _known_io_error(self, record):
        """The last error this boot already had when the disk was prepared: it is not the new swap's."""
        known = record.get('earlierIoError') or {}
        return known.get('time') if known.get('bootId') == self._boot_id() else None

    def _io_error_this_boot(self, record):
        """Whether a recorded swap error is from this boot.

        After a reboot the same disk, checked again by identity and signature, is enabled again.
        An older Agent recorded the error without its boot: it stays until the disk is disabled.
        """
        error = record.get('ioError')
        if isinstance(error, dict):
            return error.get('bootId') == self._boot_id()
        return bool(error)

    def _boot_id(self):
        return self.files.read('/proc/sys/kernel/random/boot_id').strip()

    def keep_io_error(self):
        """Record an observed swap error: neither the kernel log nor a lost disk shows it after a reboot."""
        record = self._record()
        if record and not self._io_error_this_boot(record) and record.get('stage') == 'ACTIVE' \
                and 'SWAP_DISK_IO_ERROR' in self._observe(record, self._swaps())['reasons']:
            record['ioError'] = {'bootId': self._boot_id()}
            self._save(record)

    def _zram_backing_devices(self):
        devices = []
        for name in self.files.listdir('/sys/block'):
            if not name.startswith('zram'):
                continue
            try:
                value = self.files.read('/sys/block/%s/backing_dev' % name).strip()
            except (IOError, OSError):
                continue
            if value and value != 'none':
                devices.append(value)
        return devices

    def _swaps(self):
        """Enabled swap devices (resolved) with the bytes swapped out to each."""
        swaps = {}
        for line in self.files.read('/proc/swaps').splitlines()[1:]:
            fields = line.split()
            if len(fields) < 4:
                continue
            try:
                device = self.files.realpath(fields[0])
            except (IOError, OSError):
                device = fields[0]
            swaps[device] = int(fields[3]) * 1024
        return swaps

    def _signature(self, device):
        """The swap UUID, '' when blkid found no signature, None when the probe gave no answer."""
        result = self.run(['blkid', '-p', '-s', 'UUID', '-o', 'value', device], timeout=10)
        if result.get('returncode') == 0:
            return (result.get('stdout') or '').strip()
        # blkid -p exits 2 when it finds nothing, and on some probe errors too: a dry-run wipefs that
        # lists no swap signature confirms it. Any other answer, a timeout included, proves nothing.
        if result.get('returncode') == 2 and not (result.get('stderr') or '').strip():
            listed = self.run(['wipefs', '--no-act', '--noheadings', '--output', 'TYPE', device], timeout=10)
            if listed.get('returncode') == 0 and 'swap' not in (listed.get('stdout') or '').split():
                return ''
        return None

    # ------------------------------------------------------------ changes

    def prepare(self, candidate_id, overwrite):
        self._changes[self.record_path] = 'prepare'
        try:
            self._prepare(candidate_id, overwrite)
        finally:
            self._changes.pop(self.record_path, None)
        return self.inventory()

    def disable(self):
        self._changes[self.record_path] = 'disable'
        try:
            self._disable()
        finally:
            self._changes.pop(self.record_path, None)
        return self.inventory()

    def _prepare(self, candidate_id, overwrite):
        inventory = self.inventory()
        if 'SWAP_DISK_ALREADY_CONFIGURED' in inventory['preparationReasons']:
            raise Rejected('SWAP_DISK_ALREADY_CONFIGURED')
        if inventory['otherSwaps']:
            # ZRAM (or any other swap) is drained before the disk becomes the Host's only swap.
            raise Rejected('OTHER_SWAP_ACTIVE', {'devices': inventory['otherSwaps']})
        chosen = next((c for c in inventory['candidates'] if c['id'] == candidate_id), None)
        if chosen is None:
            raise Rejected('SWAP_DISK_CANDIDATE_NOT_FOUND')
        if chosen['state'] == 'NEEDS_OVERWRITE_CONFIRMATION' and overwrite is not True:
            raise Rejected('OVERWRITE_CONFIRMATION_REQUIRED')
        if chosen['state'] not in ('AVAILABLE', 'NEEDS_OVERWRITE_CONFIRMATION'):
            raise Rejected('SWAP_DISK_CANDIDATE_NOT_ELIGIBLE', {'reasons': chosen['reasons']})
        device = chosen['byIdPath']
        # The signature is chosen and recorded before the disk changes: an interrupted preparation is a fault
        # that disable cleans up, wiping only a signature this preparation wrote.
        record = {'stage': 'PREPARING', 'device': chosen['device'], 'byIdPath': chosen['byIdPath'], 'model': chosen['model'],
                  'serial': chosen['serial'], 'wwn': chosen['wwn'], 'capacityBytes': chosen['capacityBytes'], 'uuid': str(uuid.uuid4()),
                  'originalTuning': {},
                  'earlierIoError': {'bootId': self._boot_id(), 'time': self._last_io_error(chosen['device'])}}
        self._save(record)
        # The disk the administrator chose is checked again just before it is written:
        # a by-id link that now names another disk stops the preparation.
        target = self.files.realpath(device)
        if not self._matching_candidate(record, target, self.probe(self.host_uuid) or {}):
            self.files.remove(self.record_path)
            raise Rejected('SWAP_DISK_IDENTITY_MISMATCH')
        if chosen['state'] == 'NEEDS_OVERWRITE_CONFIRMATION':
            self._must(['wipefs', '-a', target])
            # Two commands write the disk: it is checked again between them.
            if self._verified_device(record) != target:
                raise Rejected('SWAP_DISK_IDENTITY_MISMATCH')
        self._must(['mkswap', '-L', SWAP_LABEL, '-U', record['uuid'], target])
        if self._signature(target) != record['uuid']:
            raise Rejected('SWAP_SIGNATURE_UNREADABLE')
        self._set_boot_entry(record['uuid'])
        self._must(['swapon', '--discard', device])
        record['stage'] = 'ACTIVE'
        self._save(record)
        self._tune(record, chosen['device'])

    def _disable(self):
        record = self._record()
        if not record:
            return
        swaps = self._swaps()
        disk = self._observe(record, swaps)
        device = disk.get('device')
        if not record.get('uuid'):
            raise Rejected('SWAP_DISK_PREPARATION_INCOMPLETE')
        # A preparation or disable that stopped part way may have left no signature of its own to wipe.
        unfinished = record.get('stage') in ('PREPARING', 'DISABLING')
        if 'SWAP_DISK_NOT_FOUND' in disk['reasons']:
            enabled = sorted(name for name in swaps if NVME_DEVICE.match(DELETED_DEVICE.sub('', name)))
            if enabled:
                # The kernel still uses the removed disk as swap: only a Host reboot releases it.
                raise Rejected('SWAP_DISK_NOT_FOUND', {'enabledSwaps': enabled})
            # The disk is gone and no longer swap: nothing is left to read back or to wipe.
            if record.get('originalTuning'):
                self._tune(record, None, restoring=True)
            self._set_boot_entry(None)
            self.files.remove(self.record_path)
            return
        if 'SWAP_DISK_IDENTITY_MISMATCH' in disk['reasons']:
            raise Rejected('SWAP_DISK_IDENTITY_MISMATCH')
        if device in swaps:
            if 'SWAP_DISK_SIGNATURE_MISMATCH' in disk['reasons']:
                raise Rejected('SWAP_DISK_SIGNATURE_MISMATCH')
            available = self._mem_available()
            required = swaps[device] + SWAPOFF_MARGIN_BYTES
            if available < required:
                raise Rejected('INSUFFICIENT_MEMORY_FOR_SWAPOFF', {
                    'swappedBytes': swaps[device], 'availableBytes': available, 'requiredBytes': required})
        path = record.get('byIdPath')
        signature = self._signature(path)
        # A disk with swap errors that is no longer swap is given up even if it cannot be read any more:
        # bad sectors can also make the probe find no signature at all.
        broken = not signature and record.get('ioError') and device not in swaps
        if not broken and (signature is None or not signature and not unfinished):
            # An unanswered probe keeps the record: the disk may still carry this preparation's signature.
            raise Rejected('SWAP_SIGNATURE_UNREADABLE')
        ours = signature == record['uuid']
        if ours:
            if not self._matching_candidate(record, self.files.realpath(path), self.probe(self.host_uuid) or {}):
                raise Rejected('SWAP_DISK_IDENTITY_MISMATCH')
            if record.get('stage') != 'DISABLING':
                # Recorded before any change: a restart part way does not enable the disk again,
                # and a retry after the wipe finds no signature and finishes the cleanup.
                record['stage'] = 'DISABLING'
                self._save(record)
        if device in swaps:
            self._must(['swapoff', record['byIdPath']], LONG_COMMAND_SECONDS)
            # The disk may have been replaced while swapoff ran: check it again before restoring or wiping.
            if not self._matching_candidate(record, self.files.realpath(path), self.probe(self.host_uuid) or {}):
                raise Rejected('SWAP_DISK_IDENTITY_MISMATCH')
            if ours:
                # A helper may have written another swap signature once the disk was off: only ours is wiped.
                signature = self._signature(path)
                if signature is None:
                    raise Rejected('SWAP_SIGNATURE_UNREADABLE')
                ours = signature == record['uuid']
        if record.get('originalTuning'):
            # A helper may have replaced the inactive signature. Only restore host settings in that case.
            self._tune(record, device if ours else None, restoring=True)
        if ours:
            # Checked again right before the wipe, after the tuning was restored: the disk and its signature
            # are read from the verified kernel device, which is also the one wiped.
            target = self._verified_device(record)
            signature = self._signature(target)
            if signature is None:
                raise Rejected('SWAP_SIGNATURE_UNREADABLE')
            if signature == record['uuid']:
                self._must(['wipefs', '-a', '-t', 'swap', target])
        self._set_boot_entry(None)
        self.files.remove(self.record_path)

    def _verified_device(self, record):
        """The kernel device of the recorded disk, checked against its identity just before it is written.

        Commands that write the disk get this name, not the by-id link: udev may point the link at another
        disk at any time, while a kernel name keeps naming the same disk until that disk is removed.
        """
        try:
            device = self.files.realpath(record.get('byIdPath'))
        except (IOError, OSError):
            raise Rejected('SWAP_DISK_NOT_FOUND')
        if not self._matching_candidate(record, device, self.probe(self.host_uuid) or {}):
            raise Rejected('SWAP_DISK_IDENTITY_MISMATCH')
        return device

    @staticmethod
    def _matching_candidate(record, device, probe):
        for item in probe.get('candidates') or []:
            if (item.get('type') != 'block' or item.get('device') != device
                    or 'SERIAL_IDENTITY_NOT_UNIQUE' in (item.get('reasons') or [])):
                continue
            stable = item.get('stableIdentity') or {}
            if (record.get('byIdPath') and record['byIdPath'] == item.get('byIdPath')
                    and record.get('serial') and record['serial'] == stable.get('serial')
                    and (not record.get('wwn') or record['wwn'] == stable.get('wwn'))):
                return item
        return None

    def restore(self):
        """Only a disk we finished preparing can be re-enabled after boot."""
        record = self._record()
        if not record:
            return False
        uuid = record.get('uuid')
        if not uuid or record.get('stage') != 'ACTIVE':
            # A disk being disabled keeps the boot entry its cleanup removed.
            raise Rejected('SWAP_DISK_PREPARATION_INCOMPLETE')
        # Also migrate an earlier managed fstab entry before the next boot.
        self._set_boot_entry(uuid)
        swaps = self._swaps()
        probe = self.probe(self.host_uuid) or {}
        disk = self._observe(record, swaps, probe)
        if disk['reasons'] not in ([], ['SWAP_DISK_NOT_ENABLED']):
            raise Rejected(disk['reasons'][0])
        device = disk['device']
        path = record.get('byIdPath')
        candidate = self._matching_candidate(record, device, probe)
        if device not in swaps:
            checked = self._candidate(candidate, None, self._zram_backing_devices())
            if checked['state'] not in ('AVAILABLE', 'NEEDS_OVERWRITE_CONFIRMATION'):
                raise Rejected('SWAP_DISK_CANDIDATE_NOT_ELIGIBLE', {'reasons': checked['reasons']})
            if self._signature(path) != uuid:
                raise Rejected('SWAP_DISK_SIGNATURE_MISMATCH')
            self._must(['swapon', '--discard', path])
        changed = False
        if record.get('ioError'):
            # The error was before a reboot and the disk checked out again: it is no longer a fault.
            del record['ioError']
            changed = True
        if record.get('device') != device:
            # The same disk, verified by identity and signature, came back under another name.
            record['device'] = device
            changed = True
        if changed:
            self._save(record)
        # Older Agent versions prepared disks without taking ownership of host tuning.
        if 'originalTuning' in record:
            self._tune(record, device)
        return True

    def _tuning_state(self, record, device):
        """Whether the Host settings disk swap needs are in effect, and those that are not."""
        applied = record.get('appliedTuning') or {}
        reasons = []
        for name, path, _ in self._tuning_knobs(record, device):
            if name not in applied:
                reasons.append('SWAP_TUNING_NOT_APPLIED:' + name)
                continue
            try:
                changed = applied[name] is None or self._tuning_value(name, path) != applied[name]
            except (IOError, OSError, ValueError):
                reasons.append('SWAP_TUNING_UNREADABLE:' + name)
                continue
            if changed:
                # An administrator's value is kept, not overwritten.
                reasons.append('SWAP_TUNING_CHANGED:' + name)
        return {'applied': not reasons, 'reasons': reasons}

    def _tuning_value(self, name, path):
        value = self.files.read(path).strip()
        if name == 'scheduler':
            for token in value.split():
                if token.startswith('[') and token.endswith(']'):
                    return token[1:-1]
            if value == 'none':
                return value
            raise ValueError('invalid scheduler: %s' % value)
        return str(int(value))

    def _tuning_knobs(self, record, device, restoring=False):
        """(name, path, value) of each Host setting disk swap changes on this Host."""
        knobs = [('watermark_scale_factor', '/proc/sys/vm/watermark_scale_factor', '200')]
        if restoring:
            minimum = record.get('originalTuning', {}).get('min_free_kbytes')
        else:
            # The validated guide specifies 1/2/3 GiB at 64/128/256 GB; leave smaller hosts alone.
            try:
                total = next((int(line.split()[1]) * 1024 for line in self.files.read('/proc/meminfo').splitlines()
                              if line.startswith('MemTotal:')), 0)
            except (IOError, OSError, ValueError, IndexError) as exc:
                logger.warning('Cannot determine swap memory reserve: %s', exc)
                total = 0
            minimum = next((str(size << 20) for gb, size in ((256, 3), (128, 2), (64, 1))
                            if total >= gb * 10 ** 9), None)
        if minimum:
            knobs.append(('min_free_kbytes', '/proc/sys/vm/min_free_kbytes', minimum))
        if device and NVME_DEVICE.match(device):
            queue = '/sys/block/%s/queue/' % os.path.basename(_nvme_disk(device))
            knobs.extend([('scheduler', queue + 'scheduler', 'mq-deadline'),
                          ('nr_requests', queue + 'nr_requests', '64')])
        return knobs

    def _tune(self, record, device, restoring=False):
        original = record.get('originalTuning', {})
        knobs = self._tuning_knobs(record, device, restoring)
        current = self._tuning_value

        # Capture queue depth before switching scheduler, which can reset it.
        if not restoring:
            saved = dict(original)
            for name, path, _ in knobs:
                if name not in saved:
                    try:
                        saved[name] = current(name, path)
                    except (IOError, OSError, ValueError) as exc:
                        logger.warning('Cannot read swap tuning %s: %s', path, exc)
            if saved != original:
                record['originalTuning'] = saved
                try:
                    self._save(record)
                except (IOError, OSError) as exc:
                    logger.warning('Cannot save original swap tuning: %s', exc)
                    return
                original = saved
        # The values the Agent set; None marks one an administrator changed afterwards, which stays theirs.
        # A record from an older Agent has none and is restored as before.
        applied = record.get('appliedTuning')
        owned = dict(applied or {})
        scheduler_written = False
        depth = None
        # Without the current depth the scheduler is left as it is: switching it would reset a depth
        # an administrator may have set.
        keep_queue = False
        queue_depth = next((path for name, path, _ in knobs if name == 'nr_requests'), None)
        if not restoring and queue_depth and 'nr_requests' in original and applied and 'nr_requests' in applied:
            # Setting the scheduler again resets the depth: an administrator's depth is read before, and kept.
            try:
                actual = current('nr_requests', queue_depth)
                if applied['nr_requests'] is None or actual not in (applied['nr_requests'], original['nr_requests']):
                    depth = actual
            except (IOError, OSError, ValueError) as exc:
                logger.warning('Cannot read swap tuning %s, its queue is left as it is: %s', queue_depth, exc)
                keep_queue = True
        if restoring and queue_depth and 'nr_requests' in original:
            # Restoring the scheduler resets the queue depth, so whose depth it is is decided before,
            # and recorded: a retry after the scheduler was restored still restores the same value.
            depth = record.get('restoreQueueDepth')
            if depth is None:
                try:
                    actual = current('nr_requests', queue_depth)
                    mine = applied is None or 'nr_requests' not in applied or (
                        applied['nr_requests'] is not None and actual in (applied['nr_requests'], original['nr_requests']))
                    depth = original['nr_requests'] if mine else actual
                    record['restoreQueueDepth'] = depth
                    self._save(record)
                except (IOError, OSError, ValueError) as exc:
                    raise Rejected('SWAP_DISK_COMMAND_FAILED', {'command': queue_depth, 'stderr': str(exc)})
        for name, path, target in knobs:
            if name not in original or (name == 'scheduler' and 'nr_requests' not in original):
                continue
            if keep_queue and name in ('scheduler', 'nr_requests'):
                continue
            try:
                actual = current(name, path)
                # Changing the scheduler resets the queue depth: that value is the kernel's, not an administrator's.
                reset = name == 'nr_requests' and scheduler_written
                if name == 'nr_requests' and depth is not None:
                    target = depth
                elif not reset and applied is not None and name in applied and (
                        applied[name] is None or actual not in (applied[name], original[name])):
                    # Back at its original value it was reset, as at boot; any other value is the administrator's.
                    if applied[name] is not None:
                        logger.info('Swap tuning %s is %s, not the %s the Agent set; it is left as it is',
                                    path, actual, applied[name])
                    owned[name] = None
                    continue
                elif restoring:
                    if applied is not None and actual != applied.get(name):
                        continue
                    target = original[name]
                elif name in ('watermark_scale_factor', 'min_free_kbytes'):
                    target = str(max(int(original[name]), int(actual), int(target)))
                if actual != target:
                    self.files.write_kernel(path, target)
                    scheduler_written = scheduler_written or name == 'scheduler'
                    if current(name, path) != target:
                        raise ValueError('expected %s after write' % target)
                if not restoring:
                    owned[name] = None if name == 'nr_requests' and depth is not None else target
            except (IOError, OSError, ValueError) as exc:
                if restoring:
                    # Keep the signature and original values so disable can be retried.
                    raise Rejected('SWAP_DISK_COMMAND_FAILED', {'command': path, 'stderr': str(exc)})
                logger.warning('Cannot apply swap tuning %s: %s', path, exc)
        if restoring and record.pop('restoreQueueDepth', None) is not None:
            # Restored and read back: a later retry decides again, keeping a depth set since.
            try:
                self._save(record)
            except (IOError, OSError) as exc:
                raise Rejected('SWAP_DISK_COMMAND_FAILED', {'command': self.record_path, 'stderr': str(exc)})
        if not restoring and owned != (applied or {}):
            record['appliedTuning'] = owned
            try:
                self._save(record)
            except (IOError, OSError) as exc:
                logger.warning('Cannot save applied swap tuning: %s', exc)

    def _set_boot_entry(self, uuid):
        """Keep exactly one marked fstab line, for this signature; None removes it."""
        original = self.files.read(FSTAB)
        lines = [line for line in original.splitlines() if not line.rstrip().endswith(FSTAB_MARK)]
        if uuid:
            lines.append('UUID=%s none swap noauto,discard,nofail 0 0 %s' % (uuid, FSTAB_MARK))
        updated = '\n'.join(lines) + '\n'
        if original != updated:
            self.files.write(FSTAB, updated)

    def _mem_available(self):
        for line in self.files.read('/proc/meminfo').splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
        raise Rejected('MEMORY_AVAILABILITY_UNKNOWN')

    def _must(self, argv, timeout=60):
        result = self.run(argv, timeout=timeout)
        if result.get('returncode') != 0:
            raise Rejected('SWAP_DISK_COMMAND_FAILED', {'command': argv[0], 'stderr': (result.get('stderr') or '')[-500:]})

    def _record(self):
        try:
            record = json.loads(self.files.read(self.record_path))
        except (IOError, OSError) as exc:
            if exc.errno == 2:
                return None
            raise
        except ValueError:
            raise Rejected('SWAP_DISK_RECORD_INVALID')
        if not isinstance(record, dict) or not record:
            raise Rejected('SWAP_DISK_RECORD_INVALID')
        return record

    def _save(self, record):
        self.files.write(self.record_path, json.dumps(record, sort_keys=True))
