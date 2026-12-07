"""Protection of the Host's own services from memory pressure (FR-34).

The management node sends the services to protect, each with its share of the
Host's memory, and the budget for all of them (the Host's reserved memory). For
every service found on this Host the Agent writes a systemd drop-in:

- MemorySwapMax=0: never swapped out (cgroup v2 only);
- MemoryMin: memory the kernel never reclaims from the service, so it keeps
  running when the VMs use up the Host's memory (cgroup v2 only);
- OOMScoreAdjust: killed last; also written to the running processes, which a
  drop-in only reaches at their next start.

cgroup v2 protects a group only within its parent's protection, so every slice
holding a protected service, and the slices above it, get the sum of what they
hold. The sums follow where each service runs now, not the manifest it is in:
a service a role manifest moves into its role slice counts there once it has
been restarted into it.

Everything is written in this module's own drop-in file, so withdrawing removes
exactly what it wrote and leaves the resource isolation drop-ins alone. After
systemd reloads, the values the kernel actually holds are read back: a systemd
that does not know MemoryMin= ignores the line and only logs it.
"""

import json
import logging
import os

from kvmagent.plugins.memory_swap_disks import _LocalFiles
from kvmagent.plugins.memory_writeback_backends import _run_command

logger = logging.getLogger(__name__)

UNIT_ROOT = '/etc/systemd/system'
DROP_IN = '60-zstack-memory-protection.conf'
# Written by hand from the field guide before this was a product feature; it sorts after ours and wins.
MANUAL_DROP_IN = '90-disk-swap.conf'
CGROUP_ROOT = '/sys/fs/cgroup'
CGROUP_V1_SYSTEMD = '/sys/fs/cgroup/systemd'
# Under high availability the management node runs in root's session, not in its systemd unit.
ROOT_SESSIONS = 'user-0.slice'
MANAGEMENT_NODE_PROCESS = 'org.apache.catalina.startup.Bootstrap'
PAGE = 4096
# Withdrawing gives a process this when the value it had before is not known.
DEFAULT_OOM_SCORE_ADJ = 0


class Rejected(Exception):
    def __init__(self, reason):
        Exception.__init__(self, reason)
        self.reason = reason


class _Files(_LocalFiles):
    def exists(self, path):
        return os.path.exists(path)

    def makedirs(self, path):
        if not os.path.isdir(path):
            os.makedirs(path, 0o755)

    def rmdir(self, path):
        os.rmdir(path)

    def read_or_none(self, path):
        try:
            return self.read(path)
        except (IOError, OSError):
            return None

    def processes(self, cgroup_dir):
        """Every process in a cgroup and the groups below it."""
        pids = []
        for directory, _, names in os.walk(cgroup_dir):
            if 'cgroup.procs' in names:
                text = self.read_or_none(os.path.join(directory, 'cgroup.procs')) or ''
                pids.extend(line.strip() for line in text.splitlines() if line.strip())
        return pids


def _parse_size(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None  # infinity, empty or unknown: no limit of its own
    return number if number > 0 else None


def _parse_oom(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _slice_ancestors(control_group):
    """The slices a control group sits in, innermost first: /a.slice/b.slice/c.service -> b.slice, a.slice."""
    parts = [p for p in (control_group or '').split('/') if p]
    return [p for p in reversed(parts[:-1]) if p.endswith('.slice')]


class ServiceProtection(object):
    def __init__(self, record_path, unit_properties, runner=None, filesystem=None):
        self.record_path = record_path
        self.show = unit_properties
        self.run = runner or _run_command
        self.files = filesystem or _Files()
        self.changed = False

    # ------------------------------------------------------------ entry point

    def apply(self, command):
        if not isinstance(command, dict) or not isinstance(command.get('enabled'), bool):
            raise Rejected('INVALID_SERVICE_PROTECTION')
        if not command['enabled']:
            return self.withdraw()
        entries = command.get('entries')
        budget = command.get('budgetBytes')
        if not isinstance(entries, list) or (budget is not None and (isinstance(budget, bool) or
                                                                       not isinstance(budget, int) or budget < 0)):
            raise Rejected('INVALID_SERVICE_PROTECTION')
        v2 = self.files.exists(os.path.join(CGROUP_ROOT, 'cgroup.controllers'))
        total = self._mem_total()
        services = []
        for entry in entries:
            service = self._resolve(entry, total, v2)
            if service:
                services.append(service)
        scale = self._fit_budget(services, budget)
        slices = self._slice_sums(services) if v2 else {}
        drop_ins = {}
        for service in services:
            if service['status'] == 'PROTECTED':
                drop_ins[service['unit']] = self._unit_lines(service, v2)
        for name, low in list(slices.items()):
            # A protected slice that also holds protected services reserves the larger of the two.
            lines = drop_ins.setdefault(name, ['[Slice]'])
            own = [l for l in lines if l.startswith('MemoryMin=')]
            if own:
                low = max(low, int(own[0].split('=', 1)[1]))
                lines.remove(own[0])
            lines.append('MemoryMin=%d' % low)
            values = self.show(name, 'ControlGroup', 'MemoryMax')
            # The slice's own limit, so that a reservation it cuts off can be shown.
            slices[name] = {'memoryMinBytes': low, 'memoryMaxBytes': _parse_size(values.get('MemoryMax')),
                            'controlGroup': values.get('ControlGroup') or ''}
        written = set(self._write_drop_in(unit, '\n'.join(lines) + '\n') for unit, lines in sorted(drop_ins.items()))
        record = self._record()
        for path in self._our_drop_ins(record):
            if path not in written:
                self._remove(path)
        state = {'enabled': True, 'cgroupVersion': 2 if v2 else 1, 'budgetBytes': budget,
                 'scale': scale, 'services': services, 'slices': slices,
                 'manualDropIns': self._manual_drop_ins(),
                 'dropIns': sorted(written), 'oomBefore': dict(record.get('oomBefore') or {})}
        # Resent every few minutes: systemd reloads only when a drop-in changed, or the last reload failed.
        if self.changed or record.get('reloadPending'):
            try:
                self._reload()
            except Rejected:
                self._save(dict(state, reloadPending=True))
                raise
        alive = set()
        for service in services:
            if service['status'] == 'PROTECTED' and service.get('oomScoreAdjust') is not None:
                alive.update(self._lower_oom(service, service['oomScoreAdjust'], v2, state['oomBefore']))
        state['oomBefore'] = dict((pid, value) for pid, value in state['oomBefore'].items() if pid in alive)
        if v2:
            self._check_applied(drop_ins, services, slices)
        self._save(state)
        return self._public(state)

    def withdraw(self):
        record = self._record()
        v2 = self.files.exists(os.path.join(CGROUP_ROOT, 'cgroup.controllers'))
        for path in self._our_drop_ins(record):
            self._remove(path)
        if self.changed or record.get('reloadPending'):
            self._reload()
        before = record.get('oomBefore') or {}
        for service in record.get('services') or []:
            if service.get('oomScoreAdjust') is not None:
                self._restore_oom(self._located(service), before, v2)
        state = {'enabled': False, 'services': [], 'slices': {}, 'dropIns': [],
                 'manualDropIns': self._manual_drop_ins()}
        self._save(state)
        return self._public(state)

    def state(self):
        record = self._record()
        return self._public(record) if record else None

    # ------------------------------------------------------------ resolution

    def _resolve(self, entry, total, v2):
        if not isinstance(entry, dict):
            raise Rejected('INVALID_SERVICE_PROTECTION')
        name = entry.get('unit')
        if not isinstance(name, str) or not name.endswith(('.service', '.slice')) or '/' in name:
            raise Rejected('INVALID_SERVICE_PROTECTION')
        service = {'unit': name, 'swapOnly': entry.get('swapOnly') is True}
        if entry.get('managementNode') is True:
            # Only a Host where the management node runs in root's session protects that session.
            processes = self._management_node_processes()
            if not processes:
                return None
            service['processes'] = processes
        values = self.show(name, 'LoadState', 'ActiveState', 'ControlGroup', 'MemoryMax', 'OOMScoreAdjust')
        if not values:
            # A failed query is not a missing service: keep what was written and try again next time.
            raise Rejected('SERVICE_QUERY_FAILED')
        # systemd loads any slice name it is asked about: a slice is on this Host only while it runs.
        present = values.get('LoadState') == 'loaded' and (
            not name.endswith('.slice') or values.get('ActiveState') == 'active')
        if not present and not service.get('processes'):
            return dict(service, status='NOT_FOUND')
        service['controlGroup'] = values.get('ControlGroup') or ''
        if not v2 and service['swapOnly']:
            return None  # nothing but swap to keep, which cgroup v1 cannot
        if not service['swapOnly'] and v2 and not service.get('processes'):
            # The management node's sessions get no reservation: without memory_recursiveprot a slice's
            # reservation does not reach the session groups inside it.
            ratio, cap = entry.get('ratio'), entry.get('capBytes')
            if (isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1 or
                    isinstance(cap, bool) or not isinstance(cap, int) or cap < 0):
                raise Rejected('INVALID_SERVICE_PROTECTION')
            low = min(int(total * ratio), cap)
            own = _parse_size(values.get('MemoryMax'))
            if own is not None:
                low = min(low, own)
            # The kernel keeps memory.min in pages: an aligned value reads back unchanged.
            service['memoryMinBytes'] = low // PAGE * PAGE
        oom = entry.get('oomScoreAdjust')
        if not service['swapOnly'] and oom is not None:
            if isinstance(oom, bool) or not isinstance(oom, int) or not -1000 <= oom <= 1000:
                raise Rejected('INVALID_SERVICE_PROTECTION')
            configured = _parse_oom(values.get('OOMScoreAdjust'))
            # Only ever lowered: a service its unit already keeps lower is left as it is.
            if configured is None or configured > oom:
                service['oomScoreAdjust'] = oom
        service['status'] = 'PROTECTED'
        if not v2:
            # Without cgroup v2 only the kill order can be kept.
            service['reason'] = 'CGROUP_V1'
        return service

    @staticmethod
    def _fit_budget(services, budget):
        """Shrink every reservation by the same factor when together they exceed the Host's reserved memory."""
        wanted = sum(s.get('memoryMinBytes') or 0 for s in services if s['status'] == 'PROTECTED')
        scale = 1.0
        if budget is not None and wanted > budget:
            scale = float(budget) / wanted
        for service in services:
            if service.get('memoryMinBytes'):
                service['memoryMinBytes'] = int(service['memoryMinBytes'] * scale) // PAGE * PAGE
        return scale

    @staticmethod
    def _slice_sums(services):
        sums = {}
        for service in services:
            low = service.get('memoryMinBytes')
            if service['status'] != 'PROTECTED' or not low:
                continue
            group = service.get('controlGroup') or ''
            parents = _slice_ancestors(group)
            if service['unit'].endswith('.slice'):
                # The slice's own reservation is written in its drop-in; its parents still need the sum.
                parents = [p for p in parents if p != service['unit']]
            for name in parents:
                sums[name] = sums.get(name, 0) + low
        return sums

    # ------------------------------------------------------------ writes

    @staticmethod
    def _unit_lines(service, v2):
        section = 'Slice' if service['unit'].endswith('.slice') else 'Service'
        lines = ['[%s]' % section]
        if v2:
            lines.append('MemorySwapMax=0')
            if service.get('memoryMinBytes'):
                lines.append('MemoryMin=%d' % service['memoryMinBytes'])
        if section == 'Service' and service.get('oomScoreAdjust') is not None:
            lines.append('OOMScoreAdjust=%d' % service['oomScoreAdjust'])
        return lines

    def _write_drop_in(self, unit, text):
        directory = os.path.join(UNIT_ROOT, unit + '.d')
        path = os.path.join(directory, DROP_IN)
        if self.files.read_or_none(path) != text:
            self.files.makedirs(directory)
            self.files.write(path, text)
            self.changed = True
        return path

    def _remove(self, path):
        if self.files.read_or_none(path) is not None:
            self.files.remove(path)
            self.changed = True
        # The directory is left: resource isolation writes and removes its own drop-in there too.

    def _our_drop_ins(self, record):
        """Every drop-in of this module on the Host, recorded or not, so another writer's are found too."""
        paths = set(record.get('dropIns') or [])
        try:
            names = self.files.listdir(UNIT_ROOT)
        except (IOError, OSError):
            names = []
        for name in names:
            path = os.path.join(UNIT_ROOT, name, DROP_IN)
            if name.endswith('.d') and self.files.exists(path):
                paths.add(path)
        return sorted(paths)

    def _reload(self):
        result = self.run(['systemctl', 'daemon-reload'], timeout=30)
        if result.get('returncode'):
            raise Rejected('SYSTEMD_RELOAD_FAILED')

    def _pids(self, service, v2):
        pids = list(service.get('processes') or [])
        group = service.get('controlGroup')
        if group and not service['unit'].endswith('.slice'):
            root = CGROUP_ROOT if v2 else CGROUP_V1_SYSTEMD
            pids.extend(self.files.processes(os.path.join(root, group.lstrip('/'))))
        return pids

    def _lower_oom(self, service, value, v2, before):
        """A drop-in reaches a process at its next start; the running ones are lowered here, never raised."""
        pids = self._pids(service, v2)
        for pid in pids:
            current = _parse_oom(self.files.read_or_none('/proc/%s/oom_score_adj' % pid))
            if current is not None and current <= value:
                continue
            before.setdefault(pid, current)
            self._write_oom(pid, value)
        return pids

    def _restore_oom(self, service, before, v2):
        """Give back what each process had; one started with the drop-in only had the default."""
        for pid in self._pids(service, v2):
            if pid in before:
                previous = before[pid]
            elif _parse_oom(self.files.read_or_none('/proc/%s/oom_score_adj' % pid)) == service['oomScoreAdjust']:
                previous = None
            else:
                continue  # left as it was: it already had a lower value of its own
            self._write_oom(pid, DEFAULT_OOM_SCORE_ADJ if previous is None else previous)

    def _write_oom(self, pid, value):
        try:
            self.files.write_kernel('/proc/%s/oom_score_adj' % pid, str(value))
        except (IOError, OSError) as exc:
            # A process that exited meanwhile needs nothing.
            logger.debug('cannot set oom_score_adj of %s: %s', pid, exc)

    def _check_applied(self, drop_ins, services, slices):
        """Read back what the kernel holds; a value systemd did not apply leaves its unit unprotected."""
        groups = dict((s['unit'], s.get('controlGroup')) for s in services)
        groups.update((name, value['controlGroup']) for name, value in slices.items())
        missing = {}
        for unit, lines in drop_ins.items():
            group = groups.get(unit)
            directory = os.path.join(CGROUP_ROOT, (group or '').lstrip('/'))
            if not group or not self.files.exists(directory):
                continue  # not running: it gets the values when it starts
            wanted = [l.split('=', 1)[1] for l in lines if l.startswith('MemoryMin=')]
            swap = self.files.read_or_none(os.path.join(directory, 'memory.swap.max'))
            low = self.files.read_or_none(os.path.join(directory, 'memory.min'))
            if 'MemorySwapMax=0' in lines and (swap or '').strip() != '0':
                missing[unit] = 'SWAP_MAX_NOT_APPLIED'
            elif wanted and (low or '').strip() != wanted[0]:
                missing[unit] = 'MEMORY_MIN_NOT_APPLIED'
        for service in services:
            if service['status'] == 'PROTECTED' and service['unit'] in missing:
                service['status'] = 'UNSUPPORTED'
                service['reason'] = missing[service['unit']]
        for name, value in slices.items():
            if name in missing:
                value['reason'] = missing[name]

    # ------------------------------------------------------------ reads

    def _located(self, service):
        values = self.show(service['unit'], 'ControlGroup')
        return dict(service, controlGroup=values.get('ControlGroup') or service.get('controlGroup'))

    def _management_node_processes(self):
        group = os.path.join(CGROUP_ROOT, 'user.slice', ROOT_SESSIONS)
        found = []
        for pid in self.files.processes(group):
            command = self.files.read_or_none('/proc/%s/cmdline' % pid) or ''
            if MANAGEMENT_NODE_PROCESS in command:
                found.append(pid)
        return found

    def _mem_total(self):
        for line in (self.files.read_or_none('/proc/meminfo') or '').splitlines():
            if line.startswith('MemTotal:'):
                return int(line.split()[1]) * 1024
        raise Rejected('MEMORY_TOTAL_UNKNOWN')

    def _manual_drop_ins(self):
        found = []
        try:
            names = self.files.listdir(UNIT_ROOT)
        except (IOError, OSError):
            return found
        for name in sorted(names):
            if name.endswith('.d') and self.files.exists(os.path.join(UNIT_ROOT, name, MANUAL_DROP_IN)):
                found.append(name[:-2])
        return found

    def _record(self):
        text = self.files.read_or_none(self.record_path)
        try:
            value = json.loads(text) if text else {}
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _save(self, state):
        self.files.makedirs(os.path.dirname(self.record_path))
        self.files.write(self.record_path, json.dumps(state, sort_keys=True))

    @staticmethod
    def _public(state):
        services = [dict((k, v) for k, v in s.items() if k not in ('processes', 'controlGroup'))
                    for s in state.get('services') or []]
        slices = dict((name, dict((k, v) for k, v in value.items() if k != 'controlGroup'))
                      for name, value in (state.get('slices') or {}).items())
        return {'enabled': state.get('enabled'), 'cgroupVersion': state.get('cgroupVersion'),
                'budgetBytes': state.get('budgetBytes'), 'scale': state.get('scale'), 'services': services,
                'slices': slices, 'manualDropIns': state.get('manualDropIns') or []}
