"""Exercise the service report check of the writeback split and VM accounting without importing the whole metrics plugin."""
import ast
import calendar
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

NAMES = ('_memory_observation_seconds', '_accounting_report_quality', '_read_memory_optimization_int',
         '_zram_accounting_generation', 'MEMORY_ACCOUNTING_REPORT_MAX_AGE_SECONDS')
SIZES = {}


@pytest.fixture
def quality():
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    nodes = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name in NAMES
             or isinstance(node, ast.Assign) and any(getattr(target, 'id', None) in NAMES for target in node.targets)]
    SIZES.clear(); SIZES['/sys/block/zram0/disksize'] = '8589934592\n'
    SIZES['/proc/zram0_accounting'] = 'zram_accounting 2\nenabled 1\npage_size 4096\ngeneration 7\nsequence 3\n'
    files = lambda p: 'boot-a\n' if p == '/proc/sys/kernel/random/boot_id' else SIZES.get(p)
    linux = SimpleNamespace(read_file=files)
    scope = dict(re=re, calendar=calendar, time=time, os=os, linux=linux)
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec'), scope)
    return scope['_accounting_report_quality']


def report(**changes):
    value = {'schema_version': 2, 'quality': 'partial_vm_attribution', 'host_boot_id': 'boot-a',
             'device': '/dev/zram0', 'observed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
             'inventory': {'schema_version': 2, 'pool_generation': 7},
             'total': {'backend_committed_original_bytes': 4096}}
    value.update(changes)
    return value


@pytest.fixture
def observation_seconds():
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    nodes = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name == '_memory_observation_seconds']
    scope = dict(re=re, calendar=calendar, time=time)
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec'), scope)
    return scope['_memory_observation_seconds']


def test_a_report_time_is_read_in_utc(observation_seconds):
    assert observation_seconds('2026-11-05T16:30:59Z') == 1793896259
    assert observation_seconds('2026-11-06T00:30:59.5+08:00') == 1793896259.5


@pytest.mark.parametrize('value', ['2026-11-05T16:30:60Z', '2026-11-05T16:30:61Z', '2026-11-06T00:30:61.5+08:00'])
def test_a_report_time_with_a_leap_second_is_not_a_time(observation_seconds, value):
    # The service never writes second 60 or 61; such a report has no valid time, so it is not current.
    assert observation_seconds(value) is None


def test_a_current_report_of_this_pool_keeps_its_quality(quality):
    assert quality(report(), ['zram0'], time.time()) == 'partial_vm_attribution'


@pytest.mark.parametrize('changes', [
    {'host_boot_id': 'boot-b'},
    {'device': '/dev/zram1'},
    {'observed_at': '2020-01-01T00:00:00Z'},
    {'observed_at': None},
    {'inventory': ['not', 'an', 'object']}])
def test_a_report_of_another_pool_or_time_is_stale(quality, changes):
    # An earlier boot's or device's committed bytes, or a report made too long ago, are not this pool's.
    assert quality(report(**changes), ['zram0'], time.time()) == 'stale'


def test_a_report_that_could_not_be_built_keeps_its_own_quality(quality):
    assert quality(report(quality='unavailable'), ['zram0'], time.time()) == 'unavailable'
    assert quality(None, ['zram0'], time.time()) == 'unavailable'


def test_a_report_of_a_pool_since_reset_is_stale(quality):
    SIZES['/sys/block/zram0/disksize'] = '0\n'
    assert quality(report(), ['zram0'], time.time()) == 'stale'


@pytest.mark.parametrize('header', ['zram_accounting 2\ngeneration 8\n', 'zram_accounting 2\n', None])
def test_a_report_of_an_earlier_pool_on_the_same_device_is_stale(quality, header):
    # A pool rebuilt on the same device within the report's age has a new kernel generation.
    if header is None:
        del SIZES['/proc/zram0_accounting']
    else:
        SIZES['/proc/zram0_accounting'] = header
    assert quality(report(), ['zram0'], time.time()) == 'stale'
    assert quality(report(inventory={'schema_version': 2}), ['zram0'], time.time()) == 'stale'


class GaugeMetricFamily(object):
    def __init__(self, name, documentation, labels=()):
        self.name, self.labels, self.samples = name, labels, []

    def add_metric(self, values, value):
        self.samples.append(SimpleNamespace(name=self.name, labels=dict(zip(self.labels, values)), value=value))


@pytest.fixture
def collect():
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    nodes = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name == 'collect_memory_optimization_statistics']
    reads, accounted, absent, swap_states, swap_checks = [], [], set(), [], []
    swaps = {'active': {'zram0'}, 'cached': 0}
    state = {'quality': 'partial_vm_attribution', 'counters': {}, 'unread': set(),
             'epoch': 'epoch-a', 'change_epoch_during_quality': False}
    qemu_snapshots = {'reads': [], 'after': None}

    def report_quality(value, devices, now):
        if state['change_epoch_during_quality']:
            state['epoch'] = 'epoch-b'
        return state['quality']

    scope = dict(GaugeMetricFamily=GaugeMetricFamily, PAGE_SIZE=4096, time=time, re=re,
                 os=SimpleNamespace(listdir=lambda path: ['zram0'],
                                    path=SimpleNamespace(exists=lambda path: path not in absent)),
                 _read_qemu_anon_and_swap=lambda: qemu_snapshots['reads'].pop(0) if qemu_snapshots['reads'] else None,
                 _read_active_qemu_processes=lambda: qemu_snapshots['after'],
                 _read_memory_optimization_int=lambda path: None if path in absent or path in state['unread'] else state['counters'].get(path, 0),
                 _memory_optimization_epoch=lambda devices: state['epoch'],
                 _active_swap_devices=lambda: swaps['active'],
                 _read_zram_saved_bytes=lambda path: reads.pop(0),
                 _read_swap_cached_bytes=lambda: swaps['cached'],
                 _accounting_report_quality=report_quality,
                 _managed_swap_disk_active=lambda: swap_checks.append(True) or swap_states.pop(0),
                 collect_memory_optimization_vm_accounting=lambda value, quality: accounted.append(quality) or [])
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec'), scope)

    def run(before, after, quality='partial_vm_attribution', missing=(), unread=(), epoch_changed=False,
            epoch='epoch-a', vm_memory_footprint='default', machine_slice_memory=None,
            managed_swap_disk_active=False, ordinary_pages=0, zero_pages=0,
            managed_swap_states=None, qemu_snapshot=None, qemu_processes_after=None, qemu_snapshot_after='same',
            active_swaps=frozenset({'zram0'}), swap_cached=0):
        swaps['active'], swaps['cached'] = active_swaps, swap_cached
        if vm_memory_footprint == 'default':
            vm_memory_footprint = 0
        if machine_slice_memory is None:
            machine_slice_memory = {'anon': 0, 'swap_current': 0, 'swapcached': 0}
        reads[:] = [before, after]
        swap_checks[:] = []
        swap_states[:] = list(managed_swap_states or [])
        # The footprint is read before the slice and again after it.
        qemu_snapshots['reads'] = [qemu_snapshot, qemu_snapshot if qemu_snapshot_after == 'same' else qemu_snapshot_after]
        qemu_snapshots['after'] = qemu_processes_after
        state['quality'], state['unread'] = quality, set(unread)
        state['epoch'], state['change_epoch_during_quality'] = epoch, epoch_changed
        state['counters'] = {
            '/sys/kernel/mm/ksm/pages_sharing': ordinary_pages,
            '/sys/kernel/mm/ksm/ksm_zero_pages': zero_pages,
        }
        absent.clear(); absent.update(missing)
        del accounted[:]
        samples = [s for family in scope['collect_memory_optimization_statistics'](
            report(), vm_memory_footprint=vm_memory_footprint,
            machine_slice_memory=machine_slice_memory,
            managed_swap_disk_active=(None if managed_swap_states is not None
                                      else managed_swap_disk_active)) for s in family.samples]
        value = lambda name, **labels: next((s.value for s in samples if s.name == name and
                                             all(s.labels.get(k) == v for k, v in labels.items())), None)
        value.accounted = list(accounted)
        value.swap_check_count = len(swap_checks)
        return value
    return run


def test_a_stable_zram_pool_is_split_by_the_report(collect):
    value = collect(70 << 30, 70 << 30)
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 70 << 30
    assert value('host_zram_writeback_saved_bytes') == 4096
    assert value('host_zram_ordinary_saved_bytes') == (70 << 30) - 4096


def test_a_pool_without_an_epoch_before_the_report_is_not_split(collect):
    # Two pools were active at the first read (no epoch); one pool has an epoch by the second read.
    value = collect(70 << 30, 70 << 30, epoch=None, epoch_changed=True)
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 70 << 30
    assert value('host_zram_writeback_saved_bytes') is None


def test_a_zram_pool_that_moved_keeps_its_total_without_the_split(collect):
    # The pool changed between the reads around the report: the split is not this sample's, the native total is.
    value = collect(70 << 30, 71 << 30)
    assert value('host_zram_saved_estimate_bytes') == 71 << 30
    assert value('host_memory_saved_estimate_bytes', mechanism='zram') == 71 << 30
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 71 << 30
    assert value('host_memory_optimization_metric_quality', metric='zram', quality='observed') == 1
    assert value('host_zram_writeback_saved_bytes') is None and value('host_zram_ordinary_saved_bytes') is None


def test_a_second_active_zram_pool_keeps_the_total_without_the_split(collect):
    # The pool epoch is unknown while more than one device is active; the report counts only one of them.
    value = collect(70 << 30, 70 << 30, epoch=None)
    assert value('host_zram_saved_estimate_bytes') == 70 << 30
    assert value('host_memory_optimization_metric_quality', metric='zram', quality='observed') == 1
    assert value('host_zram_writeback_saved_bytes') is None and value('host_zram_ordinary_saved_bytes') is None
    assert value('host_memory_optimization_metric_quality', metric='zram_writeback', quality='missing') == 0


def test_pages_read_back_from_zram_are_not_a_saving(collect):
    # 870 MB in the pool, 573 MB of it also back in memory (measured on a Host).
    value = collect(870359040, 870359040, swap_cached=573796352)
    for mechanism in ('zram', 'total'):
        assert value('host_memory_saved_estimate_bytes', mechanism=mechanism) == 296562688
    assert value('host_zram_ordinary_saved_bytes') == 296562688 - 4096
    assert value('host_zram_writeback_saved_bytes') == 4096


def test_an_unknown_amount_read_back_gives_no_zram_saving(collect):
    value = collect(70 << 30, 70 << 30, swap_cached=None)
    assert value('host_zram_saved_estimate_bytes') is None
    assert value('host_memory_saved_estimate_bytes', mechanism='total') is None
    assert value('host_memory_optimization_metric_quality', metric='zram', quality='partial') == 0


def test_a_failed_zram_read_gives_no_total(collect):
    value = collect(None, 71 << 30)
    assert value('host_zram_saved_estimate_bytes') is None
    assert value('host_memory_saved_estimate_bytes', mechanism='total') is None
    assert value('host_memory_optimization_metric_quality', metric='total', quality='partial') == 0
    assert value('host_memory_optimization_metric_quality', metric='zram', quality='partial') == 0


def test_disk_swap_and_qemu_delta_are_added_once(collect):
    value = collect(0, 0, vm_memory_footprint=16384,
                    machine_slice_memory={'anon': 4096, 'swap_current': 8192, 'swapcached': 4096},
                    managed_swap_disk_active=True)
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 8192
    assert value('host_disk_swap_saved_bytes') == 4096
    assert value('host_memory_saved_estimate_bytes', mechanism='disk_swap') == 4096
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 12288


def test_ksm_total_adds_zero_pages_to_the_larger_ordinary_or_qemu_estimate(collect):
    value = collect(0, 0, ordinary_pages=2, zero_pages=3,
                    vm_memory_footprint=20 * 4096,
                    machine_slice_memory={'anon': 12 * 4096,
                                          'swap_current': 8 * 4096,
                                          'swapcached': 4 * 4096},
                    managed_swap_disk_active=True)
    # S is four pages; KSM total is three zero pages plus max(two native, four S).
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 7 * 4096
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 11 * 4096


@pytest.mark.parametrize('running', [frozenset(), frozenset({('vm-a', 123, 456)}), None])
def test_machine_slice_absence_is_an_observed_zero_only_when_no_vm_runs(collect, running):
    value = collect(0, 0, vm_memory_footprint=20 * 4096,
                    machine_slice_memory={'anon': 0, 'swap_current': 0,
                                          'swapcached': 0, 'machine_slice_absent': True},
                    managed_swap_disk_active=True, qemu_processes_after=running)
    if running == frozenset():
        assert value('host_disk_swap_saved_bytes') == 0
        assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='observed') == 1
    else:
        # A VM outside machine.slice, or an unknown set, is not counted as a zero.
        assert value('host_disk_swap_saved_bytes') is None
        assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='missing') == 0
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 0


def test_a_vm_started_between_the_qemu_snapshots_is_no_observed_zero(collect):
    value = collect(0, 0, vm_memory_footprint=None,
                    qemu_snapshot=(0, frozenset()),
                    qemu_snapshot_after=(4096, frozenset({('vm-a', 123, 456)})),
                    machine_slice_memory={'anon': 0, 'swap_current': 0,
                                          'swapcached': 0, 'machine_slice_absent': True},
                    managed_swap_disk_active=True, qemu_processes_after=frozenset())
    assert value('host_disk_swap_saved_bytes') is None
    assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='missing') == 0


@pytest.mark.parametrize('cgroups, inside', [
    ('0::/machine.slice/machine-qemu\\x2d1\\x2dvm.scope/libvirt/emulator\n', True),
    ('0::/system.slice/custom-qemu.service\n', False),
    ('12:memory:/machine.slice/machine-qemu.scope\n0::/\n', False),
    ('', False),
])
def test_only_a_qemu_inside_machine_slice_is_compared_with_it(cgroups, inside):
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and
                node.name == '_in_machine_slice')
    scope = {}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), 'exec'), scope)
    assert scope['_in_machine_slice'](cgroups) is inside


def test_disk_swap_is_missing_when_a_vm_runs_outside_machine_slice(collect):
    # The footprint read refuses a QEMU outside machine.slice: its swap is not in the slice's counters.
    value = collect(0, 0, vm_memory_footprint=None, qemu_snapshot=None,
                    machine_slice_memory={'anon': 0, 'swap_current': 0, 'swapcached': 0},
                    managed_swap_disk_active=True)
    assert value('host_disk_swap_saved_bytes') is None
    assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='missing') == 0


def test_disk_swap_is_observed_while_running_vms_change_the_slice_counters(collect):
    # A running VM moves the counters between any two reads; the last read still stands on its own.
    value = collect(0, 0, machine_slice_memory={'anon': 0, 'swap_current': 8 * 4096, 'swapcached': 4096,
                                                'footprint_max': 9 * 4096},
                    managed_swap_disk_active=True)
    assert value('host_disk_swap_saved_bytes') == 7 * 4096
    assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='observed') == 1


def test_disk_swap_counts_only_what_both_slice_reads_show_on_disk(collect):
    value = collect(0, 0, machine_slice_memory={'anon': 0, 'swap_current': 8 * 4096, 'swapcached': 0,
                                                'footprint_max': 8 * 4096, 'disk_swap_min': 0},
                    managed_swap_disk_active=True)
    assert value('host_disk_swap_saved_bytes') == 0
    assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='observed') == 1


def test_disk_swap_is_observed_while_qemu_memory_changes_between_its_reads(collect):
    running = frozenset({('vm-a', 123, 456)})
    value = collect(0, 0, vm_memory_footprint=None,
                    qemu_snapshot=(10 * 4096, running), qemu_snapshot_after=(9 * 4096, running),
                    machine_slice_memory={'anon': 2 * 4096, 'swap_current': 6 * 4096, 'swapcached': 0},
                    managed_swap_disk_active=True)
    assert value('host_disk_swap_saved_bytes') == 6 * 4096
    assert value('host_memory_saved_estimate_bytes', mechanism='total') is not None


def test_disk_swap_is_missing_when_the_running_vms_changed_while_read(collect):
    value = collect(0, 0, vm_memory_footprint=None,
                    qemu_snapshot=(4096, frozenset({('vm-a', 123, 456)})),
                    qemu_snapshot_after=(4096, frozenset()),
                    machine_slice_memory={'anon': 0, 'swap_current': 4096, 'swapcached': 0},
                    managed_swap_disk_active=True)
    assert value('host_disk_swap_saved_bytes') is None
    assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='missing') == 0


def test_missing_machine_slice_directory_has_known_zero_swap():
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and
                node.name == '_read_machine_slice_swap')
    scope = {'os': SimpleNamespace(path=SimpleNamespace(isdir=lambda path: False,
                                                        exists=lambda path: True))}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), 'exec'), scope)
    assert scope['_read_machine_slice_swap']() == {
        'anon': 0, 'swap_current': 0, 'swapcached': 0, 'machine_slice_absent': True}


def test_cgroup_v1_without_machine_slice_is_distinguished_from_v2():
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and
                node.name == '_read_machine_slice_swap')
    scope = {'os': SimpleNamespace(path=SimpleNamespace(isdir=lambda path: False,
                                                        exists=lambda path: False))}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), 'exec'), scope)
    assert scope['_read_machine_slice_swap']() == {'cgroup_v1': True}


@pytest.mark.parametrize('values,footprint_max,final_swap,disk_swap_min', [
    (['anon 4096\nswapcached 0\n', '8192\n', 'anon 4096\nswapcached 0\n', '8192\n',
      'anon 4096\nswapcached 0\n'], 12288, 8192, 8192),
    (['anon 8192\nswapcached 0\n', '8192\n', 'anon 4096\nswapcached 0\n', '4096\n',
      'anon 4096\nswapcached 0\n'], 16384, 4096, 4096),
    # A page entering swap cache after swapcached was read is not on disk.
    (['anon 4096\nswapcached 0\n', '0\n', 'anon 4096\nswapcached 0\n', '8192\n',
      'anon 4096\nswapcached 8192\n'], 12288, 8192, 0),
    # Disk swap freed and other pages entering swap cache before the last swap.current read.
    (['anon 4096\nswapcached 0\n', '65536\n', 'anon 4096\nswapcached 0\n', '32768\n',
      'anon 4096\nswapcached 32768\n'], 69632, 32768, 0),
])
def test_machine_slice_footprint_keeps_the_larger_of_two_reads(values, footprint_max, final_swap, disk_swap_min):
    import io

    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and
                node.name == '_read_machine_slice_swap')
    reads = iter(values)
    scope = {'os': SimpleNamespace(path=SimpleNamespace(isdir=lambda path: True)),
             'open': lambda path, mode: io.StringIO(next(reads))}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), 'exec'), scope)
    result = scope['_read_machine_slice_swap']()
    assert result['footprint_max'] == footprint_max
    assert result['anon'] == 4096 and result['swap_current'] == final_swap
    assert result['disk_swap_min'] == disk_swap_min


def test_only_an_active_swap_block_device_is_an_active_device():
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and
                node.name == '_active_swap_devices')
    swaps = ('Filename\tType\tSize\tUsed\tPriority\n'
             '/var/swap/zram0\tfile\t1024\t0\t-2\n'
             '/dev/zram1\tpartition\t1024\t0\t100\n')
    scope = {'os': __import__('os'), 'linux': SimpleNamespace(read_file=lambda path: swaps)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), 'exec'), scope)
    assert scope['_active_swap_devices']() == {'zram1'}


def test_changing_slice_counters_count_sharing_against_their_larger_read(collect):
    # The larger of the two slice reads: a change while reading never shows up as sharing.
    value = collect(0, 0, ordinary_pages=1, zero_pages=0,
                    vm_memory_footprint=6 * 4096,
                    machine_slice_memory={'anon': 2 * 4096,
                                          'swap_current': 0,
                                          'swapcached': 0,
                                          'footprint_max': 3 * 4096})
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 3 * 4096


def test_shared_pages_in_one_swap_slot_stay_counted_while_vms_run(collect):
    # Native KSM counters miss sharing kept in one swap slot; QEMU footprints move between reads.
    running = frozenset({('vm-a', 1, 2), ('vm-b', 3, 4)})
    value = collect(0, 0, ordinary_pages=70, zero_pages=0,
                    vm_memory_footprint=None,
                    qemu_snapshot=(500 * 4096, running), qemu_snapshot_after=(498 * 4096, running),
                    machine_slice_memory={'anon': 100 * 4096, 'swap_current': 160 * 4096,
                                          'swapcached': 10 * 4096, 'footprint_max': 251 * 4096},
                    managed_swap_disk_active=True)
    # min(500, 498) - 251 = 247 pages, more than the 70 native ones.
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 247 * 4096
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == (247 + 150) * 4096


def test_qemu_set_change_withholds_only_the_qemu_delta(collect):
    before = frozenset({('vm-a', 123, 456)})
    value = collect(0, 0, ordinary_pages=1, zero_pages=0,
                    vm_memory_footprint=None,
                    qemu_snapshot=(4 * 4096, before),
                    qemu_snapshot_after=(4 * 4096, frozenset()),
                    machine_slice_memory={'anon': 2 * 4096,
                                          'swap_current': 0,
                                          'swapcached': 0,
                                          'footprint_consistent': True})
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 4096


def test_qemu_memory_freed_while_the_slice_is_read_is_not_counted_as_sharing(collect):
    before = frozenset({('vm-a', 123, 456)})
    # min(4, 3) - 2 = 1 page, not the 2 the first QEMU read would give.
    value = collect(0, 0, ordinary_pages=0, zero_pages=0,
                    vm_memory_footprint=None,
                    qemu_snapshot=(4 * 4096, before),
                    qemu_snapshot_after=(3 * 4096, before),
                    machine_slice_memory={'anon': 2 * 4096,
                                          'swap_current': 0,
                                          'swapcached': 0,
                                          'footprint_consistent': True})
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 4096


def test_other_active_swap_gives_no_total_without_claiming_its_usage(collect):
    value = collect(0, 0, machine_slice_memory={'anon': 0, 'swap_current': 4096,
                                                'swapcached': 0},
                    managed_swap_disk_active='unknown')
    assert value('host_disk_swap_saved_bytes') is None
    assert value('host_memory_saved_estimate_bytes', mechanism='total') is None
    assert value('host_memory_optimization_metric_quality', metric='total', quality='partial') == 0


@pytest.mark.parametrize('host_uuid', ['host', None])
@pytest.mark.parametrize('state', [True, False, None])
def test_metric_swap_state_uses_the_lightweight_owned_disk_check(state, host_uuid):
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and
                node.name == '_managed_swap_disk_active')

    class Manager(object):
        def active_for_metrics(self):
            return state

        def current(self):
            raise AssertionError('metrics must not run the full inventory probe')

    # The identity is read as the Agent's handlers read it, not from the field configure() set;
    # before /host/connect there is none, and the local check still answers.
    plugin = SimpleNamespace(host_uuid=None, _load_host_uuid=lambda: host_uuid,
                             _swap_disk_manager=lambda host: Manager() if host == host_uuid else None)
    registry = SimpleNamespace(get_plugin=lambda name: plugin)
    service = SimpleNamespace(plugin_rgty=registry)
    scope = {'kvmagent': SimpleNamespace(new_rest_service=lambda: service),
             'logger': SimpleNamespace(debug=lambda *args: None)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), str(path), 'exec'), scope)
    assert scope['_managed_swap_disk_active']() is state


def test_disk_swap_unknown_does_not_become_zero_or_enter_total(collect):
    value = collect(0, 0, machine_slice_memory={}, managed_swap_disk_active=True)
    assert value('host_disk_swap_saved_bytes') is None
    assert value('host_memory_saved_estimate_bytes', mechanism='total') is None
    assert value('host_memory_optimization_metric_quality', metric='total', quality='partial') == 0
    assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='missing') == 0


def test_unavailable_qemu_or_cgroup_footprint_keeps_native_ksm_total(collect):
    value = collect(0, 0, vm_memory_footprint=None, machine_slice_memory={},
                    managed_swap_disk_active=False)
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 0
    assert value('host_memory_optimization_metric_quality', metric='ksm_total', quality='observed') == 1
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 0
    assert value('host_memory_optimization_metric_quality', metric='total', quality='estimate') == 1


@pytest.mark.parametrize('machine_slice', [{'cgroup_v1': True},
                                           {'anon': 0, 'swap_current': 0,
                                            'swapcached': 0, 'machine_slice_absent': True}])
def test_native_ksm_and_known_components_remain_complete_without_s(collect, machine_slice):
    value = collect(0, 0, vm_memory_footprint=None, machine_slice_memory=machine_slice,
                    managed_swap_disk_active=False, ordinary_pages=3, zero_pages=2)
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 5 * 4096
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 5 * 4096
    assert value('host_memory_optimization_metric_quality', metric='total', quality='estimate') == 1


def test_disabled_ksm_with_negative_s_remains_a_known_zero_total(collect):
    value = collect(0, 0, ordinary_pages=0, zero_pages=0,
                    vm_memory_footprint=0,
                    machine_slice_memory={'anon': 4096, 'swap_current': 0,
                                          'swapcached': 0},
                    managed_swap_disk_active=False)
    assert value('host_memory_saved_estimate_bytes', mechanism='ksm_total') == 0
    assert value('host_memory_saved_estimate_bytes', mechanism='total') == 0
    assert value('host_memory_optimization_metric_quality', metric='total', quality='estimate') == 1


def test_managed_disk_must_remain_active_across_machine_slice_swap_read(collect):
    value = collect(0, 0, vm_memory_footprint=4096,
                    machine_slice_memory={'anon': 0, 'swap_current': 4096,
                                          'swapcached': 0},
                    managed_swap_states=[True, False])

    assert value.swap_check_count == 2
    assert value('host_disk_swap_saved_bytes') is None
    assert value('host_memory_optimization_metric_quality', metric='disk_swap', quality='missing') == 0


def test_a_stale_report_neither_splits_the_pool_nor_accounts_vms(collect):
    value = collect(70 << 30, 70 << 30, quality='stale')
    assert value('host_zram_saved_estimate_bytes') == 70 << 30
    assert value('host_zram_writeback_saved_bytes') is None and value('host_zram_ordinary_saved_bytes') is None
    assert value.accounted == ['stale'], 'the VM accounting is given the quality of this scrape'
    assert collect(70 << 30, 70 << 30).accounted == ['partial_vm_attribution']


def test_a_pool_epoch_change_invalidates_vm_accounting(collect):
    value = collect(70 << 30, 71 << 30, epoch_changed=True)
    assert value('host_zram_saved_estimate_bytes') is None
    assert value('host_memory_optimization_metric_quality', metric='zram', quality='epoch_changed') == 0
    assert value.accounted == ['stale'], 'the previous pool accounting snapshot must not be exported'


@pytest.fixture
def accounting():
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in
             ('_memory_observation_seconds', 'collect_memory_optimization_vm_accounting')]
    scope = dict(GaugeMetricFamily=GaugeMetricFamily, re=re, calendar=calendar, time=time)
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec'), scope)

    def run(value, quality):
        samples = [s for family in scope['collect_memory_optimization_vm_accounting'](value, quality)
                   for s in family.samples]
        return lambda name, **labels: [s.value for s in samples if s.name == name and
                                       all(s.labels.get(k) == v for k, v in labels.items())]
    return run


def vm_report(**changes):
    return report(**dict(changes, vms={'vm-1': {
        'quality': 'source_memcg_inventory',
        'identity': {'instance_generation': 'g1', 'host_boot_id': 'boot-a', 'cgroup_inode': 42, 'start_time': 100},
        'metrics': {'ram_original_bytes': 8192, 'ram_payload_bytes': 1024, 'backend_committed_original_bytes': 4096}}}))


def test_a_current_report_accounts_its_vms(accounting):
    value = accounting(vm_report(), 'partial_vm_attribution')
    assert value('host_zram_vm_saved_bytes', vm_uuid='vm-1', host_boot_id='boot-a', pool_generation='7') == [11264]
    assert value('host_zram_accounting_sample_info', quality='partial_vm_attribution') == [1]


def test_a_stale_report_accounts_no_vm(accounting):
    # An earlier boot's or pool's report, or one made too long ago, is shown stale and gives no VM sample.
    value = accounting(vm_report(), 'stale')
    assert value('host_zram_accounting_sample_info', schema_version='2', quality='stale') == [1]
    for name in ('host_zram_vm_saved_bytes', 'host_zram_vm_identity_info', 'host_zram_vm_accounting_quality',
                 'host_zram_vm_sample_timestamp_seconds', 'host_zram_accounting_generation',
                 'host_zram_accounting_sequence', 'host_zram_tracking_metadata_bytes'):
        assert value(name) == [], name


def test_an_incomplete_report_keeps_its_own_quality(accounting):
    value = accounting(vm_report(quality='unavailable'), 'unavailable')
    assert value('host_zram_accounting_sample_info', quality='unavailable') == [1]
    assert value('host_zram_vm_saved_bytes') == []


def test_a_report_of_another_schema_shows_the_quality_of_this_scrape(accounting):
    value = accounting(vm_report(schema_version=1), 'stale')
    assert value('host_zram_accounting_sample_info', schema_version='1', quality='stale') == [1]
    assert value('host_zram_vm_saved_bytes') == []
    assert accounting(None, 'unavailable')('host_zram_accounting_sample_info', schema_version='unknown',
                                           quality='unavailable') == [1]


def test_a_kernel_without_the_zero_page_counter_reports_it_unsupported(collect):
    value = collect(70 << 30, 70 << 30, missing=['/sys/kernel/mm/ksm/ksm_zero_pages'])
    assert value('host_memory_optimization_metric_quality', metric='ksm_zero', quality='unsupported') == 0
    assert value('host_memory_optimization_metric_quality', metric='ksm_zero', quality='missing') is None
    assert value('host_ksm_zero_saved_bytes') is None
    # Zero pages are still merged, only not counted: the KSM subtotal is incomplete, ordinary sharing is not.
    assert value('host_memory_optimization_metric_quality', metric='ksm_total', quality='partial') == 0
    assert value('host_memory_optimization_metric_quality', metric='ksm_ordinary', quality='observed') == 1


def test_a_zero_page_counter_that_cannot_be_read_stays_missing(collect):
    value = collect(70 << 30, 70 << 30, unread=['/sys/kernel/mm/ksm/ksm_zero_pages'])
    assert value('host_memory_optimization_metric_quality', metric='ksm_zero', quality='missing') == 0
    assert value('host_memory_optimization_metric_quality', metric='ksm_zero', quality='unsupported') is None



@pytest.fixture
def hot_collect():
    import math
    from collections import defaultdict
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'collect_hot_memory_statistics']
    scope = dict(GaugeMetricFamily=GaugeMetricFamily,
                 math=SimpleNamespace(isinf=math.isinf, isnan=math.isnan), re=re, time=time,
                 defaultdict=defaultdict, linux=SimpleNamespace(read_file=lambda path: 'hot-boot'))
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec'), scope)
    return scope['collect_hot_memory_statistics']


def hot_memory_fixture():
    return {
        'schema_version': 1, 'source': 'page_idle_thp_head_v1', 'interval_seconds': 600, 'quality': 'native',
        'vms': [{
            'identity': {'uuid': '01234567-89ab-cdef-0123-456789abcdef', 'host_boot_id': 'hot-boot',
                         'instance_generation': 'instance-a', 'cgroup_inode': 10, 'start_time': 20},
            'quality': 'native', 'sampled_at': 950, 'window_start': 890, 'window_end': 950, 'window_seconds': 60,
            'hot_memory_bytes': 3 * 1024**2, 'hot_4k_bytes': 1024**2, 'hot_thp_bytes': 2 * 1024**2,
            'observed_resident_bytes': 4 * 1024**2, 'unknown_bytes': 12 * 1024**2, 'shared_bytes': 1024**2,
            'zero_bytes': 0, 'nonresident_bytes': 11 * 1024**2, 'changed_bytes': 0,
        }],
    }


def test_hot_memory_keeps_observation_time_and_spec_denominator(hot_collect):
    report = hot_memory_fixture()
    metrics = hot_collect(report, {'0123456789abcdef0123456789abcdef':
                            {'memory_bytes': 32 * 1024**2, 'start_time': 20}}, now=1000)
    samples = {sample.name: sample.value for family in metrics for sample in family.samples}
    assert samples['host_vm_hot_memory_ratio'] == 3 / 32.0
    assert samples['host_vm_hot_memory_sample_timestamp_seconds'] == 950
    assert samples['host_vm_hot_memory_thp_bytes'] == 2 * 1024**2
    assert samples['host_vm_hot_memory_unknown_bytes'] == 12 * 1024**2


@pytest.mark.parametrize('change', ['expired', 'wrong_boot', 'no_spec', 'bad_window', 'duplicate', 'null_hot', 'malformed_identity', 'nan', 'infinite', 'identity_changed', 'large_integer'])
def test_invalid_hot_memory_is_absent_never_zero(hot_collect, change):
    report = hot_memory_fixture()
    specs = {'0123456789abcdef0123456789abcdef':
             {'memory_bytes': 32 * 1024**2, 'start_time': 20}}
    now = 1000
    row = report['vms'][0]
    if change == 'expired':
        now = 2151
    elif change == 'wrong_boot':
        row['identity']['host_boot_id'] = 'old'
    elif change == 'no_spec':
        specs = {}
    elif change == 'bad_window':
        row['window_start'] = 940
    elif change == 'duplicate':
        report['vms'].append(row.copy())
    elif change == 'null_hot':
        row['hot_memory_bytes'] = None
    elif change == 'malformed_identity':
        row['identity'] = 'broken'
    elif change in ('nan', 'infinite'):
        row['hot_memory_bytes'] = float('nan' if change == 'nan' else 'inf')
    elif change == 'identity_changed':
        specs['0123456789abcdef0123456789abcdef']['start_time'] = 21
    elif change == 'large_integer':
        row['unknown_bytes'] = 10**400
    metrics = hot_collect(report, specs, now=now)
    samples = {sample.name: sample.value for family in metrics for sample in family.samples}
    assert 'host_vm_hot_memory_bytes' not in samples
    assert 'host_vm_hot_memory_ratio' not in samples


@pytest.mark.parametrize('balloon_kib', [16 * 1024**2, 24 * 1024**2])
def test_hot_memory_spec_ignores_balloon_target_and_hotplug_ceiling(monkeypatch, balloon_kib):
    import sys
    from contextlib import closing
    from xml.etree import ElementTree

    # Exercise the production XML reader with two live balloon targets. The
    # configured RAM stays 32 GiB and the 1 TiB hotplug ceiling is not a spec.
    domain_xml = ('<domain><memory unit="KiB">33554432</memory>'
                  '<currentMemory unit="KiB">%s</currentMemory>'
                  '<maxMemory unit="KiB">1073741824</maxMemory></domain>') % balloon_kib

    def loads(value):
        return SimpleNamespace(**{node.tag: SimpleNamespace(unit_=node.get('unit'), text_=node.text)
                                  for node in ElementTree.fromstring(value)})

    uuid = '01234567-89ab-cdef-0123-456789abcdef'
    active = SimpleNamespace(isActive=lambda: True, XMLDesc=lambda flags: domain_xml, UUIDString=lambda: uuid)
    stopped = SimpleNamespace(isActive=lambda: False)
    closed = []
    conn = SimpleNamespace(listAllDomains=lambda flags: [active, stopped], close=lambda: closed.append(True))
    monkeypatch.setitem(sys.modules, 'libvirt', SimpleNamespace(openReadOnly=lambda uri: conn))
    monkeypatch.setitem(sys.modules, 'zstacklib.utils', SimpleNamespace(
        linux=SimpleNamespace(get_vm_pid=lambda vm: '1234'), xmlobject=SimpleNamespace(loads=loads)))
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/prometheus.py'
    tree = ast.parse(path.read_text())
    names = {'_hot_memory_process_start_time', '_hot_memory_vm_specs'}
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    stat_fields = 'S ' + '1 ' * 18 + '42'
    def fake_open(path, mode):
        assert path == '/proc/1234/stat'
        return __import__('io').StringIO('1234 (qemu-system-x86) ' + stat_fields)
    scope = dict(closing=closing, open=fake_open, re=re)
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec'), scope)
    assert scope['_hot_memory_vm_specs']() == {uuid.replace('-', ''):
        {'memory_bytes': 32 * 1024**3, 'start_time': 42}}
    assert closed == [True]


def test_a_zram_device_no_longer_used_as_swap_is_not_a_saving(collect):
    # After switching to disk swap, a leftover zram0 holds a few metadata pages: not ZRAM's saving.
    value = collect(-8192, -8192, active_swaps=frozenset({'nvme0n1'}), swap_cached=4096)
    assert value('host_memory_saved_estimate_bytes', mechanism='zram') == 0
    assert value('host_memory_optimization_metric_quality', metric='zram', quality='disabled') is not None
