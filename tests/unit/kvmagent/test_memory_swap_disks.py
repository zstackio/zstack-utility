import json

import pytest

from kvmagent.plugins import memory_swap_disks as swap

HOST = 'a4157f3ca1214b3183b65f4a9fecfcf3'
DEV = '/dev/nvme0n1'
BY_ID = '/dev/disk/by-id/nvme-INTEL_SSDPE2KX020T8_PHLJ0001'
SIG = '2f1d7c1e-6a1e-4c55-9d1a-1b5d2a7e9c01'


def candidate(device=DEV, by_id=BY_ID, serial='PHLJ0001', reasons=None, state=None, capacity=2 << 40):
    reasons = list(reasons or [])
    return {'identity': 'candidate:' + device, 'type': 'block', 'path': by_id or device, 'device': device,
            'byIdPath': by_id, 'capacityBytes': capacity, 'transport': 'nvme',
            'state': state or ('INELIGIBLE' if reasons else 'NEEDS_OFFLINE_PREPARATION'),
            'reasons': reasons or ['NEEDS_OFFLINE_PREPARATION'],
            'stableIdentity': {'serial': serial, 'wwn': 'eui.0001', 'byIdPath': by_id}}


class Host(object):
    """A host with one swap table, one fstab, block signatures and memory, driven by the commands run."""

    def __init__(self, candidates=None, swaps=None, signatures=None, mem_available_kib=64 << 20):
        self.candidates = candidates if candidates is not None else [candidate()]
        self.swaps = dict(swaps or {})  # device -> used KiB
        self.signatures = dict(signatures or {})  # device -> swap UUID ('' for another signature)
        self.files = {'/etc/fstab': 'UUID=root / xfs defaults 0 0\n'}
        self.queue = '/sys/block/nvme0n1/queue/'
        self.files.update({'/proc/sys/vm/min_free_kbytes': '65536', '/proc/sys/vm/watermark_scale_factor': '10',
                           self.queue + 'scheduler': '[none] mq-deadline', self.queue + 'nr_requests': '128'})
        self.mem_total_kib = 268435456
        self.mem_available_kib = mem_available_kib
        self.links = {BY_ID: DEV}
        self.zram_backing = {}  # zram device name -> backing_dev
        self.files.update({'/proc/sys/kernel/random/boot_id': 'boot-1\n', '/sys/class/block/nvme0n1/dev': '259:0\n'})
        self.kernel_log = []
        self.commands = []
        self.fail = {}

    def probe(self, host_uuid):
        assert host_uuid == HOST
        return {'status': 'AVAILABLE', 'reasons': [], 'candidates': [dict(c) for c in self.candidates]}

    def listdir(self, path):
        assert path == '/sys/block'
        return sorted(['nvme0n1', 'sda'] + list(self.zram_backing))

    def read(self, path):
        if path.startswith('/sys/block/zram') and path.endswith('/backing_dev'):
            return self.zram_backing[path.split('/')[3]] + '\n'
        if path.startswith('/sys/block/') and path.endswith('/backing_dev'):
            raise IOError(2, 'missing')
        if path == '/proc/swaps':
            rows = ['Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority']
            rows += ['%s partition 1000 %d -2' % (d, used) for d, used in sorted(self.swaps.items())]
            return '\n'.join(rows) + '\n'
        if path == '/proc/meminfo':
            return 'MemTotal: %d kB\nMemAvailable: %d kB\n' % (self.mem_total_kib, self.mem_available_kib)
        if path not in self.files:
            raise IOError(2, 'missing')
        return self.files[path]

    def write(self, path, text):
        self.files[path] = text

    def write_kernel(self, path, value):
        assert path in self.files
        if path.endswith('/scheduler'):
            self.files[path] = '[none] mq-deadline' if value == 'none' else 'none [mq-deadline]'
            self.files[self.queue + 'nr_requests'] = '256'
        else:
            self.files[path] = value

    def remove(self, path):
        self.files.pop(path, None)

    def realpath(self, path):
        if path.startswith('/dev/disk/by-id/') and path not in self.links:
            raise OSError(2, 'missing')
        return self.links.get(path, path)

    def run(self, argv, timeout=5):
        self.commands.append(list(argv))
        name = argv[0]
        if name in self.fail:
            return {'returncode': 1, 'stdout': '', 'stderr': self.fail[name]}
        device = self.links.get(argv[-1], argv[-1])
        if name == 'dmesg':
            return {'returncode': 0, 'stdout': '\n'.join(self.kernel_log), 'stderr': ''}
        if name == 'blkid':
            value = self.signatures.get(device)
            return {'returncode': 0 if value else 2, 'stdout': (value + '\n') if value else '', 'stderr': ''}
        if name == 'wipefs' and '--no-act' in argv:
            value = self.signatures.get(device)
            return {'returncode': 0, 'stdout': '' if value is None else 'swap\n' if value else 'xfs\n', 'stderr': ''}
        if name == 'wipefs':
            self.signatures.pop(device, None)
        elif name == 'mkswap':
            self.signatures[device] = argv[argv.index('-U') + 1] if '-U' in argv else SIG
        elif name == 'swapon':
            self.swaps[device] = 0
        elif name == 'swapoff':
            self.swaps.pop(device, None)
        return {'returncode': 0, 'stdout': '', 'stderr': ''}


@pytest.fixture(autouse=True)
def chosen_signature(monkeypatch):
    # The preparation chooses its signature before formatting; the tests know it in advance.
    monkeypatch.setattr(swap.uuid, 'uuid4', lambda: SIG)


def disks(host, writeback_device=None):
    return swap.SwapDisks(HOST, '/var/lib/zstack/memory-optimization/operations/swap-disk',
                          runner=host.run, filesystem=host, probe=host.probe, writeback_device=writeback_device)


def ran(host, name):
    return [c for c in host.commands if c[0] == name and '--no-act' not in c]


def test_a_blank_local_nvme_disk_is_a_candidate_and_nothing_is_configured():
    inventory = disks(Host()).inventory()
    assert inventory['status'] == 'NOT_CONFIGURED' and inventory['canPrepare'] is True
    assert [(c['device'], c['state'], c['serial']) for c in inventory['candidates']] == [(DEV, 'AVAILABLE', 'PHLJ0001')]


def test_metrics_active_check_uses_owned_swap_identity_without_hardware_probe():
    host = Host(swaps={DEV: 12}, signatures={DEV: SIG})
    host.probe = lambda host_uuid: pytest.fail('metrics must not run the hardware inventory probe')
    manager = disks(host)
    host.files[manager.record_path] = json.dumps({
        'stage': 'ACTIVE', 'device': DEV, 'byIdPath': BY_ID, 'uuid': SIG})

    assert manager.active_for_metrics() is True
    assert [command[0] for command in host.commands] == ['blkid']


def test_metrics_active_check_does_not_attribute_other_swap_usage_to_owned_disk():
    host = Host(swaps={DEV: 12, '/dev/zram0': 7}, signatures={DEV: SIG})
    manager = disks(host)
    host.files[manager.record_path] = json.dumps({
        'stage': 'ACTIVE', 'device': DEV, 'byIdPath': BY_ID, 'uuid': SIG})

    assert manager.active_for_metrics() is None


def test_metrics_active_check_with_missing_by_id_link_does_not_report_disabled():
    host = Host(swaps={DEV: 12}, signatures={DEV: SIG})
    host.links.pop(BY_ID)
    manager = disks(host)
    host.files[manager.record_path] = json.dumps({
        'stage': 'ACTIVE', 'device': DEV, 'byIdPath': BY_ID, 'uuid': SIG})

    assert manager.active_for_metrics() is None


def test_an_unowned_nvme_swap_without_its_managed_record_is_unknown():
    host = Host(swaps={'/dev/nvme1n1p1': 12})
    assert disks(host).active_for_metrics() is None


def test_a_system_swap_partition_without_a_managed_record_is_disabled():
    host = Host(swaps={'/dev/sda2': 12})
    assert disks(host).active_for_metrics() is False


def test_incomplete_managed_record_with_only_system_swap_is_not_active():
    host = Host(swaps={'/dev/sda2': 12})
    host.files[disks(host).record_path] = json.dumps(
        {'stage': 'PREPARING', 'device': DEV, 'byIdPath': BY_ID, 'uuid': SIG})
    assert disks(host).active_for_metrics() is False


def test_metrics_keeps_other_swap_unknown_when_managed_record_is_active():
    host = Host(swaps={DEV: 12, '/dev/sda2': 3}, signatures={DEV: SIG})
    manager = disks(host)
    host.files[manager.record_path] = json.dumps(
        {'stage': 'ACTIVE', 'device': DEV, 'byIdPath': BY_ID, 'uuid': SIG})
    assert manager.active_for_metrics() is None


def test_zram_only_swap_without_a_disk_record_is_disabled_for_disk_swap_metrics():
    host = Host(swaps={'/dev/zram0': 12})

    assert disks(host).active_for_metrics() is False


def test_metrics_active_check_does_not_treat_a_zram_backing_device_as_disk_swap():
    host = Host(swaps={DEV: 12}, signatures={DEV: SIG})
    host.zram_backing['zram0'] = DEV
    manager = disks(host)
    host.files[manager.record_path] = json.dumps({
        'stage': 'ACTIVE', 'device': DEV, 'byIdPath': BY_ID, 'uuid': SIG})

    assert manager.active_for_metrics() is None


@pytest.mark.parametrize('device,reasons,state', [
    ('/dev/sdb', [], 'INELIGIBLE'),
    (DEV, ['SYSTEM_OR_MOUNTED_DEVICE'], 'INELIGIBLE'),
    (DEV, ['EXISTING_FILESYSTEM_OR_PARTITION_SIGNATURE'], 'NEEDS_OVERWRITE_CONFIRMATION'),
    (DEV, ['EXISTING_FILESYSTEM_OR_PARTITION_SIGNATURE', 'SERIAL_IDENTITY_MISSING'], 'INELIGIBLE'),
])
def test_only_a_local_nvme_disk_without_other_risks_can_become_the_swap_disk(device, reasons, state):
    item = disks(Host([candidate(device=device, reasons=reasons)])).inventory()['candidates'][0]
    assert item['state'] == state
    if device == '/dev/sdb':
        assert 'NOT_LOCAL_NVME_DEVICE' in item['reasons']


def test_a_partition_of_a_local_nvme_disk_is_a_candidate():
    item = disks(Host([candidate(device='/dev/nvme0n1p3')])).inventory()['candidates'][0]
    assert item['state'] == 'AVAILABLE'


def test_preparing_formats_and_enables_disk_but_defers_boot_activation_to_agent():
    host = Host()
    result = disks(host).prepare('candidate:' + DEV, overwrite=False)
    assert result['status'] == 'ACTIVE' and result['swapDisk']['uuid'] == SIG
    assert ran(host, 'mkswap') == [['mkswap', '-L', swap.SWAP_LABEL, '-U', SIG, DEV]]
    assert ran(host, 'swapon') == [['swapon', '--discard', BY_ID]]
    assert 'UUID=%s none swap noauto,discard,nofail 0 0 %s' % (SIG, swap.FSTAB_MARK) in host.files['/etc/fstab']
    assert host.files['/etc/fstab'].startswith('UUID=root / xfs defaults 0 0\n')
    record = json.loads(host.files['/var/lib/zstack/memory-optimization/operations/swap-disk'])
    assert record['stage'] == 'ACTIVE' and record['serial'] == 'PHLJ0001' and record['byIdPath'] == BY_ID
    assert not ran(host, 'wipefs')


def test_a_disk_with_data_is_overwritten_only_when_confirmed():
    host = Host([candidate(reasons=['EXISTING_FILESYSTEM_OR_PARTITION_SIGNATURE'])], signatures={DEV: ''})
    with pytest.raises(swap.Rejected) as error:
        disks(host).prepare('candidate:' + DEV, overwrite=False)
    assert error.value.reason == 'OVERWRITE_CONFIRMATION_REQUIRED' and not ran(host, 'mkswap')
    disks(host).prepare('candidate:' + DEV, overwrite=True)
    assert ran(host, 'wipefs') == [['wipefs', '-a', DEV]] and ran(host, 'mkswap')


@pytest.mark.parametrize('setup,reason', [
    (lambda h: h.swaps.update({'/dev/zram0': 0}), 'OTHER_SWAP_ACTIVE'),
    (lambda h: setattr(h, 'candidates', [candidate(reasons=['SYSTEM_OR_MOUNTED_DEVICE'])]), 'SWAP_DISK_CANDIDATE_NOT_ELIGIBLE'),
    (lambda h: setattr(h, 'candidates', []), 'SWAP_DISK_CANDIDATE_NOT_FOUND'),
])
def test_preparation_is_refused_before_touching_the_disk(setup, reason):
    host = Host()
    setup(host)
    with pytest.raises(swap.Rejected) as error:
        disks(host).prepare('candidate:' + DEV, overwrite=True)
    assert error.value.reason == reason
    assert not [c for c in host.commands if c[0] in ('wipefs', 'mkswap', 'swapon') and '--no-act' not in c]


def test_a_second_disk_is_refused_while_one_is_configured():
    host = Host()
    disks(host).prepare('candidate:' + DEV, overwrite=False)
    host.swaps.clear()
    with pytest.raises(swap.Rejected) as error:
        disks(host).prepare('candidate:' + DEV, overwrite=False)
    assert error.value.reason == 'SWAP_DISK_ALREADY_CONFIGURED'


def active_host():
    host = Host()
    disks(host).prepare('candidate:' + DEV, overwrite=False)
    host.candidates = [candidate(reasons=['SYSTEM_OR_MOUNTED_DEVICE'])]
    host.commands = []
    return host


def test_the_configured_disk_is_reported_active_while_its_signature_is_enabled():
    inventory = disks(active_host()).inventory()
    assert inventory['status'] == 'ACTIVE' and inventory['canPrepare'] is False
    assert inventory['swapDisk']['device'] == DEV and inventory['swapDisk']['reasons'] == []
    assert inventory['candidates'][0]['state'] == 'ACTIVE'


@pytest.mark.parametrize('change,reason', [
    (lambda h: h.swaps.clear(), 'SWAP_DISK_NOT_ENABLED'),
    (lambda h: h.signatures.update({DEV: 'another-uuid'}), 'SWAP_DISK_SIGNATURE_MISMATCH'),
    (lambda h: h.links.clear(), 'SWAP_DISK_NOT_FOUND'),
    (lambda h: h.links.update({BY_ID: '/dev/nvme1n1'}), 'SWAP_DISK_SIGNATURE_MISMATCH'),
])
def test_a_missing_replaced_or_not_enabled_disk_is_a_fault_and_is_never_reformatted(change, reason):
    host = active_host()
    change(host)
    inventory = disks(host).inventory()
    assert inventory['status'] == 'FAULT' and reason in inventory['swapDisk']['reasons']
    assert not [c for c in host.commands if c[0] in ('wipefs', 'mkswap', 'swapon') and '--no-act' not in c]


def test_disabling_reads_the_data_back_then_removes_the_boot_entry_and_the_signature():
    host = active_host()
    host.swaps[DEV] = 8 << 20
    result = disks(host).disable()
    assert result['status'] == 'NOT_CONFIGURED'
    assert ran(host, 'swapoff') == [['swapoff', BY_ID]] and ran(host, 'wipefs') == [['wipefs', '-a', '-t', 'swap', DEV]]
    assert host.files['/etc/fstab'] == 'UUID=root / xfs defaults 0 0\n'
    assert '/var/lib/zstack/memory-optimization/operations/swap-disk' not in host.files


def test_disabling_is_refused_when_memory_cannot_take_the_swapped_data_back():
    host = active_host()
    host.swaps[DEV] = 40 << 20
    host.mem_available_kib = 30 << 20
    with pytest.raises(swap.Rejected) as error:
        disks(host).disable()
    assert error.value.reason == 'INSUFFICIENT_MEMORY_FOR_SWAPOFF' and not ran(host, 'swapoff')
    assert error.value.details == {'swappedBytes': 40 << 30, 'availableBytes': 30 << 30,
                                   'requiredBytes': (40 << 30) + swap.SWAPOFF_MARGIN_BYTES}


def test_a_replacement_with_the_same_uuid_after_swapoff_keeps_its_signature():
    host = active_host()
    manager = disks(host)
    def replace_after_swapoff(argv, timeout):
        result = host.run(argv, timeout)
        if argv[0] == 'swapoff':
            host.candidates[0]['stableIdentity']['serial'] = 'REPLACEMENT'
        return result
    manager.run = replace_after_swapoff
    with pytest.raises(swap.Rejected) as error:
        manager.disable()
    assert error.value.reason == 'SWAP_DISK_IDENTITY_MISMATCH'
    assert not ran(host, 'wipefs') and manager.record_path in host.files


def test_disabling_does_not_wipe_a_disk_that_no_longer_carries_our_signature():
    host = active_host()
    host.swaps.clear()
    host.signatures[DEV] = 'someone-else'
    disks(host).disable()
    assert not ran(host, 'wipefs') and '/var/lib/zstack/memory-optimization/operations/swap-disk' not in host.files


@pytest.mark.parametrize('state,reason', [
    ('other_active', 'SWAP_DISK_SIGNATURE_MISMATCH'),
    ('duplicate_serial', 'SWAP_DISK_IDENTITY_MISMATCH'),
    ('unrecorded', 'SWAP_DISK_PREPARATION_INCOMPLETE'),
    ('missing', 'SWAP_DISK_NOT_FOUND'),
])
def test_disable_preserves_swap_and_configuration_when_ownership_is_uncertain(state, reason):
    host = active_host()
    manager = disks(host)
    if state == 'other_active':
        host.signatures[DEV] = 'other-swap'
    elif state == 'duplicate_serial':
        host.candidates[0]['reasons'].append('SERIAL_IDENTITY_NOT_UNIQUE')
    elif state == 'unrecorded':
        record = json.loads(host.files[manager.record_path])
        record.update(stage='PREPARING', uuid=None)
        host.files[manager.record_path] = json.dumps(record)
    else:
        host.links.clear()
    before = dict(host.files)
    with pytest.raises(swap.Rejected) as error:
        manager.disable()
    assert error.value.reason == reason
    assert host.files == before and DEV in host.swaps
    assert not ran(host, 'swapoff') and not ran(host, 'wipefs')


def test_an_interrupted_preparation_is_a_fault_that_disable_cleans_up():
    host = Host()
    host.fail['swapon'] = 'swapon failed'
    with pytest.raises(swap.Rejected):
        disks(host).prepare('candidate:' + DEV, overwrite=False)
    inventory = disks(host).inventory()
    assert inventory['status'] == 'FAULT' and 'SWAP_DISK_PREPARATION_INCOMPLETE' in inventory['swapDisk']['reasons']
    host.fail.clear()
    assert disks(host).disable()['status'] == 'NOT_CONFIGURED'
    assert swap.FSTAB_MARK not in host.files['/etc/fstab'] and DEV not in host.signatures


def test_disabling_without_a_swap_disk_succeeds_without_commands():
    host = Host()
    assert disks(host).disable()['status'] == 'NOT_CONFIGURED' and host.commands == []


@pytest.mark.parametrize('device,backing', [(DEV, DEV), ('/dev/nvme0n1p1', DEV), (DEV, '/dev/nvme0n1p2'), (DEV, 'none')])
def test_a_disk_zram_writes_back_to_is_never_a_swap_disk_candidate(device, backing):
    host = Host([candidate(device=device)])
    host.zram_backing = {'zram0': backing}
    item = disks(host).inventory()['candidates'][0]
    if backing == 'none':
        assert item['state'] == 'AVAILABLE'
    else:
        assert item['state'] == 'INELIGIBLE' and 'ZRAM_WRITEBACK_BACKEND' in item['reasons']


def test_the_configured_writeback_disk_stays_reserved_while_zram_is_drained():
    host = Host()
    item = disks(host, writeback_device=DEV).inventory()['candidates'][0]
    assert item['state'] == 'INELIGIBLE' and item['reasons'] == ['WRITEBACK_BACKEND_CONFIGURED']
    with pytest.raises(swap.Rejected) as error:
        disks(host, writeback_device=DEV).prepare('candidate:' + DEV, overwrite=True)
    assert error.value.reason == 'SWAP_DISK_CANDIDATE_NOT_ELIGIBLE' and not ran(host, 'mkswap')

def test_managed_disk_and_foreign_swap_cannot_report_exclusive_activation():
    host = active_host()
    host.swaps['/dev/zram0'] = 0
    state = disks(host).inventory()
    assert state['status'] == 'FAULT' and state['otherSwaps'] == ['/dev/zram0']
    assert state['swapDisk']['reasons'] == ['OTHER_SWAP_ACTIVE']


def test_agent_restores_original_disk_after_rename_and_is_idempotent():
    host = active_host()
    moved = '/dev/nvme3n1'
    host.candidates = [candidate(device=moved, reasons=[swap.SIGNATURE_REASON])]
    host.links[BY_ID] = moved
    host.swaps.clear()
    host.signatures = {moved: SIG}
    host.files['/etc/fstab'] = host.files['/etc/fstab'].replace('noauto,', '')
    disks(host).restore()
    disks(host).restore()
    assert ran(host, 'swapon') == [['swapon', '--discard', BY_ID]]
    assert 'noauto,discard,nofail' in host.files['/etc/fstab']
    assert not ran(host, 'mkswap') and not ran(host, 'wipefs')
    host.swaps[moved] = 12
    assert disks(host).active_for_metrics() is True, 'the renamed disk is still attributed'


def test_a_preparation_stopped_before_formatting_is_cleaned_up_without_a_wipe():
    host = Host()
    host.fail['mkswap'] = 'mkswap failed'
    with pytest.raises(swap.Rejected):
        disks(host).prepare('candidate:' + DEV, overwrite=False)
    host.fail.clear()
    assert disks(host).disable()['status'] == 'NOT_CONFIGURED'
    assert not ran(host, 'wipefs') and swap.FSTAB_MARK not in host.files['/etc/fstab']


def test_a_preparation_whose_signature_was_not_read_back_wipes_only_its_own_signature():
    host = Host()
    signature = host.run
    def run(argv, timeout=5):
        # The format succeeds; the readback right after it does not.
        if argv[0] == 'blkid' and not ran(host, 'wipefs') and len(ran(host, 'blkid')) == 0 and ran(host, 'mkswap'):
            host.commands.append(list(argv))
            return {'returncode': 1, 'stdout': '', 'stderr': 'blkid failed'}
        return signature(argv, timeout)
    manager = swap.SwapDisks(HOST, '/var/lib/zstack/memory-optimization/operations/swap-disk',
                             runner=run, filesystem=host, probe=host.probe)
    with pytest.raises(swap.Rejected):
        manager.prepare('candidate:' + DEV, overwrite=False)
    assert host.signatures[DEV] == SIG
    assert manager.disable()['status'] == 'NOT_CONFIGURED'
    assert ran(host, 'wipefs') == [['wipefs', '-a', '-t', 'swap', DEV]] and DEV not in host.signatures


def test_a_disable_stopped_after_the_wipe_finishes_on_retry():
    host = active_host()
    manager = disks(host)
    write = host.write
    def fail_fstab(path, text):
        if path == '/etc/fstab':
            raise IOError(28, 'no space left')
        write(path, text)
    host.write = fail_fstab
    with pytest.raises(IOError):
        manager.disable()
    assert DEV not in host.signatures and manager.record_path in host.files
    host.write = write
    assert manager.disable()['status'] == 'NOT_CONFIGURED'
    assert swap.FSTAB_MARK not in host.files['/etc/fstab'] and manager.record_path not in host.files


@pytest.mark.parametrize('failure,reason', [
    ('cloned_uuid', 'SWAP_DISK_IDENTITY_MISMATCH'),
    ('new_uuid', 'SWAP_DISK_SIGNATURE_MISMATCH'),
    ('missing', 'SWAP_DISK_NOT_FOUND'),
    ('foreign_swap', 'OTHER_SWAP_ACTIVE'),
    ('mounted', 'SWAP_DISK_CANDIDATE_NOT_ELIGIBLE'),
])
def test_agent_refuses_an_unproven_swap_disk_on_boot(failure, reason):
    host = active_host()
    host.swaps.clear()
    host.candidates = [candidate(reasons=[swap.SIGNATURE_REASON])]
    if failure == 'cloned_uuid':
        host.candidates[0]['stableIdentity']['serial'] = 'OTHER-DISK'
    elif failure == 'new_uuid':
        host.signatures[DEV] = 'another-signature'
    elif failure == 'missing':
        host.links.clear()
    elif failure == 'foreign_swap':
        host.swaps['/dev/zram0'] = 0
    else:
        host.candidates[0]['reasons'].append('SYSTEM_OR_MOUNTED_DEVICE')
    with pytest.raises(swap.Rejected) as error:
        disks(host).restore()
    assert error.value.reason == reason
    assert not ran(host, 'swapon') and not ran(host, 'mkswap') and not ran(host, 'wipefs')

@pytest.mark.parametrize('memory_kib,minimum', [(32 << 20, '65536'), (65337320, '1048576'),
                                                (128 << 20, '2097152'), (256 << 20, '3145728')])
def test_swap_tuning_survives_reconnect_and_restores_original_values(memory_kib, minimum):
    host = Host()
    host.mem_total_kib = memory_kib
    manager = disks(host)
    original = dict(host.files)
    manager.prepare('candidate:' + DEV, False)
    assert host.files['/proc/sys/vm/min_free_kbytes'] == minimum
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '200'
    assert host.files[host.queue + 'scheduler'] == 'none [mq-deadline]'
    assert host.files[host.queue + 'nr_requests'] == '64'
    host.files.update(original)
    assert disks(host).restore()
    assert host.files[host.queue + 'nr_requests'] == '64'
    assert host.files['/proc/sys/vm/min_free_kbytes'] == minimum
    manager.disable()
    assert host.files == original


def test_tuning_restores_only_the_host_after_an_inactive_disk_signature_changes():
    host = active_host()
    host.swaps.clear()
    host.signatures[DEV] = 'new-owner'
    host.files[host.queue + 'nr_requests'] = '72'
    disks(host).disable()
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '10'
    assert host.files[host.queue + 'nr_requests'] == '72'


def test_failed_tuning_restore_can_be_retried_before_erasing_the_signature():
    host = active_host()
    manager = disks(host)
    del host.files[host.queue + 'nr_requests']
    # Keep scheduler at its original setting so changing it cannot recreate the missing attribute.
    host.files[host.queue + 'scheduler'] = '[none] mq-deadline'
    with pytest.raises(swap.Rejected):
        manager.disable()
    assert host.signatures[DEV] == SIG and manager.record_path in host.files
    host.files[host.queue + 'nr_requests'] = '64'
    manager.disable()
    assert host.files[host.queue + 'nr_requests'] == '128'

def test_queue_depth_restore_is_retried_after_the_scheduler_was_restored():
    host = active_host()
    manager = disks(host)
    write = host.write_kernel

    def fail_queue_depth_once(path, value):
        if path.endswith('/nr_requests'):
            host.write_kernel = write
            raise IOError(16, 'busy')
        write(path, value)
    host.write_kernel = fail_queue_depth_once
    with pytest.raises(swap.Rejected):
        manager.disable()
    # The scheduler is back and has reset the depth; the retry still restores the original depth.
    assert host.files[host.queue + 'scheduler'] == '[none] mq-deadline'
    assert host.files[host.queue + 'nr_requests'] == '256'
    manager.disable()
    assert host.files[host.queue + 'nr_requests'] == '128' and manager.record_path not in host.files


def test_an_administrator_queue_depth_survives_the_scheduler_restore():
    host = active_host()
    host.files[host.queue + 'nr_requests'] = '72'
    disks(host).disable()
    assert host.files[host.queue + 'scheduler'] == '[none] mq-deadline'
    assert host.files[host.queue + 'nr_requests'] == '72'


def test_an_unanswered_signature_probe_keeps_an_unfinished_preparation():
    host = Host()
    host.fail['swapon'] = 'swapon failed'
    manager = disks(host)
    with pytest.raises(swap.Rejected):
        manager.prepare('candidate:' + DEV, False)
    host.fail = {'blkid': 'timed out'}
    with pytest.raises(swap.Rejected, match='SWAP_SIGNATURE_UNREADABLE'):
        manager.disable()
    assert manager.record_path in host.files and host.signatures[DEV] == SIG
    host.fail = {}
    manager.disable()
    assert DEV not in host.signatures and manager.record_path not in host.files


def test_a_disable_stopped_after_swapoff_is_not_enabled_again_at_restart():
    host = active_host()
    manager = disks(host)
    del host.files[host.queue + 'nr_requests']
    with pytest.raises(swap.Rejected):
        manager.disable()
    assert DEV not in host.swaps and json.loads(host.files[manager.record_path])['stage'] == 'DISABLING'
    with pytest.raises(swap.Rejected, match='SWAP_DISK_PREPARATION_INCOMPLETE'):
        disks(host).restore()
    assert DEV not in host.swaps and not ran(host, 'swapon')


def test_prepare_stops_when_the_chosen_disk_changes_before_it_is_written():
    host = Host()
    record_path = '/var/lib/zstack/memory-optimization/operations/swap-disk'
    probe = host.probe

    def replaced_once_recorded(host_uuid):
        result = probe(host_uuid)
        if record_path in host.files:
            result['candidates'][0]['stableIdentity']['serial'] = 'REPLACEMENT'
        return result
    host.probe = replaced_once_recorded
    with pytest.raises(swap.Rejected, match='SWAP_DISK_IDENTITY_MISMATCH'):
        disks(host).prepare('candidate:' + DEV, False)
    assert not ran(host, 'wipefs') and not ran(host, 'mkswap') and record_path not in host.files


def test_a_disk_replaced_between_the_wipe_and_the_format_is_not_formatted():
    host = Host([candidate(reasons=['EXISTING_FILESYSTEM_OR_PARTITION_SIGNATURE'])], signatures={DEV: ''})
    probe = host.probe

    def replaced_after_the_wipe(host_uuid):
        result = probe(host_uuid)
        if ran(host, 'wipefs'):
            result['candidates'][0]['stableIdentity']['serial'] = 'REPLACEMENT'
        return result
    host.probe = replaced_after_the_wipe
    with pytest.raises(swap.Rejected, match='SWAP_DISK_IDENTITY_MISMATCH'):
        disks(host).prepare('candidate:' + DEV, overwrite=True)
    assert ran(host, 'wipefs') == [['wipefs', '-a', DEV]] and not ran(host, 'mkswap')


def test_a_disk_replaced_after_the_tuning_is_restored_is_not_wiped():
    host = active_host()
    probe = host.probe
    checks = []

    def replaced_before_the_wipe(host_uuid):
        result = probe(host_uuid)
        if ran(host, 'swapoff'):
            checks.append(host_uuid)
            if len(checks) > 1:
                result['candidates'][0]['stableIdentity']['serial'] = 'REPLACEMENT'
        return result
    host.probe = replaced_before_the_wipe
    manager = disks(host)
    with pytest.raises(swap.Rejected, match='SWAP_DISK_IDENTITY_MISMATCH'):
        manager.disable()
    assert ran(host, 'swapoff') and not ran(host, 'wipefs') and manager.record_path in host.files


def test_a_signature_written_after_swapoff_is_not_wiped():
    host = active_host()
    manager = disks(host)
    run = host.run

    def another_swap_after_swapoff(argv, timeout=5):
        result = run(argv, timeout)
        if argv[0] == 'swapoff':
            host.signatures[DEV] = 'another-swap'
        return result
    manager.run = another_swap_after_swapoff
    manager.disable()
    assert not ran(host, 'wipefs') and host.signatures[DEV] == 'another-swap'
    assert manager.record_path not in host.files


def test_restore_leaves_the_queue_when_its_depth_cannot_be_read():
    host = Host()
    manager = disks(host)
    manager.prepare('candidate:' + DEV, False)
    host.files[host.queue + 'scheduler'] = '[none] mq-deadline'
    del host.files[host.queue + 'nr_requests']
    assert disks(host).restore()
    assert host.files[host.queue + 'scheduler'] == '[none] mq-deadline'


def test_a_queue_depth_set_after_a_failed_cleanup_is_kept_on_retry():
    host = active_host()
    manager = disks(host)
    host.fail['wipefs'] = 'busy'
    with pytest.raises(swap.Rejected):
        manager.disable()
    assert host.files[host.queue + 'nr_requests'] == '128'
    host.files[host.queue + 'nr_requests'] = '72'
    host.fail = {}
    manager.disable()
    assert host.files[host.queue + 'nr_requests'] == '72' and manager.record_path not in host.files


def test_restore_keeps_an_administrator_queue_depth_when_setting_the_scheduler_again():
    host = Host()
    manager = disks(host)
    manager.prepare('candidate:' + DEV, False)
    host.files[host.queue + 'scheduler'] = '[none] mq-deadline'
    host.files[host.queue + 'nr_requests'] = '72'
    assert disks(host).restore()
    assert host.files[host.queue + 'scheduler'] == 'none [mq-deadline]'
    assert host.files[host.queue + 'nr_requests'] == '72'
    assert json.loads(host.files[manager.record_path])['appliedTuning']['nr_requests'] is None


def test_a_blkid_exit_2_with_the_swap_signature_still_listed_keeps_the_record():
    host = Host()
    host.fail['swapon'] = 'swapon failed'
    manager = disks(host)
    with pytest.raises(swap.Rejected):
        manager.prepare('candidate:' + DEV, False)
    host.fail = {}
    run = host.run

    def blkid_probe_error(argv, timeout=5):
        if argv[0] == 'blkid':
            host.commands.append(list(argv))
            return {'returncode': 2, 'stdout': '', 'stderr': ''}
        return run(argv, timeout)
    host.run = blkid_probe_error
    with pytest.raises(swap.Rejected, match='SWAP_SIGNATURE_UNREADABLE'):
        disks(host).disable()
    assert manager.record_path in host.files and host.signatures[DEV] == SIG


def test_managed_partition_tunes_its_parent_queue_and_keeps_higher_watermark():
    host = Host([candidate(device=DEV + 'p1')])
    host.links[BY_ID] = DEV + 'p1'
    host.files['/proc/sys/vm/watermark_scale_factor'] = '350'
    host.files[host.queue + 'nr_requests'] = '96'
    manager = disks(host)
    manager.prepare('candidate:' + DEV + 'p1', False)
    assert host.files[host.queue + 'nr_requests'] == '64'
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '350'
    host.files['/proc/sys/vm/watermark_scale_factor'] = '450'
    assert disks(host).restore()
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '450', 'a value set later is not tuned again'
    manager.disable()
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '450', 'nor restored over'
    assert host.files[host.queue + 'nr_requests'] == '96'
    assert host.files['/proc/sys/vm/min_free_kbytes'] == '65536', 'what the Agent set is restored'


def test_older_managed_disk_restores_swap_without_adopting_host_tuning():
    host = active_host()
    manager = disks(host)
    record = json.loads(host.files[manager.record_path])
    del record['originalTuning']
    host.files[manager.record_path] = json.dumps(record)
    host.files['/proc/sys/vm/watermark_scale_factor'] = '23'
    host.files[host.queue + 'nr_requests'] = '96'
    host.swaps.clear()
    host.candidates = [candidate(reasons=[swap.SIGNATURE_REASON])]
    assert manager.restore() and DEV in host.swaps
    assert manager.restore()
    manager.disable()
    assert host.files[host.queue + 'nr_requests'] == '96'
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '23'


def test_unreadable_queue_depth_leaves_scheduler_unchanged():
    host = Host()
    del host.files[host.queue + 'nr_requests']
    disks(host).prepare('candidate:' + DEV, False)
    assert DEV in host.swaps and host.files[host.queue + 'scheduler'] == '[none] mq-deadline'
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '200'


def swap_error(seconds, device='259:0'):
    return '[%s] Write-error on swap-device (%s:2048)' % (seconds, device)


def test_a_removed_disk_that_is_no_longer_swap_is_given_up_and_another_can_be_prepared():
    host = active_host()
    host.links.clear()
    host.candidates = []
    host.swaps = {'/dev/nvme0n1\\040(deleted)': 12}
    manager = disks(host)
    with pytest.raises(swap.Rejected) as error:
        manager.disable()
    # The kernel keeps a removed swap disk until the Host reboots.
    assert error.value.details == {'enabledSwaps': ['/dev/nvme0n1\\040(deleted)']}
    assert manager.record_path in host.files

    host.swaps.clear()
    assert manager.disable()['status'] == 'NOT_CONFIGURED'
    assert swap.FSTAB_MARK not in host.files['/etc/fstab']
    assert host.files['/proc/sys/vm/watermark_scale_factor'] == '10'
    assert not ran(host, 'wipefs') and not ran(host, 'swapoff')

    by_id = '/dev/disk/by-id/nvme-NEW_PHLJ0002'
    host.links[by_id] = DEV
    host.signatures.clear()
    host.candidates = [candidate(by_id=by_id, serial='PHLJ0002')]
    assert manager.prepare('candidate:' + DEV, overwrite=False)['status'] == 'ACTIVE'


@pytest.mark.parametrize('unreadable', ['probe error', 'no signature found'])
def test_a_swap_error_is_a_fault_until_the_disk_is_disabled(unreadable):
    host = active_host()
    manager = disks(host)
    host.kernel_log = [swap_error('100.5', '252:0'), '[101.0] Write-error on swap-device (garbled']
    assert manager.inventory()['status'] == 'ACTIVE'
    host.kernel_log.append(swap_error('102.5'))
    inventory = manager.inventory()
    assert inventory['status'] == 'FAULT' and inventory['swapDisk']['reasons'] == ['SWAP_DISK_IO_ERROR']

    manager.keep_io_error()
    host.kernel_log = []
    assert manager.current()['reasons'] == ['SWAP_DISK_IO_ERROR']
    # Within the same boot, an Agent restart does not enable the disk again.
    host.swaps.clear()
    with pytest.raises(swap.Rejected) as error:
        manager.restore()
    assert error.value.reason == 'SWAP_DISK_IO_ERROR' and not ran(host, 'swapon')
    # It can be given up even when its signature cannot be read any more.
    if unreadable == 'probe error':
        host.fail['blkid'] = 'Input/output error'
    else:
        host.signatures.clear()
    assert manager.disable()['status'] == 'NOT_CONFIGURED'
    assert not [c for c in host.commands if c[0] == 'wipefs' and '--no-act' not in c]


def test_a_disk_lost_while_enabled_is_enabled_again_after_it_returns_and_the_host_reboots():
    host = active_host()
    manager = disks(host)
    host.links.clear()
    host.swaps = {DEV + '\\040(deleted)': 12}
    assert manager.current()['reasons'] == ['SWAP_DISK_NOT_FOUND', 'SWAP_DISK_IO_ERROR']

    # Back under another name, the enabled swap is still the lost one.
    moved = '/dev/nvme1n2'
    host.links[BY_ID] = moved
    host.signatures = {moved: SIG}
    host.candidates = [candidate(device=moved, reasons=[swap.SIGNATURE_REASON])]
    assert manager.current()['reasons'] == ['OTHER_SWAP_ACTIVE', 'SWAP_DISK_IO_ERROR']
    manager.keep_io_error()

    # Still the same boot: the recorded error keeps it a fault although the lost swap is gone.
    host.links[BY_ID] = DEV
    host.signatures = {DEV: SIG}
    host.candidates = [candidate(reasons=[swap.SIGNATURE_REASON])]
    host.swaps.clear()
    with pytest.raises(swap.Rejected) as error:
        manager.restore()
    assert error.value.reason == 'SWAP_DISK_IO_ERROR' and not ran(host, 'swapon')

    # After a reboot the same disk, checked by identity and signature, is enabled again.
    host.files['/proc/sys/kernel/random/boot_id'] = 'boot-2\n'
    assert manager.restore() is True and host.swaps == {DEV: 0}
    assert not ran(host, 'mkswap') and not ran(host, 'wipefs')
    assert 'ioError' not in manager._record()
    assert manager.inventory()['status'] == 'ACTIVE'


def test_a_swap_error_before_a_reboot_keeps_a_different_disk_a_fault():
    host = active_host()
    manager = disks(host)
    host.kernel_log = [swap_error('102.5')]
    manager.keep_io_error()
    host.kernel_log = []
    host.swaps.clear()
    host.files['/proc/sys/kernel/random/boot_id'] = 'boot-2\n'
    # Another disk now carries the recorded name: it is not enabled and the record is kept.
    host.signatures = {DEV: 'another-signature'}
    with pytest.raises(swap.Rejected) as error:
        manager.restore()
    assert error.value.reason == 'SWAP_DISK_SIGNATURE_MISMATCH' and not ran(host, 'swapon')
    assert manager.current()['reasons'] == ['SWAP_DISK_SIGNATURE_MISMATCH']
    assert manager._record()['ioError']


def test_a_swap_error_recorded_by_an_older_agent_stays_a_fault_after_a_reboot():
    host = active_host()
    manager = disks(host)
    record = manager._record()
    record['ioError'] = True
    manager._save(record)
    host.swaps.clear()
    host.files['/proc/sys/kernel/random/boot_id'] = 'boot-2\n'
    with pytest.raises(swap.Rejected) as error:
        manager.restore()
    assert error.value.reason == 'SWAP_DISK_IO_ERROR' and not ran(host, 'swapon')


def test_a_disk_absent_only_while_the_host_was_off_is_enabled_again():
    host = active_host()
    manager = disks(host)
    host.swaps.clear()
    host.links.clear()
    assert manager.current()['reasons'] == ['SWAP_DISK_NOT_FOUND']
    manager.keep_io_error()
    host.links[BY_ID] = DEV
    host.candidates = [candidate(reasons=[swap.SIGNATURE_REASON])]
    assert manager.restore() is True and host.swaps == {DEV: 0}


def test_an_error_from_before_the_preparation_is_not_the_new_swaps():
    host = Host()
    host.kernel_log = [swap_error('100.5')]
    manager = disks(host)
    assert manager.prepare('candidate:' + DEV, overwrite=False)['status'] == 'ACTIVE'
    host.kernel_log = []
    assert manager.inventory()['status'] == 'ACTIVE'
    host.kernel_log = [swap_error('200.5')]
    assert manager.inventory()['status'] == 'FAULT'


def test_a_running_preparation_is_reported_as_preparing_and_a_running_disable_is_no_fault():
    host = Host()
    manager = disks(host)
    seen = {}

    def observe(argv, timeout):
        if argv[0] in ('swapon', 'swapoff'):
            manager.run = host.run
            seen[argv[0]] = (manager.inventory(), manager.current())
        return host.run(argv, timeout)
    manager.run = observe
    manager.prepare('candidate:' + DEV, overwrite=False)
    inventory, current = seen['swapon']
    assert inventory['status'] == 'PREPARING' and inventory['swapDisk']['reasons'] == []
    assert inventory['candidates'][0]['state'] == 'PREPARING'
    assert current['changing'] and 'SWAP_DISK_PREPARATION_INCOMPLETE' in current['reasons']

    host.candidates = [candidate(reasons=['SYSTEM_OR_MOUNTED_DEVICE'])]
    manager.run = observe
    manager.disable()
    assert seen['swapoff'][0]['status'] == 'ACTIVE'
    assert manager.current() is None


def test_a_disk_below_the_minimum_capacity_is_not_a_candidate_but_a_configured_one_is_restored():
    host = Host([candidate(capacity=(100 << 30) - 1)])
    item = disks(host).inventory()['candidates'][0]
    assert item['state'] == 'INELIGIBLE' and item['reasons'] == ['CAPACITY_BELOW_MINIMUM']
    assert disks(Host([candidate(capacity=100 << 30)])).inventory()['canPrepare'] is True
    configured = active_host()
    configured.candidates = [candidate(capacity=8 << 30)]
    configured.swaps.clear()
    assert disks(configured).restore() is True and DEV in configured.swaps


def test_the_tuning_state_names_the_settings_not_in_effect():
    host = active_host()
    manager = disks(host)
    assert manager.inventory()['swapDisk']['tuning'] == {'applied': True, 'reasons': []}
    host.files['/proc/sys/vm/watermark_scale_factor'] = '50'
    host.files.pop(host.queue + 'nr_requests')
    assert manager.inventory()['swapDisk']['tuning'] == {
        'applied': False, 'reasons': ['SWAP_TUNING_CHANGED:watermark_scale_factor', 'SWAP_TUNING_UNREADABLE:nr_requests']}
    record = json.loads(host.files[manager.record_path])
    record.pop('appliedTuning')
    host.files[manager.record_path] = json.dumps(record)
    assert 'SWAP_TUNING_NOT_APPLIED:scheduler' in manager.inventory()['swapDisk']['tuning']['reasons']


def test_vms_killed_for_lack_of_memory_are_read_from_the_kernel_log():
    kill = ('[%s] oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=emulator,mems_allowed=0,global_oom,'
            'task_memcg=%s,task=%s,pid=15,uid=0')
    vm = '/machine.slice/machine-qemu\\x2d12\\x2d' + HOST + '.scope/libvirt/emulator'
    log = [kill % ('10.5', '/system.slice/sshd.service', 'sshd'), kill % (' 20.125', vm, 'qemu-kvm'), 'unrelated']
    assert swap.oom_killed_vms(lambda argv, timeout: {'returncode': 0, 'stdout': '\n'.join(log)}) == [
        {'vmUuid': HOST, 'time': '20.125'}]
    assert swap.oom_killed_vms(lambda argv, timeout: {'returncode': 1}) is None
