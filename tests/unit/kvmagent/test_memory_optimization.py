"""Converge the host to the desired memory optimisation through a fake service."""
import errno
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kvmagent.plugins import memory_optimization as module
from kvmagent.plugins import memory_optimization_ksm_native as ksm_native
from kvmagent.plugins.memory_optimization import Converging, MemoryOptimizationPlugin, Rejected
from kvmagent.plugins import memory_writeback_backends as backends
from kvmagent.plugins import memory_writeback_maintenance as maintenance
from kvmagent.plugins import memory_swap_disks

HOST = '1' * 32
POOL = 'a' * 64
OPERATION = '0123456789abcdef' * 2


class FakeService(object):
    """The ZRAM service's idempotent API, as the Agent sees it."""

    def __init__(self):
        self.calls = []
        self.vm_policy = {}
        self.pool = POOL
        self.paused = False
        self.maintenance = False
        self.efficiency = False
        self.capacity = {'logical_capacity': {}, 'physical_memory_limit': {}}
        self.capacity_state = 'APPLIED'
        self.capacity_reason = None
        self.writeback = False
        self.receipts = {'pool': {'stage': 'NOT_STARTED'}, 'backend': {'stage': 'NOT_STARTED'}}
        self.activation_error = None
        self.hold_error = None
        self.activated = set()
        self.pool_reason = 'NO_QUALIFIED_MANAGED_POOL: VM_INVENTORY_EMPTY'
        self.backend_resource = {}
        self.backend_view = {'claimed': True}
        self.mode = 'reclaim'

    def __call__(self, action, payload):
        self.calls.append((action, dict(payload)))
        if action == 'status':
            return {'host_zram': {'pool_generation': self.pool, 'reason': None if self.pool else self.pool_reason},
                    'mode': self.mode,
                    'lifecycle': {'paused': self.paused}, 'maintenance_blocks_activation': self.maintenance,
                    'pending_operations': None, 'backend_resource': dict(self.backend_resource)}
        if action == 'host-cpu-state':
            return {'efficiency_enabled': self.efficiency, 'idle_cpu_threshold_percent': 5,
                    'idle_duration_seconds': 60}
        if action == 'host-cpu':
            self.efficiency = payload['efficiency_enabled']
            return {'revision': 1}
        if action == 'capacity-state':
            return {'desired': {'configured': dict(self.capacity)}, 'apply_state': self.capacity_state,
                    'reason': self.capacity_reason}
        if action == 'capacity':
            self.capacity = {'logical_capacity': payload['logical_capacity'],
                             'physical_memory_limit': payload['physical_memory_limit']}
            if self.pool:
                self.capacity_state = 'PENDING_MAINTENANCE'
            return {'_http_status': 202 if self.pool else 200}
        if action == 'tuning-state':
            return {'settings': {'host_floor_bytes': 0, 'writeback': {'enabled': self.writeback, 'batch_bytes': 1}}}
        if action == 'tuning':
            self.writeback = payload['settings']['writeback']['enabled']
            return {}
        if action == 'lifecycle-pause':
            self.paused = payload['action'] == 'pause'
            return {'paused': self.paused}
        if action == 'lifecycle-activate-maintenance':
            if self.activation_error:
                return {'_http_status': 409, 'error': self.activation_error}
            if self.writeback:
                return {'_http_status': 409, 'error': 'MAINTENANCE_ACTIVATION_WRITEBACK_MUST_REMAIN_DISABLED'}
            if payload['request_id'] in self.activated:
                # One activation per preparation: a repeated one answers its receipt and changes nothing.
                return {'receipt': {'stage': 'UNPAUSED'}}
            prepared = self.receipts['pool']
            # Like the service: a completed pool preparation of this generation must be named exactly;
            # a backend one is checked by its own identity.
            if prepared.get('stage') == 'APPLIED' and prepared.get('pool_generation') == payload['expected_pool_generation'] \
                    and prepared.get('expected_control_operation_uuid') != payload['expected_control_operation_uuid']:
                # The service activates only the exact preparation it recorded.
                return {'_http_status': 409, 'error': 'MAINTENANCE_ACTIVATION_PREPARATION_MISMATCH'}
            self.activated.add(payload['request_id'])
            self.paused = False
            return {'receipt': {'stage': 'UNPAUSED'}}
        if action in ('zram-pool-maintenance-finalize', 'backend-maintenance-finalize'):
            kind = 'pool' if action.startswith('zram') else 'backend'
            self.receipts[kind] = dict(self.receipts[kind], stage='APPLIED')
            self.maintenance = False
            return self.receipts[kind]
        if action == 'migration-hold' and self.hold_error:
            return {'_http_status': 409, 'error': self.hold_error}
        if action == 'backend-view':
            return dict(self.backend_view)
        if action == 'vm-policy':
            self.vm_policy[payload['_resource']] = {'mode': payload['mode'], 'instance_generation': payload['expected_instance_generation']}
        if action == 'vm-policy-state':
            return self.vm_policy[payload['_resource']]
        if action in ('vm-policy', 'migration-hold', 'accounting'):
            return {'claimed': True}
        raise AssertionError('unexpected service call %s' % action)

    def actions(self):
        return [action for action, _ in self.calls if not action.endswith('-state') and action != 'status']


@pytest.fixture
def host(tmp_path, monkeypatch):
    service = FakeService()
    plugin = MemoryOptimizationPlugin(service_call=service)
    state_dir = tmp_path / 'service-state'
    state_dir.mkdir()
    plugin.configure({'hostUuid': HOST, 'operationDir': str(tmp_path / 'operations'),
                      'zramConfig': str(tmp_path / 'config.json')})
    (tmp_path / 'config.json').write_text(json.dumps({'managed': True, 'mode': 'reclaim',
                                                      'resource_authorized': True, 'device': '/dev/zram0',
                                                      'state_dir': str(state_dir)}))
    (tmp_path / 'swaps').write_text('Filename Type Size Used Priority\n')
    monkeypatch.setattr(plugin, 'PROC_SWAPS_PATH', str(tmp_path / 'swaps'))
    world = {'unit': 'active', 'drained': None, 'executors': {}, 'started': [], 'never_used': False}
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {'supported': True, 'ksm': True, 'zram': True})
    monkeypatch.setattr(plugin, '_managed_service_installed', lambda: True)
    monkeypatch.setattr(plugin, '_managed_service_never_used', lambda: world['never_used'])
    monkeypatch.setattr(plugin, '_service_available', lambda: world['unit'] == 'active')
    monkeypatch.setattr(plugin, '_service_unit_state', lambda: world['unit'])
    monkeypatch.setattr(plugin, '_drain_check', lambda: world['drained'])
    monkeypatch.setattr(plugin, '_executor_state',
                        lambda unit: world['executors'].get(unit, ('absent', None)))
    monkeypatch.setattr(plugin, '_observe', lambda: {})
    monkeypatch.setattr(plugin, '_converge_ksm', lambda ksm, control: world.setdefault('ksm', []).append((ksm, control)))
    monkeypatch.setattr(plugin, '_receipt', lambda kind: dict(service.receipts[kind]))
    monkeypatch.setattr(plugin, '_current_boot_id', lambda: 'boot')
    monkeypatch.setattr(plugin, '_zram_device_reset', lambda: world.get('zram_reset', True), raising=False)
    (tmp_path / 'swappiness').write_text('60\n')
    monkeypatch.setattr(plugin, 'SWAPPINESS_PATH', str(tmp_path / 'swappiness'))

    def run_executor(unit, argument, request=None):
        world['started'].append((unit, argument, request))
        world['executors'][unit] = ('running', None)
    monkeypatch.setattr(plugin, '_run_executor', run_executor)

    def command(argv, timeout):
        if argv[:2] == ['systemctl', 'stop']:
            world['unit'] = 'inactive'
        if argv[:2] == ['systemctl', 'start']:
            world['unit'] = 'active'
        if argv[:2] == ['systemctl', 'reset-failed']:
            world['executors'].pop(argv[2], None)
        return ''
    monkeypatch.setattr(plugin, '_bounded_command_output', staticmethod(command))
    return plugin, service, world


def desired(control='active', zram=True, logical=None, writeback=False, ksm=None):
    return {'control': control, 'ksm': {'enabled': ksm},
            'zram': {'enabled': zram, 'logicalCapacityBytes': logical, 'ramLimitBytes': None},
            'writeback': {'enabled': writeback}}


def apply(plugin, generation, want):
    return plugin.apply({'hostUuid': HOST, 'generation': generation, 'desired': want})


def test_invalid_requests_are_rejected_without_side_effects(host):
    plugin, service, world = host
    assert apply(plugin, 1, {'control': 'sideways'})['reasonCode'] == 'INVALID_DESIRED_CONFIGURATION'
    assert plugin.apply({'hostUuid': 'other', 'generation': 1, 'desired': desired()})['reasonCode'] == 'HOST_IDENTITY_UNKNOWN'
    assert apply(plugin, True, desired())['reasonCode'] == 'INVALID_GENERATION'
    assert apply(plugin, 1, desired(logical=4097))['reasonCode'] == 'INVALID_DESIRED_CONFIGURATION'
    assert apply(plugin, 1, desired(ksm=1))['reasonCode'] == 'INVALID_DESIRED_CONFIGURATION'
    assert apply(plugin, 1, desired(zram=0))['reasonCode'] == 'INVALID_DESIRED_CONFIGURATION'
    assert service.actions() == [] and plugin._applied_generation() is None


@pytest.mark.parametrize('memtotal_kb', [7000000, 8 << 20, 64 << 20])
def test_ksm_sleep_is_the_nearest_the_vendor_script_can_reach(memtotal_kb):
    native = ksm_native.native_sleep_msec(20, memtotal_kb)
    assert max(10, native * ksm_native.SLEEP_BASE_KB // memtotal_kb) in (20, 21)


@pytest.mark.parametrize('zero', [None, False])
def test_unmanaged_ksm_takes_out_only_the_block_the_agent_added(host, tmp_path, monkeypatch, zero):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    conf.write_text(ksm_native.render_config('KSM_MONITOR_INTERVAL=60\n', 1, 2000, 20))
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    monkeypatch.setattr(plugin, 'NATIVE_KSM_FILES', [str(conf)])
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: 'active')
    monkeypatch.setattr(plugin, '_read_ksm_zero_pages', lambda: '1')
    written, commands = [], []
    monkeypatch.setattr(plugin, '_write_ksm_sysfs', lambda name, value: written.append((name, value)))
    monkeypatch.setattr(module.subprocess, 'check_call', lambda argv: commands.append(argv))
    # Zero pages may still be managed; the ksmtuned settings belong to KSM itself.
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': zero}, 'active')
    assert conf.read_text() == 'KSM_MONITOR_INTERVAL=60\n'
    assert written == ([] if zero is None else [('use_zero_pages', '0')])
    # A running ksmtuned reads its settings only when it starts; it keeps running.
    assert commands == [['systemctl', 'restart', plugin.KSM_TUNED_UNIT]]
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': zero}, 'active')
    assert len(commands) == 1


@pytest.mark.parametrize('tuned', ['activating', 'deactivating', None])
def test_unmanaged_ksm_keeps_the_block_until_ksmtuned_settles(host, tmp_path, monkeypatch, tuned):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    managed = ksm_native.render_config('KSM_MONITOR_INTERVAL=60\n', 1, 2000, 20)
    conf.write_text(managed)
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    states = {'tuned': tuned}
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: states['tuned'])
    commands = []
    monkeypatch.setattr(module.subprocess, 'check_call', lambda argv: commands.append(argv))
    # Without a settled state the restart could be missed, and the block would be gone for the next try.
    with pytest.raises(Converging):
        MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    assert conf.read_text() == managed and commands == []
    states['tuned'] = 'active'
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    assert conf.read_text() == 'KSM_MONITOR_INTERVAL=60\n'
    assert commands == [['systemctl', 'restart', plugin.KSM_TUNED_UNIT]]


def test_unmanaged_ksm_restarts_ksmtuned_again_after_a_failed_restart(host, tmp_path, monkeypatch):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    conf.write_text(ksm_native.render_config('KSM_MONITOR_INTERVAL=60\n', 1, 2000, 20))
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: 'active')
    commands = []

    def restart(argv):
        commands.append(argv)
        if len(commands) == 1:
            raise module.subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(module.subprocess, 'check_call', restart)
    with pytest.raises(module.subprocess.CalledProcessError):
        MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    # The block is already gone; the next pass still restarts the ksmtuned that kept the old settings.
    assert conf.read_text() == 'KSM_MONITOR_INTERVAL=60\n'
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    assert commands == [['systemctl', 'restart', plugin.KSM_TUNED_UNIT]] * 2


def test_unmanaged_ksm_keeps_restarting_a_ksmtuned_left_failed_until_it_runs(host, tmp_path, monkeypatch):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    conf.write_text(ksm_native.render_config('KSM_MONITOR_INTERVAL=60\n', 1, 2000, 20))
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    record = tmp_path / 'lock' / plugin.KSM_TUNED_RESTART
    states = {'tuned': 'active', 'starts': False}
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: states['tuned'])
    commands = []

    def restart(argv):
        commands.append(argv)
        # A restart whose start fails leaves ksmtuned failed.
        states['tuned'] = 'active' if states['starts'] else 'failed'
        if not states['starts']:
            raise module.subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(module.subprocess, 'check_call', restart)
    for _ in range(2):
        with pytest.raises(module.subprocess.CalledProcessError):
            MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
        assert record.exists(), 'the restart is still owed while ksmtuned is %s' % states['tuned']
    states['starts'] = True
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    assert states['tuned'] == 'active' and not record.exists()
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    assert commands == [['systemctl', 'restart', plugin.KSM_TUNED_UNIT]] * 3


def test_an_enabled_ksm_still_restarts_ksmtuned_after_a_pass_that_stopped_past_the_new_settings(
        host, tmp_path, monkeypatch):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    conf.write_text('KSM_MONITOR_INTERVAL=60\n')
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    monkeypatch.setattr(plugin, 'NATIVE_KSM_FILES', [str(conf)])
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: 'active')
    monkeypatch.setattr(plugin, '_read_ksm_zero_pages', lambda: 'unsupported')
    monkeypatch.setattr(plugin, '_read_ksm_sysfs', lambda name: '1')
    monkeypatch.setattr(plugin, '_write_ksm_sysfs', lambda name, value: None)
    record = tmp_path / 'lock' / plugin.KSM_TUNED_RESTART
    commands = []

    def systemctl(argv):
        commands.append(argv)
        if len(commands) == 1:
            # The pass stops after the new settings are in the file, before ksmtuned is restarted.
            raise module.subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(module.subprocess, 'check_call', systemctl)
    with pytest.raises(module.subprocess.CalledProcessError):
        MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': True, 'zeroPagesEnabled': None}, 'active')
    assert ksm_native.MANAGED_BEGIN in conf.read_text() and record.exists()
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': True, 'zeroPagesEnabled': None}, 'active')
    assert commands[-1] == ['systemctl', 'restart', plugin.KSM_TUNED_UNIT] and not record.exists()
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': True, 'zeroPagesEnabled': None}, 'active')
    assert commands.count(['systemctl', 'restart', plugin.KSM_TUNED_UNIT]) == 1


def test_a_disabled_ksm_drops_a_restart_still_owed_and_ksmtuned_stays_stopped(host, tmp_path, monkeypatch):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    conf.write_text(ksm_native.render_config('KSM_MONITOR_INTERVAL=60\n', 1, 2000, 20))
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    monkeypatch.setattr(plugin, 'NATIVE_KSM_FILES', [str(conf)])
    monkeypatch.setattr(plugin, '_read_ksm_zero_pages', lambda: 'unsupported')
    monkeypatch.setattr(plugin, '_read_ksm_sysfs', lambda name: '0')
    monkeypatch.setattr(plugin, '_write_ksm_sysfs', lambda name, value: None)
    record = tmp_path / 'lock' / plugin.KSM_TUNED_RESTART
    states = {'tuned': 'active'}
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: states['tuned'])
    commands = []

    def systemctl(argv):
        commands.append(argv)
        if argv[1] == 'restart':
            states['tuned'] = 'failed'
            raise module.subprocess.CalledProcessError(1, argv)
        if argv[1] == 'stop' and argv[2] == plugin.KSM_TUNED_UNIT:
            states['tuned'] = 'inactive'
    monkeypatch.setattr(module.subprocess, 'check_call', systemctl)
    with pytest.raises(module.subprocess.CalledProcessError):
        MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    assert record.exists()
    # Turning KSM off stops ksmtuned on purpose; the restart owed from the release no longer applies.
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': False, 'zeroPagesEnabled': None}, 'active')
    assert not record.exists(), 'an explicit stop cancels the restart still owed'
    del commands[:]
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': None, 'zeroPagesEnabled': None}, 'active')
    assert commands == [] and states['tuned'] == 'inactive', 'unmanaged KSM keeps the stopped ksmtuned stopped'


@pytest.mark.parametrize('writeback, running', [(None, False), (False, False), (False, True)])
def test_unmanaged_zram_leaves_reclaim_as_it_is(host, writeback, running):
    plugin, service, world = host
    service.efficiency, service.writeback = True, running
    # none on the MN: like an unmanaged KSM, the running state stays as it is; writeback off is its own switch.
    result = apply(plugin, 9, desired(zram=None, writeback=writeback))
    assert result['status'] == 'Succeeded', result
    assert service.efficiency is True and service.writeback is False
    if not running:
        assert 'host-cpu' not in service.actions()


def test_a_busy_host_answers_in_progress_within_the_callers_budget(host):
    plugin, service, world = host
    budget = {'communication': {'communicationSeconds': 1}}
    with plugin._host_lock():
        started = time.time()
        result = plugin.apply(dict(budget, hostUuid=HOST, generation=3, desired=desired()))
        hold = json.loads(plugin.migration_hold({module.http.REQUEST_BODY: json.dumps(dict(
            budget, hostUuid=HOST, operationUuid='m' * 32, resourceUuid='v' * 32, holdAction='acquire',
            poolGeneration=POOL))}))
    assert time.time() - started < 5
    assert result['status'] == 'Converging' and result['reasonCode'] == 'HOST_OPERATION_IN_PROGRESS'
    # The MN retries a hold that is in progress instead of recording it unknown.
    assert hold['status'] == 'Converging' and hold['reasonCode'] == 'HOST_OPERATION_IN_PROGRESS', hold


@pytest.mark.parametrize('error, status, retry', [('MIGRATION_HOLD_WAITING_FOR_IN_FLIGHT', 'Converging', 1),
                                                  ('POOL_GENERATION_MISMATCH', 'Failed', None)])
def test_a_hold_waiting_for_a_running_reclaim_is_retried_soon(host, error, status, retry):
    plugin, service, world = host
    service.hold_error = error
    hold = json.loads(plugin.migration_hold({module.http.REQUEST_BODY: json.dumps(dict(
        hostUuid=HOST, operationUuid='m' * 32, resourceUuid='v' * 32, holdAction='acquire', poolGeneration=POOL))}))
    assert (hold['status'], hold['reasonCode'], hold.get('retryAfterSeconds')) == (status, error, retry), hold


def test_an_older_generation_is_rejected_while_a_newer_one_converges(host):
    plugin, service, world = host
    world['unit'] = 'starting'
    assert apply(plugin, 11, desired())['reasonCode'] == 'SERVICE_STARTING'
    world['unit'] = 'active'
    stale = apply(plugin, 10, desired(zram=False))
    assert stale['reasonCode'] == 'STALE_GENERATION'
    # The Host names the generation it took, so a sender whose record restarted (a re-added Host) numbers above it.
    assert stale['acceptedGeneration'] == 11 and stale['appliedGeneration'] is None
    assert apply(plugin, 11, desired())['status'] == 'Succeeded'


def test_an_older_generation_is_rejected_without_changes(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_managed_service_installed', lambda: False)
    assert apply(plugin, 4, desired(zram=None, ksm=True))['status'] == 'Succeeded'
    stale = apply(plugin, 3, desired(zram=None, ksm=False))
    assert stale['status'] == 'Failed' and stale['reasonCode'] == 'STALE_GENERATION'
    assert stale['appliedGeneration'] == 4 and stale['acceptedGeneration'] == 4
    # A Host that recorded no accepted generation (an earlier Agent) still names the one it applied.
    os.remove(os.path.join(plugin.operation_dir, 'accepted-generation'))
    assert apply(plugin, 3, desired(zram=None, ksm=False))['acceptedGeneration'] == 4
    assert world['ksm'] == [({'enabled': True, 'zeroPagesEnabled': None}, 'active')]
    assert apply(plugin, 4, desired(zram=None, ksm=True))['status'] == 'Succeeded'


def test_ksm_only_host_needs_no_zram_service(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_managed_service_installed', lambda: False)
    result = apply(plugin, 3, desired(zram=None, ksm=True))
    assert result['status'] == 'Succeeded' and result['appliedGeneration'] == 3
    assert world['ksm'] == [({'enabled': True, 'zeroPagesEnabled': None}, 'active')]
    assert service.calls == []


def test_enabling_zram_writes_capacity_tuning_then_opens_reclaim(host):
    plugin, service, world = host
    service.pool = None
    result = apply(plugin, 5, desired(logical=8 << 30, writeback=True))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'WAITING_FOR_POOL'
    assert service.actions() == ['capacity', 'tuning', 'host-cpu']
    assert service.efficiency is True and service.writeback is True
    assert service.capacity['logical_capacity'] == {'bytes': 8 << 30}


@pytest.mark.parametrize('current, expected', [('0\n', '60'), ('30\n', '30\n')])
def test_zram_needs_a_swappiness_above_zero(host, tmp_path, monkeypatch, current, expected):
    plugin, service, world = host
    swappiness, conf = tmp_path / 'swappiness', tmp_path / '99-zstack-zram.conf'
    swappiness.write_text(current)
    monkeypatch.setattr(plugin, 'SWAPPINESS_PATH', str(swappiness))
    monkeypatch.setattr(plugin, 'SWAPPINESS_CONF', str(conf))
    assert apply(plugin, 3, desired())['status'] == 'Succeeded'
    assert swappiness.read_text() == expected
    # A value above zero is the administrator's; only a zero is raised and kept across reboots.
    assert conf.exists() is (current == '0\n')


def test_resending_the_applied_configuration_changes_nothing(host):
    plugin, service, world = host
    service.efficiency, service.writeback = True, True
    service.capacity = {'logical_capacity': {'bytes': 8 << 30}, 'physical_memory_limit': {}}
    result = apply(plugin, 6, desired(logical=8 << 30, writeback=True))
    assert result['status'] == 'Succeeded' and service.actions() == []


def test_an_unset_capacity_matches_the_service_default_without_rewriting_it(host):
    plugin, service, world = host
    service.efficiency = True
    service.capacity = {'logical_capacity': {'percent_of_host': 50.0},
                        'physical_memory_limit': {'percent_of_logical': 100.0}}
    result = apply(plugin, 6, desired())
    assert result['status'] == 'Succeeded' and service.actions() == []
    assert world['started'] == []


def test_a_pool_on_the_earlier_default_ram_limit_keeps_it(host):
    plugin, service, world = host
    service.efficiency = True
    # The service stores its default as percentages; the earlier one limited the RAM to half the logical capacity.
    service.capacity = {'logical_capacity': {'percent_of_host': 50.0},
                        'physical_memory_limit': {'percent_of_logical': 50.0}}
    result = apply(plugin, 6, desired())
    # An unset capacity still matches it: the pool is not drained and rebuilt unasked.
    assert result['status'] == 'Succeeded' and service.actions() == []
    assert world['started'] == []


def test_a_drained_host_with_its_service_stopped_rebuilds_instead_of_rejecting(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})
    result = apply(plugin, 7, desired())
    assert result['status'] == 'Converging', result
    assert world['started'][0][1] == '--prepare-zram-pool'


def test_an_unknown_capability_without_reclaim_interfaces_leaves_zram_unmanaged(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'interfaces': {'cgroupv2': True, 'memory_reclaim': False}})
    assert apply(plugin, 7, desired())['status'] == 'Succeeded'
    assert world['started'] == []


def test_a_running_service_with_unknown_reclaim_capability_keeps_the_request_pending(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'service': True, 'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})
    result = apply(plugin, 8, desired(writeback=True))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', result
    assert result['acceptedGeneration'] == 8 and result['appliedGeneration'] is None, result
    assert service.actions() == []


def test_an_unknown_capability_pauses_before_applying_writeback_and_keeps_generation_pending(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'service': True, 'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})
    result = apply(plugin, 8, desired(control='paused', writeback=True))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', result
    assert result['acceptedGeneration'] == 8 and result['appliedGeneration'] is None, result
    assert service.paused is True
    assert 'tuning' not in service.actions()


def test_a_paused_unknown_zram_does_not_authorize_or_restart_the_observe_service(host, tmp_path, monkeypatch):
    plugin, service, world = host
    config_path = tmp_path / 'config.json'
    original_config = {'managed': True, 'mode': 'observe', 'resource_authorized': False,
                       'device': '/dev/zram0'}
    config_path.write_text(json.dumps(original_config))
    commands = []
    run_command = plugin._bounded_command_output

    def record_command(argv, timeout):
        commands.append(list(argv))
        return run_command(argv, timeout)

    monkeypatch.setattr(plugin, '_bounded_command_output', record_command)
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'service': True, 'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})

    result = apply(plugin, 8, desired(control='paused'))

    assert result['status'] == 'Converging' and result['reasonCode'] == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', result
    assert result['acceptedGeneration'] == 8 and result['appliedGeneration'] is None, result
    assert json.loads(config_path.read_text()) == original_config
    assert not any(command[:2] == ['systemctl', 'restart'] for command in commands)
    assert service.paused is True
    assert 'lifecycle-pause' in service.actions()
    assert 'capacity' not in service.actions() and 'tuning' not in service.actions()
    assert world['started'] == []


@pytest.mark.parametrize('initial_unit', ['inactive', 'failed'])
@pytest.mark.parametrize('after_start_unknown', [False, True])
def test_unknown_capability_starts_stopped_service_before_deciding_reclaim_authorization(
        host, tmp_path, monkeypatch, initial_unit, after_start_unknown):
    plugin, service, world = host
    world['unit'] = initial_unit
    config_path = tmp_path / 'config.json'
    initial_config = {'managed': True, 'mode': 'observe', 'resource_authorized': False,
                      'device': '/dev/zram0'}
    config_path.write_text(json.dumps(initial_config))
    unknown = {'supported': True, 'ksm': True, 'zram': False,
               'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
               'interfaces': {'cgroupv2': True, 'memory_reclaim': True}}
    explicit = {'supported': True, 'ksm': True, 'zram': True, 'service': True,
                'interfaces': {'cgroupv2': True, 'memory_reclaim': True}}
    probes = iter([unknown, unknown if after_start_unknown else explicit])
    events = []
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: (events.append('probe'), next(probes))[1])
    run_command = plugin._bounded_command_output

    def record_command(argv, timeout):
        if argv[:2] in (['systemctl', 'start'], ['systemctl', 'restart']):
            events.append(argv[1])
        return run_command(argv, timeout)

    monkeypatch.setattr(plugin, '_bounded_command_output', record_command)
    result = apply(plugin, 9, desired())

    assert events[0] == 'probe'
    assert 'start' in events
    assert events.index('start') < events.index('probe', 1)
    if after_start_unknown:
        assert result['status'] == 'Converging' and result['reasonCode'] == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', result
        assert json.loads(config_path.read_text()) == initial_config
        assert 'restart' not in events
    else:
        assert 'restart' in events and events.index('probe', 1) < events.index('restart')
        assert json.loads(config_path.read_text())['resource_authorized'] is True


def test_a_pause_stops_reclaim_and_leaves_a_pending_capacity_to_resume(host):
    plugin, service, world = host
    service.efficiency = True
    service.capacity_state = 'PENDING_MAINTENANCE'

    paused = apply(plugin, 8, desired(control='paused'))

    assert paused.get('reasonCode') != 'CAPACITY_MAINTENANCE', paused
    assert service.paused is True and service.efficiency is False
    assert world['started'] == []

    resumed = apply(plugin, 9, desired())

    # Resume drains to rebuild the pool with the new capacity.
    assert resumed['reasonCode'] == 'DRAINING', resumed
    assert len(world['started']) == 1


def test_an_unknown_capability_pauses_before_pending_maintenance_with_unchanged_capacity(host, monkeypatch):
    plugin, service, world = host
    service.capacity_state = 'PENDING_MAINTENANCE'
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'service': True, 'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})

    result = apply(plugin, 8, desired(control='paused'))

    assert result['status'] == 'Converging' and result['reasonCode'] == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', result
    assert result['acceptedGeneration'] == 8 and result['appliedGeneration'] is None, result
    assert service.paused is True
    assert 'capacity' not in service.actions()
    assert 'tuning' not in service.actions()
    assert world['started'] == []


def test_an_unknown_capability_does_not_apply_capacity_during_pause(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'service': True, 'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})

    result = apply(plugin, 8, desired(control='paused', logical=4096))

    assert result['status'] == 'Converging' and result['reasonCode'] == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', result
    assert result['acceptedGeneration'] == 8 and result['appliedGeneration'] is None, result
    assert service.paused is True
    assert 'capacity' not in service.actions()


def test_an_unknown_capability_does_not_block_an_explicit_drain(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN',
        'service': True, 'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})
    drained = []
    monkeypatch.setattr(plugin, '_drain', lambda generation: drained.append(generation))
    result = apply(plugin, 9, desired(control='drained', writeback=True))
    assert result['status'] == 'Succeeded', result
    assert drained == [9]


@pytest.mark.parametrize('capabilities, ksm', [
    ({'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'UNSUPPORTED_RECLAIM_KERNEL'}, True),
    ({'supported': False, 'ksm': False, 'zram': False, 'zramReasonCode': 'UNSUPPORTED_OS_RELEASE'}, None)])
def test_what_the_host_cannot_run_is_left_unmanaged_without_failing(host, monkeypatch, capabilities, ksm):
    plugin, service, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: capabilities)
    # A new cloud enables both by default; a Host without them must not fail and raise alarms.
    result = apply(plugin, 8, desired(ksm=True, writeback=True))
    assert result['status'] == 'Succeeded', result
    assert service.actions() == []
    assert world['ksm'] == [({'enabled': ksm, 'zeroPagesEnabled': None}, 'active')]


def test_a_new_capacity_for_a_live_pool_drains_it_for_rebuild(host):
    plugin, service, world = host
    service.efficiency = True
    result = apply(plugin, 7, desired(logical=8 << 30))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'DRAINING'
    # Reclaim stops before the capacity write, and the drain pauses and stops the service.
    actions = service.actions()
    assert actions[:2] == ['host-cpu', 'capacity'] and 'lifecycle-pause' in actions
    assert world['unit'] == 'inactive' and world['started'][0][:2] == ('zstack-memory-drain-7', '--drain')
    assert result['appliedGeneration'] is None


def test_a_pool_reconciling_unknown_operations_is_not_drained(host):
    plugin, service, world = host
    service.efficiency = True
    service.capacity = {'logical_capacity': {'percent_of_host': 50.0},
                        'physical_memory_limit': {'percent_of_logical': 100.0}}
    service.capacity_state, service.capacity_reason = 'RECONCILING', 'UNKNOWN_OPERATION_REQUIRES_RECONCILIATION'
    result = apply(plugin, 7, desired())
    # The running service reconciles them itself; a drain is refused until then.
    assert result['status'] == 'Converging', result
    assert result['reasonCode'] == 'UNKNOWN_OPERATION_REQUIRES_RECONCILIATION'
    assert world['unit'] == 'active' and world['started'] == [] and service.actions() == []
    service.capacity_state, service.capacity_reason = 'APPLIED', None
    assert apply(plugin, 7, desired())['status'] == 'Succeeded'


def test_first_enable_authorizes_the_packaged_config_then_waits_for_the_pool(host, tmp_path):
    plugin, service, world = host
    service.mode = 'observe'
    (tmp_path / 'config.json').write_text(json.dumps({'managed': True, 'mode': 'observe',
                                                      'resource_authorized': False}))
    service.pool = None
    run_command = plugin._bounded_command_output

    def restart(argv, timeout):
        result = run_command(argv, timeout)
        if argv[:2] == ['systemctl', 'restart']:
            service.mode = 'reclaim'
        return result

    plugin._bounded_command_output = restart
    first = apply(plugin, 1, desired())
    assert first['status'] == 'Converging' and first['reasonCode'] == 'SERVICE_STARTING'
    config = json.loads((tmp_path / 'config.json').read_text())
    assert config['mode'] == 'reclaim' and config['resource_authorized'] is True
    second = apply(plugin, 1, desired())
    assert second['status'] == 'Converging' and second['reasonCode'] == 'WAITING_FOR_POOL'
    assert second['retryAfterSeconds'] == MemoryOptimizationPlugin.WAIT_RETRY_SECONDS
    assert service.efficiency is True
    service.pool = POOL
    assert apply(plugin, 1, desired())['status'] == 'Succeeded'


def test_first_enable_retries_reclaim_restart_after_config_write(host, tmp_path, monkeypatch):
    plugin, service, world = host
    service.mode = 'observe'
    config_path = tmp_path / 'config.json'
    config_path.write_text(json.dumps({'managed': True, 'mode': 'observe',
                                       'resource_authorized': False, 'device': '/dev/zram0'}))
    restarts = []
    errors = []
    monkeypatch.setattr(module.logger, 'error', errors.append)

    def restart(argv, timeout):
        if argv[:2] == ['systemctl', 'restart']:
            restarts.append(argv)
            if len(restarts) == 1:
                raise module.subprocess.CalledProcessError(1, argv)
            service.mode = 'reclaim'
        return ''

    monkeypatch.setattr(plugin, '_bounded_command_output', restart)
    first = apply(plugin, 1, desired())
    assert first['status'] == 'Converging' and first['reasonCode'] == 'SERVICE_STARTING', first
    assert json.loads(config_path.read_text())['resource_authorized'] is True
    second = apply(plugin, 1, desired())
    assert len(restarts) == 2
    assert service.mode == 'reclaim'
    assert second['status'] == 'Succeeded', second
    assert len(errors) == 1
    assert 'Host[%s]' % HOST in errors[0]
    assert 'zram-memory.service' in errors[0] and 'exit status 1' in errors[0]


def test_reclaim_restart_waits_for_status_after_service_recovers(host, tmp_path, monkeypatch):
    plugin, service, world = host
    service.mode = 'observe'
    (tmp_path / 'config.json').write_text(json.dumps({'managed': True, 'mode': 'reclaim',
                                                      'resource_authorized': True}))
    status_unavailable = {'remaining': 2}
    restarts = []
    original_service = plugin._service

    def service_call(action, payload=None, resource=None):
        if action == 'status':
            if status_unavailable['remaining']:
                status_unavailable['remaining'] -= 1
                raise Rejected('SERVICE_STATUS_TEMPORARILY_UNAVAILABLE')
            return {'mode': service.mode}
        return original_service(action, payload, resource)

    def restart(argv, timeout):
        if argv[:2] == ['systemctl', 'restart']:
            restarts.append(argv)
            service.mode = 'reclaim'
        return ''

    errors = []
    monkeypatch.setattr(module.logger, 'error', errors.append)
    monkeypatch.setattr(plugin, '_service', service_call)
    monkeypatch.setattr(plugin, '_bounded_command_output', restart)
    for _ in range(2):
        with pytest.raises(Converging) as unavailable:
            plugin._authorize_reclaim()
        # An unreadable status is told apart from a starting service, and its cause is logged.
        assert unavailable.value.reason == 'SERVICE_STATUS_UNAVAILABLE'
    assert not restarts
    assert len(errors) == 2
    assert all('Host[%s]' % HOST in error and 'zram-memory.service' in error
               and 'SERVICE_STATUS_TEMPORARILY_UNAVAILABLE' in error for error in errors)
    plugin._authorize_reclaim()
    assert len(restarts) == 1 and service.mode == 'reclaim'


@pytest.mark.parametrize('status', [{}, {'mode': 'starting'}])
def test_reclaim_restart_waits_for_unknown_service_mode(host, tmp_path, monkeypatch, status):
    plugin, service, world = host
    (tmp_path / 'config.json').write_text(json.dumps({'managed': True, 'mode': 'reclaim',
                                                      'resource_authorized': True}))
    restarts = []

    def service_call(action, payload=None, resource=None):
        if action == 'status':
            return status
        return service(action, payload or {})

    monkeypatch.setattr(plugin, '_service', service_call)
    monkeypatch.setattr(plugin, '_bounded_command_output', lambda argv, timeout: restarts.append(argv))
    with pytest.raises(Converging):
        plugin._authorize_reclaim()
    assert not restarts


def test_host_lock_accepts_a_directory_created_concurrently(host, monkeypatch):
    plugin, service, world = host
    makedirs = os.makedirs

    def race(pathname, mode=0o777):
        makedirs(pathname, mode)
        raise OSError(errno.EEXIST, 'already created', pathname)

    monkeypatch.setattr(module.os, 'makedirs', race)
    with plugin._host_lock():
        pass
    assert os.path.exists(os.path.join(plugin.operation_dir, plugin.HOST_LOCK))


@pytest.mark.parametrize('trailing_blank_lines', [0, 1, 2])
def test_ksmtuned_config_round_trip_preserves_customer_trailing_blank_lines(trailing_blank_lines):
    customer = 'KSM_MONITOR_INTERVAL=60\n' + ('\n' * trailing_blank_lines)
    rendered = ksm_native.render_config(customer, 1, 2000, 20)
    assert ksm_native.render_config(rendered, 1, 2000, 20) == rendered
    assert ksm_native.remove_config(rendered) == customer


@pytest.mark.parametrize('customer', [
    'KSM_MONITOR_INTERVAL=60\r\nKSM_SLEEP_MSEC=10\r\n',  # CRLF line ends
    'KSM_MONITOR_INTERVAL=60',  # no line end after the last line
    'KSM_MONITOR_INTERVAL=60\r\nKSM_SLEEP_MSEC=10',
])
def test_ksmtuned_config_round_trip_keeps_customer_line_ends(customer):
    rendered = ksm_native.render_config(customer, 1, 2000, 20)
    assert rendered.endswith(ksm_native.MANAGED_END + '\n')
    assert ksm_native.render_config(rendered, 1, 2000, 20) == rendered
    assert ksm_native.remove_config(rendered) == customer


@pytest.mark.parametrize('customer', [
    b'KSM_MONITOR_INTERVAL=60\r\n',
    b'KSM_MONITOR_INTERVAL=60',
    b'KSM_MONITOR_INTERVAL=60\r\nKSM_SLEEP_MSEC=10',
])
def test_enabling_then_releasing_ksm_leaves_the_customer_file_bytes_as_they_were(host, tmp_path, monkeypatch, customer):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    conf.write_bytes(customer)
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    monkeypatch.setattr(plugin, 'NATIVE_KSM_FILES', [str(conf)])
    monkeypatch.setattr(plugin, '_read_ksm_zero_pages', lambda: 'unsupported')
    monkeypatch.setattr(plugin, '_read_ksm_sysfs', lambda name: '1')
    monkeypatch.setattr(plugin, '_write_ksm_sysfs', lambda name, value: None)
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: 'inactive')
    monkeypatch.setattr(module.subprocess, 'check_call', lambda command: None)
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': True, 'zeroPagesEnabled': None}, 'active')
    assert ksm_native.MANAGED_BEGIN.encode('utf-8') in conf.read_bytes()
    MemoryOptimizationPlugin._release_ksm_config(plugin)
    assert conf.read_bytes() == customer


def test_a_disabled_ksm_is_stopped_even_when_its_managed_block_is_broken(host, tmp_path, monkeypatch):
    plugin, service, world = host
    conf = tmp_path / 'ksmtuned.conf'
    block = ksm_native.render_config('', 1, 2000, 20)
    # Someone copied the managed block: the Agent can no longer render the file.
    conf.write_text('KSM_MONITOR_INTERVAL=60\n' + block + block)
    monkeypatch.setattr(plugin, 'KSM_CONF', str(conf))
    monkeypatch.setattr(plugin, 'KSM_LOCK', str(tmp_path / 'lock' / 'ksm.lock'))
    monkeypatch.setattr(plugin, 'NATIVE_KSM_FILES', [str(conf)])
    monkeypatch.setattr(plugin, '_read_ksm_zero_pages', lambda: 'unsupported')
    sysfs = {'run': '1'}
    monkeypatch.setattr(plugin, '_read_ksm_sysfs', lambda name: sysfs[name])
    monkeypatch.setattr(plugin, '_write_ksm_sysfs', lambda name, value: sysfs.__setitem__(name, value))
    monkeypatch.setattr(plugin, '_native_service_state', lambda unit, default: 'active')
    commands, errors = [], []
    monkeypatch.setattr(module.subprocess, 'check_call', commands.append)
    monkeypatch.setattr(module.logger, 'error', errors.append)
    before = conf.read_text()
    MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': True, 'zeroPagesEnabled': None}, 'paused')
    assert ['systemctl', 'stop', plugin.KSM_TUNED_UNIT] in commands
    assert ['systemctl', 'stop', plugin.KSM_UNIT] in commands
    assert sysfs['run'] == '0'
    # The broken file is left for the operator and the cause is logged.
    assert conf.read_text() == before
    assert len(errors) == 1 and 'KSM_CONFIG_MULTIPLE_MANAGED_BLOCKS' in errors[0]
    with pytest.raises(Rejected):
        MemoryOptimizationPlugin._converge_ksm(plugin, {'enabled': True, 'zeroPagesEnabled': None}, 'active')


def test_removing_a_legacy_ksmtuned_block_preserves_the_blank_line_outside_it():
    legacy = ('KSM_MONITOR_INTERVAL=60\n\n' + ksm_native.MANAGED_BEGIN + '\n'
              '# CONFIG_REVISION=1\nKSM_NPAGES_MIN=2000\n' + ksm_native.MANAGED_END + '\n')
    assert ksm_native.remove_config(legacy) == 'KSM_MONITOR_INTERVAL=60\n\n'


def test_a_pool_is_not_drained_while_a_vm_is_migrating(host, monkeypatch):
    plugin, service, world = host
    original = plugin.service_call
    holds = [{'operation_id': OPERATION, 'pool_generation': POOL}]
    def native(action, payload):
        result = original(action, payload)
        if action == 'status':
            result = dict(result, lifecycle=dict(result.get('lifecycle') or {}, migrationHolds=list(holds)))
        return result
    monkeypatch.setattr(plugin, 'service_call', native)
    result = apply(plugin, 7, desired(control='drained'))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'MIGRATION_IN_PROGRESS'
    assert world['unit'] == 'active' and world['started'] == []
    assert 'lifecycle-pause' not in service.actions()
    del holds[:]
    result = apply(plugin, 7, desired(control='drained'))
    assert result['reasonCode'] == 'DRAINING'


def test_drain_runs_once_and_completes_from_the_native_check(host):
    plugin, service, world = host
    service.efficiency = True
    first = apply(plugin, 9, desired(control='drained'))
    assert first['reasonCode'] == 'DRAINING' and len(world['started']) == 1
    assert service.paused is True and service.efficiency is False
    assert world['ksm'][-1][1] == 'drained'
    assert apply(plugin, 9, desired(control='drained'))['reasonCode'] == 'DRAINING'
    assert len(world['started']) == 1
    world['executors']['zstack-memory-drain-9'] = ('exited', 0)
    world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}
    assert apply(plugin, 9, desired(control='drained'))['status'] == 'Succeeded'
    # A drained host stays drained while paused or with ZRAM off.
    assert apply(plugin, 10, desired(control='paused'))['status'] == 'Succeeded'
    assert apply(plugin, 11, desired(zram=False))['status'] == 'Succeeded'
    assert len(world['started']) == 1


def test_a_failed_drain_reports_the_service_reason(host, monkeypatch):
    plugin, service, world = host
    world['executors']['zstack-memory-drain-9'] = ('exited', 1)
    monkeypatch.setattr(plugin, '_executor_error', lambda unit, default: 'DRAIN_RESERVE_UNQUALIFIED')
    result = apply(plugin, 9, desired(control='drained'))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'DRAIN_RESERVE_UNQUALIFIED'
    # A retry that has restarted the drain reports its current work rather than an older failure.
    assert apply(plugin, 9, desired(control='drained'))['reasonCode'] == 'DRAINING'
    assert world['started'][-1][:2] == ('zstack-memory-drain-9', '--drain')


def test_a_drain_waits_for_the_service_to_stop_before_it_starts(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_bounded_command_output', staticmethod(lambda argv, timeout: ''))
    world['unit'] = 'active'
    result = apply(plugin, 9, desired(control='drained'))
    assert result['reasonCode'] == 'SERVICE_STOPPING' and world['started'] == []


def test_a_drain_with_no_pool_holds_the_running_service_paused(host, monkeypatch):
    plugin, service, world = host
    # A reboot emptied the RAM-only pool, and with no VM running the service opens none.
    service.pool, service.efficiency = None, True
    record = {'kept': True}
    monkeypatch.setattr(plugin, '_no_recorded_pool', lambda: not record['kept'])
    # A pool still recorded may be one the service has not opened yet: it is not taken as none.
    assert apply(plugin, 24, desired(control='drained'))['reasonCode'] == 'DRAIN_POOL_IDENTITY_UNKNOWN'
    record['kept'] = False
    assert apply(plugin, 24, desired(control='drained'))['status'] == 'Succeeded'
    # Nothing to withdraw: held paused so that no pool forms, with the service left running.
    assert service.paused is True and service.efficiency is False
    assert world['unit'] == 'active' and world['started'] == []
    # Resume lifts the hold; the pool opens once a VM runs.
    assert apply(plugin, 25, desired())['reasonCode'] == 'WAITING_FOR_POOL'
    assert service.paused is False


def test_inactive_service_with_zram_still_used_as_swap_is_unknown_and_really_drained(host, tmp_path):
    plugin, service, world = host
    world.update({'unit': 'inactive', 'drained': {'state': MemoryOptimizationPlugin.DRAINED,
                                                   'pool_generation': POOL}, 'zram_reset': False})
    swaps = tmp_path / 'swaps'
    swaps.write_text('Filename Type Size Used Priority\n/dev/zram0 partition 1048576 1 100\n')

    observed = MemoryOptimizationPlugin._observe(plugin)
    assert observed['control'] == 'unknown', observed
    assert observed['zram'].get('poolGeneration') != 'none', observed
    assert plugin._is_drained() is False

    result = apply(plugin, 30, desired(control='drained'))
    assert result['reasonCode'] == 'DRAINING', result
    assert world['started'] == [('zstack-memory-drain-30', '--drain', None)]


def test_stopped_reset_device_with_no_pool_is_explicitly_observed_as_none(host):
    plugin, service, world = host
    world.update({'unit': 'inactive', 'drained': {'state': MemoryOptimizationPlugin.DRAINED},
                  'zram_reset': True})

    observed = MemoryOptimizationPlugin._observe(plugin)

    assert observed['control'] == 'drained', observed
    assert observed['zram']['poolGeneration'] == 'none', observed


def test_resume_after_drain_prepares_finalizes_and_activates_the_pool(host):
    plugin, service, world = host
    world['unit'], service.paused = 'inactive', True
    world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}
    first = apply(plugin, 12, desired())
    assert first['reasonCode'] == 'POOL_PREPARING'
    unit, argument, request = world['started'][0]
    assert (unit, argument) == ('zstack-memory-zram-pool-12', '--prepare-zram-pool')
    assert request['request_id'] == 'pool-12-' + POOL[:16] and request['expected_pool_generation'] == POOL
    # The executor reset the pool and recorded it; the service starts paused, behind its fence.
    world['executors'][unit] = ('exited', 0)
    service.receipts['pool'] = {'stage': 'AWAITING_SERVICE_READBACK', 'request_id': request['request_id'],
                                'expected_control_operation_uuid': request['expected_control_operation_uuid'],
                                'pool_generation': POOL, 'host_boot_id': 'boot'}
    service.pool, service.maintenance = None, True
    world['drained'] = None
    second = apply(plugin, 12, desired())
    assert world['unit'] == 'active' and service.receipts['pool']['stage'] == 'APPLIED'
    activation = [payload for action, payload in service.calls if action == 'lifecycle-activate-maintenance']
    assert activation and activation[0]['request_id'] == 'activate-' + request['request_id']
    assert activation[0]['expected_control_operation_uuid'] == request['expected_control_operation_uuid']
    assert service.paused is False and service.efficiency is True
    assert second['reasonCode'] == 'WAITING_FOR_POOL'
    service.pool = POOL
    assert apply(plugin, 12, desired())['status'] == 'Succeeded'


def test_a_rebuilt_pool_waits_paused_while_zram_is_off(host):
    plugin, service, world = host
    service.pool, service.paused = None, True
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'pool-9-' + POOL[:16], 'pool_generation': POOL,
                                'expected_control_operation_uuid': 'pool-9-' + POOL[:16]}
    # KSM only: the pool is not wanted, so it is neither activated nor resumed and the configuration succeeds.
    result = apply(plugin, 9, desired(zram=False, ksm=True))
    assert result['status'] == 'Succeeded', result
    assert 'lifecycle-activate-maintenance' not in service.actions()
    assert ('lifecycle-pause', {'action': 'resume'}) not in service.calls
    assert service.paused is True
    # ZRAM on again opens the rebuilt pool through the service's activation.
    apply(plugin, 10, desired(zram=True, ksm=True))
    activation = [payload for action, payload in service.calls if action == 'lifecycle-activate-maintenance']
    assert activation and activation[-1]['request_id'] == 'activate-pool-9-' + POOL[:16]
    assert service.paused is False


def test_activation_names_the_preparation_of_the_current_drain(host, tmp_path):
    plugin, service, world = host
    service.pool, service.paused = None, True
    # Each kind keeps its latest receipt; the other kind's may be of an earlier drain cycle.
    service.receipts['backend'] = {'stage': 'APPLIED', 'request_id': 'backend-3-x', 'pool_generation': 'b' * 64}
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'pool-9-' + POOL[:16], 'pool_generation': POOL,
                                'expected_control_operation_uuid': 'pool-9-' + POOL[:16]}
    apply(plugin, 9, desired())
    activation = [payload for action, payload in service.calls if action == 'lifecycle-activate-maintenance']
    assert activation[-1]['expected_pool_generation'] == POOL
    assert activation[-1]['request_id'] == 'activate-pool-9-' + POOL[:16]
    # A Host with a backend rebuilt its pool by preparing the backend, even after an earlier RAM-only rebuild.
    config = json.loads((tmp_path / 'config.json').read_text())
    config['backend'] = {'device': '/dev/vdb'}
    (tmp_path / 'config.json').write_text(json.dumps(config))
    service.calls[:] = []
    service.paused = True
    service.receipts['backend'] = {'stage': 'APPLIED', 'request_id': 'backend-24-x', 'pool_generation': 'b' * 64}
    apply(plugin, 10, desired())
    activation = [payload for action, payload in service.calls if action == 'lifecycle-activate-maintenance']
    assert activation[-1]['expected_pool_generation'] == 'b' * 64
    assert activation[-1]['request_id'] == 'activate-backend-24-x'
    assert service.paused is False


def test_a_writeback_host_activates_its_rebuilt_pool_before_writeback_is_on_again(host):
    plugin, service, world = host
    service.pool, service.paused, service.writeback = None, True, True
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'pool-19-' + POOL[:16], 'pool_generation': POOL,
                                'expected_control_operation_uuid': 'pool-19-' + POOL[:16]}
    # The service keeps writeback as tuned before the drain, and activates only with it off.
    first = apply(plugin, 19, desired(writeback=True))
    assert first['reasonCode'] == 'WAITING_FOR_POOL', first
    assert service.paused is False and service.writeback is False
    service.pool = POOL
    assert apply(plugin, 19, desired(writeback=True))['status'] == 'Succeeded'
    assert service.writeback is True and service.efficiency is True


def test_a_service_started_over_a_drained_pool_rebuilds_the_pool(host):
    plugin, service, world = host
    # Started by hand after the drain: paused behind the drain fence, with an earlier cycle's receipt.
    service.pool, service.paused, service.maintenance = None, True, True
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'pool-23-' + 'e' * 16, 'pool_generation': 'e' * 64,
                                'expected_control_operation_uuid': 'pool-23-' + 'e' * 16}
    service.activated.add('activate-pool-23-' + 'e' * 16)
    world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}
    result = apply(plugin, 30, desired())
    assert result['reasonCode'] == 'POOL_PREPARING', result
    assert world['unit'] == 'inactive'
    assert world['started'][-1][:2] == ('zstack-memory-zram-pool-30', '--prepare-zram-pool')
    assert world['started'][-1][2]['expected_pool_generation'] == POOL


def test_a_backend_prepared_without_a_pool_resumes_and_waits_for_the_pool(host):
    plugin, service, world = host
    service.pool, service.paused = None, True
    service.receipts['backend'] = {'stage': 'APPLIED', 'request_id': 'backend-35-x'}
    result = apply(plugin, 35, desired(writeback=True))
    assert result['reasonCode'] == 'WAITING_FOR_POOL', result
    assert service.paused is False
    assert not [action for action, payload in service.calls if action == 'lifecycle-activate-maintenance']


def test_a_preparation_of_an_earlier_boot_is_not_activated_again(host):
    plugin, service, world = host
    service.pool, service.paused = None, True
    # Activated in the boot that prepared it; a reboot emptied its device and the service
    # activates only preparations of the current boot.
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'pool-54-x', 'pool_generation': POOL,
                                'host_boot_id': 'earlier-boot'}
    result = apply(plugin, 61, desired())
    assert result['reasonCode'] == 'WAITING_FOR_POOL', result
    assert service.paused is False
    assert 'lifecycle-activate-maintenance' not in service.actions()


@pytest.mark.parametrize('reason, expected', [
    ('NO_QUALIFIED_MANAGED_POOL: VM_INVENTORY_EMPTY', 'WAITING_FOR_POOL'),
    ('NO_QUALIFIED_MANAGED_POOL: open /var/lib/zram-efficiency/stock-pool.json: no such file', 'WAITING_FOR_POOL'),
    ('NO_QUALIFIED_MANAGED_POOL: EXCLUSIVE_ZRAM_ROUTE_REQUIRED: /dev/dm-1', 'WAITING_FOR_POOL: EXCLUSIVE_ZRAM_ROUTE_REQUIRED')])
def test_waiting_for_the_pool_names_what_blocks_it(host, reason, expected):
    plugin, service, world = host
    service.pool, service.pool_reason = None, reason
    assert apply(plugin, 35, desired())['reasonCode'] == expected


@pytest.mark.parametrize('error, retry', [('MAINTENANCE_ACTIVATION_NATIVE_NOT_READY', 5),
                                          ('MAINTENANCE_ACTIVATION_VM_INVENTORY_NOT_READY', 30)])
def test_an_activation_waiting_for_the_service_to_settle_is_converging(host, error, retry):
    plugin, service, world = host
    service.pool, service.paused = None, True
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'pool-9-' + POOL[:16], 'pool_generation': POOL,
                                'expected_control_operation_uuid': 'pool-9-' + POOL[:16]}
    service.activation_error = error
    result = apply(plugin, 9, desired())
    assert (result['status'], result['reasonCode'], result['retryAfterSeconds']) == ('Converging', error, retry)
    assert service.paused is True


def test_a_rejected_activation_keeps_the_pool_drained(host):
    plugin, service, world = host
    service.paused, service.pool = True, None
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'pool-12', 'pool_generation': POOL}
    service.activation_error = 'MAINTENANCE_ACTIVATION_PREPARATION_MISMATCH'
    result = apply(plugin, 13, desired())
    assert result['status'] == 'Failed' and result['reasonCode'] == 'MAINTENANCE_ACTIVATION_PREPARATION_MISMATCH'
    assert service.paused is True


def test_ordinary_pause_and_resume_use_the_lifecycle_gate(host):
    plugin, service, world = host
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': 'older-cycle', 'pool_generation': 'b' * 64}
    assert apply(plugin, 14, desired(control='paused'))['status'] == 'Succeeded' and service.paused
    assert world['ksm'][-1][1] == 'paused'
    assert apply(plugin, 15, desired())['status'] == 'Succeeded' and not service.paused
    assert 'lifecycle-activate-maintenance' not in service.actions()


@pytest.mark.parametrize('zram', [False, True])
def test_a_pause_after_the_preparation_was_activated_resumes_through_the_lifecycle_gate(host, tmp_path, zram):
    plugin, service, world = host
    service.pool = None
    request = 'pool-9-' + POOL[:16]
    service.receipts['pool'] = {'stage': 'APPLIED', 'request_id': request, 'pool_generation': POOL,
                                'expected_control_operation_uuid': request, 'host_boot_id': 'boot'}
    # The service already opened this preparation and recorded so; the later pause is an ordinary one.
    service.activated.add('activate-' + request)
    receipt = tmp_path / 'service-state' / 'maintenance-activations' / ('activate-' + request) / 'receipt.json'
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({'request_id': 'activate-' + request, 'stage': 'UNPAUSED',
                                   'host_boot_id': 'boot', 'pool_generation': POOL}))
    assert apply(plugin, 22, desired(control='paused', zram=zram, ksm=True))['status'] == 'Succeeded'
    assert service.paused
    apply(plugin, 23, desired(zram=zram, ksm=True))
    assert ('lifecycle-pause', {'action': 'resume'}) in service.calls
    assert 'lifecycle-activate-maintenance' not in service.actions()
    assert service.paused is False


def test_a_maintenance_needing_review_is_reported_not_retried(host):
    plugin, service, world = host
    service.receipts['backend'] = {'stage': 'FAILED_REQUIRES_REVIEW', 'reason': 'BACKEND_TARGET_CHANGED'}
    result = apply(plugin, 16, desired())
    assert result['status'] == 'Failed' and result['reasonCode'] == 'BACKEND_TARGET_CHANGED'
    assert world['started'] == []


def test_zram_reports_the_first_missing_host_precondition(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    present = set(['/sys/kernel/mm/ksm/run', '/sys/kernel/mm/ksm/pages_to_scan', '/sys/kernel/mm/ksm/sleep_millisecs'])
    monkeypatch.setattr(module.os.path, 'exists', lambda path: path in present)
    monkeypatch.setattr(module.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(plugin, 'host_release_from_os_release', lambda text: 'h84r')
    monkeypatch.setattr(plugin, 'installed_reclaim_candidate', lambda release, kernel: None)
    # cgroup v1 without PSI or a loaded zram: the cgroup is what to fix first.
    capabilities = MemoryOptimizationPlugin.discover_capabilities(plugin)
    assert capabilities['zram'] is False and capabilities['zramReasonCode'] == 'UNSUPPORTED_CGROUP_MEMORY'
    present.update(['/sys/fs/cgroup/cgroup.controllers', '/sys/fs/cgroup/memory.reclaim'])
    assert MemoryOptimizationPlugin.discover_capabilities(plugin)['zramReasonCode'] == 'HOST_PSI_UNAVAILABLE'


def test_vm_bind_sets_the_instance_policy_and_revoke_changes_nothing(host):
    plugin, service, world = host
    request = {'body': json.dumps({'hostUuid': HOST, 'action': 'bind', 'resourceUuid': 'b' * 32,
                                   'expectedInstanceGeneration': 'g1', 'participation': 'deny',
                                   'operationUuid': 'c' * 32})}
    reply = json.loads(plugin.vm_efficiency(request))
    assert reply['status'] == 'Succeeded'
    assert service.calls[-2] == ('vm-policy', {'expected_instance_generation': 'g1', 'mode': 'deny',
                                              'cpu_rule': None, '_resource': 'b' * 32})
    revoke = {'body': json.dumps({'hostUuid': HOST, 'action': 'revoke', 'resourceUuid': 'b' * 32})}
    assert json.loads(plugin.vm_efficiency(revoke))['status'] == 'Succeeded'
    assert service.calls[-1] == ('vm-policy-state', {'_resource': 'b' * 32})
    assert len(service.calls) == 2





def test_vm_policy_write_is_converging_when_readback_fails(host, monkeypatch):
    plugin, service, world = host
    calls = []
    def service_call(action, payload, resource=None):
        calls.append(action)
        if action == 'vm-policy':
            return {'mode': payload['mode'], 'instance_generation': payload['expected_instance_generation']}
        if action == 'vm-policy-state':
            raise RuntimeError('readback transport unavailable')
        raise AssertionError(action)
    monkeypatch.setattr(plugin, 'service_call', service_call)
    request = {'body': json.dumps({'hostUuid': HOST, 'action': 'bind', 'resourceUuid': 'b' * 32,
                                   'expectedInstanceGeneration': 'g1', 'participation': 'deny'})}
    reply = json.loads(plugin.vm_efficiency(request))
    assert calls == ['vm-policy', 'vm-policy-state']
    assert reply['success'] and reply['status'] == 'Converging'
    assert reply['reasonCode'] == 'VM_POLICY_STATE_UNCONFIRMED'
    assert reply['state'] == {'instance_generation': 'g1', 'mode': 'deny'}


def _reboot_reclaim_host(plugin, service, world, monkeypatch, capacity, receipt_device='/dev/vdb',
                         serial='disk-a', recorded='disk-a'):
    world['unit'] = 'failed'
    monkeypatch.setattr(plugin, '_drain_check', lambda: {
        'error': 'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT: earlier boot claim'})
    monkeypatch.setattr(plugin, '_read_service_config', lambda: {'backend': {'device': '/dev/vdb'}})
    if recorded:
        # Recorded while the disk was this Host's active backend in the earlier boot.
        plugin._remember_backend_identity({'candidates': [{'device': '/dev/vdb', 'state': 'ACTIVE', 'stableIdentity': {
            'serial': recorded, 'wwn': '', 'byIdPath': '/dev/disk/by-id/virtio-' + recorded}}]})
    monkeypatch.setattr(plugin, '_current_boot_id', lambda: '6315d9da-c7cd-4b6c-9d80-c58617c8eabb')
    service.receipts['backend'] = {'stage': 'APPLIED', 'request_id': 'backend-3-x',
                                   'candidate_id': 'candidate:' + 'c' * 64,
                                   'target_identity': {'canonical_device': receipt_device, 'capacity_bytes': 1 << 30}}
    scans = world.setdefault('scans', [])
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: scans.append(host_uuid) or {
        'canPrepare': True, 'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                                            'state': 'NEEDS_OFFLINE_PREPARATION', 'capacityBytes': capacity, 'stableIdentity': {
                                                'serial': serial, 'wwn': '',
                                                'byIdPath': '/dev/disk/by-id/virtio-' + serial}}]})
    built = []
    monkeypatch.setattr(module, 'build_backend_maintenance_request',
                        lambda inventory, preparation: built.append(preparation) or {'request_id': preparation['requestId']})
    return built


def test_a_stopped_service_is_not_started_while_an_executor_holds_its_state(host):
    plugin, service, world = host
    world['unit'] = 'failed'
    # A preparation executor finishing after a reboot still holds the service state.
    world['drained'] = {'error': 'state directory already in use: resource temporarily unavailable'}
    result = apply(plugin, 7, desired())
    assert result['status'] == 'Converging' and result['reasonCode'] == 'HOST_OPERATION_IN_PROGRESS', result
    assert world['unit'] == 'failed'
    world['drained'] = None
    apply(plugin, 7, desired())
    assert world['unit'] == 'active'


def test_a_rebooted_writeback_host_prepares_the_same_disk_again(host, monkeypatch):
    plugin, service, world = host
    built = _reboot_reclaim_host(plugin, service, world, monkeypatch, 1 << 30)
    run = plugin._bounded_command_output
    # The unit, disabled at boot, has not loaded the zram module; it is loaded before the disk is checked.
    monkeypatch.setattr(plugin, '_bounded_command_output',
                        staticmethod(lambda argv, timeout: world['scans'].append(argv[0]) or run(argv, timeout)))
    result = apply(plugin, 7, desired(writeback=True))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'BACKEND_PREPARING', result
    assert built[0]['candidateId'] == 'candidate:' + 'd' * 64
    assert built[0]['backendCapacityBytes'] == 1 << 30
    assert built[0]['expectedPoolGeneration'] == 'none'
    assert built[0]['expectedHostBootId'] == '6315d9da-c7cd-4b6c-9d80-c58617c8eabb'
    assert world['started'][0][:2] == ('zstack-memory-backend-backend-7-6315d9dac7cd4b6c',
                                       '--prepare-backend-maintenance')
    # A resend while the executor runs does not scan the disks again.
    assert apply(plugin, 7, desired(writeback=True))['reasonCode'] == 'BACKEND_PREPARING'
    assert world['scans'] == [plugin.ZRAM_MODULE_LOADER, HOST]


def test_a_preparation_left_unfinished_by_a_reboot_is_prepared_again(host, monkeypatch):
    plugin, service, world = host
    built = _reboot_reclaim_host(plugin, service, world, monkeypatch, 1 << 30)
    service.receipts['backend'].update(stage='AWAITING_SERVICE_READBACK', request_id='backend-6-x',
                                       host_boot_id='ee9d1165-923d-46e3-9077-a94bbbd11dfb')
    result = apply(plugin, 7, desired(writeback=True))
    assert result['reasonCode'] == 'BACKEND_PREPARING', result
    assert built and world['started'][0][1] == '--prepare-backend-maintenance'


def test_a_service_stopped_by_a_reboot_with_a_claimed_backend_is_not_reported_stopped(host):
    plugin, service, world = host
    # The service refuses to start until the backend the earlier boot claimed is reclaimed.
    world['drained'] = {'error': 'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT: earlier boot claim'}
    assert plugin._observed_control('failed', {}) == 'unknown'
    # A service that crashed is.
    world['drained'] = None
    assert plugin._observed_control('failed', {}) == 'stopped'


def test_observing_a_stopped_service_waits_for_no_running_apply(host):
    plugin, service, world = host
    world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED}
    assert plugin._observed_control('inactive', {}) == 'drained'
    with plugin._host_lock():
        # The service's state lock may be in use by the apply; report, do not collide.
        world['drained'] = None
        assert plugin._observed_control('inactive', {}) == 'unknown'


@pytest.mark.parametrize('receipt_boot, can_prepare', [('boot', False), ('earlier-boot', True)])
def test_only_an_unfinished_preparation_of_this_boot_blocks_a_new_one(host, monkeypatch, receipt_boot, can_prepare):
    plugin, service, world = host
    world['unit'] = 'failed'
    world['drained'] = {'error': 'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT'}
    service.receipts['backend'] = {'stage': 'AWAITING_SERVICE_READBACK', 'host_boot_id': receipt_boot}
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'device': '/dev/vdb', 'state': 'NEEDS_OFFLINE_PREPARATION'}]})
    inventory = plugin._writeback_inventory(HOST)
    assert inventory['canPrepare'] is can_prepare, inventory['preparationReasons']


@pytest.mark.parametrize('drained, record, generation', [({'error': 'state directory already in use'}, 'kept', None),
                                                         (None, 'kept', None),
                                                         ({'error': 'state directory already in use'}, 'unreadable', None),
                                                         ({'error': 'state directory already in use'}, 'relative', None),
                                                         ({'error': 'state directory already in use'}, 'absent', 'none')])
def test_a_stopped_service_has_no_pool_only_when_none_is_recorded(host, tmp_path, monkeypatch,
                                                                  drained, record, generation):
    plugin, service, world = host
    world['unit'], world['drained'] = 'inactive', drained
    state = tmp_path / 'state'
    state.mkdir()
    if record == 'kept':
        (state / 'stock-pool.json').write_text(json.dumps({'generation': POOL}))
    if record == 'unreadable':
        def lstat(path, real=os.lstat):
            if str(path).startswith(str(state)):
                raise OSError(errno.EACCES, 'Permission denied', path)
            return real(path)
        monkeypatch.setattr(module.os, 'lstat', lstat)
    state_dir = 'memory-state' if record == 'relative' else str(state)
    (tmp_path / 'config.json').write_text(json.dumps({'managed': True, 'mode': 'reclaim', 'resource_authorized': True,
                                                      'device': '/dev/zram0', 'state_dir': state_dir}))
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'device': '/dev/vdb', 'state': 'NEEDS_OFFLINE_PREPARATION'}]})
    inventory = plugin._writeback_inventory(HOST)
    assert inventory['poolGeneration'] == generation, inventory
    assert inventory['canPrepare'] is (generation == 'none'), inventory['preparationReasons']


def test_only_a_possible_candidate_is_probed_for_signatures():
    from kvmagent.plugins import memory_writeback_backends as backends
    volumes = [{'name': '/dev/mapper/vg-lv%d' % i, 'kname': 'dm-%d' % i, 'type': 'lvm', 'size': 1 << 30,
                'maj:min': '253:%d' % i} for i in range(300)]
    lsblk = {'blockdevices': [{'name': '/dev/vdb', 'kname': 'vdb', 'type': 'disk', 'size': 1 << 30,
                               'maj:min': '252:16', 'serial': 'disk-a', 'tran': 'virtio',
                               'children': [{'name': '/dev/vdb1', 'kname': 'vdb1', 'type': 'part',
                                             'maj:min': '252:17', 'size': 1 << 29}]}] + volumes}
    probed = []

    def runner(argv, timeout=5):
        if argv[0] == 'lsblk':
            return {'returncode': 0, 'stdout': json.dumps(lsblk), 'stderr': ''}
        if argv[0] == 'blkid':
            probed.append(argv[-1])
        return {'returncode': 2, 'stdout': '', 'stderr': ''}

    class Filesystem(object):
        def read(self, path):
            if path == '/proc/sys/kernel/random/boot_id':
                return 'boot'
            raise IOError(2, path)

        def exists(self, path):
            return False

        def listdir(self, path):
            if path == '/dev/disk/by-id':
                return ['virtio-disk-a-part1']
            raise OSError(2, path)

        def realpath(self, path):
            return '/dev/vdb1' if path == '/dev/disk/by-id/virtio-disk-a-part1' else path

        def stat(self, path):
            raise OSError(2, path)

        lstat = stat
    result = backends.probe_writeback_backends(HOST, runner=runner, filesystem=Filesystem())
    partition = next(c for c in result['candidates'] if c['device'] == '/dev/vdb1')
    assert partition['byIdPath'] == '/dev/disk/by-id/virtio-disk-a-part1'
    # 300 logical volumes are ineligible anyway; a signature probe each would outlast the MN call.
    assert len([path for path in probed if path.startswith('/dev/mapper/')]) == 0


def test_a_partition_is_identified_by_its_disk_alias_with_the_partition_number():
    lsblk = {'blockdevices': [{'name': '/dev/vdb', 'kname': 'vdb', 'type': 'disk', 'size': 1 << 30,
                               'maj:min': '252:16', 'serial': 'disk-a', 'tran': 'virtio', 'children': [
        {'name': '/dev/vdb%d' % number, 'kname': 'vdb%d' % number, 'pkname': 'vdb', 'type': 'part',
         'size': 1 << 28, 'maj:min': '252:%d' % (16 + number)} for number in (1, 2)]}]}
    # udev's names; an alias of the same form for another device is not this partition's.
    links = {'/dev/disk/by-id/virtio-disk-a': '/dev/vdb', '/dev/disk/by-id/virtio-disk-a-part1': '/dev/vdb1',
             '/dev/disk/by-id/virtio-disk-a-part2': '/dev/vdc2'}

    def runner(argv, timeout=5):
        if argv[0] == 'lsblk':
            return {'returncode': 0, 'stdout': json.dumps(lsblk), 'stderr': ''}
        return {'returncode': 2, 'stdout': '', 'stderr': ''}

    class Filesystem(object):
        def read(self, path):
            if path == '/proc/sys/kernel/random/boot_id':
                return 'boot'
            raise IOError(2, path)

        def exists(self, path):
            return False

        def listdir(self, path):
            if path == '/dev/disk/by-id':
                return [os.path.basename(link) for link in links]
            raise OSError(2, path)

        def realpath(self, path):
            return links.get(path, path)

        def stat(self, path):
            raise OSError(2, path)

        lstat = stat
    inventory = backends.probe_writeback_backends(HOST, runner=runner, filesystem=Filesystem())
    candidates = dict((item['device'], item) for item in inventory['candidates'])
    assert candidates['/dev/vdb1']['byIdPath'] == '/dev/disk/by-id/virtio-disk-a-part1'
    assert 'BY_ID_IDENTITY_MISSING' not in candidates['/dev/vdb1']['reasons']
    assert 'BY_ID_IDENTITY_MISSING' in candidates['/dev/vdb2']['reasons']


@pytest.mark.parametrize('mount,signature,reasons', [
    (None, '', ['NEEDS_OFFLINE_PREPARATION']),
    (None, 'TYPE=xfs\n', ['EXISTING_FILESYSTEM_OR_PARTITION_SIGNATURE']),
    # An unmounted partition of the system disk is not a candidate, one beside a mounted data partition is.
    ('/', '', ['SYSTEM_OR_MOUNTED_DEVICE']),
    ('/data', '', ['NEEDS_OFFLINE_PREPARATION'])])
def test_a_partition_is_judged_by_its_content_and_its_disk(mount, signature, reasons):
    disk = '/sys/devices/pci0000:00/0000:00:05.0/virtio2/block/vdb'
    lsblk = {'blockdevices': [{'name': '/dev/vdb', 'kname': 'vdb', 'type': 'disk', 'size': 1 << 30,
                               'maj:min': '252:16', 'serial': 'disk-a', 'tran': 'virtio', 'children': [
        {'name': '/dev/vdb%d' % number, 'kname': 'vdb%d' % number, 'pkname': 'vdb', 'type': 'part',
         'size': 1 << 28, 'maj:min': '252:%d' % (16 + number), 'tran': 'virtio'} for number in (1, 2)]}]}
    links = {'/dev/disk/by-id/virtio-disk-a-part2': '/dev/vdb2', '/sys/dev/block/252:16': disk,
             '/sys/dev/block/252:17': disk + '/vdb1', '/sys/dev/block/252:18': disk + '/vdb2'}
    entries = {'/dev/disk/by-id': ['virtio-disk-a-part2'], disk + '/holders': [], disk + '/slaves': [],
               disk + '/vdb1/holders': [], disk + '/vdb2/holders': []}
    files = {'/proc/sys/kernel/random/boot_id': 'boot', '/proc/swaps': 'Filename Type Size Used Priority\n',
             '/proc/self/mountinfo': '36 1 252:17 / %s rw - xfs /dev/vdb1 rw\n' % mount if mount else ''}

    def runner(argv, timeout=5):
        if argv[0] == 'lsblk':
            return {'returncode': 0, 'stdout': json.dumps(lsblk), 'stderr': ''}
        if argv[0] == 'blkid':
            # A partition always answers with its partition table entry.
            return {'returncode': 0, 'stderr': '', 'stdout':
                    'DEVNAME=%s\n%sPART_ENTRY_SCHEME=gpt\nPART_ENTRY_NUMBER=2\n' % (argv[-1], signature)}
        return {'returncode': 2, 'stdout': '', 'stderr': ''}

    class Filesystem(object):
        def read(self, path):
            if path in files:
                return files[path]
            raise IOError(2, path)

        def exists(self, path):
            return False

        def listdir(self, path):
            if path in entries:
                return list(entries[path])
            raise OSError(2, path)

        def realpath(self, path):
            return links.get(path, path)

        def stat(self, path):
            return os.stat('/dev/null')

        lstat = stat
    inventory = backends.probe_writeback_backends(HOST, runner=runner, filesystem=Filesystem())
    partition = next(item for item in inventory['candidates'] if item['device'] == '/dev/vdb2')
    assert partition['reasons'] == reasons


@pytest.mark.parametrize('parent', [[], ['dm-0']])
def test_a_partition_is_a_candidate_unless_a_mapping_holds_its_disk(parent):
    lsblk = {'blockdevices': [{'name': '/dev/vdb', 'kname': 'vdb', 'type': 'disk', 'size': 1 << 30,
                               'maj:min': '252:16', 'serial': 'disk-a', 'tran': 'virtio', 'children': [
        {'name': '/dev/vdb1', 'kname': 'vdb1', 'pkname': 'vdb', 'type': 'part', 'size': 1 << 28,
         'maj:min': '252:17'}]}]}
    links = {'/dev/disk/by-id/virtio-disk-a': '/dev/vdb', '/dev/disk/by-id/virtio-disk-a-part1': '/dev/vdb1',
             '/sys/dev/block/252:16': '/sys/devices/virtio/block/vdb',
             '/sys/dev/block/252:17': '/sys/devices/virtio/block/vdb/vdb1'}
    # A device-mapper target over the whole disk is listed under the disk, not under its partition;
    # the kernel gives only the disk a slaves directory.
    entries = {'/dev/disk/by-id': ['virtio-disk-a', 'virtio-disk-a-part1'],
               '/sys/devices/virtio/block/vdb/holders': parent, '/sys/devices/virtio/block/vdb/slaves': [],
               '/sys/devices/virtio/block/vdb/vdb1/holders': []}

    def runner(argv, timeout=5):
        if argv[0] == 'lsblk':
            return {'returncode': 0, 'stdout': json.dumps(lsblk), 'stderr': ''}
        return {'returncode': 2, 'stdout': '', 'stderr': ''}

    class Filesystem(object):
        def read(self, path):
            if path == '/proc/sys/kernel/random/boot_id':
                return 'boot'
            raise IOError(2, path)

        def exists(self, path):
            return False

        def listdir(self, path):
            if path in entries:
                return list(entries[path])
            raise OSError(2, path)

        def realpath(self, path):
            return links.get(path, path)

        def stat(self, path):
            raise OSError(2, path)

        lstat = stat
    inventory = backends.probe_writeback_backends(HOST, runner=runner, filesystem=Filesystem())
    partition = next(item for item in inventory['candidates'] if item['device'] == '/dev/vdb1')
    assert ('ACTIVE_BLOCK_HOLDERS' in partition['reasons']) == bool(parent)
    assert 'SYSFS_DEPENDENCY_STATE_UNAVAILABLE' not in partition['reasons']


@pytest.mark.parametrize('rows,configured,missing', [
    ([], '/dev/vdb', True),
    ([{'name': '/dev/vda', 'kname': 'vda', 'type': 'disk', 'size': 1 << 30,
       'maj:min': '252:0', 'serial': 'disk-a', 'tran': 'virtio'}], '/dev/vdb', True),
    # A disk configured by an alias that resolves to a listed disk is that disk, not a missing one.
    ([{'name': '/dev/vdb', 'kname': 'vdb', 'type': 'disk', 'size': 1 << 30,
       'maj:min': '252:16', 'serial': 'disk-b', 'tran': 'virtio'}], '/dev/disk/by-id/virtio-disk-b', False),
])
def test_a_claimed_disk_the_service_no_longer_finds_is_reported_not_found(rows, configured, missing):
    resource_uuid = 'f' * 32
    # The service still owns the disk, but it is gone: its resource is UNKNOWN, without an observed identity.
    backend = {'backend_resource': {'resource_uuid': resource_uuid, 'state': 'UNKNOWN', 'active': False,
                                    'reason': 'BACKEND_IDENTITY_NOT_CONFIRMED'},
               'claimed': True, 'identity_qualified': False, 'ownership_generation': resource_uuid,
               'reason': 'lstat /dev/vdb: no such file or directory'}

    def runner(argv, timeout=5):
        if argv[0] == 'lsblk':
            return {'returncode': 0, 'stdout': json.dumps({'blockdevices': rows}), 'stderr': ''}
        return {'returncode': 2, 'stdout': '', 'stderr': ''}

    class Filesystem(object):
        def read(self, path):
            if path == '/proc/sys/kernel/random/boot_id':
                return 'boot'
            if path in ('/proc/self/mountinfo', '/proc/swaps'):
                return 'Filename Type Size Used Priority\n' if path.endswith('swaps') else ''
            raise IOError(errno.ENOENT, path)

        def exists(self, path):
            return False

        def listdir(self, path):
            raise OSError(errno.ENOENT, path)

        def realpath(self, path):
            return '/dev/vdb' if path == '/dev/disk/by-id/virtio-disk-b' else path

        def stat(self, path):
            raise OSError(errno.ENOENT, path)

        lstat = stat
    inventory = backends.probe_writeback_backends(HOST, backend, {'configured': {'device': configured}},
                                                  runner=runner, filesystem=Filesystem())
    listed = [item for item in inventory['candidates'] if item.get('resourceUuid') == resource_uuid]
    if not missing:
        assert listed == [] and [item['device'] for item in inventory['candidates']] == ['/dev/vdb'], inventory
        return
    assert len(listed) == 1, inventory['candidates']
    assert listed[0]['device'] == '/dev/vdb' and listed[0]['state'] == 'DISCONNECTED', listed
    assert listed[0]['reasons'] == ['PREPARED_BACKEND_NOT_FOUND'], listed
    assert not backends.writeback_ready(listed[0])


def test_a_prepared_disk_replaced_under_its_path_is_reported_once_under_its_uuid():
    resource_uuid = 'f' * 32
    backend = {'backend_resource': {'resource_uuid': resource_uuid, 'state': 'PREPARED', 'active': False,
                                    'fingerprint': '0' * 64, 'capacity_bytes': 1 << 30,
                                    'observed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())},
               'identity_qualified': True, 'ownership_generation': resource_uuid,
               'effective': {'identity': {'boot_id': 'boot', 'device': '/dev/vdb', 'rdev': 64784, 'node_inode': 501,
                                          'sys_inode': 9001, 'capacity_bytes': 1 << 30}}}
    sysfs = '/sys/devices/pci0000:00/0000:00:05.0/virtio2/block/vdb'
    lsblk = {'blockdevices': [{'name': '/dev/vdb', 'kname': 'vdb', 'type': 'disk', 'size': 1 << 30,
                               'maj:min': '252:16', 'serial': 'disk-a', 'tran': 'virtio'}]}
    links = {'/dev/disk/by-id/virtio-disk-a': '/dev/vdb', '/sys/dev/block/252:16': sysfs}
    entries = {'/dev/disk/by-id': ['virtio-disk-a'], sysfs + '/holders': [], sysfs + '/slaves': []}

    def runner(argv, timeout=5):
        if argv[0] == 'lsblk':
            return {'returncode': 0, 'stdout': json.dumps(lsblk), 'stderr': ''}
        return {'returncode': 2, 'stdout': '', 'stderr': ''}

    class Filesystem(object):
        def read(self, path):
            if path == '/proc/sys/kernel/random/boot_id':
                return 'boot'
            if path in ('/proc/self/mountinfo', '/proc/swaps'):
                return 'Filename Type Size Used Priority\n' if path.endswith('swaps') else ''
            raise IOError(errno.ENOENT, path)

        def exists(self, path):
            return False

        def listdir(self, path):
            if path in entries:
                return list(entries[path])
            raise OSError(errno.ENOENT, path)

        def realpath(self, path):
            return links.get(path, path)

        def stat(self, path):
            # Another disk now answers at the prepared path: its inode is not the recorded one.
            if path == '/dev/vdb':
                return SimpleNamespace(st_rdev=64784, st_ino=777)
            if path == sysfs:
                return SimpleNamespace(st_ino=9001)
            raise OSError(errno.ENOENT, path)

        lstat = stat
    inventory = backends.probe_writeback_backends(HOST, backend, {'configured': {'device': '/dev/vdb'}},
                                                  runner=runner, filesystem=Filesystem())
    listed = [item for item in inventory['candidates'] if item.get('resourceUuid') == resource_uuid]
    assert len(listed) == 1, inventory['candidates']
    assert listed[0]['state'] == 'IDENTITY_MISMATCH'
    assert 'PREPARED_BACKEND_IDENTITY_MISMATCH' in listed[0]['reasons']
    assert not backends.writeback_ready(listed[0])


@pytest.mark.parametrize('own,parent,row_type,exempt', [
    (['zram0'], [], 'part', True),
    (['zram0'], ['dm-0'], 'part', False),
    (['zram0', 'dm-1'], [], 'part', False),
    (['zram0'], None, 'part', False),
    (['zram0'], ['dm-0'], 'disk', True),
    ([], [], 'part', False),
])
def test_an_active_backend_is_exempt_only_for_its_own_zram_holder(own, parent, row_type, exempt):
    # An active backend is held by its ZRAM device; a holder on the partition's disk is never its own.
    entries = {'/sys/block/vdb/vdb1/holders': own, '/sys/block/vdb/holders': parent}

    class Filesystem(object):
        def listdir(self, path):
            if entries.get(path) is None:
                raise OSError(2, path)
            return list(entries[path])
    assert backends._held_only_by_zram(Filesystem(), '/sys/block/vdb/vdb1', row_type) is exempt


@pytest.mark.parametrize('parent, exempt', [([], True), (['dm-0'], False), (None, False)])
def test_a_drained_backend_partition_is_exempt_only_while_its_disk_has_no_holder(host, monkeypatch, parent, exempt):
    plugin, service, world = host
    world.update({'unit': 'inactive', 'drained': {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}})
    # The drained pool's ZRAM device still holds its backend partition; a mapping over the whole disk
    # is listed under the disk.
    entries = {'/sys/devices/virtio/block/vdb/vdb1/holders': ['zram0'], '/sys/devices/virtio/block/vdb/holders': parent}
    listdir, exists = os.listdir, os.path.exists

    def sysfs_listdir(path):
        if path not in entries:
            return listdir(path)
        if entries[path] is None:
            raise OSError(errno.EACCES, 'denied', path)
        return list(entries[path])
    monkeypatch.setattr(module.os, 'listdir', sysfs_listdir)
    monkeypatch.setattr(module.os.path, 'exists',
                        lambda path: path == '/sys/devices/virtio/block/vdb/vdb1/partition' or exists(path))
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: '/dev/vdb1')
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'device': '/dev/vdb1', 'state': 'INELIGIBLE', 'reasons': ['ACTIVE_BLOCK_HOLDERS'],
                        'stableIdentity': {'sysfsPath': '/sys/devices/virtio/block/vdb/vdb1'}}]})
    inventory = plugin._writeback_inventory(HOST)
    assert inventory['candidates'][0]['reasons'] == (['NEEDS_OFFLINE_PREPARATION'] if exempt
                                                     else ['ACTIVE_BLOCK_HOLDERS'])
    assert inventory['canPrepare'] is exempt, inventory['preparationReasons']


def test_the_active_backend_disk_is_recorded_by_its_persistent_identity(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: '/dev/vdb')
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'device': '/dev/vdb', 'state': 'ACTIVE', 'stableIdentity': {
            'serial': 'disk-a', 'wwn': '', 'byIdPath': '/dev/disk/by-id/virtio-disk-a', 'rdev': 64784}}]})
    plugin._writeback_inventory(HOST)
    assert plugin._backend_identity() == {'device': '/dev/vdb', 'serial': 'disk-a', 'wwn': '',
                                          'byIdPath': '/dev/disk/by-id/virtio-disk-a'}


def test_an_identity_that_cannot_be_recorded_is_a_reason_of_the_inventory(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: '/dev/vdb')
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'reasons': [], 'candidates': [{'device': '/dev/vdb', 'state': 'ACTIVE', 'stableIdentity': {
            'serial': 'disk-a', 'wwn': '', 'byIdPath': '/dev/disk/by-id/virtio-disk-a'}}]})

    def full(*args, **kwargs):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(plugin, '_atomic_write', full)
    inventory = plugin._writeback_inventory(HOST)
    # The query still answers; a reboot cannot reclaim the disk without the record.
    assert inventory['candidates'][0]['state'] == 'ACTIVE'
    assert 'BACKEND_IDENTITY_NOT_RECORDED' in inventory['reasons']
    assert plugin._backend_identity() == {}


@pytest.mark.parametrize('configured, serial', [(None, 'disk-a'), ('/dev/vdc', 'disk-a'), ('/dev/vdb', '')])
def test_an_active_disk_left_without_its_identity_is_a_reason_of_the_inventory(host, monkeypatch, configured, serial):
    plugin, service, world = host
    # The configured device cannot be read or is another disk, or the disk has no persistent identifier.
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: configured)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'reasons': [], 'candidates': [{'device': '/dev/vdb', 'state': 'ACTIVE', 'stableIdentity': {
            'serial': serial, 'wwn': '', 'byIdPath': ''}}]})
    inventory = plugin._writeback_inventory(HOST)
    assert 'BACKEND_IDENTITY_NOT_RECORDED' in inventory['reasons']
    assert plugin._backend_identity() == {}


@pytest.mark.parametrize('serial, recorded', [('disk-b', 'disk-a'), ('disk-a', None)])
def test_a_rebooted_host_resets_only_the_disk_it_recorded(host, monkeypatch, serial, recorded):
    plugin, service, world = host
    # Another blank disk of the same size under the same name, or a disk never seen as the backend.
    _reboot_reclaim_host(plugin, service, world, monkeypatch, 1 << 30, serial=serial, recorded=recorded)
    result = apply(plugin, 7, desired(writeback=True))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'REBOOT_BACKEND_NOT_ELIGIBLE'
    assert world['started'] == []


def test_a_rebooted_host_with_unmanaged_writeback_prepares_its_disk_again(host, monkeypatch):
    plugin, service, world = host
    _reboot_reclaim_host(plugin, service, world, monkeypatch, 1 << 30)
    assert apply(plugin, 7, desired(writeback=None))['reasonCode'] == 'BACKEND_PREPARING'
    assert world['started'][0][1] == '--prepare-backend-maintenance'


def test_a_rebooted_host_without_writeback_runs_without_its_backend(host, tmp_path, monkeypatch):
    plugin, service, world = host
    _reboot_reclaim_host(plugin, service, world, monkeypatch, 1 << 30)
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'managed': True, 'mode': 'reclaim', 'resource_authorized': True,
                                  'device': '/dev/zram0', 'backend': {'device': '/dev/vdb'}}))
    monkeypatch.setattr(plugin, '_read_service_config', MemoryOptimizationPlugin._read_service_config.__get__(plugin))
    apply(plugin, 7, desired(writeback=False))
    assert 'backend' not in json.loads(config.read_text())
    assert world['started'] == [] and world['unit'] == 'active'
    assert plugin._backend_identity() == {}


# What a service starting after a reboot answers while it observes, behind the earlier boot's fence and without a pool.
STARTUP_OBSERVATION = 'NO_QUALIFIED_MANAGED_POOL: STARTUP_OBSERVATION_IN_PROGRESS'


def _reboot_with_earlier_drained_pool(service, world, monkeypatch, plugin, tmp_path, backend=None, refusal=None):
    """A Host rebooted with the earlier boot's drained pool record and fence; the stopped service refuses a drain."""
    state = tmp_path / 'service-state'
    (state / 'stock-pool.json').write_text('{}')
    config = tmp_path / 'config.json'
    settings = {'managed': True, 'mode': 'reclaim', 'resource_authorized': True, 'device': '/dev/zram0',
                'state_dir': str(state)}
    if backend:
        settings['backend'] = {'device': backend}
    config.write_text(json.dumps(settings))
    monkeypatch.setattr(plugin, '_read_service_config', MemoryOptimizationPlugin._read_service_config.__get__(plugin))
    world['unit'] = 'failed' if backend else 'inactive'

    # The stopped service never reports the earlier boot's pool drained: only the running one archives it.
    def drain_check():
        if 'backend' in json.loads(config.read_text()):
            return {'error': 'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT: earlier boot claim'}
        return {'error': refusal or 'MAINTENANCE_POOL_IDENTITY_CHANGED: earlier boot pool'}
    monkeypatch.setattr(plugin, '_drain_check', drain_check)
    service.pool, service.maintenance, service.pool_reason = None, True, STARTUP_OBSERVATION

    def observation_ends(pool=None):
        (state / 'stock-pool.json').unlink()
        service.maintenance = False
        service.pool, service.pool_reason = pool, 'NO_QUALIFIED_MANAGED_POOL: VM_INVENTORY_EMPTY'
    return config, observation_ends


@pytest.mark.parametrize('control', ['drained', 'active'])
def test_a_rebooted_host_without_zram_releases_its_backend_instead_of_draining_it_again(host, tmp_path, monkeypatch,
                                                                                       control):
    plugin, service, world = host
    _reboot_reclaim_host(plugin, service, world, monkeypatch, 1 << 30)
    config, observation_ends = _reboot_with_earlier_drained_pool(service, world, monkeypatch, plugin, tmp_path,
                                                                 backend='/dev/vdb')

    first = apply(plugin, 7, desired(control=control, zram=False))
    assert 'backend' not in json.loads(config.read_text())
    assert plugin._backend_identity() == {}
    if control == 'active':
        # Nothing to run with ZRAM off.
        assert first['status'] == 'Succeeded', first
        assert world['unit'] == 'failed'
    else:
        # Only the running service can lift the earlier boot's pool; it is started, held paused and kept running
        # through its startup observation.
        for _ in range(2):
            result = apply(plugin, 7, desired(control=control, zram=False))
            assert (result['status'], result['reasonCode']) == ('Converging', 'WAITING_FOR_POOL'), result
            assert world['unit'] == 'active' and service.paused and service.efficiency is False
        observation_ends()
        assert apply(plugin, 8, desired(control=control, zram=False))['status'] == 'Succeeded'
        assert world['unit'] == 'active' and service.paused
    assert world['started'] == []


@pytest.mark.parametrize('operation', ['resume', 'drain'])
def test_a_host_rebooted_with_a_drained_pool_converges(host, tmp_path, monkeypatch, operation):
    plugin, service, world = host
    _, observation_ends = _reboot_with_earlier_drained_pool(
        service, world, monkeypatch, plugin, tmp_path, refusal='PERSIST_HOST_DISABLE_BEFORE_MAINTENANCE: enabled')
    want = desired() if operation == 'resume' else desired(control='drained', zram=False)

    for _ in range(3):
        # The service is not stopped during its startup observation, so it can lift the earlier boot's pool.
        result = apply(plugin, 7, want)
        assert (result['status'], result['reasonCode']) == ('Converging', 'WAITING_FOR_POOL'), result
        assert world['unit'] == 'active'
    observation_ends(POOL if operation == 'resume' else None)

    result = apply(plugin, 7, want)
    assert result['status'] == 'Succeeded', result
    assert world['unit'] == 'active' and world['started'] == []
    assert service.paused is (operation == 'drain')


@pytest.mark.parametrize('capacity, receipt_device', [(2 << 30, '/dev/vdb'), (1 << 30, '/dev/vdc')])
def test_a_rebooted_host_whose_disk_changed_is_not_prepared(host, monkeypatch, capacity, receipt_device):
    plugin, service, world = host
    _reboot_reclaim_host(plugin, service, world, monkeypatch, capacity, receipt_device)
    result = apply(plugin, 7, desired(writeback=True))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'REBOOT_BACKEND_NOT_ELIGIBLE'
    assert world['started'] == []


def test_writeback_preparation_derives_its_request_and_completes_on_resend(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'canPrepare': True, 'poolGeneration': POOL,
        'candidates': [{'device': '/dev/vdb', 'state': 'PREPARED', 'resourceUuid': 'f' * 32}]})
    built = []
    monkeypatch.setattr(module, 'build_backend_maintenance_request',
                        lambda inventory, preparation: built.append(preparation) or {'request_id': preparation['requestId']})
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20, 'candidateId': 'candidate:' + 'd' * 64,
               'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': POOL, 'backendCapacityBytes': 1 << 30,
               'resetConfirmed': True}
    def prepare():
        return json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    first = prepare()
    assert first['status'] == 'Converging' and first['reasonCode'] == 'BACKEND_PREPARING'
    assert world['unit'] == 'inactive'
    request_id = 'backend-20-' + OPERATION[:16]
    assert built[0]['requestId'] == request_id
    assert world['started'][0][:2] == ('zstack-memory-backend-' + request_id, '--prepare-backend-maintenance')
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
        'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
        'interfaces': {'cgroupv2': True, 'memory_reclaim': True, 'zram_writeback': True}})
    pending = prepare()
    assert pending['status'] == 'Converging' and pending['reasonCode'] == 'BACKEND_PREPARING', pending
    assert len(world['started']) == 1
    service.receipts['backend'] = applied_backend_receipt(request_id)
    done = prepare()
    assert done['status'] == 'Succeeded' and done['state']['maintenance']['backend_resource_uuid'] == 'f' * 32
    assert len(world['started']) == 1


def test_a_failed_same_operation_executor_is_reported_before_unknown_capability(host, monkeypatch):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    unit = 'zstack-memory-backend-' + request_id
    world['unit'] = 'inactive'
    world['executors'][unit] = ('exited', 1)
    service.receipts['backend'] = applied_backend_receipt('backend-2-older-generation')
    executor_reads = []

    def executor_state(unit_name):
        executor_reads.append(unit_name)
        return world['executors'].get(unit_name, ('absent', None))

    monkeypatch.setattr(plugin, '_executor_state', executor_state)
    refused_path = os.path.join(plugin.operation_dir, 'executors', unit + '.refused')
    recorded_when_cleared = []
    run = plugin._bounded_command_output

    def command_output(argv, timeout):
        if argv[:2] == ['systemctl', 'reset-failed']:
            recorded_when_cleared.append(os.path.exists(refused_path))
        return run(argv, timeout)
    monkeypatch.setattr(plugin, '_bounded_command_output', staticmethod(command_output))
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
        'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
        'interfaces': {'cgroupv2': True, 'memory_reclaim': True, 'zram_writeback': True}})
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: pytest.fail(
        'a failed same-operation executor must be reconciled before capabilities or inventory'))
    stderr_path = os.path.join(plugin.operation_dir, 'executors', unit + '.stderr')
    os.makedirs(os.path.dirname(stderr_path))
    with open(stderr_path, 'w') as stream:
        json.dump({'error': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED: backend owner is not configured'}, stream)
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20,
               'candidateId': 'candidate:' + 'd' * 64, 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': POOL,
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}

    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    assert result['status'] == 'Failed' and result['reasonCode'] == 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED', result
    # Read once to find the failed executor, and once more before its failure is recorded.
    assert executor_reads == [unit, unit]
    # The failed unit shows the failure until the record does, so it is cleared only after that.
    assert recorded_when_cleared == [True] and unit not in world['executors']
    assert world['started'] == []
    # The answer was recorded before it was given: with the unit cleared, a delayed copy of the request
    # gets the same answer and never reaches the inventory or a new executor.
    with open(refused_path) as stream:
        assert json.load(stream) == {'request_id': request_id, 'stage': 'FAILED_BEFORE_CHANGE',
                                     'reason': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED', 'host_boot_id': 'boot'}
    late = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert (late['status'], late['reasonCode']) == ('Failed', 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED')
    assert 'state' not in late and world['started'] == []


def test_unknown_stopped_service_does_not_hide_candidates_or_an_applied_retry(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    capabilities = {'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
                    'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
                    'interfaces': {'cgroupv2': True, 'memory_reclaim': True, 'zram_writeback': True}}
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: capabilities)
    candidate = {'device': '/dev/vdb', 'state': 'PREPARED', 'resourceUuid': 'f' * 32}
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'status': 'AVAILABLE', 'poolGeneration': POOL,
        'candidates': [candidate], 'canPrepare': True, 'preparationReasons': []})
    request_id = 'backend-20-' + OPERATION[:16]
    service.receipts['backend'] = applied_backend_receipt(request_id)
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20,
               'candidateId': 'candidate:' + 'd' * 64, 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': POOL,
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}

    listed = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({'hostUuid': HOST})}))
    assert listed['state']['candidates'] == [candidate]
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Succeeded', result
    assert world['started'] == []


def test_unknown_stopped_service_can_prepare_after_inventory_proves_pool_absent(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    service.pool = None
    capabilities = {'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
                    'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
                    'interfaces': {'cgroupv2': True, 'memory_reclaim': True, 'zram_writeback': True}}
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: capabilities)
    candidate = {'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                 'type': 'block', 'hostBootId': 'boot', 'capacityBytes': 1 << 30,
                 'state': 'NEEDS_OFFLINE_PREPARATION', 'stableIdentity': {
                     'bootId': 'boot', 'device': '/dev/vdb', 'majorMinor': '253:16', 'capacityBytes': 1 << 30,
                     'sysfsPath': '/sys/devices/virtual/block/vdb', 'sysfsInode': 1,
                     'rdev': 64784, 'nodeInode': 2}}
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'hostBootId': 'boot', 'observedAt': time.time(),
        'status': 'AVAILABLE', 'poolGeneration': 'none',
        'candidates': [candidate], 'canPrepare': True, 'preparationReasons': []})

    # The candidate is not on this host; its device stack is digested by its own test.
    monkeypatch.setattr(maintenance, '_stack_sha256', lambda fs, runner, major_minor: 'e' * 64)
    listed = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({'hostUuid': HOST})}))
    assert listed['state']['candidates'] == [candidate]
    assert listed['state']['canPrepare'] is True
    assert listed['state']['preparationReasons'] == []

    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20,
               'candidateId': candidate['identity'], 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none',
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Converging', result
    assert result['reasonCode'] == 'BACKEND_PREPARING'
    assert world['started'][0][1] == '--prepare-backend-maintenance'


def test_unknown_stopped_service_still_waits_when_pool_absence_is_unproven(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
        'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
        'interfaces': {'cgroupv2': True, 'memory_reclaim': True, 'zram_writeback': True}})
    candidate = {'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                 'state': 'NEEDS_OFFLINE_PREPARATION'}
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'status': 'AVAILABLE', 'poolGeneration': 'none',
        'candidates': [candidate], 'canPrepare': False, 'preparationReasons': ['POOL_GENERATION_UNKNOWN']})

    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({'hostUuid': HOST})}))
    assert result['state']['canPrepare'] is False
    assert result['state']['preparationReasons'] == [
        'POOL_GENERATION_UNKNOWN', 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN']
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20,
               'candidateId': candidate['identity'], 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none',
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}
    prepared = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert prepared['status'] == 'Converging'
    assert prepared['reasonCode'] == 'POOL_GENERATION_UNKNOWN'
    assert world['started'] == []


def test_unknown_capability_with_a_running_service_is_not_treated_as_a_drain(host, monkeypatch):
    plugin, _, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
        'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': True,
        'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({'hostUuid': HOST})}))
    assert result['state']['status'] == 'UNSUPPORTED'
    assert result['state']['reasons'] == ['WRITEBACK_UNSUPPORTED', 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN']


def test_prepare_uses_one_service_state_snapshot_for_capability_classification(host, monkeypatch):
    plugin, _, world = host
    capabilities = {'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
                    'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
                    'interfaces': {'cgroupv2': True, 'memory_reclaim': True}}
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: capabilities)
    unit_state = Mock(side_effect=['active', 'inactive'])
    monkeypatch.setattr(plugin, '_service_unit_state', unit_state)
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20,
               'candidateId': 'candidate:' + 'd' * 64, 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none',
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}

    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    assert result['status'] == 'Failed' and result['reasonCode'] == 'WRITEBACK_UNSUPPORTED', result
    assert unit_state.call_count == 1
    assert world['started'] == []


def test_explicitly_unsupported_host_is_rejected_when_writeback_field_is_absent(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': False, 'reasonCode': 'UNSUPPORTED_OS_RELEASE'})
    result = json.loads(plugin.writeback_backends({
        module.http.REQUEST_BODY: json.dumps({'hostUuid': HOST, 'action': 'prepare', 'generation': 1,
                                             'operationUuid': OPERATION})}))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'WRITEBACK_UNSUPPORTED', result
    assert world['started'] == []
    assert service.actions() == []


def test_unsupported_host_without_service_or_maintenance_receipts_is_rejected(host, tmp_path, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'absent'
    plugin.service_binary = str(tmp_path / 'not-installed' / 'zram-efficiency')
    monkeypatch.setattr(plugin, '_receipt', MemoryOptimizationPlugin._receipt.__get__(plugin))
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': False, 'reasonCode': 'UNSUPPORTED_OS_RELEASE'})
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 1, 'operationUuid': OPERATION}

    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    assert result['status'] == 'Failed' and result['reasonCode'] == 'WRITEBACK_UNSUPPORTED', result
    assert world['started'] == []
    assert service.actions() == []


@pytest.mark.parametrize('candidates, expected_status, expected_reason', [
    ([{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
       'state': 'NEEDS_OFFLINE_PREPARATION'}], 'Converging', 'POOL_GENERATION_UNKNOWN'),
    ([], 'Failed', 'NO_ELIGIBLE_WRITEBACK_CANDIDATE')])
def test_pool_generation_unknown_stays_retryable_without_hiding_hard_refusals(
        host, monkeypatch, candidates, expected_status, expected_reason):
    plugin, service, world = host
    world['unit'] = 'inactive'
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
        'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
        'interfaces': {'cgroupv2': True, 'memory_reclaim': True, 'zram_writeback': True}})
    monkeypatch.setattr(plugin, '_finish_recorded_maintenance', lambda: None)
    monkeypatch.setattr(plugin, '_service_state_dir', lambda: None)
    world['drained'] = {'error': 'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT'}
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': candidates})
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20,
               'candidateId': 'candidate:' + 'd' * 64, 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none',
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}

    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    assert result['status'] == expected_status and result['reasonCode'] == expected_reason, result
    assert world['started'] == []


def test_unknown_stopped_service_preserves_the_original_native_refusal(host, monkeypatch):
    plugin, service, world = host
    world.update({'unit': 'inactive', 'drained': {'state': MemoryOptimizationPlugin.DRAINED,
                                                   'pool_generation': POOL}})
    service.receipts['backend'] = {'stage': 'FAILED_REQUIRES_REVIEW', 'request_id': 'backend-20-' + OPERATION[:16],
                                   'host_boot_id': 'boot', 'reason': 'BACKEND_TARGET_CHANGED'}
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {
        'supported': True, 'ksm': True, 'zram': False, 'writeback': False,
        'zramReasonCode': 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN', 'service': False,
        'interfaces': {'cgroupv2': True, 'memory_reclaim': True}})
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20,
               'candidateId': 'candidate:' + 'd' * 64, 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': POOL,
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}

    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    assert result['status'] == 'Failed' and result['reasonCode'] == 'BACKEND_TARGET_CHANGED', result
    assert world['started'] == []


def test_an_apply_request_that_is_not_json_is_answered_as_failed(host):
    plugin, service, world = host
    result = json.loads(plugin.apply_request({module.http.REQUEST_BODY: '{broken'}))
    assert result['success'] is False, result


def applied_backend_receipt(request_id, **changes):
    receipt = {'stage': 'APPLIED', 'request_id': request_id, 'pool_generation': POOL,
               'backend_resource_uuid': 'f' * 32, 'candidate_id': 'candidate:' + 'd' * 64, 'host_boot_id': 'boot',
               'target_identity': {'canonical_device': '/dev/vdb', 'capacity_bytes': 1 << 30}}
    receipt.update(changes)
    return receipt


def prepare(plugin, **changes):
    """Send the preparation request that applied_backend_receipt('backend-20-' + OPERATION[:16]) is the receipt of."""
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20, 'candidateId': 'candidate:' + 'd' * 64,
               'operationUuid': OPERATION, 'expectedHostBootId': 'boot', 'expectedPoolGeneration': POOL,
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}
    command.update(changes)
    return json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))


@pytest.mark.parametrize('changes, request_changes', [
    ({'host_boot_id': 'earlier-boot'}, {}),
    ({'target_identity': {'canonical_device': '/dev/vdb', 'capacity_bytes': 2 << 30}}, {}),
    ({'candidate_id': 'candidate:' + 'e' * 48 + 'd' * 16}, {}),
    ({'pool_generation': 'e' * 64}, {}),
    ({}, {'resetConfirmed': False})])
def test_an_applied_preparation_answers_only_the_same_request(host, changes, request_changes):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    service.receipts['backend'] = applied_backend_receipt(request_id, **changes)
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20, 'candidateId': 'candidate:' + 'd' * 64,
               'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': POOL, 'backendCapacityBytes': 1 << 30,
               'resetConfirmed': True}
    command.update(request_changes)
    # The same request id on another boot, disk, capacity or pool, or unconfirmed, is not this request's success.
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'BACKEND_MAINTENANCE_REQUEST_CONFLICT', result
    assert world['started'] == []


def test_an_applied_preparation_without_the_boot_it_was_made_on_is_refused(host):
    plugin, service, world = host
    service.receipts['backend'] = applied_backend_receipt('backend-20-' + OPERATION[:16])
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20, 'candidateId': 'candidate:' + 'd' * 64,
               'operationUuid': OPERATION, 'expectedPoolGeneration': POOL, 'backendCapacityBytes': 1 << 30,
               'resetConfirmed': True}
    # The management node always names the boot; a request without it is not completed with the current one.
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'BACKEND_MAINTENANCE_CONFIRMATION_REQUIRED', result
    assert world['started'] == []


def test_a_new_preparation_of_the_same_disk_is_its_own_request(host, monkeypatch):
    plugin, service, world = host
    # An earlier preparation of the disk succeeded under the same generation, with a pool since released.
    service.receipts['backend'] = applied_backend_receipt('backend-20-' + 'f' * 16)
    world['unit'] = 'inactive'
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'canPrepare': True, 'poolGeneration': 'none',
        'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                        'state': 'NEEDS_OFFLINE_PREPARATION'}]})
    monkeypatch.setattr(module, 'build_backend_maintenance_request',
                        lambda inventory, preparation: {'request_id': preparation['requestId']})
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20, 'candidateId': 'candidate:' + 'd' * 64,
               'operationUuid': OPERATION, 'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none',
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'BACKEND_PREPARING', result
    assert world['started'][0][0] == 'zstack-memory-backend-backend-20-' + OPERATION[:16]


def test_a_preparation_without_its_operation_is_refused(host):
    plugin, service, world = host
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 20, 'candidateId': 'candidate:' + 'd' * 64,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none', 'backendCapacityBytes': 1 << 30,
               'resetConfirmed': True}
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'INVALID_OPERATION_UUID', result
    assert world['started'] == []


@pytest.mark.parametrize('candidates, status, reason', [
    # The same disk prepared again by another maintenance is another resource.
    ([{'device': '/dev/vdb', 'state': 'PREPARED', 'resourceUuid': 'e' * 32}], 'Failed', 'BACKEND_NOT_CURRENT'),
    # The backend the service has ready is on another disk.
    ([{'device': '/dev/vdc', 'state': 'ACTIVE', 'resourceUuid': 'f' * 32}], 'Failed', 'BACKEND_NOT_CURRENT'),
    # The service reports the request's resource, but this Agent's probe did not confirm its disk.
    ([{'device': '/dev/vdb', 'state': 'IDENTITY_MISMATCH'},
      {'device': '/dev/vdb', 'state': 'DISCONNECTED', 'resourceUuid': 'f' * 32}], 'Converging',
     'BACKEND_SERVICE_READBACK_PENDING'),
    # The service was not read, so its backend is unknown: the disk is listed as blank, or not at all.
    ([{'device': '/dev/vdb', 'state': 'NEEDS_OFFLINE_PREPARATION'}], 'Converging', 'BACKEND_SERVICE_READBACK_PENDING'),
    ([], 'Converging', 'BACKEND_SERVICE_READBACK_PENDING')])
def test_an_applied_preparation_fails_only_once_another_backend_is_seen_ready(host, monkeypatch, candidates,
                                                                            status, reason):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    service.receipts['backend'] = applied_backend_receipt(request_id)
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {'candidates': candidates})
    # The earlier success does not hold once the ready backend is another resource or disk; while its own
    # is only not seen ready, the disk the request changed is not answered as a failure.
    result = prepare(plugin)
    assert (result['status'], result['reasonCode']) == (status, reason), result
    assert world['started'] == []
    assert not os.path.exists(os.path.join(plugin.operation_dir, 'executors'))


@pytest.mark.parametrize('fault', ['signature-probe-timeout', 'by-id-link-missing', 'holders-unreadable',
                                   'mounts-unreadable'])
def test_an_applied_preparation_waits_out_a_probe_of_its_disk_that_did_not_complete(host, monkeypatch, fault):
    plugin, service, world = host
    service.receipts['backend'] = applied_backend_receipt('backend-20-' + OPERATION[:16])
    # The service reads the backend the request prepared, as after a successful finalize.
    service.backend_resource = {'resource_uuid': 'f' * 32, 'state': 'PREPARED', 'active': False,
                                'fingerprint': '0' * 64, 'capacity_bytes': 1 << 30,
                                'observed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    service.backend_view = {'claimed': True, 'identity_qualified': True, 'ownership_generation': 'f' * 32,
                            'configured': {'device': '/dev/vdb'}, 'effective': {'identity': {
                                'boot_id': 'boot', 'device': '/dev/vdb', 'rdev': 64784, 'node_inode': 501,
                                'sys_inode': 9001, 'capacity_bytes': 1 << 30}}}
    sysfs = '/sys/devices/pci0000:00/0000:00:05.0/virtio2/block/vdb'
    lsblk = {'blockdevices': [{'name': '/dev/vdb', 'kname': 'vdb', 'type': 'disk', 'size': 1 << 30,
                               'maj:min': '252:16', 'serial': 'disk-a', 'tran': 'virtio'}]}
    links = {'/dev/disk/by-id/virtio-disk-a': '/dev/vdb', '/sys/dev/block/252:16': sysfs}
    entries = {'/dev/disk/by-id': ['virtio-disk-a'], sysfs + '/holders': [], sysfs + '/slaves': []}
    faults = [fault]

    def runner(argv, timeout=5):
        if argv[0] == 'lsblk':
            return {'returncode': 0, 'stdout': json.dumps(lsblk), 'stderr': ''}
        if argv[0] == 'blkid' and 'signature-probe-timeout' in faults:
            return {'returncode': 127, 'stdout': '', 'stderr': 'timed out after 5 seconds'}
        return {'returncode': 2, 'stdout': '', 'stderr': ''}

    class Filesystem(object):
        def read(self, path):
            if path == '/proc/sys/kernel/random/boot_id':
                return 'boot'
            if path in ('/proc/self/mountinfo', '/proc/swaps'):
                if 'mounts-unreadable' in faults:
                    raise IOError(errno.EIO, path)
                return 'Filename Type Size Used Priority\n' if path.endswith('swaps') else ''
            raise IOError(errno.ENOENT, path)

        def exists(self, path):
            return False

        def listdir(self, path):
            if path == '/dev/disk/by-id' and 'by-id-link-missing' in faults:
                return []
            if path == sysfs + '/holders' and 'holders-unreadable' in faults:
                raise OSError(errno.EIO, path)
            if path in entries:
                return list(entries[path])
            raise OSError(errno.ENOENT, path)

        def realpath(self, path):
            return links.get(path, path)

        def stat(self, path):
            if path == '/dev/vdb':
                return SimpleNamespace(st_rdev=64784, st_ino=501)
            if path == sysfs:
                return SimpleNamespace(st_ino=9001)
            raise OSError(errno.ENOENT, path)

        lstat = stat
    probe = backends.probe_writeback_backends
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: probe(
        host_uuid, backend, config, runner=runner, filesystem=Filesystem()))

    waiting = prepare(plugin)
    # The service still has the request's backend; only this Agent's own look at the disk failed this once.
    assert (waiting['status'], waiting['reasonCode']) == ('Converging', 'BACKEND_SERVICE_READBACK_PENDING'), waiting
    assert not os.path.exists(os.path.join(plugin.operation_dir, 'executors'))
    del faults[:]
    done = prepare(plugin)
    assert done['status'] == 'Succeeded' and done['state']['maintenance']['backend_resource_uuid'] == 'f' * 32, done


def test_an_applied_preparation_of_an_earlier_boot_no_longer_holds_its_disk(host, monkeypatch):
    plugin, service, world = host
    service.receipts['backend'] = applied_backend_receipt('backend-20-' + OPERATION[:16], host_boot_id='earlier-boot')
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: pytest.fail(
        'a reboot ends the claim whatever the disks show'))
    # The management node resends the request it made before the Host rebooted.
    result = prepare(plugin, expectedHostBootId='earlier-boot')
    assert (result['status'], result['reasonCode']) == ('Failed', 'BACKEND_NOT_CURRENT'), result


def test_a_preparation_made_without_a_pool_completes_on_a_receipt_without_a_pool_generation(host, monkeypatch):
    plugin, service, world = host
    # The service records a pool generation only for a preparation that released a pool.
    receipt = applied_backend_receipt('backend-20-' + OPERATION[:16])
    del receipt['pool_generation']
    service.receipts['backend'] = receipt
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'candidates': [{'device': '/dev/vdb', 'state': 'PREPARED', 'resourceUuid': 'f' * 32}]})
    result = prepare(plugin, expectedPoolGeneration='none')
    assert result['status'] == 'Succeeded' and result['state']['maintenance'] == receipt, result
    assert prepare(plugin)['reasonCode'] == 'BACKEND_MAINTENANCE_REQUEST_CONFLICT'


def awaiting_readback(service, request_id, stage='AWAITING_SERVICE_READBACK'):
    """The executor of a preparation exited successfully; the service, once started, reports its backend."""
    service.receipts['backend'] = applied_backend_receipt(request_id, stage=stage)
    service.backend_resource = {'resource_uuid': 'f' * 32, 'state': 'PREPARED', 'active': False}
    service.backend_view = {'claimed': True, 'identity_qualified': True, 'ownership_generation': 'f' * 32}


@pytest.mark.parametrize('fault, reason', [('start', 'MEMORY_SERVICE_START_FAILED'),
                                           ('readback', 'BACKEND_MAINTENANCE_FAILED'),
                                           ('finalize-reply', 'BACKEND_MAINTENANCE_FAILED')])
def test_a_finalize_step_that_fails_after_the_disk_changed_is_tried_again(host, monkeypatch, fault, reason):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    world['unit'] = 'inactive' if fault == 'start' else 'active'
    world['executors']['zstack-memory-backend-' + request_id] = ('exited', 0)
    awaiting_readback(service, request_id)
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'candidates': [{'device': '/dev/vdb', 'state': 'PREPARED', 'resourceUuid': 'f' * 32}]})
    healthy = plugin._bounded_command_output
    faulty = [True]

    def flaky_service(action, payload):
        if faulty[0] and fault == 'readback' and action == 'backend-view':
            raise IOError('connection reset')
        result = service(action, payload)
        if faulty[0] and fault == 'finalize-reply' and action == 'backend-maintenance-finalize':
            # The service finalized, but its answer did not arrive.
            raise IOError('timed out')
        return result
    plugin.service_call = flaky_service
    if fault == 'start':
        monkeypatch.setattr(plugin, '_bounded_command_output', staticmethod(lambda argv, timeout: ''))

    failed = prepare(plugin)
    # The executor reset and claimed the disk; a step after it is not the request's failure.
    assert (failed['status'], failed['reasonCode']) == ('Converging', reason), failed
    assert not os.path.exists(os.path.join(plugin.operation_dir, 'executors'))
    faulty[0] = False
    monkeypatch.setattr(plugin, '_bounded_command_output', healthy)
    done = prepare(plugin)
    assert done['status'] == 'Succeeded' and done['state']['maintenance']['stage'] == 'APPLIED', done
    assert world['unit'] == 'active' and world['started'] == []


@pytest.mark.parametrize('executor, status, reason', [
    (('running', None), 'Converging', 'BACKEND_MAINTENANCE_RESET_VERIFIED'),
    (('unknown', None), 'Converging', 'BACKEND_MAINTENANCE_RESET_VERIFIED'),
    # The executor wrote its last stage while it exited.
    ('finishing', 'Converging', 'BACKEND_MAINTENANCE_RESET_VERIFIED'),
    (('exited', 1), 'Failed', 'BACKEND_MAINTENANCE_REQUIRES_REVIEW'),
    (None, 'Failed', 'BACKEND_MAINTENANCE_REQUIRES_REVIEW')])
def test_a_preparation_its_executor_abandoned_is_reported_not_awaited(host, monkeypatch, executor, status, reason):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    unit = 'zstack-memory-backend-' + request_id
    world['unit'] = 'inactive'
    service.receipts['backend'] = applied_backend_receipt(request_id, stage='RESET_VERIFIED')
    if executor == 'finishing':
        def finishing(unit_name):
            service.receipts['backend']['stage'] = 'AWAITING_SERVICE_READBACK'
            return 'exited', 0
        monkeypatch.setattr(plugin, '_executor_state', finishing)
    elif executor:
        world['executors'][unit] = executor
    result = prepare(plugin)
    assert (result['status'], result['reasonCode']) == (status, reason), result
    if status == 'Failed':
        # Answered with the receipt that shows the disk was changed; that receipt also keeps the request
        # from running again, so no refusal is recorded.
        assert result['state']['maintenance']['stage'] == 'RESET_VERIFIED'
        assert not os.path.exists(os.path.join(plugin.operation_dir, 'executors'))
        applied = apply(plugin, 21, desired())
        assert (applied['status'], applied['reasonCode']) == (status, reason), applied
    assert world['started'] == [] and world['unit'] == 'inactive'


@pytest.mark.parametrize('executor, status, reason', [
    (('running', None), 'Converging', 'POOL_MAINTENANCE_RESET_ISSUED'),
    (('exited', 1), 'Failed', 'POOL_MAINTENANCE_REQUIRES_REVIEW'),
    (None, 'Failed', 'POOL_MAINTENANCE_REQUIRES_REVIEW')])
def test_a_pool_preparation_its_executor_abandoned_is_reported_not_awaited(host, executor, status, reason):
    plugin, service, world = host
    world['unit'] = 'inactive'
    # The pool executor's unit is named by the generation of its request.
    service.receipts['pool'] = {'stage': 'RESET_ISSUED', 'request_id': 'pool-7-' + POOL[:16], 'host_boot_id': 'boot'}
    if executor:
        world['executors']['zstack-memory-zram-pool-7'] = executor
    result = apply(plugin, 8, desired())
    assert (result['status'], result['reasonCode']) == (status, reason), result
    assert world['started'] == [] and world['unit'] == 'inactive'


def test_a_preparation_answered_as_failed_never_starts_on_a_delayed_copy(host, monkeypatch):
    plugin, service, world = host
    world['unit'] = 'inactive'
    inventory = {'canPrepare': False, 'preparationReasons': ['MEMORY_SERVICE_NOT_STOPPED'], 'poolGeneration': POOL,
                 'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                                 'state': 'NEEDS_OFFLINE_PREPARATION'}]}
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: dict(inventory, hostUuid=host_uuid,
                                                                             bootId='boot'))
    monkeypatch.setattr(module, 'build_backend_maintenance_request',
                        lambda inventory, preparation: {'request_id': preparation['requestId']})
    refused = prepare(plugin)
    assert (refused['status'], refused['reasonCode']) == ('Failed', 'MEMORY_SERVICE_NOT_STOPPED'), refused
    # The management node ended the task on that answer; a delayed copy of the request finds the Host ready.
    inventory.update(canPrepare=True, preparationReasons=[])
    late = prepare(plugin)
    assert (late['status'], late['reasonCode']) == ('Failed', 'MEMORY_SERVICE_NOT_STOPPED'), late
    assert world['started'] == []
    # A management node that lost the answer reads the same one.
    query = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({
        'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 20})}))
    assert query['state']['maintenance'] == {'request_id': 'backend-20-' + OPERATION[:16], 'host_boot_id': 'boot',
                                             'stage': 'FAILED_BEFORE_CHANGE', 'reason': 'MEMORY_SERVICE_NOT_STOPPED'}
    # The next preparation is another request.
    following = prepare(plugin, operationUuid='f' * 32)
    assert (following['status'], following['reasonCode']) == ('Converging', 'BACKEND_PREPARING'), following
    assert world['started'][0][0] == 'zstack-memory-backend-backend-20-' + 'f' * 16


@pytest.mark.parametrize('evidence', ['request-directory', 'undecodable-receipt'])
def test_an_executor_that_may_have_failed_past_its_checks_is_answered_with_the_record_that_shows_it(
        host, monkeypatch, tmp_path, evidence):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    unit = 'zstack-memory-backend-' + request_id
    world['unit'] = 'inactive'
    world['executors'][unit] = ('exited', 1)
    service.receipts['backend'] = applied_backend_receipt('backend-2-older-generation')
    if evidence == 'request-directory':
        # The executor created its request directory and failed before it wrote a receipt of its own.
        os.makedirs(str(tmp_path / 'service-state' / 'backend-maintenance' / request_id))
    else:
        # What the executor printed cannot be read, so nothing proves that it changed nothing.
        os.makedirs(os.path.join(plugin.operation_dir, 'executors'))
        with open(os.path.join(plugin.operation_dir, 'executors', unit + '.receipt'), 'wb') as stream:
            stream.write(b'\xff\xfe{"request_id": 1')
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'bootId': 'boot', 'maintenance': plugin._receipt('backend')})
    record = {'request_id': request_id, 'stage': 'FAILED_REQUIRES_REVIEW', 'reason': 'BACKEND_MAINTENANCE_FAILED',
              'host_boot_id': 'boot'}
    for _ in range(2):
        # The second request finds the failed unit cleared and is answered from the record alone.
        failed = prepare(plugin)
        assert (failed['status'], failed['reasonCode']) == ('Failed', 'BACKEND_MAINTENANCE_FAILED'), failed
        assert failed['state'] == {'maintenance': record}
        assert unit not in world['executors'] and world['started'] == []
    query = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({
        'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 20})}))
    assert query['state']['maintenance'] == record


@pytest.mark.parametrize('obstacle', ['executor-running', 'executor-not-started', 'record-unwritable',
                                      'lock-unopenable'])
def test_a_failure_that_is_not_final_or_cannot_be_recorded_is_tried_again(host, monkeypatch, obstacle):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    reason = 'BACKEND_MAINTENANCE_FAILED'
    if obstacle == 'lock-unopenable':
        def host_lock(wait_seconds=None):
            raise IOError(errno.EMFILE, 'too many open files', 'lock')
        monkeypatch.setattr(plugin, '_host_lock', host_lock)
    elif obstacle == 'executor-not-started':
        # systemd has the unit but has not started its process: it reports no failure and no result.
        world['unit'] = 'inactive'
        world['executors']['zstack-memory-backend-' + request_id] = ('exited', 0)
    elif obstacle == 'executor-running':
        world['executors']['zstack-memory-backend-' + request_id] = ('running', None)

        def unreadable():
            raise IOError(errno.EIO, 'input/output error')
        monkeypatch.setattr(plugin, '_finish_recorded_maintenance', unreadable)
    else:
        monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
            'canPrepare': False, 'preparationReasons': ['MEMORY_SERVICE_NOT_STOPPED'], 'candidates': []})

        def full(path, data, mode=0o600):
            raise IOError(errno.ENOSPC, 'no space left on device', path)
        monkeypatch.setattr(plugin, '_atomic_write', staticmethod(full))
        reason = 'MEMORY_SERVICE_NOT_STOPPED'
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)
    result = prepare(plugin)
    # Failed is answered only for a request that is over and recorded as such, decided under the host lock.
    assert (result['status'], result['reasonCode']) == ('Converging', reason), result
    assert world['started'] == []
    assert not os.path.exists(os.path.join(plugin.operation_dir, 'executors', 'zstack-memory-backend-%s.refused'
                                           % request_id))
    message = (logger.warn if obstacle.startswith('executor') else logger.error).call_args[0][0]
    assert obstacle == 'lock-unopenable' or (HOST in message and request_id in message)


def test_a_restarted_agent_that_does_not_know_its_host_yet_neither_refuses_nor_runs_a_preparation(host):
    plugin, service, world = host
    # The executor of the request may be at work; the Agent's Host is set by the management node's reconnect.
    plugin.host_uuid = None
    unknown = prepare(plugin)
    assert (unknown['status'], unknown['reasonCode']) == ('Converging', 'HOST_IDENTITY_UNKNOWN'), unknown
    plugin.host_uuid = '2' * 32
    other = prepare(plugin)
    assert (other['status'], other['reasonCode']) == ('Failed', 'HOST_IDENTITY_UNKNOWN'), other
    assert world['started'] == [] and service.actions() == []


def test_a_host_without_a_pool_stops_its_service_to_prepare_a_backend(host, monkeypatch):
    plugin, service, world = host
    service.pool, service.efficiency = None, True
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                        'state': 'NEEDS_OFFLINE_PREPARATION'}]})
    monkeypatch.setattr(module, 'build_backend_maintenance_request',
                        lambda inventory, preparation: {'request_id': preparation['requestId']})
    inventory = plugin._writeback_inventory(HOST)
    assert inventory['canPrepare'] is True and inventory['poolGeneration'] == 'none', inventory
    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 4, 'candidateId': 'candidate:' + 'd' * 64,
               'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none', 'backendCapacityBytes': 1 << 30,
               'resetConfirmed': True}
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Converging' and result['reasonCode'] == 'BACKEND_PREPARING', result
    # Stopped like a drain: paused, and the host policy off as the readback requires.
    assert world['unit'] == 'inactive' and service.paused is True and service.efficiency is False
    assert world['started'][0][1] == '--prepare-backend-maintenance'


@pytest.mark.parametrize('native, zram_reset, reason', [
    # The released pool's device keeps its size until a reboot; the first use refuses it.
    (None, False, 'BACKEND_MAINTENANCE_FIRST_USE_NOT_EMPTY'),
    # The prepared disk came back under another device in this boot.
    ({'error': 'BACKEND_NOT_READY: BACKEND_IDENTITY_CHANGED_REQUIRES_MAINTENANCE'}, True,
     'PREPARED_BACKEND_IDENTITY_MISMATCH')])
def test_a_stopped_host_without_a_pool_says_why_it_cannot_prepare(host, monkeypatch, native, zram_reset, reason):
    plugin, service, world = host
    world.update({'unit': 'inactive', 'drained': native, 'zram_reset': zram_reset})
    monkeypatch.setattr(plugin, '_no_recorded_pool', lambda: True)
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                        'state': 'NEEDS_OFFLINE_PREPARATION'}]})
    inventory = plugin._writeback_inventory(HOST)
    assert inventory['poolGeneration'] == 'none' and inventory['canPrepare'] is False, inventory
    assert inventory['preparationReasons'] == [reason], inventory


def test_a_failed_service_whose_claimed_disk_is_gone_says_a_reboot_reclaims_it(host, monkeypatch):
    plugin, service, world = host
    # The pool is still recorded; the service cannot start because the claimed disk left in this boot.
    world.update({'unit': 'failed', 'drained': {'error': 'BACKEND_NOT_READY: lstat /dev/vdb: no such file or directory'}})
    monkeypatch.setattr(plugin, '_no_recorded_pool', lambda: False)
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: '/dev/vdb')
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdc',
                        'state': 'NEEDS_OFFLINE_PREPARATION'}]})
    inventory = plugin._writeback_inventory(HOST)
    assert inventory['canPrepare'] is False and inventory['poolGeneration'] is None, inventory
    assert inventory['preparationReasons'] == ['PREPARED_BACKEND_IDENTITY_MISMATCH'], inventory


CAPACITY_RECORD_ONLY = ('capacity-effective.json',)
CAPACITY_AND_POOL_RECORDS = ('capacity-effective.json', 'stock-pool.json')


def _record_reboot_reclaim_state(tmp_path, world, records):
    state_dir = tmp_path / 'service-state'
    state_dir.mkdir(exist_ok=True)
    for name in records:
        (state_dir / name).write_text('{}')
    config = {'managed': True, 'mode': 'reclaim', 'resource_authorized': True,
              'device': '/dev/zram0', 'state_dir': str(state_dir)}
    (tmp_path / 'config.json').write_text(json.dumps(config))
    world.update({'unit': 'inactive', 'drained': {'error': 'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT'}})


def _claim(state_dir, device, boot, reserve=0):
    (state_dir / 'backend-ownership.json').write_text(json.dumps({
        'version': 1, 'configured': {'device': device, 'minimum_filesystem_free_bytes': reserve},
        'identity': {'boot_id': boot, 'canonical_device': device}}))


def _prepared_switch_from(state_dir, service, device, pool_generation=None):
    """A preparation of this boot made device the backend, as the executor records it."""
    service.receipts['backend'] = applied_backend_receipt('backend-3-' + OPERATION[:16],
                                                          pool_generation=pool_generation)
    plan = {'device': device, 'minimum_filesystem_free_bytes': 0, 'exclusive': True}
    (state_dir / 'backend-settings.json').write_text(json.dumps({'desired': plan, 'apply_state': 'APPLIED'}))
    (state_dir / 'backend-setup.json').write_text(json.dumps({'state': 'APPLIED', 'plan': plan, 'device': device}))


@pytest.mark.parametrize('pool, claim, configured, switch, refused', [
    # A claim of an earlier boot is prepared again only for its own disk.
    ('none', ('/dev/vdb', 'earlier-boot', 0), None, False,
     {'/dev/vdc': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED'}),
    ('none', ('/dev/vdb', 'earlier-boot', 4096), None, False,
     {'/dev/vdb': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED',
      '/dev/vdc': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED'}),
    # A drained pool without a backend: only the recorded disk, in any boot.
    ('drained', ('/dev/vdb', 'boot', 0), None, False,
     {'/dev/vdc': 'BACKEND_MAINTENANCE_EXISTING_OWNER_MISMATCH'}),
    ('drained', ('/dev/vdb', 'earlier-boot', 0), None, False,
     {'/dev/vdc': 'BACKEND_MAINTENANCE_EXISTING_OWNER_MISMATCH'}),
    ('drained', ('/dev/vdb', 'boot', 4096), None, False,
     {'/dev/vdb': 'BACKEND_MAINTENANCE_EXISTING_OWNER_MISMATCH',
      '/dev/vdc': 'BACKEND_MAINTENANCE_EXISTING_OWNER_MISMATCH'}),
    # A claim of this boot without a pool: only the prepared switch from that disk to another one.
    ('none', ('/dev/vdb', 'boot', 0), '/dev/vdb', False,
     {'/dev/vdb': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED',
      '/dev/vdc': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED'}),
    ('none', ('/dev/vdb', 'boot', 0), '/dev/vdb', True,
     {'/dev/vdb': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED'}),
    # The executor takes the prepared disk over only from a preparation made without a pool.
    ('none', ('/dev/vdb', 'boot', 0), '/dev/vdb', 'after-pool',
     {'/dev/vdb': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED',
      '/dev/vdc': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED'}),
    ('none', None, None, False, {}),
])
def test_the_preflight_refuses_the_disks_the_executor_refuses_for_the_recorded_claim(
        host, tmp_path, monkeypatch, pool, claim, configured, switch, refused):
    plugin, service, world = host
    state_dir = tmp_path / 'service-state'
    world['unit'] = 'inactive'
    if pool == 'drained':
        (state_dir / 'stock-pool.json').write_text('{}')
        world['drained'] = {'state': MemoryOptimizationPlugin.DRAINED, 'pool_generation': POOL}
    if claim:
        _claim(state_dir, *claim)
    if switch:
        _prepared_switch_from(state_dir, service, configured, POOL if switch == 'after-pool' else None)
    settings = json.loads((tmp_path / 'config.json').read_text())
    if configured:
        settings['backend'] = {'device': configured}
    (tmp_path / 'config.json').write_text(json.dumps(settings))
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + name[-1] * 64, 'device': name,
                        'state': 'NEEDS_OFFLINE_PREPARATION', 'reasons': ['NEEDS_OFFLINE_PREPARATION']}
                       for name in ('/dev/vdb', '/dev/vdc')]})

    inventory = plugin._writeback_inventory(HOST)

    assert inventory['preparationReasons'] == ([] if len(refused) < 2 else ['NO_ELIGIBLE_WRITEBACK_CANDIDATE'])
    assert dict((item['device'], item['reasons'][0]) for item in inventory['candidates']
                if item['state'] == 'INELIGIBLE') == refused
    for item in inventory['candidates']:
        assert item['state'] == ('INELIGIBLE' if item['device'] in refused else 'NEEDS_OFFLINE_PREPARATION')


LEFTOVER_POOL_RECORDS = ('zram-ownership.json', 'capacity-effective.json', 'ram-admission.json', 'maintenance',
                         'writeback-schedule.json')


@pytest.mark.parametrize('leftover', LEFTOVER_POOL_RECORDS)
@pytest.mark.parametrize('situation', [None, 'earlier-boot-claim', 'running-without-pool', 'backend-of-this-boot'])
def test_leftover_pool_records_block_a_preparation_unless_the_earlier_boot_claim_is_reclaimed(
        host, tmp_path, monkeypatch, leftover, situation):
    plugin, service, world = host
    state_dir = tmp_path / 'service-state'
    world['unit'] = 'inactive'
    if leftover == 'maintenance':
        (state_dir / leftover).mkdir()
    else:
        (state_dir / leftover).write_text('{}')
    if situation == 'earlier-boot-claim':
        _claim(state_dir, '/dev/vdb', 'earlier-boot')
    elif situation == 'running-without-pool':
        world['unit'], service.pool = 'active', None
    elif situation == 'backend-of-this-boot':
        _claim(state_dir, '/dev/vdb', 'boot')
        settings = json.loads((tmp_path / 'config.json').read_text())
        settings['backend'] = {'device': '/dev/vdb'}
        (tmp_path / 'config.json').write_text(json.dumps(settings))
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + 'b' * 64, 'device': '/dev/vdb',
                        'state': 'NEEDS_OFFLINE_PREPARATION', 'reasons': ['NEEDS_OFFLINE_PREPARATION']}]})

    inventory = plugin._writeback_inventory(HOST)

    # Preparing again the disk an earlier boot claimed sets aside the records of its pool's capacity and
    # writeback, but the pool's ownership and fence only together with the pool's record.
    retired = situation == 'earlier-boot-claim' and leftover not in ('zram-ownership.json', 'maintenance')
    assert ('BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED' in inventory['preparationReasons']) is not retired


def test_a_replacement_backend_is_recorded_before_its_pool_is_active(host, monkeypatch):
    plugin, service, world = host
    devices = iter(['/dev/vdb', '/dev/vdc'])
    current = {}
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: current['device'])

    def disk(device, serial, state):
        return {'device': device, 'state': state, 'stableIdentity': {
            'serial': serial, 'wwn': '', 'byIdPath': '/dev/disk/by-id/virtio-' + serial}}
    current['device'] = next(devices)
    assert plugin._remember_backend_identity({'candidates': [disk('/dev/vdb', 'disk-a', 'ACTIVE')]})
    # The drained pool's backend was replaced: the configuration names the new disk, prepared but not yet active.
    current['device'] = next(devices)
    assert plugin._remember_backend_identity({'candidates': [disk('/dev/vdb', 'disk-a', 'NEEDS_OFFLINE_PREPARATION'),
                                                             disk('/dev/vdc', 'disk-b', 'PREPARED')]})
    # A reboot then reclaims the new disk, not the old one.
    assert plugin._backend_identity()['device'] == '/dev/vdc'
    assert plugin._same_backend_disk(disk('/dev/vdc', 'disk-b', 'NEEDS_OFFLINE_PREPARATION'),
                                     plugin._backend_identity())


def test_a_leftover_capacity_record_blocks_backend_preflight(host, tmp_path, monkeypatch):
    plugin, service, world = host
    _record_reboot_reclaim_state(tmp_path, world, CAPACITY_RECORD_ONLY)
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                        'state': 'NEEDS_OFFLINE_PREPARATION'}]})

    inventory = plugin._writeback_inventory(HOST)

    assert inventory['poolGeneration'] == 'none'
    assert inventory['canPrepare'] is False
    assert inventory['preparationReasons'] == ['BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED']


def test_capacity_record_does_not_block_reboot_reclaim_while_pool_record_exists(host, tmp_path, monkeypatch):
    plugin, service, world = host
    _record_reboot_reclaim_state(tmp_path, world, CAPACITY_AND_POOL_RECORDS)
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                        'state': 'NEEDS_OFFLINE_PREPARATION'}]})

    inventory = plugin._writeback_inventory(HOST)

    assert inventory['poolGeneration'] == 'none'
    assert inventory['canPrepare'] is True
    assert 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED' not in inventory['preparationReasons']


@pytest.mark.parametrize('disksize, mm_stat, backing, swaps, reset', [
    ('0', '0 0 0 0 0 0 0 0 0', 'none', '', True),
    ('2978701312', '4096 74 12288 0 12288 0 0 0 0', 'none', '', False),
    ('0', '0 0 0 1073741824 0 0 0 0 0', 'none', '', False),
    ('0', '0 0 0 0 0 0 0 0 0', '/dev/vdb', '', False),
    ('0', '0 0 0 0 0 0 0 0 0', 'none', '/dev/zram0 partition 0 0 100\n', False)])
def test_the_zram_device_is_reset_only_without_size_limit_backing_or_swap(host, tmp_path, monkeypatch,
                                                                          disksize, mm_stat, backing, swaps, reset):
    plugin, service, world = host
    block = tmp_path / 'block' / 'zram0'
    block.mkdir(parents=True)
    (block / 'disksize').write_text(disksize + '\n')
    (block / 'mm_stat').write_text(mm_stat + '\n')
    (block / 'backing_dev').write_text(backing + '\n')
    (tmp_path / 'swaps').write_text('Filename\tType\tSize\tUsed\tPriority\n' + swaps)
    monkeypatch.setattr(plugin, 'SYS_BLOCK_PATH', str(tmp_path / 'block'))
    monkeypatch.setattr(plugin, 'PROC_SWAPS_PATH', str(tmp_path / 'swaps'))
    assert MemoryOptimizationPlugin._zram_device_reset(plugin) is reset


def test_an_earlier_agent_journal_is_moved_aside_on_start(tmp_path):
    operations = tmp_path / 'operations'
    (operations / 'drain').mkdir(parents=True)
    (operations / ('e' * 32 + '.json')).write_text('{}')
    (operations / 'active-control').write_text('e' * 32)
    (operations / 'applied-generation').write_text('4\n')
    (operations / '.host-control.flock').write_text('')
    plugin = MemoryOptimizationPlugin(service_call=FakeService())
    plugin.configure({'hostUuid': HOST, 'operationDir': str(operations)})
    plugin._retire_legacy_records()
    assert sorted(os.listdir(str(operations))) == ['.host-control.flock', 'applied-generation']
    legacy = [path for path in os.listdir(str(tmp_path)) if path.startswith('operations-legacy-')]
    assert len(legacy) == 1
    assert sorted(os.listdir(str(tmp_path / legacy[0]))) == sorted(['drain', 'e' * 32 + '.json', 'active-control'])
    assert plugin._applied_generation() == 4


def test_a_journal_that_cannot_be_moved_aside_does_not_stop_the_agent(tmp_path, monkeypatch):
    operations = tmp_path / 'operations'
    operations.mkdir()
    (operations / 'active-control').write_text('e' * 32)
    plugin = MemoryOptimizationPlugin(service_call=FakeService())
    plugin.configure({'hostUuid': HOST, 'operationDir': str(operations)})

    def refuse(source, target):
        raise OSError(30, 'Read-only file system')
    monkeypatch.setattr(module.shutil, 'move', refuse)
    plugin._retire_legacy_records()


@pytest.mark.parametrize('state, can_back, prepared', [
    ('NEEDS_OFFLINE_PREPARATION', True, False), ('PREPARED', True, True), ('ACTIVE', True, True),
    ('INELIGIBLE', False, False), ('DISCONNECTED', False, False), ('IDENTITY_MISMATCH', False, False)])
def test_a_candidate_state_alone_decides_whether_it_backs_writeback(state, can_back, prepared):
    candidate = {'device': '/dev/vdb', 'state': state}
    assert backends.eligible(candidate) is can_back
    assert backends.writeback_ready(candidate) is prepared
    if state == 'NEEDS_OFFLINE_PREPARATION':
        return
    inventory = {'observedAt': time.time(), 'candidates': [dict(candidate, identity='candidate:x', type='block')]}
    with pytest.raises(ValueError) as rejected:
        maintenance._canonical_candidate(inventory, 'candidate:x')
    assert str(rejected.value) == 'WRITEBACK_CANDIDATE_NOT_PREPARABLE'


@pytest.mark.parametrize('timestamp', ['NaN', 'Infinity', '-Infinity', float('nan'), float('inf'), float('-inf')])
def test_writeback_inventory_rejects_non_finite_observation_time(timestamp):
    inventory = {'observedAt': timestamp, 'candidates': []}

    with pytest.raises(ValueError, match='WRITEBACK_INVENTORY_TIMESTAMP_REQUIRED'):
        maintenance._canonical_candidate(inventory, 'candidate:' + 'a' * 64)


@pytest.mark.parametrize('partition', [False, True])
def test_a_maintenance_request_digests_the_device_stack_as_the_service_does(partition):
    import hashlib
    disk = '/sys/devices/pci0000:00/0000:00:1d.0/nvme/nvme0/nvme0n1'
    sysfs = {'259:0': (disk, 101), '259:3': (disk + '/nvme0n1p3', 103)}
    major_minor = '259:3' if partition else '259:0'
    device = '/dev/nvme0n1p3' if partition else '/dev/nvme0n1'
    candidate_id = 'candidate:' + 'c' * 64
    stable = {'boot_id': 'boot', 'device': device, 'major_minor': major_minor, 'capacity_bytes': 1 << 30,
              'sysfs_path': sysfs[major_minor][0], 'sysfs_inode': str(sysfs[major_minor][1]),
              'rdev': 66307, 'node_inode': 900}
    inventory = {'observedAt': time.time(), 'hostBootId': 'boot', 'candidates': [{
        'identity': candidate_id, 'type': 'block', 'state': 'NEEDS_OFFLINE_PREPARATION',
        'host_boot_id': 'boot', 'capacity_bytes': 1 << 30, 'stable_identity': stable}]}

    class Filesystem(object):
        def realpath(self, path):
            return sysfs[path[len('/sys/dev/block/'):]][0]

        def stat(self, path):
            return SimpleNamespace(st_ino=next(ino for real, ino in sysfs.values() if real == path))

        def exists(self, path):
            return path == disk + '/nvme0n1p3/partition'

        def read(self, path):
            assert path == disk + '/dev'
            return '259:0\n'

        def listdir(self, path):
            assert path == disk + '/slaves'
            return []

    def runner(argv, timeout=5):
        raise AssertionError(argv)

    request = maintenance.build_backend_maintenance_request(inventory, {
        'requestId': 'backend-1', 'candidateId': candidate_id, 'expectedHostBootId': 'boot',
        'expectedPoolGeneration': 'none', 'backendCapacityBytes': 1 << 30, 'resetConfirmed': True},
        filesystem=Filesystem(), runner=runner)
    # The service hashes each device's own line, then a partition's disk digest, else its slaves' digests.
    expected = hashlib.sha256(('259:0:%s:101\n' % disk).encode('utf-8')).hexdigest()
    if partition:
        expected = hashlib.sha256(('259:3:%s/nvme0n1p3:103\n' % disk + expected).encode('utf-8')).hexdigest()
    target = request['target_identity']
    assert target['stack_sha256'] == expected
    assert (target['canonical_device'], target['sysfs_inode']) == (device, sysfs[major_minor][1])


def test_a_unit_systemd_cannot_report_is_unknown_and_logged(host, monkeypatch):
    plugin, service, world = host
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)

    def timeout(argv, seconds):
        raise RuntimeError('BOUNDED_COMMAND_TIMEOUT')
    monkeypatch.setattr(plugin, '_bounded_command_output', staticmethod(timeout))
    assert MemoryOptimizationPlugin._service_unit_state(plugin) == 'unknown'
    assert 'BOUNDED_COMMAND_TIMEOUT' in logger.error.call_args[0][0]


def test_libvirt_that_cannot_be_reached_leaves_the_vm_inventory_incomplete(host, monkeypatch):
    plugin, service, world = host
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)

    def refused(uri):
        raise Exception('Failed to connect socket to /var/run/libvirt/libvirt-sock-ro')
    monkeypatch.setitem(sys.modules, 'libvirt', SimpleNamespace(openReadOnly=refused))
    assert plugin._complete_vm_inventory({}) == ({}, False)
    assert 'libvirt-sock-ro' in logger.error.call_args[0][0]


def test_an_unreadable_backend_service_is_reported_and_logged_but_a_bug_is_not_hidden(host, monkeypatch):
    plugin, service, world = host
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'device': '/dev/vdb', 'state': 'NEEDS_OFFLINE_PREPARATION'}]})
    failure = [IOError('memory service socket closed')]

    def call(action, payload):
        if action == 'backend-view':
            raise failure[0]
        return service(action, payload)
    monkeypatch.setattr(plugin, 'service_call', call)
    inventory = plugin._writeback_inventory(HOST)
    assert 'BACKEND_SERVICE_OBSERVATION_UNAVAILABLE' in inventory['reasons']
    assert 'socket closed' in logger.error.call_args[0][0]

    failure[0] = KeyError('a bug in the agent')
    with pytest.raises(KeyError):
        plugin._writeback_inventory(HOST)


@pytest.mark.parametrize('observation', [
    ('ioerror', IOError),
    ('oserror', OSError),
    ('missing-host-zram', {'backend_resource': {}}),
    ('missing-pool-generation', {'backend_resource': {}, 'host_zram': {}})])
def test_active_service_without_observed_pool_generation_cannot_prepare_a_backend(host, monkeypatch, observation):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_previous_backend_device', lambda: None)
    monkeypatch.setattr(module, 'probe_writeback_backends', lambda host_uuid, backend, config: {
        'candidates': [{'identity': 'candidate:' + 'd' * 64, 'device': '/dev/vdb',
                        'state': 'NEEDS_OFFLINE_PREPARATION'}]})

    def call(action, payload):
        if action == 'status':
            if isinstance(observation[1], type) and issubclass(observation[1], IOError):
                raise observation[1]('memory service status unavailable')
            return dict(observation[1])
        return service(action, payload)
    monkeypatch.setattr(plugin, 'service_call', call)

    inventory = plugin._writeback_inventory(HOST)
    assert inventory['poolGeneration'] is None, inventory
    assert inventory['canPrepare'] is False, inventory
    assert 'POOL_GENERATION_UNKNOWN' in inventory['preparationReasons'], inventory

    command = {'hostUuid': HOST, 'action': 'prepare', 'generation': 4,
               'candidateId': 'candidate:' + 'd' * 64, 'operationUuid': OPERATION,
               'expectedHostBootId': 'boot', 'expectedPoolGeneration': 'none',
               'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    assert result['status'] == 'Failed' and result['reasonCode'] == 'POOL_GENERATION_UNKNOWN', result
    assert world['started'] == []


def test_a_service_switch_is_named_not_a_bare_boolean(host):
    plugin, service, world = host
    cpu = {'efficiency_enabled': True}
    plugin._set_efficiency(cpu, module.EfficiencyMode.DISABLED)
    assert cpu['efficiency_enabled'] is False and service.efficiency is False
    calls = len(service.calls)
    for wrong in (True, False, 'enabled', 'disabled', module.WritebackMode.ENABLED):
        with pytest.raises(ValueError):
            plugin._set_efficiency(cpu, wrong)
    for wrong in (True, False, 'enabled', 'disabled', module.EfficiencyMode.ENABLED):
        with pytest.raises(ValueError):
            plugin._set_writeback(wrong)
    assert len(service.calls) == calls, 'a refused switch changes nothing on the service'
    assert cpu['efficiency_enabled'] is False


def test_a_stored_drain_reason_only_replaces_its_own_activation_fence(host):
    plugin, service, world = host
    reason = 'MAINTENANCE_RESTORE_RESERVE_OR_NATIVE_QUALIFICATION'
    plugin._record_maintenance_block(7, reason)

    assert plugin._blocked_reason(7, 'MAINTENANCE_BLOCKS_ACTIVATION') == reason
    assert plugin._blocked_reason(7, 'WAITING_FOR_POOL') == reason
    assert plugin._blocked_reason(7, 'DRAINING') == 'DRAINING'
    assert plugin._blocked_reason(8, 'WAITING_FOR_POOL') == 'WAITING_FOR_POOL'
    assert plugin._blocked_reason(8, 'MAINTENANCE_BLOCKS_ACTIVATION') == 'MAINTENANCE_BLOCKS_ACTIVATION'


def test_apply_retry_keeps_the_reason_for_a_blocked_activation(host):
    plugin, service, world = host
    reason = 'MAINTENANCE_RESTORE_RESERVE_OR_NATIVE_QUALIFICATION'
    plugin._record_maintenance_block(7, reason)
    service.pool, service.maintenance = None, True
    world['drained'] = {'state': 'NOT_DRAINED'}

    result = apply(plugin, 7, desired())

    assert result['status'] == 'Failed' and result['reasonCode'] == reason, result
    assert world['unit'] == 'inactive'


def test_a_drain_refused_before_the_service_restarted_is_reported_at_once(host):
    plugin, service, world = host
    reason = 'MAINTENANCE_RESTORE_RESERVE_OR_NATIVE_QUALIFICATION'
    unit = 'zstack-memory-drain-7'
    # The drain of the lowered RAM limit failed; the service started again and is still observing.
    world['executors'][unit] = ('exited', 1)
    executors = os.path.join(plugin.operation_dir, 'executors')
    os.makedirs(executors)
    with open(os.path.join(executors, unit + '.stderr'), 'w') as stream:
        json.dump({'error': reason + ': reserve not restorable'}, stream)
    service.pool, service.pool_reason = None, 'NO_QUALIFIED_MANAGED_POOL: STARTUP_OBSERVATION_IN_PROGRESS'

    result = apply(plugin, 7, desired())

    assert result['status'] == 'Failed' and result['reasonCode'] == reason, result
    assert plugin._maintenance_block(7) == {'generation': 7, 'reason': reason}
    assert unit not in world['executors'] and world['started'] == []
    # Without a refused drain of this generation the Host waits for its pool as before.
    assert apply(plugin, 8, desired())['reasonCode'] == 'WAITING_FOR_POOL'


def test_a_drain_refused_for_memory_keeps_its_amounts_while_it_is_retried(host):
    plugin, service, world = host
    reason = 'INSUFFICIENT_MEMORY_FOR_SWAPOFF: available=747446272 required=5368709120'
    unit = 'zstack-memory-drain-7'
    world['executors'][unit] = ('exited', 1)
    executors = os.path.join(plugin.operation_dir, 'executors')
    os.makedirs(executors)
    with open(os.path.join(executors, unit + '.stderr'), 'w') as stream:
        json.dump({'error': reason}, stream)
    service.pool, service.pool_reason = None, 'NO_QUALIFIED_MANAGED_POOL: STARTUP_OBSERVATION_IN_PROGRESS'

    refused = apply(plugin, 7, desired())
    assert refused['status'] == 'Failed' and refused['reasonCode'] == reason, refused
    # The service started again and observes its pool before the next attempt.
    retried = apply(plugin, 7, desired())
    assert retried['status'] == 'Converging' and retried['reasonCode'] == reason, retried


def test_a_current_rejection_does_not_inherit_an_older_drain_reason(host, monkeypatch):
    plugin, service, world = host
    plugin._record_maintenance_block(7, 'OLD_DRAIN_REFUSAL')
    monkeypatch.setattr(plugin, '_converge', lambda desired, generation: (_ for _ in ()).throw(Rejected('CURRENT_REJECTION')))

    result = apply(plugin, 7, desired())

    assert result['status'] == 'Failed'
    assert result['reasonCode'] == 'CURRENT_REJECTION'


def test_a_newer_configuration_does_not_inherit_an_older_drain_refusal(host, monkeypatch):
    plugin, service, world = host
    plugin._record_maintenance_block(7, 'MAINTENANCE_RESTORE_RESERVE_OR_NATIVE_QUALIFICATION')
    service.pool = None
    result = apply(plugin, 8, desired())
    assert result['reasonCode'] == 'WAITING_FOR_POOL', result
    assert plugin._maintenance_block(7) is None
    plugin._record_maintenance_block(8, 'X_REASON')
    service.pool = POOL
    assert apply(plugin, 8, desired())['status'] == 'Succeeded'
    assert plugin._maintenance_block(7) is None


def test_the_drain_refusal_record_is_kept_when_the_agent_starts(tmp_path):
    operations = tmp_path / 'operations'
    operations.mkdir()
    (operations / 'maintenance-block').write_text('{}')
    plugin = MemoryOptimizationPlugin(service_call=FakeService())
    plugin.configure({'hostUuid': HOST, 'operationDir': str(operations)})
    plugin._retire_legacy_records()
    assert os.listdir(str(operations)) == ['maintenance-block']


def test_a_corrupt_drain_refusal_record_is_unknown_not_absent(host, tmp_path, monkeypatch):
    plugin, service, world = host
    path = os.path.join(plugin.operation_dir, plugin.MAINTENANCE_BLOCK)
    os.makedirs(plugin.operation_dir, exist_ok=True)
    with open(path, 'w') as stream:
        stream.write('{')
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)

    with pytest.raises(Converging, match='MAINTENANCE_BLOCK_STATE_UNKNOWN'):
        plugin._maintenance_block(7)
    message = logger.error.call_args[0][0]
    assert HOST in message and path in message and '(parse)' in message and 'generation 7' in message


def test_an_unreadable_drain_refusal_record_is_unknown_not_absent(host, monkeypatch):
    plugin, service, world = host
    real_open = open

    def unreadable(path, *args, **kwargs):
        if path == os.path.join(plugin.operation_dir, plugin.MAINTENANCE_BLOCK):
            raise IOError(errno.EACCES, 'permission denied')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(module, 'open', unreadable, raising=False)
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)

    with pytest.raises(Converging, match='MAINTENANCE_BLOCK_STATE_UNKNOWN'):
        plugin._maintenance_block(7)
    message = logger.error.call_args[0][0]
    assert HOST in message and '(read)' in message and 'permission denied' in message and 'generation 7' in message
    assert os.path.join(plugin.operation_dir, plugin.MAINTENANCE_BLOCK) in message


def test_a_drain_refusal_record_write_failure_is_reported(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_atomic_write', lambda *args: (_ for _ in ()).throw(IOError('read-only')))
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)

    with pytest.raises(Rejected, match='MAINTENANCE_BLOCK_RECORD_FAILED'):
        plugin._record_maintenance_block(7, 'DRAIN_REFUSED')
    message = logger.error.call_args[0][0]
    assert HOST in message and 'generation 7' in message and '(write)' in message and 'read-only' in message
    assert os.path.join(plugin.operation_dir, plugin.MAINTENANCE_BLOCK) in message


def test_a_drain_refusal_record_clear_failure_is_reported(host, tmp_path, monkeypatch):
    plugin, service, world = host
    path = os.path.join(plugin.operation_dir, plugin.MAINTENANCE_BLOCK)
    os.makedirs(plugin.operation_dir, exist_ok=True)
    with open(path, 'w') as stream:
        stream.write('{}')
    real_remove = os.remove

    def unremovable(candidate):
        if candidate == path:
            raise OSError(errno.EACCES, 'permission denied')
        return real_remove(candidate)

    monkeypatch.setattr(module.os, 'remove', unremovable)
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)

    with pytest.raises(Rejected, match='MAINTENANCE_BLOCK_RECORD_FAILED'):
        plugin._clear_maintenance_block(7)
    message = logger.error.call_args[0][0]
    assert HOST in message and path in message and 'generation 7' in message and '(clear)' in message


def test_a_failed_maintenance_block_clear_does_not_advance_applied_generation(host, monkeypatch):
    plugin, service, world = host
    plugin._record_applied_generation(6)
    plugin._record_maintenance_block(7, 'MAINTENANCE_BLOCKS_ACTIVATION')
    monkeypatch.setattr(plugin, '_converge', lambda desired_config, generation: None)
    monkeypatch.setattr(plugin, '_clear_maintenance_block',
                        lambda: (_ for _ in ()).throw(Rejected('MAINTENANCE_BLOCK_RECORD_FAILED')))

    result = apply(plugin, 7, desired())

    assert result['status'] == 'Failed', result
    assert plugin._applied_generation() == 6


@pytest.mark.parametrize('capabilities,cause', [
    ({'supported': True, 'ksm': True, 'zram': False, 'zramReasonCode': 'UNSUPPORTED_CGROUP_MEMORY', 'writeback': False},
     'UNSUPPORTED_CGROUP_MEMORY'),
    ({'supported': True, 'ksm': True, 'zram': True, 'zramReasonCode': None, 'writeback': False},
     'ZRAM_WRITEBACK_UNAVAILABLE'),
    ({'supported': False, 'reasonCode': 'UNSUPPORTED_OS_RELEASE', 'ksm': False, 'zram': False,
      'zramReasonCode': None, 'writeback': False}, 'UNSUPPORTED_OS_RELEASE'),
])
def test_a_host_without_writeback_reports_why_instead_of_failing_the_query(host, monkeypatch, capabilities, cause):
    plugin, service, world = host
    world['unit'] = 'absent'
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: dict(capabilities))
    monkeypatch.setattr(plugin, '_receipt', lambda kind: {'stage': 'NOT_STARTED'})
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({'hostUuid': HOST})}))
    assert result['success'] is True and result['status'] == 'Succeeded'
    state = result['state']
    assert (state['hostUuid'], state['status'], state['candidates']) == (HOST, 'UNSUPPORTED', [])
    assert state['reasons'] == ['WRITEBACK_UNSUPPORTED', cause] and state['preparationReasons'] == state['reasons']
    prepare = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({
        'hostUuid': HOST, 'action': 'prepare', 'generation': 1, 'operationUuid': OPERATION})}))
    assert (prepare['success'], prepare['reasonCode']) == (False, 'WRITEBACK_UNSUPPORTED')
    assert service.actions() == []


def test_a_host_with_writeback_still_lists_its_disks(host, monkeypatch):
    plugin, _, _ = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {'supported': True, 'ksm': True, 'zram': True, 'writeback': True})
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {'hostUuid': host_uuid, 'status': 'AVAILABLE'})
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({'hostUuid': HOST})}))
    assert result['state'] == {'hostUuid': HOST, 'status': 'AVAILABLE'}


@pytest.mark.parametrize('executor,receipt_request,generation,evidence,failed', [
    (('exited', 1), 'backend-4-0123456789abcdef', 5, None, 'FAILED_BEFORE_CHANGE'),
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'other-printed', 'FAILED_BEFORE_CHANGE'),
    (('running', None), 'backend-4-0123456789abcdef', 5, None, None),
    (('exited', 1), 'backend-5-0123456789abcdef', 5, None, None),
    (('exited', 1), 'backend-4-0123456789abcdef', None, None, None),
    (('exited', 0), 'backend-4-0123456789abcdef', 5, None, None),
    # It got past its checks and exited non-zero without a receipt left: it failed, with the disk to review.
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'state', 'FAILED_REQUIRES_REVIEW'),
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'printed', 'FAILED_REQUIRES_REVIEW'),
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'unknown', None),
    # The receipt changed after the inventory snapshot; the decision re-reads it under the host lock.
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'receipt-changed', None),
    # A resent prepare for this request waits for the host lock.
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'in-flight', None),
    # A printed receipt that cannot be read or parsed may be this request's.
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'unreadable', None),
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'corrupt', None),
    (('exited', 1), 'backend-4-0123456789abcdef', 5, 'undecodable', None),
])
def test_query_reports_how_an_interrupted_preparation_without_a_receipt_failed(host, monkeypatch, tmp_path, executor,
                                                                              receipt_request, generation, evidence,
                                                                              failed):
    plugin, _, world = host
    unit = 'zstack-memory-backend-backend-5-0123456789abcdef'
    world['executors'][unit] = executor
    state_dir = str(tmp_path / 'state')
    if evidence == 'unknown':
        # A damaged service configuration leaves the state directory unknown.
        def unreadable_config():
            raise ValueError('config is not JSON')
        monkeypatch.setattr(plugin, '_read_service_config', unreadable_config)
    else:
        monkeypatch.setattr(plugin, '_service_state_dir', lambda: state_dir)
    executors = os.path.join(plugin.operation_dir, 'executors')
    os.makedirs(executors)
    with open(os.path.join(executors, '%s.stderr' % unit), 'w') as stream:
        json.dump({'error': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED: leftover pool evidence'}, stream)
    printed = {'printed': 'backend-5-0123456789abcdef', 'other-printed': 'backend-4-0123456789abcdef'}
    printed_path = os.path.join(executors, '%s.receipt' % unit)
    with open(printed_path, 'w') as stream:
        if evidence in printed:
            json.dump({'request_id': printed[evidence], 'stage': 'ARCHIVED'}, stream)
        elif evidence == 'corrupt':
            stream.write('{"request_id": "backend-5-')
    if evidence == 'undecodable':
        with open(printed_path, 'wb') as stream:
            stream.write(b'\xff\xfe{"request_id": "backend-5-0123456789abcdef"}')
    if evidence == 'unreadable':
        def guarded_open(path, *args):
            if path == printed_path:
                raise IOError(errno.EACCES, 'denied', path)
            return open(path, *args)
        monkeypatch.setattr(module, 'open', guarded_open, raising=False)
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)
    if evidence == 'state':
        os.makedirs(os.path.join(state_dir, 'backend-maintenance', 'backend-5-0123456789abcdef'))
    receipt = {'request_id': receipt_request, 'stage': 'APPLIED', 'host_boot_id': 'boot'}
    current = dict(receipt, request_id='backend-5-0123456789abcdef') if evidence == 'receipt-changed' else receipt
    monkeypatch.setattr(plugin, '_receipt', lambda kind: dict(current))
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'bootId': 'boot', 'status': 'AVAILABLE', 'maintenance': dict(receipt)})
    command = {'hostUuid': HOST, 'operationUuid': OPERATION}
    if generation is not None:
        command['generation'] = generation

    if evidence == 'in-flight':
        with plugin._preparing('backend-5-0123456789abcdef'):
            result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))
    else:
        result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    assert result['status'] == 'Succeeded' and result['state']['hostUuid'] == HOST
    expected = {'request_id': 'backend-5-0123456789abcdef', 'stage': failed,
                'reason': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED', 'host_boot_id': 'boot'}
    assert result['state']['maintenance'] == (expected if failed else receipt)
    # The answer is recorded before it is given, so a later prepare for this request is refused.
    assert os.path.exists(os.path.join(executors, unit + '.refused')) is bool(failed)
    # The exited unit is neither reset nor started again.
    assert world['executors'][unit] == executor and world['started'] == []
    if evidence in ('unreadable', 'corrupt', 'undecodable'):
        message = logger.error.call_args[0][0]
        assert HOST in message and 'backend-5-0123456789abcdef' in message and printed_path in message
    elif evidence == 'unknown':
        # Without the service state directory nothing is concluded, and the log says why.
        message = logger.error.call_args[0][0]
        assert HOST in message and 'backend-5-0123456789abcdef' in message and plugin.zram_config_path in message
        assert 'config is not JSON' in logger.warn.call_args[0][0]
    else:
        assert not logger.error.called


NOT_STARTED = ('FAILED_BEFORE_CHANGE', 'BACKEND_PREPARATION_NOT_STARTED')


@pytest.mark.parametrize('receipt_request,in_flight,evidence,failed', [
    ('backend-4-0123456789abcdef', False, None, NOT_STARTED),
    ('backend-4-0123456789abcdef', True, None, None),
    ('backend-5-0123456789abcdef', False, None, None),
    # The Agent wrote the executor's request, but no executor got as far as its request directory:
    # the launch failed, the Host rebooted first, or the executor was refused and its unit cleared.
    ('backend-4-0123456789abcdef', False, 'request', NOT_STARTED),
    ('backend-4-0123456789abcdef', False, 'refused-executor',
     ('FAILED_BEFORE_CHANGE', 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED')),
    # An executor got past its checks. Launched in an earlier boot it cannot go on; in this boot it may.
    ('backend-4-0123456789abcdef', False, 'earlier-boot',
     ('FAILED_REQUIRES_REVIEW', 'BACKEND_MAINTENANCE_BOOT_ID_MISMATCH')),
    ('backend-4-0123456789abcdef', False, 'this-boot', None),
    ('backend-4-0123456789abcdef', False, 'state', None),
    ('backend-4-0123456789abcdef', False, 'unknown', None),
    ('backend-4-0123456789abcdef', False, 'unreadable', None),
    ('backend-4-0123456789abcdef', False, 'lock', None),
    # The executor's request cannot be read: which boot it was made for is not known.
    ('backend-4-0123456789abcdef', False, 'request-unreadable', None),
    ('backend-4-0123456789abcdef', False, 'request-corrupt', None),
    # The service was removed with its configuration after the request was launched.
    ('backend-4-0123456789abcdef', False, 'removed-printed', None),
    ('backend-4-0123456789abcdef', False, 'removed-launched', None),
])
def test_query_reports_how_a_preparation_without_an_executor_ended(host, monkeypatch, tmp_path, receipt_request,
                                                                   in_flight, evidence, failed):
    plugin, _, world = host
    unit = 'zstack-memory-backend-backend-5-0123456789abcdef'
    state_dir = str(tmp_path / 'state')
    removed = evidence.startswith('removed') if evidence else False
    monkeypatch.setattr(plugin, '_service_state_dir', lambda: None if evidence == 'unknown' or removed else state_dir)
    if removed:
        monkeypatch.setattr(plugin, '_managed_service_installed', lambda: False)
        plugin.service_binary = str(tmp_path / 'removed' / 'zram-efficiency')
    launched = {'request': 'boot', 'refused-executor': 'boot', 'earlier-boot': 'earlier-boot', 'this-boot': 'boot',
                'request-unreadable': 'earlier-boot', 'request-corrupt': 'earlier-boot',
                'removed-printed': 'boot', 'removed-launched': 'boot'}
    request_path = os.path.join(plugin.operation_dir, 'executors', unit + '.request')
    if evidence in launched:
        # A launch writes the executor's request, with the boot it is made for, before systemd-run.
        os.makedirs(os.path.join(plugin.operation_dir, 'executors'))
        with open(os.path.join(plugin.operation_dir, 'executors', unit + '.request'), 'w') as stream:
            json.dump({'request_id': 'backend-5-0123456789abcdef', 'expected_host_boot_id': launched[evidence]},
                      stream)
    if evidence == 'refused-executor':
        with open(os.path.join(plugin.operation_dir, 'executors', unit + '.stderr'), 'w') as stream:
            json.dump({'error': 'BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED: leftover pool evidence'}, stream)
    if evidence == 'removed-printed':
        with open(os.path.join(plugin.operation_dir, 'executors', unit + '.receipt'), 'w') as stream:
            json.dump({'request_id': 'backend-5-0123456789abcdef', 'stage': 'ARCHIVED'}, stream)
    if evidence == 'request-corrupt':
        with open(request_path, 'w') as stream:
            stream.write('{"expected_host_boot_id": "earl')
    elif evidence == 'request-unreadable':
        def guarded_open(path, *args):
            if path == request_path:
                raise IOError(errno.EACCES, 'denied', path)
            return open(path, *args)
        monkeypatch.setattr(module, 'open', guarded_open, raising=False)
    if evidence in ('state', 'earlier-boot', 'this-boot', 'request-unreadable', 'request-corrupt'):
        os.makedirs(os.path.join(state_dir, 'backend-maintenance', 'backend-5-0123456789abcdef'))
    elif evidence == 'unreadable':
        # A path that cannot be checked is not proof that nothing was launched.
        def lstat(path):
            raise OSError(errno.EACCES, 'denied', path)
        monkeypatch.setattr(module.os, 'lstat', lstat)
    elif evidence == 'lock':
        def host_lock(wait_seconds=None):
            raise OSError(errno.EROFS, 'read-only', 'lock')
        monkeypatch.setattr(plugin, '_host_lock', host_lock)
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)
    receipt = {'request_id': receipt_request, 'stage': 'APPLIED', 'host_boot_id': 'boot'}
    monkeypatch.setattr(plugin, '_receipt', lambda kind: dict(receipt))
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'bootId': 'boot', 'status': 'AVAILABLE', 'maintenance': dict(receipt)})
    command = {'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 5}

    def query():
        return json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    if in_flight:
        # A prepare for this request already reached the Agent and waits for the host lock.
        with plugin._preparing('backend-5-0123456789abcdef'):
            result = query()
    else:
        result = query()

    assert result['status'] == 'Succeeded'
    assert result['state']['maintenance'] == ({'request_id': 'backend-5-0123456789abcdef', 'stage': failed[0],
                                               'reason': failed[1], 'host_boot_id': 'boot'} if failed else receipt)
    assert world['started'] == []
    assert os.path.exists(os.path.join(plugin.operation_dir, 'executors', unit + '.refused')) is bool(failed)
    if evidence in ('lock', 'unreadable'):
        message = logger.error.call_args[0][0]
        assert HOST in message and 'backend-5-0123456789abcdef' in message
        assert ('(host lock)' in message and 'read-only' in message if evidence == 'lock'
                else '(evidence read %s' % state_dir in message and 'denied' in message)
    elif evidence in ('request-unreadable', 'request-corrupt', 'removed-launched'):
        # The log names the file that left the request unconfirmed.
        message = logger.error.call_args[0][0]
        assert HOST in message and 'backend-5-0123456789abcdef' in message and request_path in message
    elif evidence == 'removed-printed':
        assert not logger.error.called


@pytest.mark.parametrize('executor,reason', [
    (None, 'BACKEND_PREPARATION_NOT_STARTED'),
    (('exited', 1), 'BACKEND_MAINTENANCE_FAILED'),
])
def test_a_prepare_arriving_after_the_failed_before_change_answer_never_starts(host, monkeypatch, tmp_path,
                                                                             executor, reason):
    plugin, _, world = host
    unit = 'zstack-memory-backend-backend-5-0123456789abcdef'
    if executor:
        world['executors'][unit] = executor
    monkeypatch.setattr(plugin, '_service_state_dir', lambda: str(tmp_path / 'state'))
    receipt = {'request_id': 'backend-4-0123456789abcdef', 'stage': 'APPLIED', 'host_boot_id': 'boot'}
    monkeypatch.setattr(plugin, '_receipt', lambda kind: dict(receipt))
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'bootId': plugin._current_boot_id(), 'status': 'AVAILABLE',
        'maintenance': dict(receipt)})
    command = {'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 5}

    def call(body):
        return json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(body)}))

    prepare = dict(command, action='prepare', candidateId='candidate:' + 'a' * 64, expectedHostBootId='boot',
                   expectedPoolGeneration='none', backendCapacityBytes=1 << 30, resetConfirmed=True)

    first = call(command)['state']['maintenance']
    assert (first['stage'], first['reason'], first['host_boot_id']) == ('FAILED_BEFORE_CHANGE', reason, 'boot')
    for _ in range(2):
        # A late or resent prepare is refused for the recorded reason; it neither retires the exited unit
        # nor starts a new one.
        assert (call(prepare)['success'], call(prepare)['reasonCode']) == (False, reason)
        assert world['executors'].get(unit) == executor and world['started'] == []
    # The Host reboots before the management node closes the task; the exited unit is gone with it.
    monkeypatch.setattr(plugin, '_current_boot_id', lambda: 'later-boot')
    world['executors'].pop(unit, None)
    # The record still refuses this request, so the answer holds in the boot the query is made in.
    again = call(command)['state']
    assert again['maintenance'] == dict(first, host_boot_id='later-boot')
    assert again['maintenance']['host_boot_id'] == again['bootId']
    assert call(prepare)['reasonCode'] == reason and world['started'] == []


@pytest.mark.parametrize('damage', [b'\xff\xfe{', b'{"request_id": "backend-5-', b'{"reason": "BACKEND_TARGET_CHANGED"}'])
def test_a_damaged_refusal_record_still_refuses_but_does_not_say_the_request_never_started(host, monkeypatch,
                                                                                          damage):
    plugin, _, world = host
    unit = 'zstack-memory-backend-backend-5-0123456789abcdef'
    path = os.path.join(plugin.operation_dir, 'executors', unit + '.refused')
    # The request had got past its executor's checks before it failed.
    plugin._record_backend_refusal('backend-5-0123456789abcdef', 'FAILED_REQUIRES_REVIEW', 'BACKEND_TARGET_CHANGED')
    with open(path, 'wb') as stream:
        stream.write(damage)
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)
    prepare = {'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 5, 'action': 'prepare',
               'candidateId': 'candidate:' + 'a' * 64, 'expectedHostBootId': 'boot',
               'expectedPoolGeneration': 'none', 'backendCapacityBytes': 1 << 30, 'resetConfirmed': True}
    for _ in range(2):
        reply = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(prepare)}))
        assert reply['success'] is False and reply['reasonCode'] in ('BACKEND_MAINTENANCE_FAILED',
                                                                     'BACKEND_TARGET_CHANGED')
        assert world['started'] == []
    # The query cannot tell how the request ended, so it reports no outcome and the request stays unconfirmed.
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {'hostUuid': host_uuid, 'bootId': 'boot'})
    query = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({
        'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 5})}))
    assert query['status'] == 'Succeeded' and 'maintenance' not in query['state'], query
    message = logger.error.call_args[0][0]
    assert HOST in message and 'backend-5-0123456789abcdef' in message and path in message


@pytest.mark.parametrize('stage, receipt_request, obstacle, finished', [
    ('AWAITING_SERVICE_READBACK', 'backend-5-0123456789abcdef', None, True),
    ('FINALIZING', 'backend-5-0123456789abcdef', None, True),
    # A prepare for the request is on its way to do the same.
    ('AWAITING_SERVICE_READBACK', 'backend-5-0123456789abcdef', 'in-flight', False),
    ('AWAITING_SERVICE_READBACK', 'backend-5-0123456789abcdef', 'unstartable', False),
    # Its executor is still at work.
    ('RESET_VERIFIED', 'backend-5-0123456789abcdef', None, False),
    # A preparation the query does not name, and one of an earlier boot, are not the query's to finish.
    ('AWAITING_SERVICE_READBACK', 'backend-4-0123456789abcdef', None, False),
    ('AWAITING_SERVICE_READBACK', 'backend-5-0123456789abcdef', 'earlier-boot', False),
])
def test_a_takeover_query_finishes_the_preparation_only_the_agent_can_finish(host, monkeypatch, stage,
                                                                           receipt_request, obstacle, finished):
    plugin, service, world = host
    world['unit'] = 'inactive'
    world['executors']['zstack-memory-backend-backend-5-0123456789abcdef'] = (
        ('running', None) if stage == 'RESET_VERIFIED' else ('exited', 0))
    awaiting_readback(service, receipt_request, stage)
    if obstacle == 'earlier-boot':
        service.receipts['backend']['host_boot_id'] = 'earlier-boot'
    elif obstacle == 'unstartable':
        monkeypatch.setattr(plugin, '_bounded_command_output', staticmethod(lambda argv, timeout: ''))
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'bootId': 'boot', 'status': 'AVAILABLE', 'maintenance': plugin._receipt('backend')})
    command = {'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 5}

    def query():
        return json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps(command)}))

    if obstacle == 'in-flight':
        with plugin._preparing('backend-5-0123456789abcdef'):
            result = query()
    else:
        result = query()
    # No prepare is resent after a takeover, so the query starts the service and finalizes; what it reports
    # is the receipt after that.
    assert result['status'] == 'Succeeded'
    assert result['state']['maintenance'] == dict(service.receipts['backend'])
    assert (service.receipts['backend']['stage'] == 'APPLIED') is finished
    assert ('backend-maintenance-finalize' in service.actions()) is finished
    assert (world['unit'] == 'active') is finished and world['started'] == []


@pytest.mark.parametrize('executor, reason', [(('exited', 1), 'BACKEND_TARGET_CHANGED'),
                                              (None, 'BACKEND_MAINTENANCE_REQUIRES_REVIEW')])
def test_a_takeover_query_ends_the_preparation_its_executor_abandoned(host, monkeypatch, executor, reason):
    plugin, service, world = host
    request_id = 'backend-20-' + OPERATION[:16]
    unit = 'zstack-memory-backend-' + request_id
    world['unit'] = 'inactive'
    # The executor changed the disk and stopped in this boot at a stage only it advances.
    service.receipts['backend'] = applied_backend_receipt(request_id, stage='RESET_VERIFIED')
    executors = os.path.join(plugin.operation_dir, 'executors')
    os.makedirs(executors)
    if executor:
        world['executors'][unit] = executor
        with open(os.path.join(executors, unit + '.stderr'), 'w') as stream:
            json.dump({'error': 'BACKEND_TARGET_CHANGED: the disk changed'}, stream)
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: {
        'hostUuid': host_uuid, 'bootId': 'boot', 'status': 'AVAILABLE', 'maintenance': plugin._receipt('backend')})

    def query():
        return json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({
            'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 20})}))

    ended = {'request_id': request_id, 'stage': 'FAILED_REQUIRES_REVIEW', 'reason': reason, 'host_boot_id': 'boot'}
    for _ in range(2):
        result = query()
        assert result['status'] == 'Succeeded' and result['state']['maintenance'] == ended, result
    assert os.path.exists(os.path.join(executors, unit + '.refused'))
    # A late prepare of the same request is refused for that reason and does not run its executor again.
    late = prepare(plugin)
    assert (late['success'], late['reasonCode']) == (False, reason)
    assert world['started'] == [] and world['executors'].get(unit) == executor
    assert service.receipts['backend']['stage'] == 'RESET_VERIFIED'


def test_a_host_without_writeback_still_reports_how_the_named_preparation_ended(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {'supported': False,
                                                                  'reasonCode': 'UNSUPPORTED_OS_RELEASE'})
    monkeypatch.setattr(plugin, '_writeback_inventory', lambda host_uuid: pytest.fail('no disk list on this Host'))
    service.receipts['backend'] = applied_backend_receipt('backend-6-0123456789abcdef')

    def query(generation):
        return json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({
            'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': generation})}))['state']

    never_started = query(5)
    assert (never_started['status'], never_started['bootId']) == ('UNSUPPORTED', 'boot')
    assert never_started['maintenance'] == {'request_id': 'backend-5-0123456789abcdef', 'host_boot_id': 'boot',
                                            'stage': 'FAILED_BEFORE_CHANGE',
                                            'reason': 'BACKEND_PREPARATION_NOT_STARTED'}
    # A request with a receipt of its own is reported with it.
    assert query(6)['maintenance'] == service.receipts['backend']


@pytest.mark.parametrize('service_state', ['not-installed', 'receipt-unreadable'])
def test_a_host_without_writeback_answers_the_query_also_without_a_readable_receipt(host, tmp_path, monkeypatch,
                                                                                   service_state):
    plugin, service, world = host
    world['unit'] = 'absent'
    monkeypatch.setattr(plugin, 'discover_capabilities', lambda: {'supported': False,
                                                                  'reasonCode': 'UNSUPPORTED_OS_RELEASE'})
    if service_state == 'not-installed':
        # An unsupported Host usually has neither the service's unit, its binary nor its configuration.
        plugin.service_binary = str(tmp_path / 'not-installed' / 'zram-efficiency')
        os.remove(plugin.zram_config_path)
        monkeypatch.setattr(plugin, '_managed_service_installed', lambda: False)
        monkeypatch.setattr(plugin, '_receipt', MemoryOptimizationPlugin._receipt.__get__(plugin))
    else:
        def unreadable(kind):
            raise Converging('%s_MAINTENANCE_STATUS_UNKNOWN' % kind.upper())
        monkeypatch.setattr(plugin, '_receipt', unreadable)
    logger = Mock()
    monkeypatch.setattr(module, 'logger', logger)
    result = json.loads(plugin.writeback_backends({module.http.REQUEST_BODY: json.dumps({
        'hostUuid': HOST, 'operationUuid': OPERATION, 'generation': 5})}))
    assert result['status'] == 'Succeeded', result
    assert (result['state']['status'], result['state']['bootId']) == ('UNSUPPORTED', 'boot')
    refused = os.path.exists(os.path.join(plugin.operation_dir, 'executors',
                                          'zstack-memory-backend-backend-5-0123456789abcdef.refused'))
    if service_state == 'not-installed':
        # Without the service no executor ran and no receipt exists: the request never started.
        assert result['state']['maintenance'] == {'request_id': 'backend-5-0123456789abcdef', 'host_boot_id': 'boot',
                                                  'stage': 'FAILED_BEFORE_CHANGE',
                                                  'reason': 'BACKEND_PREPARATION_NOT_STARTED'}
        assert refused
    else:
        # Nothing is concluded about the request, but the query itself is answered.
        assert 'maintenance' not in result['state'] and not refused
        message = logger.error.call_args_list[0][0][0]
        assert HOST in message and 'backend-5-0123456789abcdef' in message
        assert 'BACKEND_MAINTENANCE_STATUS_UNKNOWN' in message


class FakeSwapDisks(object):
    def __init__(self, refuse=None, disk=None):
        self.calls, self.refuse, self.disk = [], refuse, disk

    def current(self):
        return self.disk

    def inventory(self):
        self.calls.append(('inventory',))
        return {'status': 'NOT_CONFIGURED'}

    def prepare(self, candidate_id, overwrite):
        self.calls.append(('prepare', candidate_id, overwrite))
        if self.refuse:
            raise memory_swap_disks.Rejected(self.refuse, {'devices': ['/dev/zram0']})
        return {'status': 'ACTIVE'}

    def disable(self):
        self.calls.append(('disable',))
        return {'status': 'NOT_CONFIGURED'}


def swap_disk_request(plugin, **command):
    command.setdefault('hostUuid', HOST)
    return json.loads(plugin.swap_disks({module.http.REQUEST_BODY: json.dumps(command)}))


@pytest.mark.parametrize('command,call,status', [
    ({}, ('inventory',), 'NOT_CONFIGURED'),
    ({'action': 'prepare', 'candidateId': 'candidate:x', 'overwrite': True}, ('prepare', 'candidate:x', True), 'ACTIVE'),
    ({'action': 'prepare', 'candidateId': 'candidate:x', 'overwrite': 'yes'}, ('prepare', 'candidate:x', False), 'ACTIVE'),
    ({'action': 'disable'}, ('disable',), 'NOT_CONFIGURED'),
])
def test_swap_disk_requests_reach_the_swap_disk_with_the_zram_service_stopped(host, monkeypatch, command, call, status):
    plugin, _, world = host
    world['unit'] = 'inactive'
    disks = FakeSwapDisks()
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)
    result = swap_disk_request(plugin, **command)
    assert result['success'] is True and result['state']['status'] == status and disks.calls == [call]
    if not command:
        assert 'swapDevices' not in result['state']


@pytest.mark.parametrize('swap_devices', [None, '', '/dev/nvme0n1p1|partition|1024|-2'])
def test_swap_disk_mutations_report_the_latest_swap_devices(host, monkeypatch, swap_devices):
    host_plugin = SimpleNamespace(get_swap_devices=lambda: swap_devices)
    monkeypatch.setitem(sys.modules, 'kvmagent.plugins.host_plugin', host_plugin)
    plugin, _, world = host
    world['unit'] = 'inactive'
    disks = FakeSwapDisks()
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)

    result = swap_disk_request(plugin, action='disable')

    assert result['success'] is True and result['status'] == 'Succeeded'
    assert result['state'].get('swapDevices') == swap_devices
    assert disks.calls == [('disable',)]


def test_swap_device_collection_failure_does_not_fail_a_completed_disk_operation(host, monkeypatch):
    host_plugin = SimpleNamespace(get_swap_devices=lambda: (_ for _ in ()).throw(IOError('proc swaps unavailable')))
    monkeypatch.setitem(sys.modules, 'kvmagent.plugins.host_plugin', host_plugin)
    plugin, _, world = host
    world['unit'] = 'inactive'
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: FakeSwapDisks())

    result = swap_disk_request(plugin, action='disable')

    assert result['success'] is True and result['status'] == 'Succeeded'
    assert result['state'].get('swapDevices') is None


def test_a_swap_disk_is_not_prepared_while_the_zram_service_runs(host, monkeypatch):
    plugin, _, world = host
    disks = FakeSwapDisks()
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)
    result = swap_disk_request(plugin, action='prepare', candidateId='candidate:x')
    assert result['success'] is False and result['reasonCode'] == 'MEMORY_SERVICE_NOT_STOPPED' and disks.calls == []


@pytest.mark.parametrize('pool,recorded,reset,maintenance,expected', [
    (None, False, True, False, 'Succeeded'),
    (POOL, False, True, False, 'MEMORY_SERVICE_NOT_STOPPED'),
    (None, True, True, False, 'MEMORY_SERVICE_NOT_STOPPED'),
    (None, False, False, False, 'MEMORY_SERVICE_NOT_STOPPED'),
    (None, False, True, True, 'MEMORY_SERVICE_NOT_STOPPED'),
])
def test_a_swap_disk_prepare_stops_a_running_service_that_has_no_pool(host, monkeypatch, pool, recorded, reset,
                                                                      maintenance, expected):
    # A drain of an empty pool leaves the service running; prepare stops it as the swap policy does at boot.
    plugin, service, world = host
    service.pool, service.maintenance = pool, maintenance
    world['zram_reset'] = reset
    monkeypatch.setattr(plugin, '_no_recorded_pool', lambda: not recorded)
    disks = FakeSwapDisks()
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)

    result = swap_disk_request(plugin, action='prepare', candidateId='candidate:x')

    assert result.get('reasonCode', result['status']) == expected, result
    if expected == 'Succeeded':
        assert world['unit'] == 'inactive' and service.paused
        assert disks.calls == [('prepare', 'candidate:x', False)]
    else:
        assert world['unit'] == 'active' and not service.paused and disks.calls == []


@pytest.mark.parametrize('installed,reason', [
    (True, 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN'),
    (False, 'ABI_INCOMPLETE'),
])
def test_a_stopped_service_without_its_zram_device_leaves_the_reclaim_verdict_unknown(tmp_path, monkeypatch,
                                                                                      installed, reason):
    # On a disk swap Host after a reboot the service is stopped and the zram module is not loaded:
    # only the service can tell, once started, whether ZRAM works.
    plugin = MemoryOptimizationPlugin(service_call=FakeService())
    plugin.configure({'hostUuid': HOST, 'operationDir': str(tmp_path / 'operations')})
    present = {'/sys/kernel/mm/ksm/run', '/sys/kernel/mm/ksm/pages_to_scan', '/sys/kernel/mm/ksm/sleep_millisecs',
               '/sys/fs/cgroup/cgroup.controllers', '/sys/fs/cgroup/memory.reclaim',
               '/proc/pressure/memory', '/proc/pressure/io'}
    monkeypatch.setattr(module.os.path, 'exists', lambda path: path in present)
    monkeypatch.setattr(module.os.path, 'isfile', lambda path: True)
    monkeypatch.setattr(module.os, 'sysconf', lambda name: 4096)
    monkeypatch.setattr(module.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(module.platform, 'release', lambda: '5.10.0-h84r')
    monkeypatch.setattr(plugin, 'host_release_from_os_release', lambda content: 'h84r')
    monkeypatch.setattr(plugin, '_service_available', lambda: False)
    monkeypatch.setattr(plugin, '_managed_service_installed', lambda: installed)
    monkeypatch.setattr(plugin, '_managed_service_never_used', lambda: False)
    monkeypatch.setattr(plugin, 'installed_reclaim_candidate', lambda release, kernel: None)

    capabilities = plugin.discover_capabilities()

    assert capabilities['zramReasonCode'] == reason, capabilities
    assert bool(plugin._reclaim_capability_unknown(capabilities)) is installed


def test_a_refused_swap_disk_change_reports_its_reason_and_details(host, monkeypatch):
    plugin, _, world = host
    world['unit'] = 'failed'
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: FakeSwapDisks('OTHER_SWAP_ACTIVE'))
    result = swap_disk_request(plugin, action='prepare', candidateId='candidate:x')
    assert (result['success'], result['reasonCode'], result['details']) == (False, 'OTHER_SWAP_ACTIVE', {'devices': ['/dev/zram0']})


def test_a_swap_disk_request_for_another_host_or_action_is_refused(host, monkeypatch):
    plugin, _, _ = host
    disks = FakeSwapDisks()
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)
    assert swap_disk_request(plugin, hostUuid='f' * 32)['reasonCode'] == 'HOST_IDENTITY_UNKNOWN'
    assert swap_disk_request(plugin, action='format')['reasonCode'] == 'INVALID_SWAP_DISK_ACTION'
    assert disks.calls == []


@pytest.mark.parametrize('backend,configured,unit,expected', [
    ('swap', False, 'active', 'SWAP_DISK_NOT_CONFIGURED'),
    ('swap', True, 'unknown', 'MEMORY_SERVICE_NOT_STOPPED'),
    ('swap', True, 'inactive', 'Succeeded'),
    ('zram', True, 'inactive', 'SWAP_DISK_ALREADY_CONFIGURED'),
])
def test_changing_the_backend_preserves_the_previous_disk(host, monkeypatch, backend, configured, unit, expected):
    plugin, service, world = host
    world['unit'] = unit
    disks = FakeSwapDisks()
    disks.current = lambda: {'reasons': []} if configured else None
    def restore():
        if configured:
            disks.calls.append(('restore',))
        return configured
    disks.restore = restore
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)
    want = desired(zram=None)
    want['reclaim'] = {'backend': backend}
    reply = apply(plugin, 1, want)
    assert reply.get('reasonCode', reply['status']) == expected
    assert disks.calls == ([('restore',)] if expected == 'Succeeded' else [])
    assert service.actions() == []


@pytest.mark.parametrize('unit,release,expected', [
    # A running ZRAM service older than disk swap keeps its pool until the Host is upgraded.
    ('active', '40.el8', 'MEMORY_COMPONENT_UPGRADE_REQUIRED'),
    # A swap disk already in use is restored as before, whatever the service release.
    ('inactive', '40.el8', 'Succeeded'),
    ('inactive', '103.el8', 'Succeeded'),
])
def test_disk_swap_waits_for_the_memory_service_upgrade(host, monkeypatch, unit, release, expected):
    plugin, service, world = host
    world['unit'] = unit
    disks = FakeSwapDisks()
    disks.current = lambda: {'reasons': []}
    disks.restore = lambda: disks.calls.append(('restore',)) or True
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)
    def command(argv, timeout):
        return release if argv[0] == 'rpm' else ''
    monkeypatch.setattr(plugin, '_bounded_command_output', staticmethod(command))
    want = desired(zram=None)
    want['reclaim'] = {'backend': 'swap'}

    reply = apply(plugin, 1, want)

    if expected == 'Succeeded':
        assert reply['status'] == 'Succeeded', reply
        assert disks.calls == [('restore',)]
    else:
        assert reply['success'] is True, reply
        assert (reply['status'], reply['reasonCode'], reply['retryAfterSeconds']) == ('Converging', expected, 60)
        assert disks.calls == [] and world['unit'] == 'active' and not service.paused
    assert service.actions() == []


def test_a_swap_disk_prepare_keeps_a_memory_service_older_than_disk_swap(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_no_recorded_pool', lambda: True)
    monkeypatch.setattr(plugin, '_bounded_command_output',
                        staticmethod(lambda argv, timeout: '40.el8' if argv[0] == 'rpm' else ''))
    disks = FakeSwapDisks()
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)

    result = swap_disk_request(plugin, action='prepare', candidateId='candidate:x')

    assert result.get('reasonCode') == 'MEMORY_COMPONENT_UPGRADE_REQUIRED', result
    assert world['unit'] == 'active' and not service.paused and disks.calls == []


@pytest.mark.parametrize('pool,recorded,reset,maintenance,reasons,expected', [
    (None, False, True, False, [], 'Succeeded'),
    (POOL, False, True, False, [], 'MEMORY_SERVICE_NOT_STOPPED'),
    (None, True, True, False, [], 'MEMORY_SERVICE_NOT_STOPPED'),
    (None, False, False, False, [], 'MEMORY_SERVICE_NOT_STOPPED'),
    (None, False, True, True, [], 'HOST_OPERATION_IN_PROGRESS'),
    (None, False, True, False, ['SWAP_DISK_IDENTITY_MISMATCH'], 'SWAP_DISK_IDENTITY_MISMATCH'),
])
def test_swap_policy_after_boot_only_stops_an_empty_service(host, monkeypatch, pool, recorded, reset,
                                                          maintenance, reasons, expected):
    plugin, service, world = host
    service.pool, service.maintenance = pool, maintenance
    world['zram_reset'] = reset
    monkeypatch.setattr(plugin, '_no_recorded_pool', lambda: not recorded)
    disks = FakeSwapDisks()
    disks.current = lambda: {'reasons': reasons}
    restored = []
    def restore():
        restored.append(world['unit'])
        return True
    disks.restore = restore
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)
    want = desired(zram=False)
    want['reclaim'] = {'backend': 'swap'}

    reply = apply(plugin, 1, want)

    assert reply.get('reasonCode', reply['status']) == expected
    if expected == 'Succeeded':
        assert restored == ['inactive']
        assert service.paused
    else:
        assert world['unit'] == 'active' and restored == [] and not service.paused


def test_the_swap_disk_record_is_kept_when_the_agent_starts(tmp_path):
    operations = tmp_path / 'operations'
    operations.mkdir()
    (operations / 'swap-disk').write_text('{}')
    plugin = MemoryOptimizationPlugin(service_call=FakeService())
    plugin.configure({'hostUuid': HOST, 'operationDir': str(operations)})
    plugin._retire_legacy_records()
    assert os.listdir(str(operations)) == ['swap-disk']


def test_the_swap_disk_keeps_the_configured_writeback_disk_reserved(host, tmp_path):
    plugin, _, _ = host
    config = json.loads((tmp_path / 'config.json').read_text())
    config['backend'] = {'device': '/dev/nvme0n1'}
    (tmp_path / 'config.json').write_text(json.dumps(config))
    disks = plugin._swap_disk_manager(HOST)
    assert disks.writeback_device == '/dev/nvme0n1'
    assert disks.record_path == str(tmp_path / 'operations' / 'swap-disk')


@pytest.mark.parametrize('interval', [300, 301, 600, 86400])
def test_hot_memory_period_uses_seconds(host, interval):
    plugin, _, _ = host
    want = desired()
    want['hotMemory'] = {'enabled': True, 'interval': interval}
    assert plugin._desired(want)['hotMemory']['interval'] == interval


@pytest.mark.parametrize('interval', [True, 299, 86401, 600.5, '600'])
def test_invalid_hot_memory_period_has_no_side_effect(host, interval):
    plugin, service, world = host
    want = desired()
    want['hotMemory'] = {'enabled': True, 'interval': interval}
    assert apply(plugin, 1, want)['reasonCode'] == 'INVALID_DESIRED_CONFIGURATION'
    assert not service.calls


def test_hot_memory_lifecycle_is_independent_and_idempotent(host, tmp_path, monkeypatch):
    plugin, service, world = host
    config = tmp_path / 'hotmem.json'
    config.write_text('{"interval_seconds":600}')
    monkeypatch.setattr(plugin, 'HOT_MEMORY_CONFIG', str(config))
    unit = {'LoadState': 'loaded', 'ActiveState': 'inactive', 'SubState': 'dead', 'UnitFileState': 'disabled'}
    calls = []
    monkeypatch.setattr(plugin, '_unit_properties', lambda name, *keys: dict(unit))

    def run(argv, timeout):
        calls.append(argv)
        if argv[1] == 'enable':
            unit.update(ActiveState='active', SubState='running', UnitFileState='enabled')
        elif argv[1] == 'disable':
            unit.update(ActiveState='inactive', SubState='dead', UnitFileState='disabled')
    monkeypatch.setattr(plugin, '_bounded_command_output', run)
    monkeypatch.setattr(plugin, '_managed_service_installed', lambda: False)
    want = desired(control='paused', zram=False)
    want['hotMemory'] = {'enabled': True, 'interval': 600}
    assert apply(plugin, 1, want)['status'] == 'Succeeded'
    assert calls == [['systemctl', 'enable', '--now', plugin.MANAGED_HOT_MEMORY_UNIT]]
    assert not service.calls
    calls[:] = []
    assert apply(plugin, 2, want)['status'] == 'Succeeded'
    assert not calls
    want['hotMemory']['interval'] = 900
    assert apply(plugin, 3, want)['status'] == 'Succeeded'
    assert json.loads(config.read_text()) == {'interval_seconds': 900}
    assert calls == [['systemctl', 'restart', plugin.MANAGED_HOT_MEMORY_UNIT]]
    calls[:] = []
    want['hotMemory']['enabled'] = False
    assert apply(plugin, 4, want)['status'] == 'Succeeded'
    assert calls == [['systemctl', 'disable', '--now', plugin.MANAGED_HOT_MEMORY_UNIT]]
    assert not service.calls


@pytest.mark.parametrize('starting, state, expected', [
    (True, {'ActiveState': 'activating', 'SubState': 'start'}, Converging),
    (True, {'ActiveState': 'active', 'SubState': 'running'}, None),
    (True, {'ActiveState': 'failed', 'SubState': 'failed'}, Rejected),
    (True, {'ActiveState': 'activating', 'SubState': 'auto-restart'}, Rejected),
    (False, {'ActiveState': 'deactivating', 'SubState': 'stop'}, Converging),
    (False, {'ActiveState': 'inactive', 'SubState': 'dead'}, None),
    (False, {'ActiveState': 'active', 'SubState': 'running'}, Rejected),
])
def test_hot_memory_command_timeout_uses_current_unit_state(host, monkeypatch, starting, state, expected):
    plugin, _, _ = host
    monkeypatch.setattr(plugin, '_bounded_command_output',
                        lambda *args: (_ for _ in ()).throw(RuntimeError('BOUNDED_COMMAND_TIMEOUT')))
    monkeypatch.setattr(plugin, '_unit_properties', lambda *args: dict(state))
    if expected is None:
        plugin._run_hot_memory_command(['systemctl', 'enable', '--now', plugin.MANAGED_HOT_MEMORY_UNIT],
                                       plugin.MANAGED_HOT_MEMORY_UNIT, starting)
    else:
        reason = ('HOT_MEMORY_SERVICE_STARTING' if starting else 'HOT_MEMORY_SERVICE_STOPPING')
        if expected is Rejected:
            reason = ('HOT_MEMORY_SERVICE_START_FAILED' if starting else 'HOT_MEMORY_SERVICE_STOP_FAILED')
        with pytest.raises(expected, match=reason):
            plugin._run_hot_memory_command(['systemctl', 'enable', '--now', plugin.MANAGED_HOT_MEMORY_UNIT],
                                           plugin.MANAGED_HOT_MEMORY_UNIT, starting)


@pytest.mark.parametrize('properties, expected', [
    ({'LoadState': 'not-found', 'ActiveState': 'inactive'}, 'absent'),
    ({'LoadState': 'loaded', 'ActiveState': 'active'}, 'active'),
    ({'LoadState': 'loaded', 'ActiveState': 'failed'}, 'failed'),
    ({'LoadState': 'masked'}, 'unknown'),
    ({}, 'unknown'),
])
def test_hot_memory_service_observation(host, monkeypatch, properties, expected):
    plugin, _, _ = host
    monkeypatch.setattr(plugin, '_unit_properties', lambda *args: properties)
    monkeypatch.setattr(plugin, '_observe_ksm', lambda: {})
    monkeypatch.setattr(plugin, '_libvirt_vm_generations', lambda: ({}, True))
    assert MemoryOptimizationPlugin._observe(plugin)['hotMemory']['serviceState'] == expected


def test_missing_hotmem_package_does_not_block_default_off(host, monkeypatch):
    plugin, _, _ = host
    monkeypatch.setattr(plugin, '_unit_properties', lambda *args: {'LoadState': 'not-found'})
    plugin._converge_hot_memory({'enabled': False})
    with pytest.raises(Rejected, match='HOT_MEMORY_SERVICE_NOT_INSTALLED'):
        plugin._converge_hot_memory({'enabled': True})


@pytest.mark.parametrize('error, status', [
    (Rejected('HOT_MEMORY_SERVICE_NOT_INSTALLED'), 'Failed'),
    (Converging('HOT_MEMORY_SERVICE_STARTING'), 'Converging'),
    (OSError('start failed'), 'Failed')])
def test_hot_memory_failure_does_not_block_ksm_or_zram(host, monkeypatch, error, status):
    plugin, service, world = host
    def fail(_):
        raise error
    monkeypatch.setattr(plugin, '_converge_hot_memory', fail)
    want = desired(ksm=True)
    want['hotMemory'] = {'enabled': True, 'interval': 600}
    result = apply(plugin, 1, want)
    # An observer that is not installed or does not start is reported, and the generation is
    # applied: KSM and ZRAM have converged. One still starting is asked again, as before.
    if status == 'Failed':
        assert result['status'] == 'Succeeded' and result['appliedGeneration'] == 1
    else:
        assert result['status'] == 'Converging' and result['appliedGeneration'] is None
    assert world['ksm'] and 'host-cpu' in service.actions() and service.efficiency
    assert result['state']['hotMemory']['status'] == status
    assert result['state']['hotMemory']['reasonCode'].startswith('HOT_MEMORY_')


def test_hot_memory_off_with_unreadable_observer_state_is_retried(host, monkeypatch):
    plugin, _, _ = host
    commands = []
    monkeypatch.setattr(plugin, '_unit_properties', lambda *args: {})
    monkeypatch.setattr(plugin, '_bounded_command_output', lambda argv, timeout: commands.append(argv) or '')
    with pytest.raises(Converging) as error:
        plugin._converge_hot_memory({'enabled': False})
    # A running observer cannot be told from an absent one: it is not reported off.
    assert error.value.reason == 'HOT_MEMORY_SERVICE_STATE_UNKNOWN' and not commands


@pytest.mark.parametrize('agent_restarted', [False, True])
@pytest.mark.parametrize('failure', [RuntimeError('systemctl timed out before the restart job'),
                                     subprocess.CalledProcessError(1, ['systemctl', 'restart'])])
def test_hot_memory_restart_owed_for_a_new_interval_survives_a_failed_restart(
        host, tmp_path, monkeypatch, failure, agent_restarted):
    plugin, _, _ = host
    config = tmp_path / 'hotmem.json'
    config.write_text('{"interval_seconds":600}')
    monkeypatch.setattr(plugin, 'HOT_MEMORY_CONFIG', str(config))
    unit = {'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'running', 'UnitFileState': 'enabled'}
    monkeypatch.setattr(plugin, '_unit_properties', lambda name, *keys: dict(unit))
    calls, failing = [], [True]

    def run(argv, timeout):
        calls.append(argv)
        if argv[1] == 'restart' and failing[0]:
            raise failure
    monkeypatch.setattr(plugin, '_bounded_command_output', run)
    with pytest.raises(Converging):
        plugin._converge_hot_memory({'enabled': True, 'interval': 900})
    assert json.loads(config.read_text()) == {'interval_seconds': 900}
    if agent_restarted:
        plugin._retire_legacy_records()
    failing[0] = False
    calls[:] = []
    plugin._converge_hot_memory({'enabled': True, 'interval': 900})
    assert calls == [['systemctl', 'restart', plugin.MANAGED_HOT_MEMORY_UNIT]]
    calls[:] = []
    plugin._converge_hot_memory({'enabled': True, 'interval': 900})
    assert not calls


@pytest.mark.parametrize('unit_file, command', [
    ('enabled-runtime', ['systemctl', 'disable', '--runtime', '--now', 'zstack-memory-observer.service']),
    ('enabled', ['systemctl', 'disable', '--now', 'zstack-memory-observer.service'])])
def test_hot_memory_off_disables_runtime_enablement_and_reads_it_back(host, monkeypatch, unit_file, command):
    plugin, _, _ = host
    unit = {'LoadState': 'loaded', 'ActiveState': 'inactive', 'SubState': 'dead', 'UnitFileState': unit_file}
    commands = []
    monkeypatch.setattr(plugin, '_unit_properties', lambda name, *keys: dict(unit))
    monkeypatch.setattr(plugin, '_bounded_command_output', lambda argv, timeout: commands.append(argv) or '')
    with pytest.raises(Converging, match='HOT_MEMORY_SERVICE_STOPPING'):
        plugin._converge_hot_memory({'enabled': False})
    assert commands == [command]
    unit['UnitFileState'] = 'disabled'
    commands[:] = []
    plugin._converge_hot_memory({'enabled': False})
    assert not commands


def test_hot_memory_without_a_period_keeps_the_period_on_the_host(host, tmp_path, monkeypatch):
    plugin, _, _ = host
    config = tmp_path / 'hotmem.json'
    config.write_text('{"interval_seconds":900}')
    monkeypatch.setattr(plugin, 'HOT_MEMORY_CONFIG', str(config))
    unit = {'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'running', 'UnitFileState': 'enabled'}
    calls = []
    monkeypatch.setattr(plugin, '_unit_properties', lambda name, *keys: dict(unit))
    monkeypatch.setattr(plugin, '_bounded_command_output', lambda argv, timeout: calls.append(argv) or '')
    plugin._converge_hot_memory({'enabled': True})
    assert json.loads(config.read_text()) == {'interval_seconds': 900} and not calls


def test_ksm_growth_bound_uses_the_faster_rate_of_the_window():
    assert MemoryOptimizationPlugin._ksm_rate_growth_bytes(1.0, (2000, 20)) == 51 * 2000 * 4096


def test_hot_memory_off_with_an_unknown_unloaded_observer_is_retried(host, monkeypatch):
    plugin, _, _ = host
    commands = []
    monkeypatch.setattr(plugin, '_unit_properties', lambda *args: {'LoadState': 'error', 'ActiveState': 'unknown'})
    monkeypatch.setattr(plugin, '_bounded_command_output', lambda argv, timeout: commands.append(argv) or '')
    with pytest.raises(Converging, match='HOT_MEMORY_SERVICE_STATE_UNKNOWN'):
        plugin._converge_hot_memory({'enabled': False})
    assert not commands


@pytest.mark.parametrize('state', [{'LoadState': 'masked'}, {'LoadState': 'not-found', 'ActiveState': 'active'}])
def test_hot_memory_off_needs_no_installed_or_readable_observer(host, monkeypatch, state):
    plugin, _, _ = host
    commands = []
    monkeypatch.setattr(plugin, '_unit_properties', lambda *args: dict(state))
    monkeypatch.setattr(plugin, '_bounded_command_output', lambda argv, timeout: commands.append(argv) or '')
    plugin._converge_hot_memory({'enabled': False})
    # only an observer left running after its package was removed is stopped
    assert commands == ([['systemctl', 'stop', 'zstack-memory-observer.service']] if state.get('ActiveState') == 'active' else [])
    with pytest.raises(Rejected, match='HOT_MEMORY_SERVICE_'):
        plugin._converge_hot_memory({'enabled': True})


@pytest.mark.parametrize('hot_error', [False, True])
def test_zram_pending_does_not_hide_hot_memory_result(host, monkeypatch, hot_error):
    plugin, service, world = host
    world['unit'] = 'starting'
    calls = []
    def converge_hot(desired):
        calls.append(desired)
        if hot_error:
            raise Rejected('HOT_MEMORY_SERVICE_NOT_INSTALLED')
    monkeypatch.setattr(plugin, '_converge_hot_memory', converge_hot)
    want = desired()
    want['hotMemory'] = {'enabled': True, 'interval': 600}
    result = apply(plugin, 1, want)
    assert result['status'] == 'Converging' and result['reasonCode'] == 'SERVICE_STARTING'
    assert result['state']['hotMemory']['status'] == ('Failed' if hot_error else 'Succeeded')
    assert calls == [want['hotMemory']]
    assert result['appliedGeneration'] is None


@pytest.fixture
def direct_host(host, tmp_path, monkeypatch):
    import libvirt
    import stat
    from zstacklib.utils import qmp
    plugin, service, world = host
    vm = '3' * 32
    emulator, running = tmp_path / 'qemu', tmp_path / 'running-qemu'
    # libvirt shows the version 2 marker only when the host emulator it probed has the parameters
    world.update(boot='boot', daemon=901, active=True,
                 xml="<capabilities><host><migration_features><live/>"
                     "<zstack_swap_direct version='2'/></migration_features></host>"
                     "<guest><arch name='x86_64'><emulator>%s</emulator></arch></guest></capabilities>" % emulator,
                 parameters={'x-swap-direct-type': -1, 'x-swap-direct-zobj': True},
                 qemu_caps=[{'capability': 'x-swap-direct', 'state': False}])
    emulator.write_bytes(b'prototype'); running.write_bytes(b'prototype')
    paths = {'/proc/902/exe': str(running)}
    for pid in (901, 902, 903):
        path = tmp_path / ('stat-%d' % pid)
        path.write_text('%d (worker (qemu)) ' % pid + ' '.join(['0'] * 19 + ['55']))
        paths['/proc/%d/stat' % pid] = str(path)
    original_open, original_stat, original_lstat = open, os.stat, os.lstat
    monkeypatch.setattr(module, 'open', lambda path, *args, **kwargs:
                        original_open(paths.get(str(path), path), *args, **kwargs), raising=False)
    monkeypatch.setattr(module.os, 'stat', lambda path, *args, **kwargs:
                        original_stat(paths.get(str(path), path), *args, **kwargs))
    monkeypatch.setattr(module.os, 'lstat', lambda path, *args, **kwargs:
                        SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=65024, st_ino=1)
                        if path == '/dev/zram0' else original_lstat(path, *args, **kwargs))
    monkeypatch.setattr(module.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(module.linux, 'get_libvirtd_pid', lambda: world['daemon'], raising=False)
    monkeypatch.setattr(module.linux, 'get_vm_pid', lambda name: 902 if name == vm else None, raising=False)
    monkeypatch.setattr(plugin, '_current_boot_id', lambda: world['boot'])
    domain = SimpleNamespace(UUIDString=lambda: vm, isActive=lambda: world['active'],
                             XMLDesc=lambda flags: '<domain><devices><emulator>%s</emulator></devices></domain>' % emulator)
    connection = SimpleNamespace(getCapabilities=Mock(side_effect=lambda: world['xml']),
                                 listAllDomains=lambda flags: [domain], close=Mock())
    monkeypatch.setattr(libvirt, 'openReadOnly', Mock(return_value=connection), raising=False)
    query = Mock(side_effect=lambda name, command, **kwargs:
                 world['parameters'] if command == 'query-migrate-parameters' else world['qemu_caps'])
    monkeypatch.setattr(qmp, 'execute_qmp_command', query, raising=False)
    kernel = Mock()
    monkeypatch.setattr(plugin, '_swap_direct_kernel_abi', kernel)
    monkeypatch.setattr(plugin, '_swap_direct_preflight', Mock(side_effect=AssertionError('no migration preflight')))
    monkeypatch.setattr(plugin, '_probe_swap_type', Mock(side_effect=AssertionError('no pageout probe')))
    state = {'bootId': 'boot', 'zram': {'poolGeneration': POOL,
                                      'pool': {'pool_generation': POOL, 'device': '/dev/zram0'}}}
    return plugin, service, world, state, connection, query, kernel, emulator, running, paths


def test_swap_direct_host_gate_is_cached_by_boot_pool_and_daemon_without_side_effects(direct_host):
    plugin, service, world, state, conn, query, kernel, _, _, paths = direct_host
    world['xml'] = '<capabilities><host><migration_features><live/></migration_features></host></capabilities>'
    before = list(service.calls)
    first = plugin._swap_direct_capability(state)
    cache = plugin._swap_direct_capability_cache
    assert first['supported'] is False
    assert first['reasonCode'] == 'SWAP_DIRECT_LIBVIRT_CAPABILITY_UNCONFIRMED'
    first['supported'] = True
    assert plugin._swap_direct_capability(state)['supported'] is False
    assert plugin._swap_direct_capability_cache is cache
    assert conn.getCapabilities.call_count == 1
    state['bootId'] = world['boot'] = 'new-boot'
    assert plugin._swap_direct_capability(state)['bootId'] == 'new-boot'
    assert conn.getCapabilities.call_count == 2
    state['zram']['poolGeneration'] = state['zram']['pool']['pool_generation'] = 'new-pool'
    assert plugin._swap_direct_capability(state)['poolGeneration'] == 'new-pool'
    assert conn.getCapabilities.call_count == 3
    world['daemon'] = 903
    plugin._swap_direct_capability(state)
    assert conn.getCapabilities.call_count == 4
    state['zram'].pop('poolGeneration')
    assert plugin._swap_direct_capability(state)['reasonCode'] == 'SWAP_DIRECT_MANAGED_POOL_REQUIRED'
    state.pop('bootId')
    assert plugin._swap_direct_capability(state)['reasonCode'] == 'SWAP_DIRECT_HOST_IDENTITY_UNKNOWN'
    assert service.calls == before
    query.assert_not_called(); kernel.assert_not_called()
    plugin._swap_direct_preflight.assert_not_called(); plugin._probe_swap_type.assert_not_called()


@pytest.mark.parametrize('change', ['boot', 'pool', 'daemon-pid', 'daemon-start', 'binary'])
def test_swap_direct_positive_cache_requires_current_process_and_binary_evidence(direct_host, change):
    plugin, service, world, state, conn, query, kernel, emulator, running, paths = direct_host
    first = plugin._swap_direct_capability(state)
    assert first['supported'] is True
    first['supported'] = False
    assert plugin._swap_direct_capability(state)['supported'] is True
    assert (conn.getCapabilities.call_count, kernel.call_count) == (1, 1)
    if change == 'boot':
        state['bootId'] = world['boot'] = 'new-boot'
    elif change == 'pool':
        state['zram']['poolGeneration'] = state['zram']['pool']['pool_generation'] = 'new-pool'
    elif change == 'daemon-pid':
        world['daemon'] = 903
    elif change == 'daemon-start':
        with open(paths['/proc/901/stat'], 'w') as stream:
            stream.write('901 (libvirtd) ' + ' '.join(['0'] * 19 + ['66']))
    else:
        # A replaced QEMU package: libvirt probes it again, and so is its marker read again.
        emulator.write_bytes(b'replaced prototype')
    assert plugin._swap_direct_capability(state)['supported'] is True
    assert (conn.getCapabilities.call_count, kernel.call_count) == (2, 2)
    # The marker proves the QEMU binary: no running QEMU is asked.
    query.assert_not_called()
    assert service.calls == []


@pytest.mark.parametrize('xml', [
    '<capabilities><host><migration_features><zstack_swap_direct version="1"/></migration_features></host></capabilities>',
    '<capabilities><host><migration_features><zstack_swap_direct version="2"/><zstack_swap_direct version="2"/></migration_features></host></capabilities>',
    '<capabilities><host><zstack_swap_direct version="2"/></host></capabilities>',
    '<capabilities><host><migration_features><zstack_swap_direct/></migration_features></host></capabilities>',
    '<capabilities><host><migration_features><zstack_swap_direct version="2"><extra/></zstack_swap_direct></migration_features></host></capabilities>',
    '<capabilities><host/><host><migration_features><zstack_swap_direct version="2"/></migration_features></host></capabilities>',
    '<broken'])
def test_swap_direct_unproven_libvirt_never_reaches_kernel_or_qemu(direct_host, xml):
    plugin, _, world, state, _, query, kernel, _, _, _ = direct_host
    world['xml'] = xml
    result = plugin._swap_direct_capability(state)
    assert result['supported'] is False and result['reasonCode']
    kernel.assert_not_called(); query.assert_not_called()


def test_swap_direct_libvirt_failure_and_restart_are_not_permanent_negative_evidence(direct_host):
    plugin, _, world, state, conn, _, _, _, _, paths = direct_host
    conn.getCapabilities.side_effect = IOError('temporarily unavailable')
    assert plugin._swap_direct_capability(state)['supported'] is False
    assert plugin._swap_direct_capability_cache is None
    def restart():
        with open(paths['/proc/901/stat'], 'w') as stream:
            stream.write('901 (libvirtd) ' + ' '.join(['0'] * 19 + ['77']))
        return world['xml']
    conn.getCapabilities.side_effect = restart
    assert plugin._swap_direct_capability(state)['reasonCode'] == 'SWAP_DIRECT_LIBVIRT_IDENTITY_CHANGED'
    assert plugin._swap_direct_capability_cache is None
    conn.getCapabilities.side_effect = lambda: world['xml']
    assert plugin._swap_direct_capability(state)['supported'] is True


@pytest.mark.parametrize('case', ['no-vm', 'old-running-qemu', 'kernel'])
def test_swap_direct_marker_proves_source_read_without_a_running_qemu(direct_host, case):
    # FR-40: a Host with no running VM qualifies; the kernel decides whether it can take cold pages.
    plugin, _, world, state, conn, query, kernel, _, _, _ = direct_host
    if case == 'no-vm':
        world['active'] = False
    elif case == 'old-running-qemu':
        world['parameters'] = {}
    else:
        kernel.side_effect = OSError(errno.ENOTTY, 'unsupported')
    result = plugin._swap_direct_capability(state)
    assert (result['sourceRead'], result['sourceReasonCode'], result['protocol']) == (True, None, 2)
    assert (result['backend'], result['backendGeneration']) == ('zram', POOL)
    if case == 'kernel':
        assert (result['targetInstall'], result['supported']) == (False, False)
        assert result['targetReasonCode'] == result['reasonCode'] == 'SWAP_DIRECT_KERNEL_ABI_UNSUPPORTED'
    else:
        assert (result['targetInstall'], result['supported'], result['reasonCode']) == (True, True, None)
    query.assert_not_called()


def test_host_observation_publishes_negative_direct_gate_without_preflight(direct_host, monkeypatch):
    plugin, service, world, _, _, _, _, _, _, _ = direct_host
    world['xml'] = '<capabilities><host/></capabilities>'
    monkeypatch.setattr(plugin, '_observe_ksm', lambda: {})
    monkeypatch.setattr(plugin, '_complete_vm_inventory', lambda native, swap=False: ({}, True))
    state = MemoryOptimizationPlugin._observe(plugin)
    capability = state['capabilities']['swapDirect']
    reason = 'SWAP_DIRECT_LIBVIRT_CAPABILITY_UNCONFIRMED'
    pool = state['zram']['poolGeneration']
    assert capability == {'supported': False, 'reasonCode': reason, 'bootId': state['bootId'], 'poolGeneration': pool,
                          'backend': 'zram', 'backendGeneration': pool, 'sourceRead': False,
                          'sourceReasonCode': reason, 'targetInstall': False, 'targetReasonCode': reason}
    assert 'migration-hold' not in service.actions()
    plugin._swap_direct_preflight.assert_not_called()


@pytest.mark.parametrize('changed', ['pool', 'daemon-missing'])
def test_swap_direct_lost_host_identity_invalidates_a_positive_cache(direct_host, changed):
    plugin, _, world, state, conn, query, kernel, _, _, _ = direct_host
    assert plugin._swap_direct_capability(state)['supported'] is True
    if changed == 'pool':
        state['zram']['pool']['pool_generation'] = 'mismatched-native-pool'
    else:
        world['daemon'] = None
    assert plugin._swap_direct_capability(state)['supported'] is False
    assert plugin._swap_direct_capability_cache is None
    assert (conn.getCapabilities.call_count, query.call_count, kernel.call_count) == (1, 0, 1)


def test_swap_direct_rechecks_identity_and_forwards_different_local_types(host, monkeypatch):
    plugin, service, world = host
    source = {'hostUuid': HOST, 'bootId': 'boot', 'poolGeneration': POOL, 'instanceGeneration': 'vm-generation',
              'device': 0, 'rdev': '65024', 'swapType': 3, 'compressor': 'lzo-rle', 'qemuSha256': 'qemu-hash',
              'backendIdentity': {'rdev': '66048'}, 'supported': True}
    destination = dict(source, hostUuid='2' * 32, swapType=7, device=1, rdev='65025')
    request = {'operationUuid': OPERATION, 'source': source, 'destination': destination}
    monkeypatch.setattr(plugin, '_swap_direct_preflight', lambda query, state, **kwargs: dict(source))
    params = plugin.prepare_swap_direct('3' * 32, request)
    assert params['x-swap-direct-source-type'] == 3
    assert params['x-swap-direct-dest-type'] == 7
    assert params['x-swap-direct-dest-rdev'] == 65025
    # Java generic maps may round-trip small, exact integral values as doubles.
    destination['swapType'] = 7.0
    assert plugin.prepare_swap_direct('3' * 32, request)['x-swap-direct-dest-type'] == 7
    monkeypatch.setattr(plugin, '_swap_direct_preflight', lambda query, state, **kwargs: dict(source, poolGeneration='new-pool'))
    with pytest.raises(Rejected, match='PREPARED_IDENTITY_CHANGED:poolGeneration'):
        plugin.prepare_swap_direct('3' * 32, request)


def test_swap_direct_running_qemu_proof_says_whether_it_reads_cold_pages_back(direct_host):
    # A VM started before its QEMU package was upgraded runs a QEMU without source-only reads.
    plugin, _, world, state, conn, query, kernel, _, _, _ = direct_host
    assert plugin._swap_direct_qemu(conn, '3' * 32)[0]['sourceOnly'] is False
    world['parameters'] = dict(world['parameters'], **{'x-swap-direct-source-only': False})
    assert plugin._swap_direct_qemu(conn, '3' * 32)[0]['sourceOnly'] is True


@pytest.fixture
def preflight_host(host, tmp_path, monkeypatch):
    import io
    import stat
    import libvirt
    plugin, service, world = host
    gib = 1 << 30
    vm = '3' * 32
    status = {'host_zram': {'pool_generation': POOL, 'device': '/dev/zram0', 'backend': {}},
              'lifecycle': {'migrationHolds': [{'operation_id': OPERATION, 'pool_generation': POOL}]}}
    world.update(vm_identities={vm: {'instance_generation': 'vm-generation', 'pid': 902, 'start_time': '55'}},
                 capability={'supported': True, 'sourceRead': True, 'targetInstall': True},
                 proof={'qemuSha256': 'qemu-hash', 'probeVmUuid': vm, 'sourceOnly': True})

    def call(action, payload=None):
        if action == 'status':
            return status
        if action == 'vm-identities':
            return {'identities': dict(world['vm_identities'])}
        raise AssertionError('unexpected service call %s' % action)
    monkeypatch.setattr(plugin, '_service', call)
    monkeypatch.setattr(plugin, '_swap_direct_capability', lambda state: dict(world['capability']))
    swaps = tmp_path / 'preflight-swaps'
    swaps.write_text('Filename Type Size Used Priority\n/dev/zram0 partition %d 0 100\n' % (gib // 1024))
    monkeypatch.setattr(plugin, 'PROC_SWAPS_PATH', str(swaps))
    monkeypatch.setattr(plugin, 'SYS_BLOCK_PATH', str(tmp_path))
    sysfs = tmp_path / 'zram0'
    sysfs.mkdir()
    (sysfs / 'comp_algorithm').write_text('[lzo] lzo-rle')
    (sysfs / 'backing_dev').write_text('none')
    (sysfs / 'mm_stat').write_text('0 0 0 %d' % gib)
    original_lstat, original_open = os.lstat, open
    monkeypatch.setattr(module.os, 'lstat', lambda path: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=65024, st_ino=1)
                        if path == '/dev/zram0' else original_lstat(path))
    files = {'/proc/meminfo': 'MemAvailable: %d kB\n' % (2 * gib // 1024), '/proc/902/status': 'VmSwap: 1024 kB\n'}
    monkeypatch.setattr(module, 'open', lambda path, *args, **kwargs: io.StringIO(files[path]) if path in files
                        else original_open(path, *args, **kwargs), raising=False)
    monkeypatch.setattr(module.platform, 'machine', lambda: 'x86_64')
    kernel = Mock()
    monkeypatch.setattr(plugin, '_swap_direct_kernel_abi', kernel)
    monkeypatch.setattr(plugin, '_probe_swap_type', lambda: 3)
    domain = SimpleNamespace(maxMemory=lambda: gib // 1024, XMLDesc=lambda flags: '<domain/>')
    qemu = Mock(side_effect=lambda conn, name=None: (dict(world['proof'], _pid=902, _emulator='/usr/libexec/qemu-kvm',
                                                         _generation=(902, '55')), domain))
    monkeypatch.setattr(plugin, '_swap_direct_qemu', qemu)
    monkeypatch.setattr(plugin, '_swap_direct_process_generation', lambda pid, emulator=None: (902, '55'))
    monkeypatch.setattr(libvirt, 'openReadOnly', Mock(return_value=SimpleNamespace(
        getLibVersion=lambda: 8000000, close=Mock())), raising=False)
    state = {'bootId': 'boot', 'inventoryComplete': True, 'vms': {vm: {'instanceGeneration': 'vm-generation'}}}
    return plugin, world, kernel, qemu, state, vm


def test_swap_direct_source_read_preflight_needs_only_the_source_side(preflight_host):
    plugin, world, kernel, qemu, state, vm = preflight_host
    world['capability'] = {'supported': False, 'sourceRead': True, 'targetInstall': False,
                           'reasonCode': 'SWAP_DIRECT_KERNEL_ABI_UNSUPPORTED'}
    command = {'operationUuid': OPERATION, 'poolGeneration': POOL, 'resourceUuid': vm, 'swapDirectSource': True,
               'swapDirectMode': 'source', 'expectedInstanceGeneration': 'vm-generation'}
    result = plugin._swap_direct_preflight(command, state)
    assert (result['supported'], result['protocol'], result['backend'], result['backendGeneration']) == \
        (True, 2, 'zram', POOL)
    assert (result['swapType'], result['instanceGeneration'], result['coldBytes']) == (3, 'vm-generation', str(1 << 20))
    # Reading cold pages back needs no kernel object interface and no estimate for a destination pool.
    kernel.assert_not_called()
    assert 'backingPages' not in result
    # A full direct migration from the same Host needs the kernel interface too.
    with pytest.raises(Rejected, match='SWAP_DIRECT_KERNEL_ABI_UNSUPPORTED'):
        plugin._swap_direct_preflight(dict(command, swapDirectMode='full'), state)
    world['proof']['sourceOnly'] = False
    with pytest.raises(Rejected, match='SWAP_DIRECT_RUNNING_QEMU_PROTOCOL_UNCONFIRMED'):
        plugin._swap_direct_preflight(command, state)
    world['proof']['sourceOnly'] = True
    world['capability'] = {'supported': False, 'sourceRead': False,
                           'sourceReasonCode': 'SWAP_DIRECT_LIBVIRT_CAPABILITY_UNCONFIRMED'}
    with pytest.raises(Rejected, match='SWAP_DIRECT_LIBVIRT_CAPABILITY_UNCONFIRMED'):
        plugin._swap_direct_preflight(command, state)


def test_swap_direct_destination_preflight_needs_no_running_qemu(preflight_host):
    # FR-40: libvirt's marker proves the QEMU binary the destination starts.
    plugin, world, kernel, qemu, state, vm = preflight_host
    world['vm_identities'] = {}
    command = {'operationUuid': OPERATION, 'poolGeneration': POOL, 'resourceUuid': vm, 'swapDirectSource': False,
               'swapDirectMemoryBytes': str(1 << 30), 'swapDirectColdBytes': str(1 << 26)}
    result = plugin._swap_direct_preflight(command, {'bootId': 'boot', 'inventoryComplete': True, 'vms': {}})
    assert (result['supported'], result['protocol'], result['backend'], result['compressor']) == (True, 2, 'zram', 'lzo')
    qemu.assert_not_called()
    kernel.assert_called_once()
    world['vm_identities'] = {vm: {'instance_generation': 'elsewhere'}}
    with pytest.raises(Rejected, match='SWAP_DIRECT_DESTINATION_VM_PRESENT'):
        plugin._swap_direct_preflight(command, {'bootId': 'boot', 'inventoryComplete': True, 'vms': {}})


def test_swap_direct_source_read_command_names_only_the_source(host, monkeypatch):
    plugin, service, world = host
    source = {'hostUuid': HOST, 'bootId': 'boot', 'poolGeneration': POOL, 'instanceGeneration': 'vm-generation',
              'device': 0, 'rdev': '65024', 'swapType': 3, 'compressor': 'lzo-rle', 'qemuSha256': 'qemu-hash',
              'backendIdentity': {}, 'supported': True}
    queries = []
    monkeypatch.setattr(plugin, '_swap_direct_preflight',
                        lambda query, state, **kwargs: queries.append(query) or dict(source))
    params = plugin.prepare_swap_direct('3' * 32, {'operationUuid': OPERATION, 'mode': 'source', 'source': source})
    assert params == {'x-swap-direct': True, 'x-swap-direct-mode': 'source', 'x-swap-direct-source-type': 3}
    assert queries[-1]['swapDirectMode'] == 'source'
    # A full direct migration keeps the parameters a version 1 peer understands.
    destination = dict(source, hostUuid='2' * 32, swapType=7, device=1, rdev='65025')
    full = plugin.prepare_swap_direct('3' * 32, {'operationUuid': OPERATION, 'source': source,
                                                 'destination': destination})
    assert 'x-swap-direct-mode' not in full and full['x-swap-direct-dest-type'] == 7
    assert queries[-1].get('swapDirectMode') == 'full'


@pytest.mark.parametrize('held', [False, True])
def test_swap_direct_missing_hold_or_host_proof_does_not_probe_or_touch_devices(host, monkeypatch, held):
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_swap_direct_capability', lambda state: {'supported': False, 'reasonCode': 'SWAP_DIRECT_LIBVIRT_CAPABILITY_UNCONFIRMED'})
    probe = Mock(side_effect=AssertionError('must not probe without hold'))
    monkeypatch.setattr(plugin, '_probe_swap_type', probe)
    monkeypatch.setattr(module.platform, 'machine', lambda: 'x86_64')
    if held:
        status = {'host_zram': {'pool_generation': POOL},
                  'lifecycle': {'migrationHolds': [{'operation_id': OPERATION, 'pool_generation': POOL}]}}
        monkeypatch.setattr(plugin, '_service', lambda action: status)
    reason = 'LIBVIRT_CAPABILITY_UNCONFIRMED' if held else 'MIGRATION_HOLD_MISSING'
    with pytest.raises(Rejected, match=reason):
        plugin._swap_direct_preflight({'operationUuid': OPERATION, 'poolGeneration': POOL},
                                      {'bootId': 'boot', 'zram': {'poolGeneration': POOL}})
    probe.assert_not_called()


@pytest.mark.parametrize('original, used, expected', [
    (32 << 20, 1 << 20, 1 << 30),            # too little in the pool to tell: the whole size
    (8 << 30, 2400 << 20, 375 << 20),        # 0.29 of the data, plus a quarter
    (8 << 30, 8 << 30, 1 << 30),             # never more than the pages themselves
])
def test_swap_direct_cold_pool_bytes_follow_the_source_pool(host, original, used, expected):
    plugin, service, world = host
    assert plugin._swap_direct_cold_pool_bytes(1 << 30, [original, 0, used, 0]) == expected


def test_swap_direct_rejects_fractional_or_boolean_swap_type(host, monkeypatch):
    plugin, service, world = host
    source = {'hostUuid': HOST, 'supported': True, 'device': 0, 'rdev': '65024', 'swapType': 3, 'compressor': 'lzo'}
    monkeypatch.setattr(plugin, '_swap_direct_preflight', lambda query, state, **kwargs: dict(source))
    for value in (True, 1.25, -1, 32):
        request = {'operationUuid': OPERATION, 'source': source, 'destination': dict(source, swapType=value)}
        with pytest.raises(Rejected, match='INVALID_DEVICE_IDENTITY'):
            plugin.prepare_swap_direct('3' * 32, request)


@pytest.mark.parametrize('exhausted', ['ram', 'slots', 'pool', 'backend', 'no_disk_written_back', None, 'no_disk',
                                       'pool_fits_estimate', 'pool_without_estimate', 'estimate_too_big'])
def test_swap_direct_capacity_is_checked_before_opening_the_device(host, tmp_path, monkeypatch, exhausted):
    import io
    import stat
    plugin, service, world = host
    gib = 1 << 30
    no_disk = exhausted in ('no_disk', 'no_disk_written_back')
    monkeypatch.setattr(plugin, '_swap_direct_capability', lambda state: {'supported': True})
    status = {'host_zram': {'pool_generation': POOL, 'device': '/dev/zram0',
                          'backend': {} if no_disk else {'identity': {'boot_id': 'boot', 'capacity_bytes': gib}}},
              'lifecycle': {'migrationHolds': [{'operation_id': OPERATION, 'pool_generation': POOL}]}}
    monkeypatch.setattr(plugin, '_service', lambda action: status)
    swaps = tmp_path / 'swaps'
    swaps.write_text('Filename Type Size Used Priority\n/dev/zram0 partition %d %d 100\n' %
                     (gib // 1024, (gib - 4096) // 1024 if exhausted == 'slots' else 0))
    monkeypatch.setattr(plugin, 'PROC_SWAPS_PATH', str(swaps))
    monkeypatch.setattr(plugin, 'SYS_BLOCK_PATH', str(tmp_path))
    sysfs = tmp_path / 'zram0'; sysfs.mkdir()
    (sysfs / 'comp_algorithm').write_text('[lzo] lzo-rle')
    (sysfs / 'backing_dev').write_text('none' if no_disk else 'nvme0n1')
    # the estimate cases leave room for gib // 16: less than the cold pages, more than they need compressed
    used = gib if exhausted == 'pool' else gib - gib // 16 if exhausted in ('pool_fits_estimate', 'pool_without_estimate') else 0
    (sysfs / 'mm_stat').write_text('0 0 %d %d' % (used, gib))
    if not no_disk:
        (sysfs / 'bd_stat').write_text('%d 0 0' % (gib // 4096 - 1 if exhausted == 'backend' else 0))
    original_stat = os.lstat
    monkeypatch.setattr(module.os, 'lstat', lambda path: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=65024, st_ino=1)
                        if path == '/dev/zram0' else original_stat(path))
    original_open = open
    monkeypatch.setattr(module, 'open', lambda path, *args, **kwargs:
                        io.StringIO('MemAvailable: %d kB\n' % (0 if exhausted == 'ram' else 2 * gib // 1024))
                        if path == '/proc/meminfo' else original_open(path, *args, **kwargs), raising=False)
    device = Mock(side_effect=RuntimeError('capacity accepted before device open'))
    monkeypatch.setattr(module, '_Descriptor', device)
    command = {'operationUuid': OPERATION, 'poolGeneration': POOL, 'swapDirectSource': False,
               'swapDirectMemoryBytes': str(gib), 'swapDirectColdBytes': str(gib // 8)}
    if exhausted == 'pool_fits_estimate':
        command['swapDirectColdPoolBytes'] = str(gib // 32)
    if exhausted == 'estimate_too_big':
        command['swapDirectColdPoolBytes'] = str(gib // 4)
    if exhausted == 'estimate_too_big':
        with pytest.raises(Rejected, match='SWAP_DIRECT_CAPACITY_UNKNOWN'):
            plugin._swap_direct_preflight(command, {'bootId': 'boot'})
        device.assert_not_called()
    elif exhausted == 'no_disk_written_back':
        # Written-back pages need a writeback disk on the destination.
        command['swapDirectWritebackPages'] = '3'
        with pytest.raises(Rejected, match='DESTINATION_WRITEBACK_REQUIRED'):
            plugin._swap_direct_preflight(command, {'bootId': 'boot'})
        device.assert_not_called()
    elif exhausted and exhausted not in ('no_disk', 'pool_fits_estimate'):
        with pytest.raises(Rejected, match='DESTINATION_CAPACITY_INSUFFICIENT'):
            plugin._swap_direct_preflight(command, {'bootId': 'boot'})
        device.assert_not_called()
    else:
        import contextlib
        import struct
        import errno
        device.side_effect = None
        device.return_value = contextlib.nullcontext(7)
        original_fstat = os.fstat
        # only the fake device descriptor: the test runner reads its own files too
        monkeypatch.setattr(module.os, 'fstat', lambda fd: SimpleNamespace(st_rdev=65024) if fd == 7 else original_fstat(fd))
        operations = []
        def check_empty_ioctl(fd, operation, batch, mutate):
            objs, nr, done, compressor = struct.unpack('=QII32s', batch)
            assert (fd, objs, nr, done, mutate) == (7, 0, 0, 0, True)
            # GET fills the selected compressor; PUT must reuse that buffer.
            if operation == 0xc0305aa0:
                batch[:] = struct.pack('=QII32s', 0, 0, 0, b'lzo')
            elif compressor.rstrip(b'\0') != b'lzo':
                raise OSError(errno.EPROTO, 'compressor mismatch')
            operations.append(operation)
            return 0
        monkeypatch.setattr(module.fcntl, 'ioctl', check_empty_ioctl)
        monkeypatch.setattr(plugin, '_probe_swap_type', Mock(side_effect=RuntimeError('ABI accepted before probe')))
        with pytest.raises(RuntimeError, match='ABI accepted before probe'):
            plugin._swap_direct_preflight(command, {'bootId': 'boot'})
        device.assert_called_once()
        assert operations == [0xc0305aa0, 0xc0305aa1]


@pytest.mark.parametrize('output, expected', [('3\n', 3), ('MADVISE_FAILED\n', 'SWAP_DIRECT_PROBE_MADVISE_FAILED'),
                                              ('NOT_SWAPPED\n', 'SWAP_DIRECT_PROBE_NOT_SWAPPED'), ('', 'SWAP_DIRECT_PROBE_NOT_SWAPPED')])
def test_swap_type_probe_runs_outside_the_agent_cgroup(host, monkeypatch, output, expected):
    # The agent may be kept out of swap, so the probe page is paged out by a child in the root cgroup.
    plugin, service, world = host
    calls = []
    monkeypatch.setattr(type(plugin), '_bounded_command_output',
                        staticmethod(lambda command, timeout: calls.append(command) or output))
    if isinstance(expected, int):
        assert plugin._probe_swap_type() == expected
    else:
        with pytest.raises(Rejected, match=expected):
            plugin._probe_swap_type()
    assert 'echo $$ > /sys/fs/cgroup/cgroup.procs' in calls[0][2]
    assert calls[0][3:] == [module.sys.executable, plugin.SWAP_TYPE_PROBE]


@pytest.mark.parametrize('changed, expected', [(False, 1), (True, 0)])
def test_swap_direct_backing_estimate_counts_only_unchanged_native_wb_pages(host, tmp_path, monkeypatch, changed, expected):
    import ctypes
    import struct
    plugin, service, world = host
    proc = tmp_path / 'proc'
    root = proc / '123'
    root.mkdir(parents=True)
    (root / 'stat').write_text('123 (qemu) ' + ' '.join(['S'] + ['0'] * 18 + ['321']))
    (root / 'maps').write_text('1000-5000 rw-p 00000000 00:00 0 \n')
    # native written back, native compressed, resident, other swap type
    entries = [(1 << 62) | (9 << 5) | 3, (1 << 62) | (10 << 5) | 3, 1 << 63, (1 << 62) | (11 << 5) | 4]
    (root / 'pagemap').write_bytes(struct.pack('=5Q', 0, *entries))
    device = tmp_path / 'zram0'
    device.write_bytes(b'')
    def get_objects(fd, command, batch, mutate):
        assert command == 0xc0305aa0
        address, count, _, comp = struct.unpack('=QII32s', batch)
        objs = (ctypes.c_char * (40 * count)).from_address(address)
        for i in range(count):
            obj = list(struct.unpack_from('=QQQIIiI', objs, i * 40))
            assert obj[0] in (9, 10)
            obj[5] = -errno.EAGAIN if obj[0] == 9 else 0
            struct.pack_into('=QQQIIiI', objs, i * 40, *obj)
        batch[:] = struct.pack('=QII32s', address, count, count, comp)
        if changed:
            entries[0] = 1 << 63
            (root / 'pagemap').write_bytes(struct.pack('=5Q', 0, *entries))
    monkeypatch.setattr(module.fcntl, 'ioctl', get_objects)
    pages, quality = plugin._swap_direct_backing_pages(123, 16384, str(device), 0, 3, str(proc))
    assert (pages, quality) == (expected, 'native_get_pagemap')
    (root / 'maps').write_text('1000-5000 rw-p 00000000 00:00 0 \n6000-a000 rw-p 00000000 00:00 0 \n')
    assert plugin._swap_direct_backing_pages(123, 16384, str(device), 0, 3, str(proc)) == (0, 'guest_mapping_unconfirmed')


def test_swap_direct_quota_is_forwarded_only_through_existing_hold_write(host):
    plugin, service, world = host
    hold = json.loads(plugin.migration_hold({module.http.REQUEST_BODY: json.dumps(dict(
        hostUuid=HOST, operationUuid=OPERATION, resourceUuid='v' * 32, holdAction='acquire',
        poolGeneration=POOL, writebackPages='625004'))}))
    assert hold['status'] == 'Succeeded'
    payload = next(payload for action, payload in service.calls if action == 'migration-hold')
    assert payload['writeback_pages'] == 625004


@pytest.mark.parametrize('action, pages', [('acquire', None), ('acquire', '0'), ('release', None), ('release', '625004'), ('release', 'invalid')])
def test_an_ordinary_migration_hold_is_understood_by_a_service_without_the_quota_field(host, action, pages):
    # The phase-one service rejects a request with a field it does not know.
    plugin, service, world = host
    command = dict(hostUuid=HOST, operationUuid=OPERATION, resourceUuid='v' * 32, holdAction=action, poolGeneration=POOL)
    if pages is not None:
        command['writebackPages'] = pages
    hold = json.loads(plugin.migration_hold({module.http.REQUEST_BODY: json.dumps(command)}))
    assert hold['status'] == 'Succeeded'
    payload = [payload for name, payload in service.calls if name == 'migration-hold'][-1]
    assert set(payload) == {'action', 'operation_id', 'pool_generation'}


@pytest.mark.parametrize('xml, refused', [
    ('<domain><memoryBacking><nosharepages/></memoryBacking></domain>', False),
    ('<domain><memoryBacking><source type="anonymous"/><access mode="private"/></memoryBacking></domain>', False),
    ('<domain><memoryBacking><hugepages/></memoryBacking></domain>', True),
    ('<domain><memoryBacking><source type="memfd"/><access mode="shared"/></memoryBacking></domain>', True),
    ('<domain><memoryBacking><source type="file"/></memoryBacking></domain>', True),
    ('<domain><cpu><numa><cell id="0" memAccess="shared"/></numa></cpu></domain>', True),
    ('<domain><memoryBacking><access mode="private"/></memoryBacking><cpu><numa><cell id="0"/></numa></cpu></domain>', True),
    ('<domain><cpu><numa><cell id="0" memAccess="private"/></numa></cpu></domain>', True),
    ('<domain><cpu><numa><cell id="0"/></numa></cpu></domain>', False),
    ('<domain><devices><memory model="nvdimm"/></devices></domain>', True),
])
def test_swap_direct_refuses_guest_memory_that_qemu_would_reject(xml, refused):
    # Refused in the preflight, such a VM migrates the ordinary way instead of failing in QEMU.
    domain = SimpleNamespace(XMLDesc=lambda flags: xml)
    if refused:
        with pytest.raises(Rejected, match='SWAP_DIRECT_GUEST_MEMORY_UNSUPPORTED'):
            MemoryOptimizationPlugin._swap_direct_guest_memory(domain)
    else:
        MemoryOptimizationPlugin._swap_direct_guest_memory(domain)


@pytest.fixture
def runtime_ksm(host, monkeypatch):
    plugin, service, world = host
    monkeypatch.setattr(module.cherrypy.engine, 'state', module.cherrypy.engine.states.STARTED)
    from zstacklib.utils import qmp
    vm = 'b' * 32
    command = {'hostUuid': HOST, 'resourceUuid': vm, 'action': 'set-ksm',
               'expectedInstanceGeneration': 'g1', 'operationUuid': OPERATION, 'ksmEnabled': False}
    merges = {'/objects/guest-node0': True, '/objects/guest-node1': True}
    calls = []
    def native(action, payload):
        calls.append((action, dict(payload)))
        if action == 'vm-identities':
            return {'identities': {vm: {'uuid': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', 'instance_generation': 'g1', 'pid': 1234, 'start_time': 55}}}
        if action == 'ksm-recovery':
            return {}
        if action == 'status':
            return {'lifecycle': {}}
        raise AssertionError(action)
    def monitor(vm_uuid, action, **args):
        assert vm_uuid == vm
        calls.append((action, args))
        if action == 'qom-set':
            merges[args['path']] = args['value']
            return {}
        if action == 'qom-get':
            return merges[args['path']]
        raise AssertionError(action)
    monkeypatch.setattr(plugin, 'service_call', native)
    monkeypatch.setattr(qmp, 'execute_qmp_command', monitor, raising=False)
    monkeypatch.setattr(plugin, '_vm_ksm_backend', lambda value: {
        'pid': 1234, 'startTime': '55', 'domainId': 7, 'liveNoSharePages': False,
        'backends': [{'path': path, 'merge': enabled} for path, enabled in sorted(merges.items())]})
    monkeypatch.setattr(plugin, '_vm_ksm_headroom', lambda *args: {
        'availableBytes': 8 * 1024 ** 3, 'requiredBytes': 6 * 1024 ** 3})
    monkeypatch.setattr(plugin, '_mem_available', lambda: 8 * 1024 ** 3)
    return plugin, command, merges, calls


def test_runtime_ksm_disables_all_actual_backends_and_arms_durable_recovery(runtime_ksm):
    plugin, command, merges, calls = runtime_ksm
    result = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert result['success'] and result['state']['applied']
    assert list(merges.values()) == [False, False]
    operations = [payload['action'] for action, payload in calls if action == 'ksm-recovery']
    assert operations == ['prepare-ksm-recovery', 'activate-ksm-recovery']
    assert next(i for i, x in enumerate(calls) if x[0] == 'ksm-recovery') < next(i for i, x in enumerate(calls) if x[0] == 'qom-set')
    calls[:] = []
    command['ksmEnabled'] = True
    result = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert result['success'] and list(merges.values()) == [True, True]
    assert not any(action == 'ksm-recovery' for action, _ in calls)


def test_runtime_ksm_headroom_refusal_and_preflight_have_no_side_effects(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    monkeypatch.setattr(plugin, '_vm_ksm_headroom', lambda *args, **kwargs: {'availableBytes': 6, 'requiredBytes': 6})
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and reply['reasonCode'].startswith('KSM_UNMERGE_INSUFFICIENT_MEMORY')
    assert all(merges.values())
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)
    # Memory taken while the estimate ran is seen again under the Host lock.
    monkeypatch.setattr(plugin, '_vm_ksm_headroom', lambda *args, **kwargs: {
        'availableBytes': 8 * 1024 ** 3, 'requiredBytes': 6 * 1024 ** 3})
    monkeypatch.setattr(plugin, '_mem_available', lambda: 5 * 1024 ** 3)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and reply['reasonCode'].startswith('KSM_UNMERGE_INSUFFICIENT_MEMORY')
    assert all(merges.values())
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)


def test_runtime_ksm_unmerge_waits_for_the_memory_service_upgrade(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    monkeypatch.setattr(plugin, '_bounded_command_output',
                        staticmethod(lambda argv, timeout: '40.el8' if argv[0] == 'rpm' else ''))
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    # The old service has no tuning recovery: the running VM keeps its pages merged until the Host is upgraded.
    assert not reply['success'] and reply['reasonCode'] == 'MEMORY_COMPONENT_UPGRADE_REQUIRED', reply
    assert all(merges.values())
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)


def test_runtime_ksm_counts_pages_merged_after_the_scan(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    gib = 1024 ** 3
    monkeypatch.setattr(plugin, '_vm_ksm_headroom', lambda *args, **kwargs: {
        'ksmBytes': gib, 'zeroPageBytes': 0, 'unmergeUpperBoundBytes': gib,
        'availableBytes': 8 * gib, 'requiredBytes': 6 * gib})
    monkeypatch.setattr(plugin, '_mem_available', lambda: 8 * gib)
    # Only the rate the test gives counts, not the rate of the host running the test.
    monkeypatch.setattr(plugin, '_ksm_scan_rate', lambda *args, **kwargs: None)
    # KSM may merge 2 GiB more between the scan and the change: 6 + 1.5 * 2 GiB is needed.
    monkeypatch.setattr(plugin, '_ksm_merge_growth_bytes', lambda elapsed: 2 * gib)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and reply['reasonCode'].startswith('KSM_UNMERGE_INSUFFICIENT_MEMORY')
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)
    monkeypatch.setattr(plugin, '_ksm_merge_growth_bytes', lambda elapsed: 0)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert reply['success'] and any(action == 'qom-set' for action, _ in calls)


def test_runtime_ksm_waits_for_a_busy_host(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm

    def busy(command):
        raise Converging('HOST_OPERATION_IN_PROGRESS', 5)
    monkeypatch.setattr(plugin, '_vm_ksm', busy)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert reply['success'] and reply['status'] == 'Converging'
    assert reply['reasonCode'] == 'HOST_OPERATION_IN_PROGRESS' and reply['retryAfterSeconds'] == 5


def test_hot_memory_on_requires_the_observer_enabled_at_boot(host, tmp_path, monkeypatch):
    plugin, _, _ = host
    config = tmp_path / 'hotmem.json'
    config.write_text('{"interval_seconds":600}')
    monkeypatch.setattr(plugin, 'HOT_MEMORY_CONFIG', str(config))
    # Running, but enabling it at boot did not take.
    unit = {'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'running', 'UnitFileState': 'disabled'}
    monkeypatch.setattr(plugin, '_unit_properties', lambda name, *keys: dict(unit))
    monkeypatch.setattr(plugin, '_bounded_command_output', lambda argv, timeout: '')
    with pytest.raises(Rejected, match='HOT_MEMORY_SERVICE_ENABLE_FAILED'):
        plugin._converge_hot_memory({'enabled': True})
    unit['UnitFileState'] = 'enabled'
    plugin._converge_hot_memory({'enabled': True})


@pytest.mark.parametrize('before,after,error,expected', [
    # A failed observer is started again each round; still not running is a failed start.
    ('failed', {'ActiveState': 'activating', 'SubState': 'start'}, Rejected, 'HOT_MEMORY_SERVICE_START_FAILED'),
    # systemd restarting it after it exited is not a start in progress either.
    ('inactive', {'ActiveState': 'activating', 'SubState': 'auto-restart'}, Rejected, 'HOT_MEMORY_SERVICE_START_FAILED'),
    ('inactive', {'ActiveState': 'activating', 'SubState': 'start'}, Converging, 'HOT_MEMORY_SERVICE_STARTING'),
])
def test_hot_memory_observer_that_keeps_failing_shows_start_failed(host, tmp_path, monkeypatch, before, after, error,
                                                                   expected):
    plugin, _, _ = host
    config = tmp_path / 'hotmem.json'
    config.write_text('{"interval_seconds":600}')
    monkeypatch.setattr(plugin, 'HOT_MEMORY_CONFIG', str(config))
    unit = {'LoadState': 'loaded', 'ActiveState': before, 'SubState': 'dead', 'UnitFileState': 'enabled'}
    commands = []

    def run(argv, timeout):
        commands.append(argv[1])
        if argv[1] == 'enable':
            unit.update(after)
        return ''
    monkeypatch.setattr(plugin, '_unit_properties', lambda name, *keys: dict(unit))
    monkeypatch.setattr(plugin, '_bounded_command_output', run)
    with pytest.raises(error, match=expected) as raised:
        plugin._converge_hot_memory({'enabled': True})
    assert type(raised.value) is error
    assert 'enable' in commands


def test_ksm_merge_growth_is_bounded_by_the_pages_ksmd_scans(tmp_path):
    (tmp_path / 'pages_to_scan').write_text('2000\n')
    (tmp_path / 'sleep_millisecs').write_text('20\n')
    assert MemoryOptimizationPlugin._ksm_merge_growth_bytes(1.0, str(tmp_path)) == 51 * 2000 * 4096
    (tmp_path / 'sleep_millisecs').unlink()
    with pytest.raises(Rejected):
        MemoryOptimizationPlugin._ksm_merge_growth_bytes(1.0, str(tmp_path))


def test_runtime_ksm_queued_after_stop_is_rejected_without_rearming_or_qom_write(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    monkeypatch.setattr(module.cherrypy.engine, 'state', module.cherrypy.engine.states.STOPPED)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and reply['reasonCode'] == 'AGENT_STOPPING'
    assert all(merges.values())
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)


def test_runtime_ksm_allows_large_unmerge_with_required_headroom(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    gib = 1024 ** 3
    asked = []
    def headroom(pid, start_time, count_merged=False):
        asked.append(count_merged)
        return {'ksmBytes': None, 'zeroPageBytes': 0, 'unmergeUpperBoundBytes': 24 * gib,
                'availableBytes': 48 * gib, 'requiredBytes': 40 * gib}
    monkeypatch.setattr(plugin, '_vm_ksm_headroom', headroom)
    monkeypatch.setattr(plugin, '_mem_available', lambda: 48 * gib)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert reply['success'] and list(merges.values()) == [False, False]
    assert asked == [False]
    assert reply['state']['headroom']['requiredBytes'] == 40 * gib
    assert any(action == 'qom-set' for action, _ in calls)


def test_runtime_ksm_unsupported_and_stale_instance_are_not_applied(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    command['expectedInstanceGeneration'] = 'old'
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert reply['reasonCode'] == 'INSTANCE_GENERATION_CONFLICT'
    command['expectedInstanceGeneration'] = 'g1'
    def unsupported(vm):
        raise Rejected('KSM_RUNTIME_UNSUPPORTED_NEXT_START')
    monkeypatch.setattr(plugin, '_vm_ksm_backend', unsupported)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and reply['reasonCode'] == 'KSM_RUNTIME_UNSUPPORTED_NEXT_START'
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)


def test_runtime_ksm_preflight_rejects_another_vm_recovery_before_configuration_save(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    original = plugin.service_call
    active = {'phase': 'Active', 'vm_uuid': 'a' * 32, 'instance_generation': 'g-other',
              'operation_id': '2' * 32}
    monkeypatch.setattr(plugin, 'service_call', lambda action, payload:
                        {'lifecycle': {'ksmRecovery': active}} if action == 'status' else original(action, payload))
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and reply['reasonCode'] == 'KSM_RECOVERY_HOST_BUSY'
    assert all(merges.values())
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)
    # Turning sharing back on for the instance that owns the recovery cancels it.
    active.update(vm_uuid=command['resourceUuid'], instance_generation='g1')
    for path in merges: merges[path] = False
    command['ksmEnabled'] = True
    assert json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))['success']
    assert all(merges.values())
    assert ('ksm-recovery', {'action': 'restore-ksm-recovery', 'operation_id': active['operation_id'],
                             'reason': 'cancelled'}) in calls


def test_runtime_ksm_failure_restores_tuning_and_agent_lifecycle_retries(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    from zstacklib.utils import qmp
    def fail(*args, **kwargs):
        raise IOError('monitor disconnected')
    monkeypatch.setattr(qmp, 'execute_qmp_command', fail, raising=False)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success']
    actions = [payload['action'] for action, payload in calls if action == 'ksm-recovery']
    assert actions == ['prepare-ksm-recovery']
    plugin._restore_ksm_tuning('agent-startup')
    plugin.stop()
    assert calls[-2:] == [('ksm-recovery', {'action': 'restore-ksm-recovery', 'reason': 'agent-startup'}),
                         ('ksm-recovery', {'action': 'restore-ksm-recovery', 'reason': 'agent-stop'})]





def test_runtime_ksm_rolls_back_earlier_backend_when_later_update_fails(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    from zstacklib.utils import qmp
    original = qmp.execute_qmp_command
    failed = {'once': False}
    def partial(action_vm, action, **args):
        if action == 'qom-set' and args['path'] == '/objects/guest-node1' and not failed['once']:
            failed['once'] = True
            raise IOError('second backend unavailable')
        return original(action_vm, action, **args)
    monkeypatch.setattr(qmp, 'execute_qmp_command', partial, raising=False)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and failed['once']
    assert all(merges.values())
    actions = [payload['action'] for action, payload in calls if action == 'ksm-recovery']
    assert actions == ['prepare-ksm-recovery', 'restore-ksm-recovery']
    assert [args['value'] for action, args in calls if action == 'qom-set'] == [False, True]


@pytest.mark.parametrize('enabled', [False, True])
def test_hot_plugged_memory_takes_the_page_sharing_of_the_vm_memory(runtime_ksm, enabled):
    # A runtime change sets the backends that exist then; QEMU gives a new one the machine default.
    plugin, command, merges, calls = runtime_ksm
    for path in list(merges):
        merges[path] = enabled

    plugin.keep_vm_ksm_on_new_memory('b' * 32, lambda: merges.__setitem__('/objects/memdimm0', not enabled))

    assert merges['/objects/memdimm0'] is enabled
    assert [(args['path'], args['value']) for action, args in calls if action == 'qom-set'] == [
        ('/objects/memdimm0', enabled)]


@pytest.mark.parametrize('mixed,replaced', [(True, False), (False, True)])
def test_hot_plugged_memory_is_left_alone_without_one_setting_or_with_another_instance(runtime_ksm, monkeypatch,
                                                                                         mixed, replaced):
    plugin, command, merges, calls = runtime_ksm
    merges['/objects/guest-node0'] = False
    merges['/objects/guest-node1'] = mixed
    backend = plugin._vm_ksm_backend
    instances = iter([1234, 4321 if replaced else 1234])
    monkeypatch.setattr(plugin, '_vm_ksm_backend', lambda value: dict(backend(value), pid=next(instances)))

    plugin.keep_vm_ksm_on_new_memory('b' * 32, lambda: merges.__setitem__('/objects/memdimm0', True))

    assert merges['/objects/memdimm0'] is True
    assert not any(action == 'qom-set' for action, _ in calls)


def test_runtime_ksm_same_vm_can_retry_pending_recovery(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    original = plugin.service_call
    active = {'phase': 'RecoveryPending', 'vm_uuid': 'b' * 32,
              'instance_generation': 'g1', 'operation_id': 'd' * 32}
    def service(action, payload, resource=None):
        if action == 'status':
            return {'lifecycle': {'ksmRecovery': active}}
        if action == 'ksm-recovery' and payload['action'] == 'restore-ksm-recovery':
            calls.append((action, dict(payload)))
            active['phase'] = 'Restored'
            return {}
        return original(action, payload)
    monkeypatch.setattr(plugin, 'service_call', service)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert reply['success'] and list(merges.values()) == [False, False]
    assert [payload['action'] for action, payload in calls if action == 'ksm-recovery'] == [
        'restore-ksm-recovery', 'prepare-ksm-recovery', 'activate-ksm-recovery']








def test_runtime_ksm_retry_activates_prepared_recovery_when_backends_are_already_off(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    for path in merges:
        merges[path] = False
    original = plugin.service_call
    active = {'phase': 'Prepared', 'vm_uuid': command['resourceUuid'],
              'instance_generation': 'g1', 'operation_id': 'd' * 32}
    def service(action, payload, resource=None):
        if action == 'status':
            return {'lifecycle': {'ksmRecovery': active}}
        if action == 'ksm-recovery':
            if (payload.get('vm_uuid') != active['vm_uuid']
                    or payload.get('instance_generation') != active['instance_generation']):
                raise Rejected('KSM_RECOVERY_IDENTITY_CONFLICT')
            calls.append((action, dict(payload)))
            return {}
        return original(action, payload)
    monkeypatch.setattr(plugin, 'service_call', service)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert reply['success'] and reply['state']['applied']
    assert all(value is False for value in merges.values())
    assert [(action, payload) for action, payload in calls if action == 'ksm-recovery'] == [
        ('ksm-recovery', {'action': 'activate-ksm-recovery', 'operation_id': 'd' * 32,
                          'vm_uuid': active['vm_uuid'], 'instance_generation': active['instance_generation']})]
    assert not any(action == 'qom-set' for action, _ in calls)


def test_runtime_ksm_rolls_back_qom_write_when_ack_is_lost(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    from zstacklib.utils import qmp
    original = qmp.execute_qmp_command
    lost = {'once': False}
    def lose_ack(vm_uuid, action, **args):
        result = original(vm_uuid, action, **args)
        if action == 'qom-set' and args['value'] is False and not lost['once']:
            lost['once'] = True
            raise IOError('monitor reply lost after QEMU accepted update')
        return result
    monkeypatch.setattr(qmp, 'execute_qmp_command', lose_ack, raising=False)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and lost['once']
    assert all(merges.values())
    assert [args['value'] for action, args in calls if action == 'qom-set'] == [False, True]
    assert [payload['action'] for action, payload in calls if action == 'ksm-recovery'] == [
        'prepare-ksm-recovery', 'restore-ksm-recovery']


def test_runtime_ksm_does_not_rollback_into_replacement_instance(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    from zstacklib.utils import qmp
    generation = {'value': 'g1'}
    def service(action, payload, resource=None):
        if action == 'vm-identities':
            vm = command['resourceUuid']
            return {'identities': {vm: {'uuid': 'b' * 32, 'instance_generation': generation['value'],
                                        'pid': 1234, 'start_time': 55}}}
        if action == 'ksm-recovery':
            calls.append((action, dict(payload)))
            return {}
        if action == 'status':
            return {'lifecycle': {}}
        raise AssertionError(action)
    monkeypatch.setattr(plugin, 'service_call', service)
    original = qmp.execute_qmp_command
    def replacement(vm_uuid, action, **args):
        result = original(vm_uuid, action, **args)
        if action == 'qom-set' and args['value'] is False:
            generation['value'] = 'g2'
            raise IOError('monitor disconnected after VM replacement')
        return result
    monkeypatch.setattr(qmp, 'execute_qmp_command', replacement, raising=False)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and 'monitor disconnected' in reply['reason']
    assert list(merges.values()) == [False, True]
    assert [args['value'] for action, args in calls if action == 'qom-set'] == [False]
    assert [payload['action'] for action, payload in calls if action == 'ksm-recovery'] == ['prepare-ksm-recovery']


def test_runtime_ksm_rechecks_instance_before_each_rollback_qmp_call(runtime_ksm, monkeypatch):
    plugin, command, merges, calls = runtime_ksm
    from zstacklib.utils import qmp
    generation = {'value': 'g1'}
    identity_calls = {'count': 0}
    def service(action, payload, resource=None):
        if action == 'vm-identities':
            identity_calls['count'] += 1
            result = {'identities': {command['resourceUuid']: {
                'uuid': 'b' * 32, 'instance_generation': generation['value'], 'pid': 1234, 'start_time': 55}}}
            # The first rollback identity check succeeds, then the VM is replaced
            # before the next QMP call revalidates it.
            if identity_calls['count'] == 4:
                generation['value'] = 'g2'
                for path in merges:
                    merges[path] = False
            return result
        if action == 'ksm-recovery':
            calls.append((action, dict(payload)))
            return {}
        if action == 'status':
            return {'lifecycle': {}}
        raise AssertionError(action)
    monkeypatch.setattr(plugin, 'service_call', service)
    original = qmp.execute_qmp_command
    failed = {'once': False}
    def partial(vm_uuid, action, **args):
        if action == 'qom-set' and args['path'] == '/objects/guest-node1' and args['value'] is False and not failed['once']:
            original(vm_uuid, action, **args)
            failed['once'] = True
            raise IOError('second backend acknowledgement lost')
        return original(vm_uuid, action, **args)
    monkeypatch.setattr(qmp, 'execute_qmp_command', partial, raising=False)
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and failed['once']
    assert identity_calls['count'] >= 5
    # Only the original close writes ran; the recovery path did not write into g2.
    assert [args['value'] for action, args in calls if action == 'qom-set'] == [False, False]
    assert [payload['action'] for action, payload in calls if action == 'ksm-recovery'] == ['prepare-ksm-recovery']


def test_agent_http_shutdown_restores_temporary_ksm_tuning(host, monkeypatch):
    plugin, service, world = host
    engine = Mock()
    monkeypatch.setattr(module.cherrypy, 'engine', engine)
    monkeypatch.setattr(module.kvmagent, 'get_http_server', lambda: Mock())
    calls = []
    monkeypatch.setattr(plugin, '_service', lambda action, payload: calls.append((action, payload)))
    plugin.start()
    event, handler = engine.subscribe.call_args.args
    assert event == 'stop'
    handler()
    assert calls == [
        ('ksm-recovery', {'action': 'restore-ksm-recovery', 'reason': 'agent-startup'}),
        ('ksm-recovery', {'action': 'restore-ksm-recovery', 'reason': 'agent-stop'})]


@pytest.mark.parametrize('alias', [False, True])
def test_vm_ksm_headroom_uses_only_mergeable_present_ksm_and_zero_pages(tmp_path, monkeypatch, alias):
    import struct
    monkeypatch.setattr(module.linux, 'monotime', time.monotonic, raising=False)
    proc = tmp_path
    root = proc / '1234'
    root.mkdir()
    (root / 'smaps').write_text('00001000-00005000 rw-p 00000000 00:00 0\nRss: 8 kB\nVmFlags: rd wr mg\n'
                               '00005000-00006000 rw-p 00000000 00:00 0\nVmFlags: rd wr\n')
    entries = [0, (1 << 63) | 1, (1 << 63) | 2, (1 << 63) | (1 if alias else 3), (1 << 62) | 4, (1 << 63) | 4]
    (root / 'pagemap').write_bytes(struct.pack('=6Q', *entries))
    flags = [0] * 1024
    flags[1], flags[2], flags[4] = 1 << 21, 1 << 24, 1 << 21
    (proc / 'kpageflags').write_bytes(struct.pack('=1024Q', *flags))
    (root / 'stat').write_text('1234 (qemu) ' + ' '.join(['0'] * 19 + ['55']))
    # The VMA bound exceeds available, but the counted KSM/zero pages fit.
    (proc / 'meminfo').write_text('MemAvailable: 4194324 kB\n')
    result = MemoryOptimizationPlugin._vm_ksm_headroom(1234, '55', str(proc))
    assert result['ksmBytes'] == (2 if alias else 1) * 4096
    assert result['zeroPageBytes'] == 4096
    assert result['requiredBytes'] == 4 * 1024 ** 3 + (18432 if alias else 12288)
    assert result['requiredBytes'] < result['availableBytes'] == 4 * 1024 ** 3 + 20 * 1024
    with pytest.raises(Rejected, match='INSTANCE_GENERATION_CONFLICT'):
        MemoryOptimizationPlugin._vm_ksm_headroom(1234, '54', str(proc))


def test_vm_ksm_headroom_fast_bound_covers_zero_mappings_without_page_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(module.linux, 'monotime', time.monotonic, raising=False)
    root = tmp_path / '1234'; root.mkdir()
    # Zero-page mappings can have zero RSS; all 16GiB must remain in the bound.
    # A further 32GiB nonmergeable mapping does not contribute.
    (root / 'smaps').write_text('00000000-400000000 rw-p 00000000 00:00 0\nRss: 0 kB\nVmFlags: rd wr mg\n'
                               '400000000-c00000000 rw-p 00000000 00:00 0\nRss: 33554432 kB\nVmFlags: rd wr\n')
    (root / 'stat').write_text('1234 (qemu) ' + ' '.join(['0'] * 19 + ['55']))
    (tmp_path / 'meminfo').write_text('MemAvailable: 67108864 kB\n')
    # There is deliberately no pagemap or kpageflags: opening either would fail.
    result = MemoryOptimizationPlugin._vm_ksm_headroom(1234, '55', str(tmp_path))
    assert result['unmergeUpperBoundBytes'] == 16 * 1024 ** 3
    assert result['requiredBytes'] == 28 * 1024 ** 3
    assert result['ksmBytes'] is None and result['zeroPageBytes'] is None
    with pytest.raises(Rejected, match='INSTANCE_GENERATION_CONFLICT'):
        MemoryOptimizationPlugin._vm_ksm_headroom(1234, '54', str(tmp_path))


@pytest.mark.parametrize('memory_bytes,budget', [(4 << 30, 20), (16 << 30, 32),
                                                  (64 << 30, 120), (1024 << 30, 120), (32 << 20, 20)])
def test_vm_ksm_headroom_scan_timeout_reports_completed_pages(tmp_path, monkeypatch, runtime_ksm, memory_bytes, budget):
    root = tmp_path / '1234'; root.mkdir()
    (root / 'smaps').write_text('00000000-%x rw-p 00000000 00:00 0\nVmFlags: rd wr mg\n' % memory_bytes)
    (root / 'stat').write_text('1234 (qemu) ' + ' '.join(['0'] * 19 + ['55']))
    (tmp_path / 'meminfo').write_text('MemAvailable: 0 kB\n')
    (root / 'pagemap').write_bytes(b'\0' * (8192 * 8))
    (tmp_path / 'kpageflags').write_bytes(b'')
    clock = iter([0, 1, budget + 1])
    monkeypatch.setattr(module.linux, 'monotime', lambda: next(clock), raising=False)
    with pytest.raises(Rejected, match='KSM_UNMERGE_ESTIMATE_TIMEOUT') as caught:
        MemoryOptimizationPlugin._vm_ksm_headroom(1234, '55', str(tmp_path))
    assert str(caught.value) == caught.value.reason == 'KSM_UNMERGE_ESTIMATE_TIMEOUT'
    assert 'scanned=8192/%d pages' % (memory_bytes // 4096) in caught.value.details
    assert 'budget=%ds' % budget in caught.value.details
    assert '%' in caught.value.details
    plugin, command, merges, calls = runtime_ksm
    monkeypatch.setattr(module.linux, 'monotime', time.monotonic, raising=False)
    monkeypatch.setattr(plugin, '_vm_ksm_headroom', Mock(side_effect=caught.value))
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert reply['success'] is False and reply['status'] == 'Failed'
    assert reply['reasonCode'] == 'KSM_UNMERGE_ESTIMATE_TIMEOUT'
    assert reply['reason'] == caught.value.details
    assert all(merges.values())
    assert not any(action in ('qom-set', 'ksm-recovery') for action, _ in calls)


def test_runtime_ksm_scan_budget_does_not_extend_host_lock_wait(runtime_ksm, monkeypatch):
    from contextlib import contextmanager
    plugin, command, merges, calls = runtime_ksm
    waits = []
    @contextmanager
    def locked(wait):
        waits.append(wait)
        yield
    monkeypatch.setattr(plugin, '_host_lock', locked)
    command['communication'] = {'communicationSeconds': 180}
    result = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert result['success']
    assert waits == [15]


@pytest.mark.parametrize('replacement,unsupported', [(False, False), (True, False), (False, True), (True, True)])
def test_vm_readback_only_queries_target_and_rejects_replaced_identity(host, monkeypatch, replacement, unsupported):
    plugin, service, world = host
    vm = 'b' * 32
    identity = {'uuid': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                'instance_generation': 'g1', 'pid': 1234, 'start_time': 55}
    calls = []

    def native(action, payload):
        calls.append((action, payload))
        if action == 'vm-policy-state':
            assert payload == {'_resource': vm}
            return {'identity': identity, 'binding_generation': 'g1', 'binding_mode': 'deny'}
        if action == 'vm-identities':
            assert payload == {'vm_uuids': [vm]}
            return {'identities': {vm: dict(identity, instance_generation='g2' if replacement else 'g1')}}
        raise AssertionError('unexpected full-host observation: ' + action)

    def backend(value):
        assert value == vm
        if unsupported:
            raise Rejected('KSM_RUNTIME_UNSUPPORTED_NEXT_START')
        return {'pid': 1234, 'startTime': '55', 'liveNoSharePages': True,
                'backends': [{'path': '/objects/guest-node0', 'merge': False}]}

    monkeypatch.setattr(plugin, 'service_call', native)
    monkeypatch.setattr(plugin, '_observe', Mock(side_effect=AssertionError('full host observation')))
    monkeypatch.setattr(plugin, '_vm_ksm_backend', backend)
    result = plugin.state({module.http.REQUEST_BODY: json.dumps(
        {'hostUuid': HOST, 'resourceUuid': vm, 'vmMemoryState': True})})
    if isinstance(result, str):
        result = json.loads(result)
    state = result['state']
    plugin._observe.assert_not_called()
    if replacement:
        assert 'vms' not in state
        assert state['vmMemoryState']['reasonCode'] == 'VM_MEMORY_STATE_UNKNOWN'
    else:
        assert set(state['vms']) == {vm}
        assert state['vms'][vm] == {'instanceGeneration': 'g1', 'binding_generation': 'g1', 'binding_mode': 'deny'}
        assert state['vmMemoryState']['supported'] is not unsupported
    assert len(calls) == 2


def test_a_binding_reads_one_vm_identity_without_observing_the_host(host, monkeypatch):
    plugin, service, world = host
    vm = 'b' * 32
    calls = []
    def native(action, payload):
        calls.append(action)
        assert (action, payload) == ('vm-identities', {'vm_uuids': [vm]})
        return {'identities': {vm: {'uuid': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', 'instance_generation': 'g1'}}}
    monkeypatch.setattr(plugin, 'service_call', native)
    monkeypatch.setattr(plugin, '_observe', Mock(side_effect=AssertionError('full host observation')))
    result = json.loads(plugin.state({module.http.REQUEST_BODY: json.dumps(
        {'hostUuid': HOST, 'resourceUuid': vm, 'vmIdentity': True})}))
    assert result['state'] == {'vms': {vm: {'instanceGeneration': 'g1'}}}
    assert calls == ['vm-identities']


def test_page_sharing_on_a_host_without_the_service_takes_effect_at_the_next_start(host, monkeypatch):
    # Other operating systems and architectures have no service; the setting must still be saved.
    plugin, service, world = host
    monkeypatch.setattr(plugin, '_managed_service_installed', lambda: False)
    monkeypatch.setattr(plugin, '_service_available', lambda: False)
    monkeypatch.setattr(plugin, 'service_call', Mock(side_effect=AssertionError('no service to call')))
    monkeypatch.setattr(plugin, '_observe', Mock(side_effect=AssertionError('full host observation')))
    result = json.loads(plugin.state({module.http.REQUEST_BODY: json.dumps(
        {'hostUuid': HOST, 'resourceUuid': 'b' * 32, 'vmMemoryState': True})}))
    assert result['success']
    assert result['state']['vmMemoryState'] == {'supported': False, 'reasonCode': 'KSM_RUNTIME_UNSUPPORTED_NEXT_START'}


def test_page_sharing_while_the_installed_service_is_down_is_unknown_not_next_start(host, monkeypatch):
    # The Host has the service but it exited or was stopped: the change waits for it to come back.
    plugin, service, world = host
    world['unit'] = 'inactive'
    monkeypatch.setattr(plugin, 'service_call', Mock(side_effect=IOError('memory service socket missing')))
    monkeypatch.setattr(plugin, '_observe', Mock(side_effect=AssertionError('full host observation')))
    result = json.loads(plugin.state({module.http.REQUEST_BODY: json.dumps(
        {'hostUuid': HOST, 'resourceUuid': 'b' * 32, 'vmMemoryState': True})}))
    assert result['success']
    assert result['state']['vmMemoryState']['reasonCode'] == 'VM_MEMORY_STATE_UNKNOWN'
    assert 'supported' not in result['state']['vmMemoryState']


def test_runtime_ksm_discovers_backend_names_and_requires_merge_capability(host, monkeypatch, tmp_path):
    import builtins
    from zstacklib.utils import qmp
    import libvirt
    plugin, service, world = host
    path = tmp_path / 'stat'
    path.write_text('1234 (qemu) ' + ' '.join(['0'] * 19 + ['55']))
    real_open = builtins.open
    monkeypatch.setattr(builtins, 'open', lambda p, *a, **kw: real_open(path if p == '/proc/1234/stat' else p, *a, **kw))
    domain = SimpleNamespace(isActive=lambda: True, ID=lambda: 7, XMLDesc=lambda flags: '<domain><memoryBacking><nosharepages/></memoryBacking></domain>')
    conn = SimpleNamespace(lookupByUUIDString=lambda uuid: domain, close=lambda: None)
    monkeypatch.setattr(libvirt, 'openReadOnly', lambda uri: conn, raising=False)
    monkeypatch.setattr(module.linux, 'get_vm_pid', lambda uuid: 1234, raising=False)
    supported = [True]
    def monitor(vm, action, **args):
        if action == 'query-memdev': return [{'id': 'node-42', 'size': 8192}]
        if action == 'qom-list' and args['path'] == '/objects': return [{'name': 'node-42', 'type': 'child<memory-backend-ram>'}]
        if action == 'qom-list': return [{'name': 'merge', 'type': 'bool'}] if supported[0] else []
        if action == 'qom-get':
            assert args['path'] == '/objects/node-42'
            return False
        raise AssertionError('read-only discovery attempted ' + action)
    monkeypatch.setattr(qmp, 'execute_qmp_command', monitor, raising=False)
    proof = plugin._vm_ksm_backend('b' * 32)
    assert proof['backends'] == [{'path': '/objects/node-42', 'merge': False}]
    assert proof['liveNoSharePages'] and proof['startTime'] == '55'
    supported[0] = False
    with pytest.raises(Rejected, match='KSM_RUNTIME_UNSUPPORTED_NEXT_START'):
        plugin._vm_ksm_backend('b' * 32)


def test_vm_reclaim_readback_cannot_claim_a_replaced_instance(host, monkeypatch):
    plugin, service, world = host
    def changed(action, payload):
        result = service(action, payload)
        if action == 'vm-policy-state': return dict(result, instance_generation='replacement')
        return result
    monkeypatch.setattr(plugin, 'service_call', changed)
    command = {'hostUuid': HOST, 'action': 'bind', 'resourceUuid': 'b' * 32,
               'expectedInstanceGeneration': 'g1', 'participation': 'deny'}
    reply = json.loads(plugin.vm_efficiency({'body': json.dumps(command)}))
    assert not reply['success'] and reply['reasonCode'] == 'VM_POLICY_READBACK_MISMATCH'


SWAP = 'c0ffee00-0000-4000-8000-000000000001'
SWAP_DISK = {'device': '/dev/nvme1n1', 'uuid': SWAP, 'stage': 'ACTIVE', 'reasons': []}


@pytest.fixture
def swap_host(host, tmp_path, monkeypatch):
    """A Host reclaiming to its swap disk: the ZRAM service is stopped."""
    import stat
    plugin, service, world = host
    world['unit'] = 'inactive'
    disks = FakeSwapDisks(disk=dict(SWAP_DISK))
    monkeypatch.setattr(plugin, '_swap_disk_manager', lambda host_uuid: disks)
    swaps = tmp_path / 'swap-backend-swaps'
    # 4 GiB swap disk with 1 GiB in use.
    swaps.write_text('Filename Type Size Used Priority\n/dev/nvme1n1 partition %d %d -2\n' % (4 << 20, 1 << 20))
    monkeypatch.setattr(plugin, 'PROC_SWAPS_PATH', str(swaps))
    original_lstat = os.lstat
    monkeypatch.setattr(module.os, 'lstat', lambda path, *args, **kwargs:
                        SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=66305, st_ino=2)
                        if path == '/dev/nvme1n1' else original_lstat(path, *args, **kwargs))
    return plugin, service, world, disks, swaps


def swap_hold(plugin, action='acquire', operation=OPERATION, generation=SWAP, pages=None):
    command = dict(hostUuid=HOST, operationUuid=operation, resourceUuid='v' * 32, holdAction=action,
                   poolGeneration=generation)
    if pages is not None:
        command['writebackPages'] = str(pages)
    return json.loads(plugin.migration_hold({module.http.REQUEST_BODY: json.dumps(command)}))


def test_a_swap_backend_migration_hold_is_kept_by_the_agent_and_blocks_swap_disk_changes(swap_host):
    plugin, service, world, disks, _ = swap_host
    other = 'f' * 32
    assert swap_hold(plugin)['status'] == 'Succeeded'
    # The ZRAM service is stopped: the Agent keeps the hold itself.
    assert [action for action, _ in service.calls if action == 'migration-hold'] == []
    for action in ('disable', 'prepare'):
        refused = swap_disk_request(plugin, action=action, candidateId='candidate:x')
        assert (refused['success'], refused['reasonCode']) == (False, 'SWAP_DISK_MIGRATION_HELD')
    assert disks.calls == []
    # A destination reserves its incoming cold pages: 3 GiB are free on the disk.
    assert swap_hold(plugin, pages=(2 << 30) // 4096)['status'] == 'Succeeded'
    refused = swap_hold(plugin, operation=other, pages=(2 << 30) // 4096)
    assert (refused['status'], refused['reasonCode']) == ('Failed', 'MIGRATION_HOLD_SWAP_SPACE_INSUFFICIENT')
    assert swap_hold(plugin, operation=other, pages=(1 << 30) // 4096)['status'] == 'Succeeded'
    stale = swap_hold(plugin, operation='e' * 32, generation='another-disk')
    assert (stale['status'], stale['reasonCode']) == ('Failed', 'MIGRATION_HOLD_POOL_CHANGED')
    assert swap_hold(plugin, action='release')['status'] == 'Succeeded'
    assert swap_hold(plugin, action='release', operation=other)['status'] == 'Succeeded'
    assert swap_disk_request(plugin, action='disable')['success'] is True
    assert disks.calls == [('disable',)]


def test_a_swap_disk_that_turned_unhealthy_still_releases_its_hold(swap_host):
    plugin, service, world, disks, _ = swap_host
    assert swap_hold(plugin)['status'] == 'Succeeded'
    # Say another swap device became active: the disk no longer serves as the backend.
    disks.disk['reasons'] = ['OTHER_SWAP_ACTIVE']
    assert swap_hold(plugin, action='release')['status'] == 'Succeeded'
    assert [action for action, _ in service.calls if action == 'migration-hold'] == []
    assert plugin._swap_holds() == {}
    disks.disk['reasons'] = []
    assert swap_disk_request(plugin, action='disable', candidateId='candidate:x').get('reasonCode') \
        != 'SWAP_DISK_MIGRATION_HELD'


def test_a_swap_backend_hold_does_not_survive_a_reboot(swap_host):
    plugin, service, world, disks, _ = swap_host
    assert swap_hold(plugin)['status'] == 'Succeeded'
    plugin._current_boot_id = lambda: 'next-boot'
    assert swap_disk_request(plugin, action='disable')['success'] is True


def test_the_disk_swap_backend_is_reported_with_its_swap_disk_generation(swap_host, monkeypatch):
    plugin, service, world, disks, _ = swap_host
    monkeypatch.setattr(plugin, '_observe_ksm', lambda: {})
    monkeypatch.setattr(plugin, '_unit_properties', lambda *args: {})
    monkeypatch.setattr(plugin, '_complete_vm_inventory', lambda native, swap=False: ({}, True))
    monkeypatch.setattr(plugin, '_observed_control', lambda unit, zram: 'drained')
    monkeypatch.setattr(plugin, '_no_recorded_pool', lambda: True)
    monkeypatch.setattr(plugin, '_swap_direct_capability', lambda state: {})
    state = MemoryOptimizationPlugin._observe(plugin)
    assert state['reclaim'] == {'backend': 'swap', 'generation': SWAP}


def test_swap_direct_capability_of_the_disk_swap_backend(direct_host, monkeypatch):
    import errno
    import stat
    plugin, service, world, state, conn, query, kernel, _, _, _ = direct_host
    state = {'bootId': 'boot', 'reclaim': {'backend': 'swap', 'generation': SWAP}, 'zram': {'poolGeneration': 'none'}}
    monkeypatch.setattr(plugin, '_swap_backend_disk', lambda: dict(SWAP_DISK))
    original_lstat = module.os.lstat
    monkeypatch.setattr(module.os, 'lstat', lambda path, *args, **kwargs:
                        SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=66305, st_ino=2)
                        if path == '/dev/nvme1n1' else original_lstat(path, *args, **kwargs))
    swap_abi = Mock()
    monkeypatch.setattr(plugin, '_swap_direct_swap_abi', swap_abi)
    capability = plugin._swap_direct_capability(state)
    assert (capability['backend'], capability['backendGeneration'], capability['poolGeneration']) == ('swap', SWAP, None)
    assert (capability['sourceRead'], capability['targetInstall'], capability['supported']) == (True, True, True)
    swap_abi.assert_called_once()
    kernel.assert_not_called()
    plugin._swap_direct_capability_cache = None
    swap_abi.side_effect = IOError(errno.ENOTTY, 'not a zs kernel')
    capability = plugin._swap_direct_capability(state)
    assert (capability['sourceRead'], capability['targetInstall']) == (True, False)
    assert capability['targetReasonCode'] == 'SWAP_DIRECT_KERNEL_ABI_UNSUPPORTED'


def test_swap_direct_preflight_on_the_disk_swap_backend(preflight_host, swap_host, monkeypatch):
    plugin, world, zram_abi, qemu, state, vm = preflight_host
    _, service, _, disks, swaps = swap_host
    gib = 1 << 30
    # The ZRAM service is stopped: the VM's instance is its QEMU process, as the observation reports it.
    state = dict(state, reclaim={'backend': 'swap', 'generation': SWAP}, vms={vm: {'instanceGeneration': 'qemu:902:55'}})
    swap_abi = Mock()
    monkeypatch.setattr(plugin, '_swap_direct_swap_abi', swap_abi)
    stopped = Mock(side_effect=IOError(errno.ENOENT, 'no service socket'))
    monkeypatch.setattr(plugin, '_service', stopped)
    command = {'operationUuid': OPERATION, 'poolGeneration': SWAP, 'resourceUuid': vm, 'swapDirectSource': True,
               'swapDirectMode': 'source', 'expectedInstanceGeneration': 'qemu:902:55'}
    with pytest.raises(Rejected, match='SWAP_DIRECT_MIGRATION_HOLD_MISSING'):
        plugin._swap_direct_preflight(command, state)
    assert swap_hold(plugin)['status'] == 'Succeeded'
    result = plugin._swap_direct_preflight(command, state)
    assert (result['backend'], result['backendGeneration'], result['poolGeneration']) == ('swap', SWAP, SWAP)
    assert result['instanceGeneration'] == 'qemu:902:55'
    with pytest.raises(Rejected, match='SWAP_DIRECT_VM_IDENTITY_CHANGED'):
        plugin._swap_direct_preflight(dict(command, expectedInstanceGeneration='qemu:902:54'), state)
    assert (result['device'], result['rdev'], result['compressor'], result['swapType']) == (None, '66305', None, 3)
    assert result['coldPoolBytes'] == result['coldBytes'] == str(1 << 20)
    assert 'backingPages' not in result
    swap_abi.assert_not_called(); zram_abi.assert_not_called()
    full = plugin._swap_direct_preflight(dict(command, swapDirectMode='full'), state)
    assert full['backend'] == 'swap' and 'backingPages' not in full
    swap_abi.assert_called_once(); zram_abi.assert_not_called()
    with pytest.raises(Rejected, match='SWAP_DIRECT_POOL_IDENTITY_CHANGED'):
        plugin._swap_direct_preflight(dict(command, poolGeneration='another-disk'), state)
    # A destination: 3 GiB free, 1 GiB reserved by another incoming migration.
    world['vm_identities'] = {}
    assert swap_hold(plugin, operation='f' * 32, pages=gib // 4096)['status'] == 'Succeeded'
    incoming = {'operationUuid': OPERATION, 'poolGeneration': SWAP, 'resourceUuid': vm, 'swapDirectSource': False,
                'swapDirectMemoryBytes': str(gib), 'swapDirectColdBytes': str(2 * gib)}
    empty = dict(state, vms={})
    monkeypatch.setattr(plugin, '_libvirt_vm_generations', lambda: ({}, True))
    assert plugin._swap_direct_preflight(incoming, empty)['supported'] is True
    # The VM started here after the observation: libvirt is asked again, as the service would be.
    monkeypatch.setattr(plugin, '_libvirt_vm_generations', lambda: ({vm: {}}, True))
    with pytest.raises(Rejected, match='SWAP_DIRECT_DESTINATION_VM_PRESENT'):
        plugin._swap_direct_preflight(incoming, empty)
    monkeypatch.setattr(plugin, '_libvirt_vm_generations', lambda: ({}, True))
    with pytest.raises(Rejected, match='SWAP_DIRECT_DESTINATION_CAPACITY_INSUFFICIENT'):
        plugin._swap_direct_preflight(dict(incoming, swapDirectColdBytes=str(2 * gib + 4096)), empty)
    swaps.write_text(swaps.read_text() + '/dev/zram0 partition 1024 0 100\n')
    with pytest.raises(Rejected, match='SWAP_DIRECT_EXCLUSIVE_SWAP_REQUIRED'):
        plugin._swap_direct_preflight(incoming, empty)
    stopped.assert_not_called()


def test_a_disk_swap_host_reports_each_vm_instance_by_its_qemu_process(swap_host, monkeypatch):
    plugin, service, world, disks, _ = swap_host
    vm, gone = '3' * 32, '4' * 32
    monkeypatch.setattr(plugin, '_libvirt_vm_generations', lambda: ({vm: {}, gone: {}}, True))
    monkeypatch.setattr(plugin, '_service_available', lambda: False)
    monkeypatch.setattr(module.linux, 'get_vm_pid', lambda uuid: '902' if uuid == vm else None, raising=False)
    real = MemoryOptimizationPlugin._swap_direct_process_generation
    monkeypatch.setattr(plugin, '_swap_direct_process_generation',
                        lambda pid, emulator=None: (int(pid), '55') if pid else real(pid))
    inventory, complete = plugin._complete_vm_inventory({}, swap=True)
    assert complete and inventory[vm] == {'instanceGeneration': 'qemu:902:55'}
    assert inventory[gone] == {'identityReason': 'VM_IDENTITY_UNAVAILABLE'}
    # Without the disk-swap backend, a stopped service still leaves the instance unknown.
    inventory, _ = plugin._complete_vm_inventory({}, swap=False)
    assert inventory[vm] == {'identityReason': 'VM_IDENTITY_UNAVAILABLE'}


def test_swap_direct_swap_mode_names_both_swap_types_and_the_destination_disk(host, monkeypatch):
    plugin, service, world = host
    source = {'hostUuid': HOST, 'bootId': 'boot', 'poolGeneration': SWAP, 'instanceGeneration': 'vm-generation',
              'device': None, 'rdev': '66305', 'swapType': 1, 'compressor': None, 'qemuSha256': 'qemu-hash',
              'backendIdentity': {}, 'supported': True, 'backend': 'swap'}
    queries = []
    monkeypatch.setattr(plugin, '_swap_direct_preflight',
                        lambda query, state, **kwargs: queries.append(query) or dict(source))
    destination = dict(source, hostUuid='2' * 32, swapType=2, rdev='66306')
    params = plugin.prepare_swap_direct('3' * 32, {'operationUuid': OPERATION, 'source': source,
                                                   'destination': destination})
    assert params == {'x-swap-direct': True, 'x-swap-direct-mode': 'swap', 'x-swap-direct-source-type': 1,
                      'x-swap-direct-dest-type': 2, 'x-swap-direct-dest-rdev': 66306}
    assert queries[-1]['swapDirectMode'] == 'full'
    # Two different backends never move cold pages as cold pages.
    with pytest.raises(Rejected, match='SWAP_DIRECT_PEER_NOT_PREPARED'):
        plugin.prepare_swap_direct('3' * 32, {'operationUuid': OPERATION, 'source': source,
                                              'destination': dict(destination, backend='zram', compressor='lzo')})
    # A swap source reads its cold pages back like a ZRAM one.
    assert plugin.prepare_swap_direct('3' * 32, {'operationUuid': OPERATION, 'mode': 'source', 'source': source}) == \
        {'x-swap-direct': True, 'x-swap-direct-mode': 'source', 'x-swap-direct-source-type': 1}
