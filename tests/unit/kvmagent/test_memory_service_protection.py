import json

import pytest

from kvmagent.plugins import memory_service_protection as protection

GIB = 1 << 30
MIB = 1 << 20
RECORD = '/var/lib/zstack/memory-optimization/operations/service-protection'
UNITS = protection.UNIT_ROOT


class Host(object):
    def __init__(self, v2=True, memory=64 * GIB):
        self.files = {'/proc/meminfo': 'MemTotal:       %d kB\n' % (memory // 1024)}
        if v2:
            self.files[protection.CGROUP_ROOT + '/cgroup.controllers'] = 'cpu memory\n'
        self.units = {}
        self.procs = {}
        self.kernel = {}
        self.commands = []
        self.reload_fails = False
        # systemd 239 may not know MemoryMin=: it logs the line and ignores it.
        self.ignores_memory_min = False
        self.failing_queries = set()

    def unit(self, name, group, pids=(), memory_max='infinity', oom='0'):
        self.units[name] = {'LoadState': 'loaded', 'ActiveState': 'active', 'ControlGroup': group,
                            'MemoryMax': memory_max, 'OOMScoreAdjust': oom}
        v2 = protection.CGROUP_ROOT + '/cgroup.controllers' in self.files
        root = protection.CGROUP_ROOT if v2 else protection.CGROUP_V1_SYSTEMD
        self.procs[root + group] = list(pids)
        for pid in pids:
            self.files['/proc/%s/oom_score_adj' % pid] = oom
        if v2:
            self.files[root + group + '/memory.min'] = '0\n'

    # unit properties
    def show(self, unit, *names):
        if unit in self.failing_queries:
            return {}
        values = self.units.get(unit)
        if values is None and unit.endswith('.slice'):
            # A slice holding a known unit runs where that unit's group says.
            groups = [v['ControlGroup'] for v in self.units.values() if '/%s/' % unit in v.get('ControlGroup', '')]
            if groups:
                group = groups[0]
                values = {'LoadState': 'loaded', 'ActiveState': 'active',
                          'ControlGroup': group[:group.index('/%s/' % unit) + len(unit) + 1], 'MemoryMax': 'infinity'}
        values = values or {'LoadState': 'not-found'}
        return dict((n, values.get(n, '')) for n in names)

    # runner
    def run(self, argv, timeout=5):
        self.commands.append(list(argv))
        if argv == ['systemctl', 'daemon-reload']:
            if self.reload_fails:
                return {'returncode': 1, 'stdout': '', 'stderr': 'failed'}
            self._apply_drop_ins()
        return {'returncode': 0, 'stdout': '', 'stderr': ''}

    def _apply_drop_ins(self):
        """What systemd does on reload: the running units get the values of their drop-ins."""
        for path, text in list(self.files.items()):
            if not path.endswith('/' + protection.DROP_IN):
                continue
            unit = path[len(protection.UNIT_ROOT) + 1:-len('.d/' + protection.DROP_IN)]
            group = self.show(unit, 'ControlGroup').get('ControlGroup')
            if not group:
                continue
            directory = protection.CGROUP_ROOT + group
            lines = text.splitlines()
            low = [l.split('=', 1)[1] for l in lines if l.startswith('MemoryMin=')]
            self.files[directory + '/memory.min'] = ('0' if self.ignores_memory_min or not low else low[0]) + '\n'
            self.files[directory + '/memory.swap.max'] = ('0' if 'MemorySwapMax=0' in lines else 'max') + '\n'

    # filesystem
    def exists(self, path):
        return path in self.files or any(k.startswith(path + '/') for k in self.files)

    def makedirs(self, path):
        pass

    def rmdir(self, path):
        pass

    def read(self, path):
        if path not in self.files:
            raise IOError(2, 'missing')
        return self.files[path]

    def read_or_none(self, path):
        return self.files.get(path)

    def write(self, path, text):
        self.files[path] = text

    def write_kernel(self, path, value):
        self.kernel[path] = value
        self.files[path] = value

    def remove(self, path):
        self.files.pop(path, None)

    def listdir(self, path):
        prefix = path.rstrip('/') + '/'
        return sorted(set(k[len(prefix):].split('/')[0] for k in self.files if k.startswith(prefix)))

    def processes(self, cgroup_dir):
        return [pid for group, pids in self.procs.items()
                if group == cgroup_dir or group.startswith(cgroup_dir + '/') for pid in pids]


def manager(host):
    return protection.ServiceProtection(RECORD, host.show, runner=host.run, filesystem=host)


def drop_in(host, unit):
    return host.files.get('%s/%s.d/%s' % (UNITS, unit, protection.DROP_IN))


def entry(unit, ratio=0.001, cap=64 * MIB, oom=-990, **extra):
    value = {'unit': unit, 'ratio': ratio, 'capBytes': cap, 'oomScoreAdjust': oom}
    value.update(extra)
    return value


def compute_host():
    host = Host()
    host.unit('zstack-kvmagent.service', '/zstack-compute.slice/zstack-kvmagent.service', ['10', '11'])
    host.unit('sshd.service', '/system.slice/sshd.service', ['20'])
    host.unit('libvirtd.service', '/system.slice/libvirtd.service', ['30'])
    return host


def compute_entries():
    return [entry('zstack-kvmagent.service', 0.005, 256 * MIB),
            entry('sshd.service', 0.001, 32 * MIB, -1000),
            entry('libvirtd.service', oom=None),
            entry('multipathd.service')]


def test_services_are_protected_without_a_restart_and_their_slices_reserve_the_sum():
    host = compute_host()
    state = manager(host).apply({'enabled': True, 'budgetBytes': 16 * GIB, 'entries': compute_entries()})
    assert drop_in(host, 'zstack-kvmagent.service') == \
        '[Service]\nMemorySwapMax=0\nMemoryMin=%d\nOOMScoreAdjust=-990\n' % (256 * MIB)
    # 0.1% of 64 GiB is above the 32 MiB cap.
    assert drop_in(host, 'sshd.service') == '[Service]\nMemorySwapMax=0\nMemoryMin=%d\nOOMScoreAdjust=-1000\n' % (32 * MIB)
    # QEMU inherits libvirtd's kill order: it is not changed.
    assert drop_in(host, 'libvirtd.service') == '[Service]\nMemorySwapMax=0\nMemoryMin=%d\n' % (64 * MIB)
    # A slice protects its services only up to its own reservation; each counts where it runs now.
    assert drop_in(host, 'zstack-compute.slice') == '[Slice]\nMemoryMin=%d\n' % (256 * MIB)
    assert drop_in(host, 'system.slice') == '[Slice]\nMemoryMin=%d\n' % (96 * MIB)
    assert host.commands == [['systemctl', 'daemon-reload']]
    assert host.kernel == {'/proc/10/oom_score_adj': '-990', '/proc/11/oom_score_adj': '-990',
                           '/proc/20/oom_score_adj': '-1000'}
    statuses = dict((s['unit'], s['status']) for s in state['services'])
    assert statuses['multipathd.service'] == 'NOT_FOUND' and drop_in(host, 'multipathd.service') is None
    assert state['cgroupVersion'] == 2 and state['scale'] == 1.0


def test_an_unchanged_protection_does_not_reload_systemd():
    host = compute_host()
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    assert host.commands == [['systemctl', 'daemon-reload']]
    # The running processes are set again: a restarted one starts with the drop-in, a replaced one may not.
    assert host.kernel['/proc/10/oom_score_adj'] == '-990'


def test_reservations_above_the_reserved_memory_shrink_by_one_factor():
    host = compute_host()
    state = manager(host).apply({'enabled': True, 'budgetBytes': 176 * MIB, 'entries': compute_entries()})
    # 256 + 32 + 64 MiB wanted, half of it available.
    assert state['scale'] == 0.5
    lows = dict((s['unit'], s.get('memoryMinBytes')) for s in state['services'])
    assert lows['zstack-kvmagent.service'] == 128 * MIB and lows['sshd.service'] == 16 * MIB
    assert sum(v or 0 for v in lows.values()) <= 176 * MIB


def test_a_reservation_never_exceeds_the_service_limit():
    host = Host()
    host.unit('zstack-memory-observer.service', '/zstack-compute.slice/zstack-memory-observer.service',
              memory_max=str(16 * MIB))
    state = manager(host).apply({'enabled': True, 'budgetBytes': None,
                                 'entries': [entry('zstack-memory-observer.service')]})
    assert state['services'][0]['memoryMinBytes'] == 16 * MIB


def test_a_service_moved_into_its_role_slice_is_counted_there():
    host = compute_host()
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    # libvirtd restarted into the compute slice.
    host.unit('libvirtd.service', '/zstack-compute.slice/libvirtd.service', ['31'])
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    assert drop_in(host, 'zstack-compute.slice') == '[Slice]\nMemoryMin=%d\n' % (320 * MIB)
    assert drop_in(host, 'system.slice') == '[Slice]\nMemoryMin=%d\n' % (32 * MIB)


def test_the_management_node_in_root_sessions_is_protected_only_where_it_runs():
    group = protection.CGROUP_ROOT + '/user.slice/' + protection.ROOT_SESSIONS
    session = {'unit': protection.ROOT_SESSIONS, 'ratio': 0.06, 'capBytes': 8 * GIB, 'oomScoreAdjust': -990,
               'managementNode': True}
    host = Host()
    host.units[protection.ROOT_SESSIONS] = {'LoadState': 'loaded', 'ControlGroup': '/user.slice/user-0.slice'}
    host.procs[group + '/session-1.scope'] = ['40', '41']
    host.files['/proc/40/cmdline'] = '//bin/java\0org.apache.catalina.startup.Bootstrap\0start'
    host.files['/proc/41/cmdline'] = 'bash\0'
    host.files['/proc/40/oom_score_adj'] = '0'
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': [session]})
    # No reservation: without memory_recursiveprot it would not reach the session groups inside.
    assert drop_in(host, 'user-0.slice') == '[Slice]\nMemorySwapMax=0\n'
    assert drop_in(host, 'user.slice') is None
    # Only the management node is killed last, not every root login.
    assert host.kernel == {'/proc/40/oom_score_adj': '-990'}

    compute = Host()
    compute.units[protection.ROOT_SESSIONS] = {'LoadState': 'loaded', 'ControlGroup': '/user.slice/user-0.slice'}
    compute.procs[group + '/session-2.scope'] = ['50']
    compute.files['/proc/50/cmdline'] = 'bash\0'
    state = manager(compute).apply({'enabled': True, 'budgetBytes': None, 'entries': [session]})
    assert state['services'] == [] and drop_in(compute, 'user-0.slice') is None


def test_cgroup_v1_keeps_only_the_kill_order():
    host = Host(v2=False)
    host.unit('zstack-kvmagent.service', '/zstack-kvmagent.service', ['10'])
    host.units['zstone.share.slice'] = {'LoadState': 'loaded', 'ActiveState': 'active',
                                        'ControlGroup': '/zstone.share.slice'}
    state = manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': [
        entry('zstack-kvmagent.service', 0.005, 256 * MIB), {'unit': 'zstone.share.slice', 'swapOnly': True}]})
    assert drop_in(host, 'zstack-kvmagent.service') == '[Service]\nOOMScoreAdjust=-990\n'
    assert host.kernel == {'/proc/10/oom_score_adj': '-990'}
    statuses = dict((s['unit'], (s['status'], s.get('reason'))) for s in state['services'])
    # Nothing but swap to keep for a storage slice: not applicable on cgroup v1, not listed as unprotected.
    assert statuses == {'zstack-kvmagent.service': ('PROTECTED', 'CGROUP_V1')}
    assert state['slices'] == {} and state['cgroupVersion'] == 1


def test_a_storage_slice_is_only_kept_from_swap():
    host = Host()
    host.units['zstone.share.slice'] = {'LoadState': 'loaded', 'ActiveState': 'active',
                                        'ControlGroup': '/zstone.share.slice'}
    manager(host).apply({'enabled': True, 'budgetBytes': None,
                         'entries': [{'unit': 'zstone.share.slice', 'swapOnly': True}]})
    assert drop_in(host, 'zstone.share.slice') == '[Slice]\nMemorySwapMax=0\n'


def test_a_storage_slice_that_does_not_run_here_is_not_written():
    host = Host()
    # systemd answers loaded for any slice name it is asked about.
    host.units['zstone.share.slice'] = {'LoadState': 'loaded', 'ActiveState': 'inactive', 'ControlGroup': ''}
    state = manager(host).apply({'enabled': True, 'budgetBytes': None,
                                 'entries': [{'unit': 'zstone.share.slice', 'swapOnly': True}]})
    assert drop_in(host, 'zstone.share.slice') is None
    assert [(s['unit'], s['status']) for s in state['services']] == [('zstone.share.slice', 'NOT_FOUND')]


def test_slices_report_their_own_limit_next_to_the_reservation():
    host = compute_host()
    host.units['zstack-compute.slice'] = {'LoadState': 'loaded', 'ActiveState': 'active',
                                          'ControlGroup': '/zstack.slice/zstack-compute.slice',
                                          'MemoryMax': str(128 * MIB)}
    host.unit('zstack-kvmagent.service', '/zstack.slice/zstack-compute.slice/zstack-kvmagent.service', ['10'])
    state = manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    assert state['slices']['zstack-compute.slice'] == {'memoryMinBytes': 256 * MIB, 'memoryMaxBytes': 128 * MIB}
    assert state['slices']['system.slice'] == {'memoryMinBytes': 96 * MIB, 'memoryMaxBytes': None}


def test_a_reservation_systemd_ignores_is_reported_unsupported():
    host = compute_host()
    host.ignores_memory_min = True
    state = manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    services = dict((s['unit'], (s['status'], s.get('reason'))) for s in state['services'])
    assert services['zstack-kvmagent.service'] == ('UNSUPPORTED', 'MEMORY_MIN_NOT_APPLIED')
    assert state['slices']['system.slice']['reason'] == 'MEMORY_MIN_NOT_APPLIED'
    # The kill order does not depend on it.
    assert host.kernel['/proc/10/oom_score_adj'] == '-990'


def test_a_failed_reload_is_retried_although_the_drop_ins_are_unchanged():
    host = compute_host()
    host.reload_fails = True
    with pytest.raises(protection.Rejected, match='SYSTEMD_RELOAD_FAILED'):
        manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    host.reload_fails = False
    state = manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    assert host.commands == [['systemctl', 'daemon-reload']] * 2
    assert dict((s['unit'], s['status']) for s in state['services'])['zstack-kvmagent.service'] == 'PROTECTED'


def test_a_failed_query_keeps_what_was_written():
    host = compute_host()
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    host.failing_queries.add('sshd.service')
    with pytest.raises(protection.Rejected, match='SERVICE_QUERY_FAILED'):
        manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    assert drop_in(host, 'sshd.service')


def test_the_kill_order_is_only_lowered_and_withdrawing_gives_back_the_previous_value():
    host = Host()
    host.unit('zstack-kvmagent.service', '/system.slice/zstack-kvmagent.service', ['10', '11'])
    host.files['/proc/10/oom_score_adj'] = '-1000'
    host.unit('sshd.service', '/system.slice/sshd.service', ['20'], oom='-1000')
    entries = [entry('zstack-kvmagent.service'), entry('sshd.service', oom=-990)]
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': entries})
    # The unit already keeps sshd lower: no kill order in its drop-in.
    assert 'OOMScoreAdjust' not in drop_in(host, 'sshd.service')
    assert host.kernel == {'/proc/11/oom_score_adj': '-990'}
    host.kernel.clear()
    manager(host).withdraw()
    assert host.kernel == {'/proc/11/oom_score_adj': '0'}


def test_withdrawing_finds_drop_ins_another_writer_left():
    host = compute_host()
    stray = '%s/zstack-ha.service.d/%s' % (UNITS, protection.DROP_IN)
    host.files[stray] = '[Service]\nMemorySwapMax=0\n'
    manager(host).withdraw()
    assert stray not in host.files


def test_withdrawing_removes_what_was_written_and_restores_the_kill_order():
    host = compute_host()
    host.files['%s/sshd.service.d/50-zstack-resource-assignment.conf' % UNITS] = '[Service]\nSlice=x.slice\n'
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    host.kernel.clear()
    host.commands = []
    state = manager(host).withdraw()
    assert not [k for k in host.files if k.endswith(protection.DROP_IN)]
    # Other drop-ins of the same unit are left alone.
    assert '%s/sshd.service.d/50-zstack-resource-assignment.conf' % UNITS in host.files
    assert host.commands == [['systemctl', 'daemon-reload']]
    assert host.kernel == {'/proc/10/oom_score_adj': '0', '/proc/11/oom_score_adj': '0', '/proc/20/oom_score_adj': '0'}
    assert state['enabled'] is False and json.loads(host.files[RECORD])['dropIns'] == []


def test_a_service_dropped_from_the_list_loses_its_drop_in():
    host = compute_host()
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()[:2]})
    assert drop_in(host, 'libvirtd.service') is None and drop_in(host, 'sshd.service')


def test_hand_written_field_guide_drop_ins_are_reported_not_removed():
    host = compute_host()
    manual = '%s/sshd.service.d/%s' % (UNITS, protection.MANUAL_DROP_IN)
    host.files[manual] = '[Service]\nMemorySwapMax=0\n'
    state = manager(host).apply({'enabled': True, 'budgetBytes': None, 'entries': compute_entries()})
    assert state['manualDropIns'] == ['sshd.service'] and manual in host.files


@pytest.mark.parametrize('command', [
    None, {}, {'enabled': 'yes'}, {'enabled': True, 'entries': 'x'},
    {'enabled': True, 'entries': [{'unit': '../etc/passwd'}]},
    {'enabled': True, 'entries': [entry('sshd.service', ratio=2)]},
    {'enabled': True, 'entries': [entry('sshd.service', oom=-2000)]},
    {'enabled': True, 'budgetBytes': -1, 'entries': []},
])
def test_an_invalid_request_changes_nothing(command):
    host = compute_host()
    with pytest.raises(protection.Rejected, match='INVALID_SERVICE_PROTECTION'):
        manager(host).apply(command)
    assert not [k for k in host.files if k.startswith(UNITS)] and not host.commands and not host.kernel
