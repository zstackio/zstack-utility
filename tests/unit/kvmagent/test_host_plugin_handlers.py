# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false, reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownParameterType=false, reportMissingParameterType=false, reportUnusedImport=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnannotatedClassAttribute=false, reportAny=false, reportAttributeAccessIssue=false
from __future__ import annotations
"""
Handler-level unit tests for kvmagent.plugins.host_plugin.

Each test imports the REAL handler code, constructs a request dict,
calls the handler method, and asserts on the JSON response.
System dependencies (shell, linux, libvirt) are mocked.
"""
import io
import json
import os
import uuid
import pytest
from unittest.mock import patch, MagicMock, mock_open

from zstacklib.utils import jsonobject
from zstacklib.utils import http
from zstacklib.system.linux.decorators import retry as real_retry

# Import the real modules under test
from kvmagent import kvmagent as kva
from kvmagent.plugins import host_plugin


def _make_req(body_dict=None):
    """Build a request dict in the format handlers expect."""
    body = json.dumps(body_dict or {})
    return {
        http.REQUEST_BODY: body,
        http.REQUEST_HEADER: {},
    }


def _make_plugin():
    """Create a HostPlugin instance with minimal mocked init."""
    plugin = host_plugin.HostPlugin.__new__(host_plugin.HostPlugin)
    plugin.config = {}
    plugin.host_uuid = 'test-host-uuid-1234'
    plugin.host_socket = None
    # libvirt_version and qemu_version are properties backed by mocked calls:
    #   linux.get_libvirt_version() and qemu.get_version()
    from zstacklib.utils import linux, qemu
    linux.get_libvirt_version.return_value = '6.0.0'
    qemu.get_version.return_value = '4.2.0'
    return plugin


@pytest.fixture(autouse=True)
def _default_distribution():
    with patch.object(kva, 'get_host_distribution', return_value='centos'):
        yield


@pytest.mark.kvmagent
class TestHostPluginPing:
    """Test host_plugin.ping handler."""

    def test_ping_returns_host_uuid(self):
        plugin = _make_plugin()
        plugin.config[kva.SEND_COMMAND_URL] = 'http://mn:8080/callback'
        plugin.config[kva.VERSION] = '4.6.0'

        req = _make_req({
            'kvmagentPhysicalMemoryUsageAlarmThreshold': 0.9,
            'kvmagentPhysicalMemoryUsageHardLimit': 0.95,
        })

        result = plugin.ping(req)
        rsp = json.loads(result)

        assert rsp['success'] is True
        assert rsp['hostUuid'] == 'test-host-uuid-1234'
        assert rsp['sendCommandUrl'] == 'http://mn:8080/callback'
        assert rsp['version'] == '4.6.0'

    def test_ping_reads_version_from_file_when_not_in_config(self):
        plugin = _make_plugin()
        plugin.config[kva.SEND_COMMAND_URL] = 'http://mn:8080/callback'
        # VERSION not in config

        req = _make_req({
            'kvmagentPhysicalMemoryUsageAlarmThreshold': 0.9,
            'kvmagentPhysicalMemoryUsageHardLimit': 0.95,
        })

        with patch('os.path.exists') as mock_exists, \
             patch('builtins.open', mock_open(read_data='4.5.0\n')):
            mock_exists.side_effect = lambda p: p == host_plugin.KVMAGENT_VERSION_PATH

            result = plugin.ping(req)
            rsp = json.loads(result)

            assert rsp['success'] is True
            assert rsp['version'] == '4.5.0'


@pytest.mark.kvmagent
class TestHostPluginEcho:
    """Test host_plugin.echo handler."""

    def test_echo_returns_empty_string(self):
        plugin = _make_plugin()
        from zstacklib.utils import linux
        linux.fake_dead = MagicMock(return_value=False)

        req = _make_req()
        result = plugin.echo(req)
        assert result == ''


@pytest.mark.kvmagent
class TestHostPluginCheckFileOnHost:
    """Test host_plugin.check_file_on_host handler."""

    def test_check_file_existing(self):
        plugin = _make_plugin()

        req = _make_req({
            'paths': ['/tmp/test-file.qcow2'],
            'md5Return': False,
        })

        with patch('os.path.exists', return_value=True):
            result = plugin.check_file_on_host(req)
            rsp = json.loads(result)

            assert rsp['success'] is True
            assert '/tmp/test-file.qcow2' in rsp['existPaths']

    def test_check_file_not_existing(self):
        plugin = _make_plugin()

        req = _make_req({
            'paths': ['/tmp/nonexistent.qcow2'],
            'md5Return': False,
        })

        with patch('os.path.exists', return_value=False):
            result = plugin.check_file_on_host(req)
            rsp = json.loads(result)

            assert rsp['success'] is True
            assert rsp['existPaths'] == {}

    def test_check_file_with_md5(self):
        plugin = _make_plugin()

        req = _make_req({
            'paths': ['/tmp/test-file.qcow2'],
            'md5Return': True,
        })

        fake_content = b'hello world'
        import hashlib
        expected_md5 = hashlib.md5(fake_content).hexdigest()

        with patch('os.path.exists', return_value=True), \
             patch('builtins.open', mock_open(read_data=fake_content)):
            result = plugin.check_file_on_host(req)
            rsp = json.loads(result)

            assert rsp['success'] is True
            assert rsp['existPaths']['/tmp/test-file.qcow2'] == expected_md5


@pytest.mark.kvmagent
class TestHostPluginCapacity:
    """Test host_plugin.capacity handler."""

    def test_capacity_returns_cpu_and_memory(self):
        plugin = _make_plugin()

        from zstacklib.utils import linux, shell, sizeunit
        from kvmagent.plugins import vm_plugin

        # Mock cpu/memory functions
        linux.get_cpu_num.return_value = 8
        linux.get_cpu_speed.return_value = 2400
        linux.get_socket_num = MagicMock(return_value=2)
        linux.get_cpu_core_num.return_value = 4

        # Mock vm_plugin.get_cpu_memory_used_by_running_vms
        vm_plugin.get_cpu_memory_used_by_running_vms = MagicMock(return_value=(200, 1024 * 1024 * 1024))

        # Mock _get_total_memory (reads /proc/meminfo via shell)
        with patch.object(host_plugin, '_get_total_memory', return_value=8 * 1024 * 1024 * 1024), \
             patch.object(host_plugin.resource_control.ResourceControlManager, 'get_shared_cpu_num', return_value=8):
            req = _make_req()
            result = plugin.capacity(req)
            rsp = json.loads(result)

            assert rsp['success'] is True
            assert rsp['cpuNum'] == 8
            assert rsp['cpuSpeed'] == 2400
            assert rsp['usedCpu'] == 200
            assert rsp['totalMemory'] == 8 * 1024 * 1024 * 1024
            assert rsp['usedMemory'] == 1024 * 1024 * 1024
            assert rsp['cpuSockets'] == 2
            assert rsp['cpuCoreNum'] == 4

    def test_capacity_falls_back_when_no_shared_cpuset_is_available(self):
        plugin = _make_plugin()
        from zstacklib.utils import linux
        from kvmagent.plugins import vm_plugin

        with patch.object(
                host_plugin.resource_control.ResourceControlManager,
                'get_shared_cpu_num',
                return_value=None), \
             patch.object(linux, 'get_cpu_num', return_value=8), \
             patch.object(linux, 'get_cpu_speed', return_value=2400), \
             patch.object(linux, 'get_socket_num', return_value=2), \
             patch.object(linux, 'get_cpu_core_num', return_value=4), \
             patch.object(vm_plugin, 'get_cpu_memory_used_by_running_vms', return_value=(0, 0)), \
             patch.object(host_plugin, '_get_total_memory', return_value=8 * 1024 * 1024 * 1024):
            rsp = json.loads(plugin.capacity(_make_req()))

        assert rsp['success'] is True
        assert rsp['cpuNum'] == 8


@pytest.mark.kvmagent
class TestHostPluginResourceControl:
    def _command(self):
        return {
            'roleType': 'COMPUTE',
            'sliceName': 'zstack-compute.slice',
            'cpuSet': '0-1',
            'memory': 0,
            'handles': [
                {
                    'handleType': 'SYSTEMD_UNIT',
                    'value': 'zstack-kvmagent.service',
                    'serviceName': 'kvmagent',
                    'optional': False,
                    'restartable': False,
                },
                {
                    'handleType': 'SYSTEMD_UNIT',
                    'value': 'virtlogd.service',
                    'serviceName': 'virtlogd',
                    'optional': True,
                    'restartable': False,
                },
            ],
        }

    def test_valid_command_is_applied_once(self):
        plugin = _make_plugin()
        manager = MagicMock()
        manager.apply.return_value = {'synced': True}

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(plugin.apply_resource_control(_make_req(self._command())))

        assert rsp['success'] is True
        manager.apply.assert_called_once()
        manager.release.assert_not_called()

    def test_memory_only_command_does_not_require_cpu_set(self):
        command = self._command()
        command.pop('cpuSet')
        command['memory'] = 1024 * 1024
        manager = MagicMock()
        manager.apply.return_value = {'synced': True}

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().apply_resource_control(_make_req(command)))

        assert rsp['success'] is True
        manager.apply.assert_called_once()
        role_type, cpu_set, handles, memory, slice_name, isolation_mode = manager.apply.call_args.args
        assert role_type == 'COMPUTE'
        assert cpu_set is None
        assert [handle.serviceName for handle in handles] == ['kvmagent', 'virtlogd']
        assert memory == 1024 * 1024
        assert slice_name == 'zstack-compute.slice'
        assert isolation_mode is None

    def test_unsafe_handles_are_rejected_before_apply(self):
        cases = []

        command = self._command()
        command['roleType'] = 'MANAGEMENT'
        cases.append((command, 'not supported by the KVM agent'))

        command = self._command()
        command['sliceName'] = '../../attacker.slice'
        cases.append((command, 'not a valid systemd slice'))

        for invalid_mode in ['ISOLATED', '', False]:
            command = self._command()
            command['isolationMode'] = invalid_mode
            cases.append((command, 'must be SHARED or EXCLUSIVE'))

        command = self._command()
        command['handles'][1]['value'] = '../../attacker.service'
        cases.append((command, 'Systemd unit handle value'))

        command = self._command()
        command['handles'].append(dict(command['handles'][1]))
        cases.append((command, 'is duplicated'))

        for command, reason in cases:
            with patch.object(host_plugin.resource_control.CgroupResourceControlBackendFactory, 'cpu') as backend:
                rsp = json.loads(plugin_response := _make_plugin().apply_resource_control(_make_req(command)))

            assert rsp['success'] is False, plugin_response
            assert reason in rsp['error'], plugin_response
            backend.assert_not_called()

    def test_release_endpoint_calls_only_release(self):
        command = self._command()
        command.pop('cpuSet')
        command.pop('memory')
        manager = MagicMock()
        manager.release.return_value = {'synced': True}

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().release_resource_control(_make_req(command)))

        assert rsp['success'] is True
        manager.apply.assert_not_called()
        role_type, handles, slice_name = manager.release.call_args.args
        assert role_type == 'COMPUTE'
        assert [handle.serviceName for handle in handles] == ['kvmagent', 'virtlogd']
        assert slice_name == 'zstack-compute.slice'

    @pytest.mark.parametrize('action', ['apply', 'release'])
    def test_resource_control_failure_is_returned_to_cloud(self, action):
        manager = MagicMock()
        error = 'Systemd unit[zstack-kvmagent.service] is not active'
        getattr(manager, action).side_effect = host_plugin.resource_control.ResourceControlError(error)

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            endpoint = getattr(_make_plugin(), action + '_resource_control')
            rsp = json.loads(endpoint(_make_req(self._command())))

        assert rsp['success'] is False
        assert error in rsp['error']

    def test_pending_restart_is_successful_but_unsynced(self):
        manager = MagicMock()
        manager.apply.return_value = {'synced': False}

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().apply_resource_control(_make_req(self._command())))

        assert rsp['success'] is True
        assert rsp['synced'] is False

    def test_colon_slice_uses_the_executor_validation_pattern(self):
        command = self._command()
        command['sliceName'] = 'role:custom.slice'
        manager = MagicMock()
        manager.apply.return_value = {'synced': True}

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().apply_resource_control(_make_req(command)))

        assert rsp['success'] is True
        assert manager.apply.call_args.args[4] == 'role:custom.slice'

    def test_new_manifest_service_does_not_require_agent_code_change(self):
        command = self._command()
        command['handles'] = [{
            'handleType': 'SYSTEMD_UNIT',
            'value': 'image-store-agent.service',
            'serviceName': 'image-store-agent',
            'optional': True,
            'restartable': True,
        }]
        manager = MagicMock()
        manager.apply.return_value = {'synced': True}

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().apply_resource_control(_make_req(command)))

        assert rsp['success'] is True
        manager.apply.assert_called_once()

    def test_managed_service_usage_is_collected_from_manifest_handles(self):
        command = self._command()
        manager = MagicMock()
        manager.inspect.return_value = [{
            'serviceName': 'kvmagent',
            'restartable': False,
            'restartRequired': True,
            'state': 'RUNNING',
            'cpuSet': '0-1',
            'cpuTime': 1000,
            'memory': 4096,
            'memoryLimit': 0,
        }]

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().get_managed_service_usage(_make_req(command)))

        assert rsp['success'] is True
        assert rsp['services'][0]['serviceName'] == 'kvmagent'
        assert rsp['services'][0]['restartRequired'] is True
        manager.inspect.assert_called_once()
        role_type, handles, slice_name = manager.inspect.call_args.args
        assert role_type == 'COMPUTE'
        assert [item.serviceName for item in handles] == ['kvmagent', 'virtlogd']
        assert slice_name == 'zstack-compute.slice'

    def test_managed_service_probe_failure_is_returned_to_cloud(self):
        command = self._command()
        manager = MagicMock()
        manager.inspect.side_effect = (
            host_plugin.resource_control.ResourceControlError('No available cpuset controller was found'))

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().get_managed_service_usage(_make_req(command)))

        assert rsp['success'] is False
        assert 'No available cpuset controller was found' in rsp['error']

    def test_only_explicitly_selected_restartable_services_are_restarted(self):
        command = self._command()
        command['handles'] = [{
            'handleType': 'SYSTEMD_UNIT',
            'value': 'node_exporter.service',
            'serviceName': 'node-exporter',
            'optional': True,
            'restartable': True,
        }]
        manager = MagicMock()

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager):
            rsp = json.loads(_make_plugin().restart_managed_services(_make_req(command)))

        assert rsp['success'] is True
        manager.restart.assert_called_once()
        assert manager.restart.call_args.args[0] == 'zstack-compute.slice'
        handles = manager.restart.call_args.args[1]
        assert [item.serviceName for item in handles] == ['node-exporter']

    def test_extreme_cpu_range_is_rejected_before_backend_change(self):
        command = self._command()
        command['cpuSet'] = '0-2147483647'
        manager = host_plugin.resource_control.ResourceControlManager()

        with patch.object(host_plugin.resource_control, 'ResourceControlManager', return_value=manager), \
             patch.object(host_plugin.resource_control.resource_utils, 'read', return_value='0-7'), \
             patch.object(manager.backend_factory, 'cpu') as backend:
            rsp = json.loads(_make_plugin().apply_resource_control(_make_req(command)))

        assert rsp['success'] is False
        assert 'contains CPUs outside online CPU set' in rsp['error']
        backend.assert_not_called()


@pytest.mark.kvmagent
class TestHostPluginFactKvmModuleParameters:
    @pytest.fixture
    def fact_runtime(self):
        plugin = _make_plugin()
        plugin.IS_YUM = False
        plugin._get_features_in_libvirt = MagicMock(return_value=None)
        plugin._get_host_cpu_model = MagicMock(return_value='TestCPU')
        plugin._get_cpu_cache = MagicMock(return_value=[64, 256, 8192])
        plugin._collect_ipmi_info = MagicMock()
        runtime = {
            'flag': 'vmx',
            'model': 'Intel Xeon',
            'files': {
                '/sys/module/kvm_intel/parameters/ept': 'Y\n',
                '/sys/module/kvm_intel/parameters/nested': 'N\n',
                '/sys/module/kvm_amd/parameters/nested': '1\n',
            },
        }

        def shell_run(command):
            if command == 'grep vmx /proc/cpuinfo':
                return 0 if runtime['flag'] == 'vmx' else 1
            if command == 'grep svm /proc/cpuinfo':
                return 0 if runtime['flag'] == 'svm' else 1
            if command == 'grep -w ept /proc/cpuinfo':
                return 0
            if command == 'dmidecode':
                return 1
            raise AssertionError('unexpected command: %s' % command)

        def shell_call(command, **kwargs):
            if command.startswith('qemu-img '):
                return '4.2.0\n'
            if command.startswith('grep -m2 '):
                return runtime['model'] + '\n2400.000\n'
            if '/per socket/' in command or '/per cluster/' in command:
                return '4'
            if '/per core/' in command:
                return '2'
            if '/max MHz/' in command:
                return '2400.000'
            if '/Model name/' in command:
                return runtime['model']
            if command == 'dmidecode -s processor-frequency':
                return '2400 MHz'
            if command == 'uptime -s':
                return '2026-11-20 00:00:00'
            raise AssertionError('unexpected command: %s' % command)

        def read_parameter(path, mode):
            assert mode == 'r'
            value = runtime['files'][path]
            if isinstance(value, Exception):
                raise value
            return io.StringIO(value)

        reader = MagicMock(side_effect=read_parameter)
        plugin._set_intel_ept = MagicMock(
            side_effect=AssertionError('fact must not write EPT')
        )
        with patch.multiple(
            host_plugin, host_arch='x86_64', IS_AARCH64=False,
            IS_MIPS64EL=False, IS_LOONGARCH64=False,
        ), patch.multiple(
            host_plugin.shell, run=shell_run, call=shell_call,
            ShellCmd=lambda cmd: MagicMock(return_code=1),
        ), patch.multiple(
            host_plugin.linux, get_libvirt_package_version=lambda: '6.0.0',
            get_iscsi_initiator_name=lambda: 'iqn.test',
            get_socket_num=lambda: 2,
            get_cpu_model=MagicMock(
                side_effect=AssertionError('unexpected vendor lookup')
            ),
        ), patch.object(
            host_plugin.platform, 'machine', lambda: host_plugin.host_arch
        ), patch.object(
            host_plugin.network_ipv6, 'collect_reportable_agent_addresses',
            lambda iproute: ['192.0.2.1'],
        ), patch.object(
            host_plugin.qemu, 'get_version_from_exe_file', lambda path: '4.2.0'
        ), patch.object(
            host_plugin.misc, 'isHyperConvergedHost', lambda: False
        ), patch.object(
            host_plugin, 'get_swap_devices', lambda: None
        ), patch.object(
            host_plugin.cpu_frequency, 'get_static_cpu_ghz',
            lambda model, frequencies: '2.40',
        ), patch.object(
            host_plugin.os, 'listdir',
            side_effect=AssertionError('unexpected module scan'),
        ), patch('builtins.open', reader):
            yield plugin, runtime, reader

    def test_response_defaults_to_unknown(self):
        assert host_plugin.HostFactResponse().kvmModuleParameters is None

    @pytest.mark.parametrize('ept, nested, enabled, nested_enabled', [
        ('Y\n', 'N\n', True, False), ('N\n', 'Y\n', False, True),
        ('1\n', '0\n', True, False), ('0\n', '1\n', False, True),
        (' y \n', ' n \n', True, False),
    ])
    def test_vmx_fact_reports_runtime_booleans(
            self, fact_runtime, ept, nested, enabled, nested_enabled):
        plugin, runtime, _ = fact_runtime
        runtime['files']['/sys/module/kvm_intel/parameters/ept'] = ept
        runtime['files']['/sys/module/kvm_intel/parameters/nested'] = nested

        rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp['hvmCpuFlag'] == 'vmx'
        assert rsp['eptFlag'] == 'ept'
        assert rsp['kvmModuleParameters'] == {
            'ept': enabled, 'nested': nested_enabled,
        }
        assert rsp['qemuImgVersion'] == '4.2.0'
        assert rsp['ipAddresses'] == ['192.0.2.1']

    def test_zhaoxin_vmx_uses_intel_parameters(self, fact_runtime):
        plugin, runtime, reader = fact_runtime
        runtime['model'] = 'ZHAOXIN KaiXian CPU'
        runtime['files']['/sys/module/kvm_intel/parameters/ept'] = 'N\n'

        rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp['hostCpuModelName'] == 'ZHAOXIN KaiXian CPU'
        assert rsp['kvmModuleParameters'] == {'ept': False, 'nested': False}
        assert [call.args[0] for call in reader.call_args_list] == [
            '/sys/module/kvm_intel/parameters/ept',
            '/sys/module/kvm_intel/parameters/nested',
        ]

    @pytest.mark.parametrize('model, nested, enabled', [
        ('AMD EPYC', '1\n', True), ('Hygon CPU', 'N\n', False),
    ])
    def test_svm_fact_reports_only_nested(
            self, fact_runtime, model, nested, enabled):
        plugin, runtime, reader = fact_runtime
        runtime['flag'] = 'svm'
        runtime['model'] = model
        runtime['files']['/sys/module/kvm_amd/parameters/nested'] = nested

        rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp['hvmCpuFlag'] == 'svm'
        assert rsp['kvmModuleParameters'] == {'nested': enabled}
        reader.assert_called_once_with(
            '/sys/module/kvm_amd/parameters/nested', 'r'
        )

    @pytest.mark.parametrize('arch', ['aarch64', 'mips64el', 'loongarch64'])
    def test_non_x86_fact_reports_empty_parameters(self, fact_runtime, arch):
        plugin, _, reader = fact_runtime
        with patch.multiple(
            host_plugin, host_arch=arch, IS_AARCH64=arch == 'aarch64',
            IS_MIPS64EL=arch == 'mips64el',
            IS_LOONGARCH64=arch == 'loongarch64',
        ):
            rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp['kvmModuleParameters'] == {}
        reader.assert_not_called()

    def test_unknown_cpu_flag_keeps_fact_successful(self, fact_runtime):
        plugin, runtime, reader = fact_runtime
        runtime['flag'] = None
        with patch.object(host_plugin.logger, 'warning') as warning:
            rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp.get('kvmModuleParameters') is None
        assert rsp['qemuImgVersion'] == '4.2.0'
        reader.assert_not_called()
        warning.assert_called_once()

    @pytest.mark.parametrize('parameter', ['ept', 'nested'])
    @pytest.mark.parametrize('value', ['', ' \n', 'unknown', '2', 'YES'])
    def test_invalid_parameter_keeps_fact_successful(
            self, fact_runtime, parameter, value):
        plugin, runtime, _ = fact_runtime
        path = '/sys/module/kvm_intel/parameters/' + parameter
        runtime['files'][path] = value
        with patch.object(host_plugin.logger, 'warning') as warning:
            rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp.get('kvmModuleParameters') is None
        assert rsp['qemuImgVersion'] == '4.2.0'
        warning.assert_called_once()

    @pytest.mark.parametrize('module, parameter', [
        ('kvm_intel', 'ept'), ('kvm_intel', 'nested'), ('kvm_amd', 'nested'),
    ])
    @pytest.mark.parametrize('errno', [2, 13])
    def test_unreadable_parameter_keeps_fact_successful(
            self, fact_runtime, module, parameter, errno):
        plugin, runtime, _ = fact_runtime
        runtime['flag'] = 'svm' if module == 'kvm_amd' else 'vmx'
        path = '/sys/module/%s/parameters/%s' % (module, parameter)
        runtime['files'][path] = IOError(errno, 'unavailable', path)
        with patch.object(host_plugin.logger, 'warning') as warning:
            rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp.get('kvmModuleParameters') is None
        assert rsp['qemuImgVersion'] == '4.2.0'
        warning.assert_called_once()

    def test_read_error_keeps_fact_successful(self, fact_runtime):
        plugin, _, _ = fact_runtime
        reader = mock_open()
        reader.return_value.read.side_effect = IOError('sysfs read failed')
        with patch('builtins.open', reader):
            rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp.get('kvmModuleParameters') is None

    def test_unexpected_collection_error_fails_host_fact(self, fact_runtime):
        plugin, _, _ = fact_runtime
        with patch.object(plugin, '_get_intel_ept', side_effect=RuntimeError):
            rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is False

    def test_fact_reads_fresh_runtime_parameters(self, fact_runtime):
        plugin, runtime, reader = fact_runtime
        first = json.loads(plugin.fact(_make_req()))
        runtime['files']['/sys/module/kvm_intel/parameters/ept'] = 'N\n'
        runtime['files']['/sys/module/kvm_intel/parameters/nested'] = 'Y\n'
        second = json.loads(plugin.fact(_make_req()))

        assert first['kvmModuleParameters'] == {'ept': True, 'nested': False}
        assert second['kvmModuleParameters'] == {'ept': False, 'nested': True}
        assert reader.call_count == 4


@pytest.mark.kvmagent
class TestHostPluginIntelEptWriter:
    @pytest.mark.parametrize('value, desired, reload_module', [
        ('Y\n', True, False), ('N\n', False, False),
        ('Y\n', False, True), ('N\n', True, True),
        ('1\n', True, False), ('0\n', False, False),
    ])
    def test_writer_preserves_boolean_behavior(
            self, value, desired, reload_module):
        plugin = _make_plugin()
        reader = mock_open(read_data=value)
        with patch('builtins.open', reader), patch.object(
            host_plugin.shell, 'run', return_value=0
        ) as shell_run:
            assert plugin._set_intel_ept(desired) is None

        if reload_module:
            assert [call.args[0] for call in shell_run.call_args_list] == [
                'modprobe -r kvm-intel', 'modprobe kvm-intel ept=%d' % desired,
            ]
            reader.return_value.write.assert_called_once_with(
                'options kvm_intel ept=%d' % desired
            )
        else:
            shell_run.assert_not_called()
            reader.return_value.write.assert_not_called()

    @pytest.mark.parametrize('value', ['', 'unknown', '2'])
    def test_writer_does_not_change_module_after_invalid_read(self, value):
        reader = mock_open(read_data=value)
        with patch('builtins.open', reader), \
                patch.object(host_plugin.shell, 'run') as shell_run:
            with pytest.raises(ValueError):
                _make_plugin()._set_intel_ept(True)

        shell_run.assert_not_called()
        reader.return_value.write.assert_not_called()

    def test_writer_does_not_change_module_after_read_failure(self):
        error = IOError('sysfs read failed')
        with patch('builtins.open', side_effect=error), \
                patch.object(host_plugin.shell, 'run') as shell_run:
            with pytest.raises(IOError):
                _make_plugin()._set_intel_ept(True)

        shell_run.assert_not_called()


@pytest.mark.kvmagent
class TestHostPluginConnect:
    """Test host_plugin.connect handler."""

    @pytest.mark.xfail(reason='connect handler has too many side effects requiring extensive mocking')

    def test_connect_sets_host_uuid(self):
        plugin = _make_plugin()
        plugin.save_kvmagent_version = MagicMock()
        plugin.install_shutdown_hook = MagicMock()
        plugin.handle_usb_device_events = MagicMock()
        plugin.apply_iptables_rules = MagicMock()

        from zstacklib.utils import shell, linux
        shell.run = MagicMock(return_value=1)  # not Intel (skip EPT)
        linux.write_file = MagicMock()
        linux.write_uuids = MagicMock()

        from kvmagent.plugins import vm_plugin
        vm_plugin.cleanup_stale_vnc_iptable_chains = MagicMock()

        from zstacklib.utils.report import Report
        Report.serverUuid = None
        Report.url = None

        req = _make_req({
            'hostUuid': 'new-host-uuid',
            'sendCommandUrl': 'http://mn:8080/callback',
            'version': '4.6.0',
            'pageTableExtensionDisabled': False,
            'ignoreMsrs': True,
            'iptablesRules': [],
        })

        result = plugin.connect(req)
        rsp = json.loads(result)

        assert rsp['success'] is True
        assert plugin.host_uuid == 'new-host-uuid'
        assert plugin.config[kva.HOST_UUID] == 'new-host-uuid'
        assert plugin.config[kva.SEND_COMMAND_URL] == 'http://mn:8080/callback'
        assert rsp['libvirtVersion'] == '6.0.0'
        assert rsp['qemuVersion'] == '4.2.0'


@pytest.mark.kvmagent
class TestHostPluginFact:
    """Test host_plugin.fact handler."""

    @pytest.mark.xfail(reason='fact handler has complex libvirt XML parsing and many shell calls')

    def test_fact_returns_os_info(self):
        plugin = _make_plugin()

        from zstacklib.utils import shell, iproute

        # Mock platform.dist() and platform.linux_distribution()
        with patch('platform.dist', return_value=('centos', '7.9', 'Core'), create=True), \
             patch('platform.linux_distribution', return_value=('CentOS Linux', '7.9', 'Core'), create=True):

            # Mock shell calls
            shell.call = MagicMock(return_value='4.2.0\n')
            shell.run = MagicMock(return_value=0)  # dmidecode available

            # Mock iproute
            class FakeAddr:
                def __init__(self, addr, ifname):
                    self.address = addr
                    self.ifname = ifname
            iproute.query_addresses = MagicMock(return_value=[
                FakeAddr('192.168.1.100', 'eth0'),
            ])

            req = _make_req()
            result = plugin.fact(req)
            rsp = json.loads(result)

            assert rsp['success'] is True
            assert rsp['qemuImgVersion'] == '4.2.0'

    def test_fact_survives_swap_collection_failure(self, monkeypatch):
        plugin = _make_plugin()
        from zstacklib.utils import linux, qemu, shell

        monkeypatch.setattr(host_plugin.platform, 'freedesktop_os_release',
                            lambda: {'ID': 'centos', 'VERSION_ID': '7.9'})
        monkeypatch.setattr(host_plugin.platform, 'machine', lambda: 'aarch64')
        monkeypatch.setattr(host_plugin, 'IS_AARCH64', True)
        monkeypatch.setattr(host_plugin, 'IS_LOONGARCH64', True)
        monkeypatch.setattr(host_plugin.network_ipv6, 'collect_reportable_agent_addresses',
                            lambda *args, **kwargs: [])
        monkeypatch.setattr(host_plugin, 'get_swap_devices',
                            lambda: (_ for _ in ()).throw(RuntimeError('swap read failed')))
        monkeypatch.setattr(plugin, '_get_host_cpu_model', lambda: 'test-cpu')
        monkeypatch.setattr(plugin, '_get_cpu_cache', lambda: [])
        monkeypatch.setattr(plugin, '_collect_ipmi_info', lambda rsp: None)
        monkeypatch.setattr(plugin, 'IS_YUM', False, raising=False)
        monkeypatch.setattr(linux, 'get_libvirt_package_version', lambda: '6.0.0')
        monkeypatch.setattr(linux, 'get_iscsi_initiator_name', lambda: '')
        monkeypatch.setattr(linux, 'get_socket_num', lambda: 1)
        monkeypatch.setattr(qemu, 'get_version_from_exe_file', lambda path: '4.2.0')
        monkeypatch.setattr(qemu, 'get_path', lambda: '/usr/bin/qemu')
        monkeypatch.setattr(host_plugin.misc, 'isHyperConvergedHost', lambda: False)

        def shell_call(command, *args, **kwargs):
            if 'qemu-img --version' in command:
                return '4.2.0\n'
            if 'uptime -s' in command:
                return '2026-01-01\n'
            if 'max MHz' in command:
                return '2500'
            if 'per socket' in command:
                return '2'
            if 'per core' in command:
                return '1'
            if 'Model name' in command:
                return 'Test CPU'
            return ''

        class FakeShellCmd:
            def __init__(self, *args, **kwargs):
                self.return_code = 1
                self.stdout = ''

            def __call__(self, *args, **kwargs):
                return None

        monkeypatch.setattr(shell, 'call', shell_call)
        monkeypatch.setattr(shell, 'run', lambda *args, **kwargs: 1)
        monkeypatch.setattr(shell, 'ShellCmd', FakeShellCmd)

        rsp = json.loads(plugin.fact(_make_req()))

        assert rsp['success'] is True
        assert rsp.get('swapDevices') is None
        assert rsp['qemuImgVersion'] == '4.2.0'


@pytest.mark.kvmagent
class TestHostPluginShutdownHost:
    """Test host_plugin.shutdown_host handler."""

    def test_shutdown_host(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.ShellCmd = MagicMock()
        plugin.do_shutdown_host = MagicMock()

        req = _make_req({'uuid': 'host-uuid-1234'})
        result = plugin.shutdown_host(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginRebootHost:
    """Test host_plugin.reboot_host handler."""

    def test_reboot_host(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.ShellCmd = MagicMock()
        plugin.do_reboot_host = MagicMock()

        req = _make_req({'uuid': 'host-uuid-1234'})
        result = plugin.reboot_host(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginCleanLocalCache:
    """Test host_plugin.clean_local_cache handler."""

    def test_clean_local_cache(self):
        plugin = _make_plugin()
        from kvmagent.plugins import imagestore
        client = MagicMock()
        imagestore.ImageStoreClient = MagicMock(return_value=client)

        req = _make_req({'mountPath': '/imagestore'})
        result = plugin.clean_local_cache(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginChangePassword:
    """Test host_plugin.change_password handler."""

    def test_change_password(self):
        plugin = _make_plugin()
        from zstacklib.utils import linux, shell
        linux.write_to_temp_file = MagicMock(return_value='/tmp/passwd')
        shell.call = MagicMock()

        req = _make_req({'password': 'new-pass'})
        with patch('kvmagent.plugins.host_plugin.os.remove'):
            result = plugin.change_password(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginIdentifyHost:
    """Test host_plugin.identify_host handler."""

    def test_identify_host(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell_cmd = MagicMock(return_code=0, stdout='', stderr='')
        shell_cmd.__call__ = MagicMock()
        shell.ShellCmd = MagicMock(return_value=shell_cmd)

        req = _make_req({'interval': 10})
        result = plugin.identify_host(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginLocateHostNetworkInterface:
    """Test host_plugin.locate_host_network_interface handler."""

    def test_locate_host_network_interface(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell_cmd = MagicMock(return_code=0, stdout='', stderr='')
        shell_cmd.__call__ = MagicMock()
        shell.ShellCmd = MagicMock(return_value=shell_cmd)

        req = _make_req({'networkInterface': 'eth0', 'interval': 3})
        result = plugin.locate_host_network_interface(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginGetHostPhysicalMemoryFacts:
    """Test host_plugin.get_host_physical_memory_facts handler."""

    def test_get_host_physical_memory_facts(self):
        plugin = _make_plugin()
        dmidecode_output = (
            "Memory Device\n"
            "\tSize: 1024 MB\n"
            "\tLocator: DIMM_A1\n"
            "\tSpeed: 1600 MT/s\n"
            "\tManufacturer: TestVendor\n"
            "\tType: DDR4\n"
            "\tSerial Number: 1234\n"
            "\tRank: 2\n"
            "\tConfigured Clock Speed: 1600 MT/s\n"
            "\tConfigured Voltage: 1.2 V\n"
        )
        with patch.object(host_plugin, 'bash_roe', return_value=(0, dmidecode_output, '')):
            req = _make_req()
            result = plugin.get_host_physical_memory_facts(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginStopUsbRedirectServer:
    """Test host_plugin.stop_usb_redirect_server handler."""

    def test_stop_usb_redirect_server(self):
        plugin = _make_plugin()
        with patch.object(host_plugin, 'bash_r', return_value=0):
            req = _make_req({'port': 4000, 'busNum': '1', 'devNum': '2'})
            result = plugin.stop_usb_redirect_server(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginCheckUsbServerPort:
    """Test host_plugin.check_usb_server_port handler."""

    def test_check_usb_server_port(self):
        plugin = _make_plugin()
        with patch.object(host_plugin, 'bash_roe', return_value=(0, '1234', '')):
            req = _make_req({'portList': ['uuid1:1234', 'uuid2:2345']})
            result = plugin.check_usb_server_port(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginScanVmPort:
    """Test host_plugin.scan_vm_port handler."""

    def test_scan_vm_port(self):
        plugin = _make_plugin()
        from zstacklib.utils import linux
        linux.check_nping_result = MagicMock(side_effect=[{'22': 'open'}, {'80': 'open'}])

        with patch.object(host_plugin, 'bash_roe', return_value=(0, 'ok', '')):
            req = _make_req({'brname': 'br0', 'ip': '10.0.0.1', 'port': '22,80'})
            result = plugin.scan_vm_port(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginUpdateSpiceChannelConfig:
    """Test host_plugin.update_spice_channel_config handler."""

    def test_update_spice_channel_config(self):
        plugin = _make_plugin()
        with patch.object(host_plugin, 'bash_r', side_effect=[1, 1, 0, 0]):
            req = _make_req()
            result = plugin.update_spice_channel_config(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginCancel:
    """Test host_plugin.cancel handler."""

    def test_cancel(self):
        plugin = _make_plugin()
        from zstacklib.utils import plugin as plugin_mod
        rsp_obj = kva.AgentResponse()
        plugin_mod.cancel_job = MagicMock(return_value=rsp_obj)

        req = _make_req({'jobUuid': 'job-uuid-1234'})
        result = plugin.cancel(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginTransmitVmOperationToVm:
    """Test host_plugin.transmit_vm_operation_to_vm handler."""

    def test_transmit_vm_operation_to_vm(self):
        plugin = _make_plugin()
        plugin.config[kva.SEND_COMMAND_URL] = 'http://mn:8080/callback'
        from zstacklib.utils import http
        http.json_dump_post = MagicMock()

        req = _make_req({'uuid': 'vm-uuid-1', 'operation': 'reboot'})
        result = plugin.transmit_vm_operation_to_vm(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginTransmitZwatchInstallResultToMn:
    """Test host_plugin.transmit_zwatch_install_result_to_mn handler."""

    def test_transmit_zwatch_install_result_to_mn(self):
        plugin = _make_plugin()
        plugin.config[kva.SEND_COMMAND_URL] = 'http://mn:8080/callback'
        from zstacklib.utils import http
        http.json_dump_post = MagicMock()

        req = _make_req({'vmInstanceUuid': 'vm-uuid-1', 'version': '1.0.0'})
        def _init(self):
            kva.AgentResponse.__init__(self)

        with patch.object(host_plugin.ZwatchInstallResultRsp, '__init__', _init):
            result = plugin.transmit_zwatch_install_result_to_mn(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginUpdateHostConfiguration:
    """Test host_plugin.update_host_configuration handler."""

    def test_update_host_configuration(self):
        plugin = _make_plugin()
        from zstacklib.utils.report import Report
        Report.url = None

        req = _make_req({'sendCommandUrl': 'http://mn:8080/callback'})
        result = plugin.update_host_configuration(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginDeployColoQemu:
    """Test host_plugin.deploy_colo_qemu handler."""

    def test_deploy_colo_qemu(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.call = MagicMock(return_value='Last-Modified: Thu, 01 Jan 1970 00:00:00 GMT')
        shell.run = MagicMock(return_value=0)

        def exists_side_effect(path):
            if path in (host_plugin.COLO_LIB_PATH, host_plugin.COLO_QEMU_KVM_VERSION):
                return False
            return True

        with patch.object(host_plugin.kvmagent, 'get_host_yum_release', return_value='c79'), \
                patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.makedirs'), \
                patch('builtins.open', mock_open()):
            req = _make_req({'qemuUrl': 'http://mn:8080/qemu-${releasever}.tar.gz'})
            result = plugin.deploy_colo_qemu(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginEnableZerocopy:
    """Test host_plugin.enable_zerocopy handler."""

    def test_enable_zerocopy(self):
        plugin = _make_plugin()
        plugin._check_vhost_net_conf = MagicMock()
        plugin._try_reload_modprobe = MagicMock()

        req = _make_req()
        result = plugin.enable_zerocopy(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginHugepageDeep:
    def test_disable_hugepage_runs_script(self):
        plugin = _make_plugin()

        from zstacklib.utils import linux, shell

        linux.create_temp_file = MagicMock(return_value='/tmp/disable_hugepage.sh')
        cmd_obj = MagicMock(return_code=0, stdout='ok')
        cmd_obj.__call__ = MagicMock()
        shell.ShellCmd = MagicMock(return_value=cmd_obj)

        with patch('builtins.open', mock_open()), \
                patch('kvmagent.plugins.host_plugin.os.remove'):
            result = plugin.disable_hugepage(_make_req({}))

        rsp = json.loads(result)
        assert rsp['success'] is True

    def test_enable_hugepage_rejects_over_reserve(self):
        plugin = _make_plugin()

        from zstacklib.utils import shell

        shell.ShellCmd = MagicMock(return_value=MagicMock(__call__=MagicMock(return_value='512')))

        req = _make_req({'pageSize': 2, 'reserveSize': 1024 * 1024 * 1024})
        result = plugin.enable_hugepage(req)

        rsp = json.loads(result)
        assert rsp['success'] is False
        assert 'reserve size' in rsp['error']


@pytest.mark.kvmagent
class TestHostPluginDisableZerocopy:
    """Test host_plugin.disable_zerocopy handler."""

    def test_disable_zerocopy(self):
        plugin = _make_plugin()
        plugin._check_vhost_net_conf = MagicMock()
        plugin._try_reload_modprobe = MagicMock()

        req = _make_req()
        result = plugin.disable_zerocopy(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginZerocopyDeep:
    def test_enable_zerocopy_updates_config_and_reloads(self):
        plugin = _make_plugin()

        from zstacklib.utils import linux, shell

        cmd_obj = MagicMock(return_code=0)
        cmd_obj.__call__ = MagicMock()
        shell.ShellCmd = MagicMock(return_value=cmd_obj)
        shell.run = MagicMock(return_value=0)
        linux.read_file = MagicMock(return_value='options vhost_net experimental_zcopytx=0')

        with patch('kvmagent.plugins.host_plugin.os.path.exists', return_value=True):
            result = plugin.enable_zerocopy(_make_req({}))

        rsp = json.loads(result)
        assert rsp['success'] is True

    def test_disable_zerocopy_creates_config_when_missing(self):
        plugin = _make_plugin()

        from zstacklib.utils import linux, shell

        cmd_obj = MagicMock(return_code=0)
        cmd_obj.__call__ = MagicMock()
        shell.ShellCmd = MagicMock(return_value=cmd_obj)
        shell.run = MagicMock(return_value=0)

        with patch('kvmagent.plugins.host_plugin.os.path.exists', return_value=False):
            result = plugin.disable_zerocopy(_make_req({}))

        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginGetDevCapacity:
    """Test host_plugin.get_dev_capacity handler."""

    def test_get_dev_capacity(self):
        plugin = _make_plugin()
        from zstacklib.utils import linux
        linux.get_total_disk_size = MagicMock(return_value=100)
        linux.get_free_disk_size = MagicMock(return_value=60)
        linux.get_used_disk_apparent_size = MagicMock(return_value=40)

        req = _make_req({'dirPath': '/var/lib/zstack'})
        result = plugin.get_dev_capacity(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginAddBridgeFdbEntry:
    """Test host_plugin.add_bridge_fdb_entry handler."""

    def test_add_bridge_fdb_entry(self):
        plugin = _make_plugin()
        from zstacklib.utils import iproute
        iproute.add_fdb_entry = MagicMock()

        req = _make_req({'physicalInterface': 'eth0', 'macs': ['aa:bb:cc:dd:ee:ff']})
        result = plugin.add_bridge_fdb_entry(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginDelBridgeFdbEntry:
    """Test host_plugin.del_bridge_fdb_entry handler."""

    def test_del_bridge_fdb_entry(self):
        plugin = _make_plugin()
        from zstacklib.utils import iproute
        iproute.del_fdb_entry = MagicMock()

        req = _make_req({'physicalInterface': 'eth0', 'macs': ['aa:bb:cc:dd:ee:ff']})
        result = plugin.del_bridge_fdb_entry(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginSetupHeartbeatFile:
    def test_setup_heartbeat_file(self):
        plugin = _make_plugin()
        plugin.heartbeat_timer = {}

        from zstacklib.utils import linux, thread
        linux.is_mounted = MagicMock(return_value=True)

        timer_mock = MagicMock()
        timer_mock.start = MagicMock()
        thread.timer = MagicMock(return_value=timer_mock)

        req = _make_req({
            'heartbeatFilePaths': ['/mnt/ps/heartbeat/host1.hb'],
            'heartbeatInterval': 5,
        })

        with patch('kvmagent.plugins.host_plugin.os.path.exists', return_value=False), \
                patch('kvmagent.plugins.host_plugin.os.makedirs'):
            result = plugin.setup_heartbeat_file(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginStartUsbRedirectServer:
    def test_start_usb_redirect_server(self):
        plugin = _make_plugin()
        from zstacklib.utils import iptables, linux

        iptc = MagicMock()
        iptc.add_rule = MagicMock()
        iptc.iptable_restore = MagicMock()
        iptables.from_iptables_save = MagicMock(return_value=iptc)
        linux.check_port = MagicMock(return_value=(True, None))

        with patch.object(host_plugin, 'bash_ro', return_value=(0, 'ok')), \
                patch.object(host_plugin, 'bash_r', return_value=0):
            req = _make_req({'port': 4100, 'busNum': '1', 'devNum': '2'})
            result = plugin.start_usb_redirect_server(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['port'] == 4100


@pytest.mark.kvmagent
class TestHostPluginGetUsbDevices:
    def test_get_usb_devices(self):
        plugin = _make_plugin()
        lsusb_u = "Device 1d6b:0002\n"
        lsusb_v = (
            "Bus 001 Device 002: ID 1d6b:0002\n"
            "idVendor 0x1d6b\n"
            "idProduct 0x0002\n"
            "bcdUSB 2.00\n"
            "iManufacturer 1 Linux\n"
            "iProduct 2 Host\n"
            "iSerial 3 1234\n"
        )

        with patch.object(host_plugin, 'bash_roe', side_effect=[
            (0, lsusb_u, ''),
            (0, lsusb_v, ''),
        ]), patch.object(host_plugin, 'bash_r', return_value=1), \
                patch('kvmagent.plugins.host_plugin.logger'):
            req = _make_req({})
            result = plugin.get_usb_devices(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


    def test_get_usb_devices_same_vid_pid(self):
        """Two devices with same VID:PID should both be returned (ZSTAC-83615)."""
        plugin = _make_plugin()
        lsusb_u = "Device 0751:9842\nDevice 0751:9842\n"
        lsusb_v = (
            "Bus 001 Device 003: ID 0751:9842\n"
            "idVendor 0x0751 Camera Corp\n"
            "idProduct 0x9842 USB Camera\n"
            "bcdUSB 2.00\n"
            "iManufacturer 1 Camera Corp\n"
            "iProduct 2 USB Camera\n"
            "iSerial 3 AAA111\n"
            "\n"
            "Bus 001 Device 004: ID 0751:9842\n"
            "idVendor 0x0751 Camera Corp\n"
            "idProduct 0x9842 USB Camera\n"
            "bcdUSB 2.00\n"
            "iManufacturer 1 Camera Corp\n"
            "iProduct 2 USB Camera\n"
            "iSerial 3 BBB222\n"
        )

        with patch.object(host_plugin, 'bash_roe', side_effect=[
            (0, lsusb_u, ''),
            (0, lsusb_v, ''),
        ]), patch.object(host_plugin, 'bash_r', return_value=1), \
                patch('kvmagent.plugins.host_plugin.logger'):
            req = _make_req({})
            result = plugin.get_usb_devices(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        infos = rsp['usbDevicesInfo']
        assert len(infos) == 2, "expected 2 devices with same VID:PID, got %d" % len(infos)
        assert infos[0]['devNum'] == '003'
        assert infos[1]['devNum'] == '004'
        assert infos[0]['iSerial'] == 'AAA111'
        assert infos[1]['iSerial'] == 'BBB222'


@pytest.mark.kvmagent
class TestHostPluginUpdateOs:
    def test_update_os(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell, linux

        shell.run = MagicMock(side_effect=[0, 0, 0])
        shell_cmd = MagicMock()
        shell_cmd.return_code = 0
        shell_cmd.stdout = ''
        shell_cmd.stderr = ''
        shell_cmd.__call__ = MagicMock()
        shell.ShellCmd = MagicMock(return_value=shell_cmd)

        linux.mkdir = MagicMock()
        linux.get_libvirt_package_version = MagicMock(return_value='6.0.0')

        with patch.object(kva, 'get_host_yum_release', return_value='c79'), \
                patch('builtins.open', mock_open()):
            req = _make_req({
                'excludePackages': '',
                'updatePackages': 'kernel',
                'releaseVersion': '',
                'enableExpRepo': False,
            })
            result = plugin.update_os(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['libvirtVersion'] == '6.0.0'


@pytest.mark.kvmagent
class TestHostPluginInitHostMoc:
    def test_init_host_moc(self):
        plugin = _make_plugin()
        from zstacklib.utils import iproute
        iproute.set_link_attribute_no_error = MagicMock()

        with patch.object(host_plugin, 'bash_r', return_value=0):
            req = _make_req({
                'mode': 'mocbr',
                'masterVethName': 'veth0',
                'bridgeName': 'br0',
            })
            result = plugin.init_host_moc(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginUpdateDependency:
    def test_update_dependency(self):
        plugin = _make_plugin()
        plugin.IS_YUM = True
        plugin.IS_APT = False

        from zstacklib.utils import shell
        shell.run = MagicMock(return_value=0)

        req = _make_req({
            'zstackRepo': 'zstack-mn',
            'enableExpRepo': False,
            'excludePackages': '',
            'updatePackages': '',
        })
        with patch.object(kva, 'get_host_yum_release', return_value='c79'):
            result = plugin.update_dependency(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginGetXfsFragData:
    def test_get_xfs_frag_data(self):
        plugin = _make_plugin()
        with patch.object(host_plugin, 'bash_o', side_effect=['/dev/sda1 xfs', '2%']), \
                patch.object(host_plugin, 'bash_ro', return_value=(0, '3')):
            req = _make_req({'volumePathMap': {'vol-1': '/dev/sda1'}})
            result = plugin.get_xfs_frag_data(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['fsType'] == 'xfs'
        assert rsp['hostFrag'] == '2'
        assert rsp['volumeFragMap']['vol-1'] == 2


@pytest.mark.kvmagent
class TestHostPluginDisableHugepage:
    def test_disable_hugepage(self):
        plugin = _make_plugin()
        plugin._close_hugepage = MagicMock(return_value=(0, 'ok'))

        req = _make_req({})
        result = plugin.disable_hugepage(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginEnableHugepage:
    def test_enable_hugepage(self):
        plugin = _make_plugin()

        from zstacklib.utils import shell
        shell.ShellCmd = MagicMock(return_value=MagicMock(__call__=MagicMock(return_value='4096')))

        req = _make_req({'pageSize': 2, 'reserveSize': 1024 * 1024})
        with patch.object(host_plugin, 'bash_roe', return_value=(0, '', '')), \
                patch('builtins.open', mock_open()), \
                patch('kvmagent.plugins.host_plugin.os.path.exists', return_value=True):
            result = plugin.enable_hugepage(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginUpdateOvsCpuPinning:
    def test_update_ovs_cpu_pinning(self):
        plugin = _make_plugin()
        from zstacklib.utils import ovs
        ovs_ctl = MagicMock()
        ovs_ctl.configPmdCpuMaskForOvs = MagicMock()
        ovs.getOvsCtl = MagicMock(return_value=ovs_ctl)

        req = _make_req({'ovsCpuPinning': '0x3'})
        result = plugin.update_ovs_cpu_pinning(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginGetHostNetworkFacts:
    def test_get_host_network_facts(self):
        plugin = _make_plugin()
        plugin.get_host_networking_bonds = MagicMock(return_value=['bond0'])
        plugin.get_host_networking_interfaces = MagicMock(return_value=['eth0'])

        req = _make_req({'managementServerIp': '10.0.0.10'})
        result = plugin.get_host_network_facts(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['bondings'] == ['bond0']
        assert rsp['nics'] == ['eth0']


@pytest.mark.kvmagent
class TestHostPluginNetworkState:
    @pytest.fixture
    def lightweight_plugin(self, monkeypatch):
        plugin = _make_plugin()

        def forbidden(*args, **kwargs):
            raise AssertionError('lightweight state collection must not execute commands or full discovery')

        # Keep the VFIO guard local to this test instead of mutating the shared PCI mock.
        monkeypatch.setattr(host_plugin, 'pci', MagicMock(getAllVfioPciNic=forbidden))
        for obj, attr in [(host_plugin, 'HostNetworkInterfaceInventory'),
                          (host_plugin, 'HostNetworkBondingInventory'),
                          (host_plugin, 'get_nic_supported_max_speed'),
                          (host_plugin, 'get_nic_driver_type'),
                          (host_plugin, 'bash_o'), (host_plugin, 'bash_roe'),
                          (host_plugin.subprocess, 'check_output'),
                          (host_plugin.subprocess, 'Popen'),
                          (host_plugin.shell, 'call'),
                          (host_plugin.ip, 'get_host_physicl_nics'),
                          (plugin, 'get_host_networking_bonds'),
                          (plugin, 'get_host_networking_interfaces')]:
            monkeypatch.setattr(obj, attr, forbidden, raising=False)
        return plugin

    def test_reads_each_requested_state_once(self, lightweight_plugin):
        files = {'/sys/class/net/eth0/carrier': '1', '/sys/class/net/eth1/carrier': '0',
                 '/sys/class/net/bond0/bonding/mii_status': 'up',
                 '/sys/class/net/bond1/bonding/mii_status': 'down'}
        with patch.object(host_plugin.linux, 'read_file_strip', side_effect=files.get) as read, \
             patch.object(host_plugin.os.path, 'exists', return_value=False):
            rsp = json.loads(lightweight_plugin.get_host_network_state(_make_req({
                'interfaceNames': ['eth0', 'eth1', 'eth0'],
                'bondingNames': ['bond0', 'bond1', 'bond0']})))
        assert rsp['success'] is True
        assert rsp['nics'] == [{'interfaceName': 'eth0', 'carrierActive': True},
                               {'interfaceName': 'eth1', 'carrierActive': False}]
        assert rsp['bondings'] == [{'bondingName': 'bond0', 'miiStatus': 'up'},
                                   {'bondingName': 'bond1', 'miiStatus': 'down'}]
        assert sorted(c.args[0] for c in read.call_args_list) == sorted(files)

    @pytest.mark.parametrize('value', [None, '', 'unknown', '2'])
    def test_unknown_state_is_not_down(self, lightweight_plugin, value):
        with patch.object(host_plugin.linux, 'read_file_strip', return_value=value), \
             patch.object(host_plugin.os.path, 'exists', return_value=False):
            rsp = json.loads(lightweight_plugin.get_host_network_state(_make_req({
                'interfaceNames': ['eth0'], 'bondingNames': ['bond0']})))
        assert rsp['success'] is True
        assert rsp['nics'][0]['carrierActive'] is None
        assert rsp['bondings'][0]['miiStatus'] is None

    def test_vf_and_missing_netdev_stay_unknown(self, lightweight_plugin):
        with patch.object(host_plugin.linux, 'read_file_strip', return_value=None) as read, \
             patch.object(host_plugin.os.path, 'exists',
                          side_effect=lambda p: p == '/sys/class/net/vf0/device/physfn'):
            rsp = json.loads(lightweight_plugin.get_host_network_state(_make_req({
                'interfaceNames': ['vf0', '0000:01:00.0'], 'bondingNames': ['dpdkbond0']})))
        assert all(n['carrierActive'] is None for n in rsp['nics'])
        assert rsp['bondings'][0]['miiStatus'] is None
        assert '/sys/class/net/vf0/carrier' not in [c.args[0] for c in read.call_args_list]

    def test_invalid_names_and_empty_targets_do_not_read(self, lightweight_plugin):
        invalid = ['', '.', '..', '../eth0', 'eth0/carrier', 'eth 0', 'x' * 16, 123]
        with patch.object(host_plugin.linux, 'read_file_strip') as read:
            rsp = json.loads(lightweight_plugin.get_host_network_state(_make_req({
                'interfaceNames': invalid, 'bondingNames': invalid})))
            assert rsp['success'] is True
            assert rsp['nics'] == [] and rsp['bondings'] == []
            read.assert_not_called()

    def test_non_list_targets_are_rejected(self, lightweight_plugin):
        with patch.object(host_plugin.linux, 'read_file_strip') as read:
            rsp = json.loads(lightweight_plugin.get_host_network_state(_make_req({
                'interfaceNames': 'eth0', 'bondingNames': []})))
            assert rsp['success'] is False
            read.assert_not_called()


@pytest.mark.kvmagent
class TestHostPluginSetIpOnHostNetworkInterface:
    def test_set_ip_on_host_network_interface(self):
        plugin = _make_plugin()
        plugin._has_vlan_or_bridge = MagicMock(return_value=False)

        from zstacklib.utils import shell
        shell.call = MagicMock()
        shell.run = MagicMock(return_value=0)

        req = _make_req({
            'interfaceName': 'eth0',
            'ipAddress': '192.168.1.10',
            'netmask': '255.255.255.0',
            'gateway': '192.168.1.1',
            'oldIpAddress': None,
            'oldNetmask': None,
            'oldGateway': None,
        })
        result = plugin.set_ip_on_host_network_interface(req)
        rsp = json.loads(result)
        assert rsp['success'] is True

    @pytest.mark.parametrize('distribution', ['kylin', 'alinux'])
    def test_set_ipv6_on_host_network_interface(self, distribution):
        plugin = _make_plugin()

        from zstacklib.utils import shell
        shell.call = MagicMock()
        shell.run = MagicMock(return_value=0)

        req = _make_req({
            'interfaceName': 'eth1',
            'ipAddress': 'fd66:6:6:6:1:1:1:f257',
            'netmask': '64',
            'prefixLength': 64,
            'gateway': None,
            'oldIpAddress': None,
            'oldNetmask': None,
            'oldGateway': None,
        })
        with patch.object(kva, 'get_host_distribution', return_value=distribution):
            result = plugin.set_ip_on_host_network_interface(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        calls = [c[0][0] for c in shell.call.call_args_list]
        assert '/usr/local/bin/zs-network-setting -i eth1 fd66:6:6:6:1:1:1:f257 64' in calls

    def test_set_ip_allows_interface_with_upper_device(self):
        plugin = _make_plugin()

        from zstacklib.utils import shell
        shell.call = MagicMock()
        shell.run = MagicMock(return_value=0)

        req = _make_req({
            'interfaceName': 'bond0',
            'ipAddress': '192.168.1.10',
            'netmask': '255.255.255.0',
            'gateway': '192.168.1.1',
            'oldIpAddress': None,
            'oldNetmask': None,
            'oldGateway': None,
        })
        with patch.object(kva, 'get_host_distribution', return_value='kylin'):
            rsp = json.loads(plugin.set_ip_on_host_network_interface(req))

        assert rsp['success'] is True
        shell.call.assert_any_call(
            '/usr/local/bin/zs-network-setting -i bond0 192.168.1.10 255.255.255.0 192.168.1.1')

    def test_delete_ipv6_uses_zs_network_setting(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.call = MagicMock()
        shell.run = MagicMock(return_value=0)

        req = _make_req({
            'interfaceName': 'bond0',
            'ipAddress': None,
            'netmask': None,
            'gateway': None,
            'oldIpAddress': 'fd66::10',
            'oldNetmask': '64',
            'oldGateway': None,
        })
        with patch.object(kva, 'get_host_distribution', return_value='kylin'):
            rsp = json.loads(plugin.set_ip_on_host_network_interface(req))

        assert rsp['success'] is True
        shell.call.assert_called_once_with('/usr/local/bin/zs-network-setting --del-ipv6 bond0')

    def test_unreachable_gateway_restores_old_ip_without_raising(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.call = MagicMock()
        shell.run = MagicMock(return_value=1)

        req = _make_req({
            'interfaceName': 'bond0',
            'ipAddress': '192.168.1.20',
            'netmask': '255.255.255.0',
            'gateway': '192.168.1.1',
            'oldIpAddress': '192.168.1.10',
            'oldNetmask': '255.255.255.0',
            'oldGateway': '192.168.1.1',
        })
        with patch.object(kva, 'get_host_distribution', return_value='kylin'):
            rsp = json.loads(plugin.set_ip_on_host_network_interface(req))

        assert rsp['success'] is False
        assert rsp['error'] == 'gateway[192.168.1.1] is unreachable'
        assert [call.args[0] for call in shell.call.call_args_list] == [
            '/usr/local/bin/zs-network-setting -i bond0 192.168.1.20 255.255.255.0 192.168.1.1',
            '/usr/local/bin/zs-network-setting -d bond0',
            '/usr/local/bin/zs-network-setting -i bond0 192.168.1.10 255.255.255.0 192.168.1.1',
        ]

    def test_ipv6_keeps_existing_ip_path_without_network_manager(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.call = MagicMock()
        shell.run = MagicMock(return_value=1)
        plugin._has_vlan_or_bridge = MagicMock(return_value=False)

        req = _make_req({
            'interfaceName': 'eth1',
            'ipAddress': 'fd66::10',
            'netmask': '64',
            'prefixLength': 64,
            'gateway': None,
            'oldIpAddress': None,
            'oldNetmask': None,
            'oldGateway': None,
        })
        rsp = json.loads(plugin.set_ip_on_host_network_interface(req))

        assert rsp['success'] is True
        calls = [c[0][0] for c in shell.call.call_args_list]
        assert 'ip -6 addr flush dev eth1 scope global' in calls
        assert 'ip -6 addr add fd66::10/64 dev eth1' in calls

    def test_without_network_manager_keeps_upper_device_restriction(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.run = MagicMock(return_value=1)
        plugin._has_vlan_or_bridge = MagicMock(return_value=True)

        req = _make_req({
            'interfaceName': 'eth1',
            'ipAddress': '192.168.1.10',
            'netmask': '255.255.255.0',
            'gateway': None,
            'oldIpAddress': None,
            'oldNetmask': None,
            'oldGateway': None,
        })
        rsp = json.loads(plugin.set_ip_on_host_network_interface(req))

        assert rsp['success'] is False
        assert 'has a sub-interface or a bridge port' in rsp['error']


@pytest.mark.kvmagent
class TestHostPluginCheckInterfaceVlan:
    def test_check_interface_vlan(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.call = MagicMock(return_value='eth0.100')

        req = _make_req({'interfaceName': 'eth0', 'vlanId': 100})
        result = plugin.check_interface_vlan(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginGetInterfaceVlan:
    def test_get_interface_vlan(self):
        plugin = _make_plugin()
        from zstacklib.utils import shell
        shell.call = MagicMock(return_value='100')

        req = _make_req({'interfaceNames': ['eth0']})
        result = plugin.get_interface_vlan(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['vlanIds'] == ['100', '0']


@pytest.mark.kvmagent
class TestHostPluginGetInterfaceName:
    def test_get_interface_name(self):
        plugin = _make_plugin()
        from zstacklib.utils import iproute, shell

        class FakeLink:
            def __init__(self, ifname):
                self.ifname = ifname

        class FakeAddr:
            def __init__(self, address):
                self.address = address

        iproute.query_links = MagicMock(return_value=[FakeLink('eth0')])
        iproute.query_addresses_by_ifname = MagicMock(return_value=[FakeAddr('10.0.0.10')])
        shell.call = MagicMock(return_value='eth0')

        req = _make_req({'ipAddresses': ['10.0.0.10']})
        result = plugin.get_interface_name(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['interfaceNames'] == ['eth0']


@pytest.mark.kvmagent
class TestHostPluginNetworkInventoryDeep:
    def test_get_host_networking_interfaces_collects_inventory(self):
        plugin = _make_plugin()

        from zstacklib.utils import ip, linux, ovs, iproute

        ip.get_host_physicl_nics = MagicMock(return_value=['eth0'])
        linux.get_interface_ip_addresses = MagicMock(return_value=['192.168.1.10/24'])
        linux.get_interface_master_device = MagicMock(return_value=None)
        linux.read_file_strip = MagicMock(return_value='0')
        linux.read_file = MagicMock(side_effect=lambda path: '1' if path.endswith('/carrier') else '')
        iproute.query_addresses = MagicMock(return_value=[])
        ovs.getAllBondFromFile = MagicMock(return_value=None)
        ovs.getOffloadStatus = MagicMock(return_value='on')

        def exists_side_effect(path):
            if path.endswith('/physfn'):
                return False
            return False

        class _ThreadStub:
            def __init__(self, fn, args):
                self._fn = fn
                self._args = args

            def join(self):
                self._fn(*self._args)

        thread_facade = MagicMock()
        thread_facade.run_in_thread = MagicMock(side_effect=lambda fn, args: _ThreadStub(fn, args))

        with patch.object(host_plugin.ip, 'exclude_ipoib_interfaces', return_value=['eth0']), \
                patch('kvmagent.plugins.host_plugin.os.readlink', return_value='../../../0000:00:10.0'), \
                patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch.object(host_plugin, 'bash_roe', return_value=(0, 'Vendor: Intel\nDevice: X520\n', '')), \
                patch.object(host_plugin, 'bash_o', return_value=''), \
                patch.object(host_plugin.thread, 'ThreadFacade', thread_facade), \
                patch.object(host_plugin.subprocess, 'check_output', return_value=b'src 10.0.0.1'):
            nics = plugin.get_host_networking_interfaces('10.0.0.1')

        assert len(nics) == 1
        assert nics[0].interfaceName == 'eth0'
        assert nics[0].interfaceModel is not None

    def test_get_host_networking_bonds_parses_linux_bond(self):
        from zstacklib.utils import linux, iproute

        def read_file_side_effect(path):
            mapping = {
                '/sys/class/net/bonding_masters': 'bond0',
                '/sys/class/net/bond0/bonding/mode': 'active-backup',
                '/sys/class/net/bond0/bonding/xmit_hash_policy': 'layer2',
                '/sys/class/net/bond0/bonding/mii_status': 'up',
                '/sys/class/net/bond0/address': 'aa:bb:cc:dd:ee:ff',
                '/sys/class/net/bond0/bonding/miimon': '100',
                '/sys/class/net/bond0/bonding/all_slaves_active': '0',
                '/sys/class/net/bond0/bonding/slaves': 'eth0',
                '/sys/class/net/eth0/address': 'aa:bb:cc:dd:ee:11',
            }
            return mapping.get(path, '')

        linux.read_file = MagicMock(side_effect=read_file_side_effect)
        linux.read_file_strip = MagicMock(side_effect=lambda path: read_file_side_effect(path))
        iproute.query_addresses = MagicMock(return_value=[])

        with patch('kvmagent.plugins.host_plugin.os.path.exists', return_value=False), \
                patch.object(host_plugin, 'bash_o', return_value=''), \
                patch.object(host_plugin.subprocess, 'check_output', return_value=b''):
            bonds = host_plugin.HostPlugin.get_host_networking_bonds('10.0.0.1')

        assert bonds
        assert bonds[0].bondingName == 'bond0'


@pytest.mark.kvmagent
class TestHostPluginGetPciInfo:
    def test_filter_pci_device_ids_keeps_vfs_of_requested_pf(self):
        plugin = _make_plugin()
        device_ids = {
            '0000:0e:00.0': 'pf',
            '0000:0e:00.1': 'vf',
            '0000:0f:00.0': 'other',
        }

        def normalize_side_effect(address):
            mapping = {
                '0e:00.0': '0000:0e:00.0',
                '0000:0e:00.0': '0000:0e:00.0',
                '0000:0e:00.1': '0000:0e:00.1',
                '0000:0f:00.0': '0000:0f:00.0',
            }
            return mapping.get(address)

        with patch.object(plugin, '_get_pci_parent_address',
                          side_effect=lambda slot: '0000:0e:00.0' if slot == '0000:0e:00.1' else None), \
                patch.object(host_plugin.pci, 'normalize_pci_address', side_effect=normalize_side_effect):
            filtered = plugin._filter_pci_device_ids_by_addresses(device_ids, ['0e:00.0'])

        assert filtered == {
            '0000:0e:00.0': 'pf',
            '0000:0e:00.1': 'vf',
        }

    @pytest.mark.parametrize('vfio_exists', [False, True])
    @pytest.mark.parametrize('architecture,groups_exist,groups,expected_status', [
        ('x86_64', False, [], True),
        ('x86_64', True, [], True),
        ('x86_64', True, ['42'], True),
        ('aarch64', False, [], True),
        ('aarch64', True, [], True),
        ('aarch64', True, ['42'], True),
        ('loongarch64', False, [], True),
        ('mips64el', False, [], True),
    ])
    def test_get_pci_info_skip_grub(self, vfio_exists, architecture,
                                    groups_exist, groups, expected_status):
        plugin = _make_plugin()
        plugin._collect_format_pci_device_info = MagicMock()
        with patch.object(host_plugin, 'UpdateConfigration') as config, \
                patch.object(host_plugin, 'host_arch', architecture), \
                patch.object(host_plugin.os.path, 'exists', return_value=vfio_exists), \
                patch.object(host_plugin.os.path, 'isdir', return_value=groups_exist) as isdir, \
                patch.object(host_plugin.os, 'listdir', return_value=groups) as listdir:
            def collect_after_vfio(*args):
                if not vfio_exists:
                    config.return_value.enable_vfio_module.assert_called_once_with()
            plugin._collect_format_pci_device_info.side_effect = collect_after_vfio
            result = plugin.get_pci_info(_make_req({
                'skipGrubConfig': True, 'enableIommu': True,
                'opaque': {}, 'pciDeviceAddresses': [],
            }))
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['hostIommuStatus'] is expected_status
        isdir.assert_not_called()
        listdir.assert_not_called()
        plugin._collect_format_pci_device_info.assert_called_once()
        config.assert_called_once_with()
        if vfio_exists:
            config.return_value.enable_vfio_module.assert_not_called()
        config.return_value.updateHostIommu.assert_not_called()
        config.return_value.updateGrubConfig.assert_not_called()

    def test_get_pci_info_skip_grub_does_not_read_host_groups(self):
        plugin = _make_plugin()
        plugin._collect_format_pci_device_info = MagicMock()
        with patch.object(host_plugin, 'UpdateConfigration') as config, \
                patch.object(host_plugin, 'host_arch', 'x86_64'), \
                patch.object(host_plugin.os.path, 'exists', return_value=True), \
                patch.object(host_plugin.os.path, 'isdir', return_value=True), \
                patch.object(host_plugin.os, 'listdir', side_effect=OSError('cannot read IOMMU groups')):
            result = plugin.get_pci_info(_make_req({
                'skipGrubConfig': True, 'enableIommu': True,
                'opaque': {}, 'pciDeviceAddresses': [],
            }))

        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['hostIommuStatus'] is True
        plugin._collect_format_pci_device_info.assert_called_once()
        config.return_value.updateHostIommu.assert_not_called()
        config.return_value.updateGrubConfig.assert_not_called()


@pytest.mark.kvmagent
class TestHostPluginGetMttyInfo:
    def test_get_mtty_info(self):
        plugin = _make_plugin()
        plugin._collect_format_mtty_device_info = MagicMock()

        req = _make_req({})
        result = plugin.get_mtty_info(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginGetNumaTopology:
    def test_get_numa_topology(self):
        plugin = _make_plugin()
        nodes = {'2': {'cpus': ['2', '6', '10'], 'onlineCpus': ['2', '6'], 'coreGroups': [['2', '6']]}}
        meminfo = 'Node 2 MemTotal: 4096 kB\nNode 2 MemFree: 2048 kB\n'

        with patch.object(host_plugin.resource_control, 'get_cpu_topology', return_value=nodes) as collect, \
                patch.object(host_plugin.os.path, 'isdir', return_value=True), \
                patch('builtins.open', side_effect=lambda path, mode: io.StringIO(
                    meminfo if path.endswith('/meminfo') else '20 10\n')):
            result = plugin.get_numa_topology(_make_req({}))
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['topology'] == {'2': {
            'cpus': ['2', '6', '10'], 'onlineCpus': ['2', '6'], 'coreGroups': [['2', '6']],
            'size': 4096 * 1024, 'free': 2048 * 1024, 'distance': ['20', '10'],
        }}, 'KVM must preserve its full response while delegating CPU topology'
        collect.assert_called_once_with()

        with patch.object(host_plugin.resource_control, 'get_cpu_topology', return_value={'0': {}}), \
                patch.object(host_plugin.os.path, 'isdir', return_value=False):
            rsp = json.loads(plugin.get_numa_topology(_make_req({})))
        assert rsp['success'] is True and rsp['topology'] == {}, 'Do not read memory for synthetic NUMA nodes'


@pytest.mark.kvmagent
class TestHostPluginAttachVolumePath:
    def test_attach_volume_path(self):
        plugin = _make_plugin()
        from zstacklib.utils import lvm
        lvm.LvmRemoteStorage = MagicMock(return_value=MagicMock(mount=MagicMock(return_value='/dev/dm-1')))

        req = _make_req({
            'volumeInstallPath': 'sharedblock://path/volume',
            'mountPath': '/dev',
            'device': '/dev/dm-1',
        })
        result = plugin.attach_volume_path(req)
        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['device'] == '/dev/dm-1'


@pytest.mark.kvmagent
class TestHostPluginDetachVolumePath:
    def test_detach_volume_path(self):
        plugin = _make_plugin()
        from zstacklib.utils import ceph
        ceph.NbdRemoteStorage = MagicMock(return_value=MagicMock(umount=MagicMock()))

        req = _make_req({
            'volumeInstallPath': 'ceph://path/volume',
            'mountPath': '/dev',
            'device': '/dev/nbd0',
        })
        result = plugin.detach_volume__path(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginUpdateVmConsolePasswordLive:
    def test_update_vm_console_password_live(self):
        plugin = _make_plugin()
        from kvmagent.plugins import vm_plugin

        class FakeGraphics:
            def __init__(self, type_):
                self.type_ = type_

        class FakeDevices:
            def get_child_node_as_list(self, _name):
                return [FakeGraphics('vnc'), FakeGraphics('spice')]

        class FakeDomain:
            def __init__(self):
                self.devices = FakeDevices()

        class FakeVm:
            state = vm_plugin.Vm.VM_STATE_RUNNING
            domain_xmlobject = FakeDomain()

        vm_plugin.get_vm_by_uuid = MagicMock(return_value=FakeVm())

        with patch.object(host_plugin, 'bash_roe', return_value=(0, '', '')):
            req = _make_req({'vmUuid': 'vm-uuid', 'password': 'new-pass'})
            result = plugin.update_vm_console_password_live(req)
        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginGetPciInfoDeep:
    @pytest.mark.parametrize('device_type', [
        'IB_Controller', 'Ethernet_Controller', 'GPU_Video_Controller',
    ])
    @pytest.mark.parametrize('group_state', ['present', 'missing', 'dangling'])
    def test_only_ib_requires_an_existing_iommu_group(self, tmp_path, device_type, group_state):
        plugin = _make_plugin()
        slot = '0000:17:00.0'
        group_path = tmp_path / 'iommu_group'
        target = tmp_path / '42'
        if group_state == 'present':
            target.mkdir()
        if group_state != 'missing':
            group_path.symlink_to(target)
        resolved_group = os.path.realpath(str(group_path))
        group_exists = os.path.isdir(str(group_path))

        # Exercise a real sysfs-style link without changing other device types.
        with patch.object(host_plugin.pci, 'collect_pci_devices_with_dependencies', return_value=[]), \
                patch.object(plugin, '_set_generic_pci_device_type',
                             side_effect=lambda device, *args: setattr(device, 'type', device_type)), \
                patch.object(host_plugin.os.path, 'realpath', return_value=resolved_group), \
                patch.object(host_plugin.os.path, 'isdir', return_value=group_exists) as isdir:
            device = plugin._convert_pci_info_to_to(slot, {}, {slot: {}}, {}, {})

        assert device.type == device_type
        if device_type == 'IB_Controller' and group_state != 'present':
            assert device.iommuGroup is None
        else:
            assert device.iommuGroup == resolved_group
        if device_type == 'IB_Controller':
            isdir.assert_called_once_with('/sys/bus/pci/devices/%s/iommu_group' % slot)
        else:
            isdir.assert_not_called()

    @pytest.mark.parametrize('pci_class,class_name,config,expected', [
        ('0207', 'Infiniband controller', [], 'IB_Controller'),
        ('0207', 'Network controller', [], 'IB_Controller'),
        ('0207', 'Class 0207', [], 'IB_Controller'),
        ('0207', 'Network controller', ['Infiniband controller:'], 'IB_Controller'),
        ('0207', 'Network controller', ['Ethernet controller:Network controller'], 'IB_Controller'),
        ('0200', 'Ethernet controller', [], 'Ethernet_Controller'),
        ('0200', 'Ethernet controller', ['Infiniband controller:'], 'Ethernet_Controller'),
        ('0403', 'Audio device', ['Infiniband controller:'], 'Audio_Controller'),
        ('0c03', 'USB controller', ['Infiniband controller:'], 'USB_Controller'),
        ('0604', 'PCI bridge', ['Infiniband controller:'], 'PCI_Bridge'),
        ('ffff', 'Unknown device', ['Infiniband controller:   '], 'Generic'),
        ('ffff', 'Network controller', [], 'Generic'),
        ('ffff', 'Custom IB controller', ['Infiniband controller:Custom IB'], 'IB_Controller'),
    ])
    def test_pci_classification_uses_numeric_ib_class_and_nonempty_alias(
            self, pci_class, class_name, config, expected):
        plugin = _make_plugin()
        slot = '0000:17:00.0'
        ids_output = 'Slot: %s\nClass: %s\n' % (slot, pci_class)
        names_output = 'Slot: %s\nClass: %s\n' % (slot, class_name)
        with patch.object(host_plugin.pci, 'get_pci_device_ids', return_value=(0, ids_output, '')), \
                patch.object(host_plugin.pci, 'get_pci_device_names', return_value=(0, names_output, '')), \
                patch.object(host_plugin.pci, 'collect_pci_devices_with_dependencies', return_value=[]), \
                patch.object(host_plugin.pci, 'PCI_CLASS_INFINIBAND', 0x0207), \
                patch.object(host_plugin.linux, 'read_file_lines', return_value=config):
            device_ids, device_names, mapper = plugin._parse_pci_device_info(host_plugin.GetPciDevicesResponse())
            device = plugin._convert_pci_info_to_to(slot, device_ids[slot], device_names, mapper, {})

        assert device.type == expected
        assert device.pciDeviceAddress == slot
        assert device.description == class_name + ': '

    def test_numeric_ib_class_does_not_override_gpu_processor(self):
        plugin = _make_plugin()
        device = host_plugin.PciDeviceTO()
        device.pciDeviceAddress = '0000:17:00.0'
        device.type = 'GPU_Video_Controller'
        context = MagicMock(gpu_info_map={device.pciDeviceAddress: object()})
        with patch.object(host_plugin.pci, 'normalize_pci_address', side_effect=lambda address: address), \
                patch.object(host_plugin.pci, 'PCI_CLASS_INFINIBAND', 0x0207):
            plugin._set_generic_pci_device_type(device, {}, context, '0207')

        assert device.type == 'GPU_Video_Controller'

    def test_get_pci_info_runs_iommu_update_and_collects_devices(self):
        plugin = _make_plugin()

        for attr in ('HUAWEI', 'HAIGUANG', 'TIANSHU', 'VASTAI', 'ENFLAME', 'ALIBABA', 'KUNLUNXIN'):
            if not hasattr(host_plugin.VendorEnum, attr):
                setattr(host_plugin.VendorEnum, attr, attr.lower())

        from zstacklib.utils import linux, pci as pci_mod

        pci_mod.get_pci_device_ids = MagicMock(return_value=(
            0,
            "\n".join([
                "Slot: 0000:00:10.0",
                "Class: Ethernet controller",
                "Vendor: 8086",
                "Device: 100e",
                "SVendor: 8086",
                "SDevice: 001e",
                "Rev: 02",
            ]),
            "",
        ))
        pci_mod.get_pci_device_names = MagicMock(return_value=(
            0,
            "\n".join([
                "Slot: 0000:00:10.0",
                "Class: Ethernet controller",
                "Vendor: Intel Corporation",
                "Device: 82540EM Gigabit Ethernet Controller",
                "SVendor: Intel Corporation",
                "SDevice: PRO/1000 MT Desktop Adapter",
                "Rev: 02",
            ]),
            "",
        ))
        pci_mod.collect_pci_devices_with_dependencies = MagicMock(return_value=[])
        pci_mod.simplify_vendor_name = MagicMock(return_value='Intel')
        pci_mod.normalize_pci_address = MagicMock(side_effect=lambda addr: addr)
        pci_mod.pci_device_prepare_chain = MagicMock(return_value=[])
        pci_mod.pci_device_probe = MagicMock()
        pci_mod.update_cache_devices = MagicMock()
        pci_mod.calculate_max_addressable_memory = MagicMock()

        class _Context:
            def __init__(self, pci_device_mapper=None, opaque=None):
                self.pci_device_mapper = pci_device_mapper or {}
                self.opaque = opaque
                self.gpu_info_map = None

        pci_mod.PciDeviceProcessingContext = _Context

        linux.read_file_lines = MagicMock(
            return_value=["Ethernet controller:Ethernet controller"]
        )
        linux.read_file = MagicMock(return_value='GRUB_CMDLINE_LINUX="quiet"\n')
        linux.write_file = MagicMock()

        def bash_roe_side_effect(cmd, *_args, **_kwargs):
            if "virsh list --uuid" in cmd:
                return (1, "", "error")
            if "grep -E 'intel_iommu" in cmd:
                return (1, "", "")
            if "grep -E 'modprobe.blacklist" in cmd:
                return (1, "", "")
            if "sed -i" in cmd:
                return (0, "", "")
            if "grep 'intel_iommu=on'" in cmd:
                return (0, "", "")
            return (0, "", "")

        def exists_side_effect(path):
            if path in ("/etc/default/grub", "/boot/grub2/grub.cfg"):
                return True
            if path == "/etc/modprobe.d/iommu_unsafe_interrupts.conf":
                return False
            if path == "/dev/vfio/vfio":
                return False
            if "sriov_totalvfs" in path or "sriov_numvfs" in path or "physfn" in path:
                return False
            return False

        with patch.object(host_plugin, 'bash_roe', side_effect=bash_roe_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.path.isdir', return_value=True), \
                patch('kvmagent.plugins.host_plugin.os.listdir', return_value=['iommu0']), \
                patch('builtins.open', mock_open(read_data='')):
            req = _make_req({
                'skipGrubConfig': False,
                'enableIommu': True,
                'opaque': False,
                'pciDeviceAddresses': [],
            })
            result = plugin.get_pci_info(req)

        rsp = json.loads(result)
        assert rsp['error'] == ''
        assert rsp['hostIommuStatus'] is True
        assert rsp['pciDevicesInfo'][0]['type'] == 'Ethernet_Controller'

    def test_get_pci_info_reports_nvidia_vfio_mdev_virtualizable(self):
        plugin = _make_plugin()

        for attr in ('HUAWEI', 'HAIGUANG', 'TIANSHU', 'VASTAI', 'ENFLAME', 'ALIBABA', 'KUNLUNXIN'):
            if not hasattr(host_plugin.VendorEnum, attr):
                setattr(host_plugin.VendorEnum, attr, attr.lower())

        from zstacklib.utils import linux, pci as pci_mod

        pci_mod.get_pci_device_ids = MagicMock(return_value=(
            0,
            "\n".join([
                "Slot: 0000:65:00.0",
                "Class: 3D controller",
                "Vendor: 10de",
                "Device: 1db6",
                "SVendor: 10de",
                "SDevice: 12a2",
                "Rev: a1",
            ]),
            "",
        ))
        pci_mod.get_pci_device_names = MagicMock(return_value=(
            0,
            "\n".join([
                "Slot: 0000:65:00.0",
                "Class: 3D controller",
                "Vendor: NVIDIA Corporation",
                "Device: Tesla",
                "SVendor: NVIDIA Corporation",
                "SDevice: Tesla",
                "Rev: a1",
            ]),
            "",
        ))
        pci_mod.collect_pci_devices_with_dependencies = MagicMock(return_value=[])
        pci_mod.simplify_vendor_name = MagicMock(return_value='NVIDIA')
        pci_mod.normalize_pci_address = MagicMock(side_effect=lambda addr: addr)
        pci_mod.pci_device_prepare_chain = MagicMock(return_value=[])
        pci_mod.pci_device_probe = MagicMock()
        pci_mod.update_cache_devices = MagicMock()
        pci_mod.calculate_max_addressable_memory = MagicMock()

        class _Context:
            def __init__(self, pci_device_mapper=None, opaque=None):
                self.pci_device_mapper = pci_device_mapper or {}
                self.opaque = opaque
                self.gpu_info_map = None

        pci_mod.PciDeviceProcessingContext = _Context

        linux.read_file_lines = MagicMock(return_value=[])

        def bash_roe_side_effect(cmd, *_args, **_kwargs):
            if "nvidia-smi vgpu -i" in cmd:
                return (0, """index : 0
vGPU Type ID : 25
Framebuffer : 1024 MB
""", "")
            if "ls /sys/bus/pci/devices/0000:65:00.0/ | grep virtfn" in cmd:
                return (0, "virtfn0\n", "")
            if "ls /sys/bus/mdev/devices/" in cmd:
                return (0, "", "")
            if "virsh list --uuid" in cmd:
                return (1, "", "")
            return (0, "", "")

        def exists_side_effect(path):
            if path.endswith('/mdev_supported_types'):
                return False
            if path.endswith('/virtfn0/mdev_supported_types'):
                return True
            if "sriov_totalvfs" in path or "sriov_numvfs" in path or "physfn" in path:
                return False
            return False

        def isdir_side_effect(path):
            if path.endswith('/mdev_supported_types'):
                return False
            if path.endswith('/virtfn0/mdev_supported_types'):
                return True
            return False

        def listdir_side_effect(path):
            if path.endswith('/mdev_supported_types'):
                return ['nvidia-1']
            return []

        def open_side_effect(path, _mode='r', *_args, **_kwargs):
            if path.endswith('available_instances'):
                return io.StringIO('1')
            return io.StringIO()

        with patch.object(host_plugin, 'bash_roe', side_effect=bash_roe_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.path.isdir', side_effect=isdir_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.listdir', side_effect=listdir_side_effect), \
                patch('builtins.open', side_effect=open_side_effect):
            req = _make_req({
                'skipGrubConfig': True,
                'enableIommu': True,
                'opaque': False,
                'pciDeviceAddresses': [],
            })
            result = plugin.get_pci_info(req)

        rsp = json.loads(result)
        assert rsp['error'] == ''
        assert rsp['pciDevicesInfo'][0]['virtStatus'] == 'VFIO_MDEV_VIRTUALIZABLE'
        assert rsp['pciDevicesInfo'][0]['virtState'] == 'VIRTUALIZABLE'
        assert rsp['pciDevicesInfo'][0]['virtCapabilities'] == ['VFIO_MDEV']

    def test_get_pci_info_reports_nvidia_vfio_mdev_virtualized_when_creatable_query_fails_on_pf(self):
        plugin = _make_plugin()

        for attr in ('HUAWEI', 'HAIGUANG', 'TIANSHU', 'VASTAI', 'ENFLAME', 'ALIBABA', 'KUNLUNXIN'):
            if not hasattr(host_plugin.VendorEnum, attr):
                setattr(host_plugin.VendorEnum, attr, attr.lower())

        from zstacklib.utils import linux, pci as pci_mod

        pci_mod.get_pci_device_ids = MagicMock(return_value=(
            0,
            "\n".join([
                "Slot: 0000:65:00.0",
                "Class: 3D controller",
                "Vendor: 10de",
                "Device: 1db6",
                "SVendor: 10de",
                "SDevice: 12a2",
                "Rev: a1",
            ]),
            "",
        ))
        pci_mod.get_pci_device_names = MagicMock(return_value=(
            0,
            "\n".join([
                "Slot: 0000:65:00.0",
                "Class: 3D controller",
                "Vendor: NVIDIA Corporation",
                "Device: Tesla",
                "SVendor: NVIDIA Corporation",
                "SDevice: Tesla",
                "Rev: a1",
            ]),
            "",
        ))
        pci_mod.collect_pci_devices_with_dependencies = MagicMock(return_value=[])
        pci_mod.simplify_vendor_name = MagicMock(return_value='NVIDIA')
        pci_mod.normalize_pci_address = MagicMock(side_effect=lambda addr: addr)
        pci_mod.pci_device_prepare_chain = MagicMock(return_value=[])
        pci_mod.pci_device_probe = MagicMock()
        pci_mod.update_cache_devices = MagicMock()
        pci_mod.calculate_max_addressable_memory = MagicMock()

        class _Context:
            def __init__(self, pci_device_mapper=None, opaque=None):
                self.pci_device_mapper = pci_device_mapper or {}
                self.opaque = opaque
                self.gpu_info_map = None

        pci_mod.PciDeviceProcessingContext = _Context

        linux.read_file_lines = MagicMock(return_value=[])

        def bash_roe_side_effect(cmd, *_args, **_kwargs):
            if "nvidia-smi vgpu -i 0000:65:00.0 -v -c" in cmd:
                return (1, "", "creatable types unavailable on PF")
            if "nvidia-smi vgpu -i 0000:65:00.0 -s | grep -v 0000:65:00.0" in cmd:
                return (0, "profile-a\n", "")
            if "nvidia-smi vgpu -i 0000:65:00.0 -c | grep -v 0000:65:00.0" in cmd:
                return (1, "", "")
            if "nvidia-smi vgpu -i 0000:65:00.0 -s" in cmd:
                return (0, """index : 0
vGPU Type ID : 25
Framebuffer : 1024 MB
""", "")
            if "ls /sys/bus/pci/devices/0000:65:00.0/ | grep virtfn" in cmd:
                return (0, "virtfn0\n", "")
            if "ls /sys/bus/mdev/devices/" in cmd:
                return (0, "11111111-1111-1111-1111-111111111111\n", "")
            if "virsh list --uuid" in cmd:
                return (1, "", "")
            return (0, "", "")

        def exists_side_effect(path):
            if path.endswith('/mdev_supported_types'):
                return False
            if path.endswith('/virtfn0/mdev_supported_types'):
                return True
            if path.endswith('/virtfn0/11111111-1111-1111-1111-111111111111'):
                return True
            if "sriov_totalvfs" in path or "sriov_numvfs" in path or "physfn" in path:
                return False
            return False

        def isdir_side_effect(path):
            if path.endswith('/mdev_supported_types'):
                return False
            if path.endswith('/virtfn0/mdev_supported_types'):
                return True
            return False

        def listdir_side_effect(path):
            if path.endswith('/virtfn0/mdev_supported_types'):
                return ['nvidia-1']
            return []

        def open_side_effect(path, _mode='r', *_args, **_kwargs):
            if path.endswith('available_instances'):
                return io.StringIO('1')
            return io.StringIO()

        with patch.object(host_plugin, 'bash_roe', side_effect=bash_roe_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.path.isdir', side_effect=isdir_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.listdir', side_effect=listdir_side_effect), \
                patch('builtins.open', side_effect=open_side_effect):
            req = _make_req({
                'skipGrubConfig': True,
                'enableIommu': True,
                'opaque': False,
                'pciDeviceAddresses': [],
            })
            result = plugin.get_pci_info(req)

        rsp = json.loads(result)
        assert rsp['error'] == ''
        assert rsp['pciDevicesInfo'][0]['virtStatus'] == 'VFIO_MDEV_VIRTUALIZED'
        assert rsp['pciDevicesInfo'][0]['virtState'] == 'VIRTUALIZED'
        assert rsp['pciDevicesInfo'][0]['virtCapabilities'] == ['VFIO_MDEV']


@pytest.mark.kvmagent
class TestHostPluginSriovHandlersDeep:
    def test_generate_sriov_pci_devices_for_ethernet(self):
        plugin = _make_plugin()

        from zstacklib.utils import gpu, pci as pci_mod

        gpu.get_all_gpu_infos_by_pci = MagicMock(return_value={})
        pci_mod.normalize_pci_address = MagicMock(side_effect=lambda addr: addr)

        def exists_side_effect(path):
            if path.endswith('sriov_numvfs'):
                return True
            if path.startswith('/dev/shm/pci_sriov_gim'):
                return False
            return False

        with patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch.object(host_plugin, 'bash_roe', return_value=(0, '', '')), \
                patch.object(host_plugin, 'bash_r', return_value=0), \
                patch('builtins.open', side_effect=lambda *a, **k: io.StringIO()):
            req = _make_req({
                'pciDeviceType': 'Ethernet_Controller',
                'pciDeviceAddress': '0000:00:10.0',
                'virtPartNum': 2,
                'interfaceName': 'eth0',
                'reSplite': False,
            })
            result = plugin.generate_sriov_pci_devices(req)

        rsp = json.loads(result)
        assert rsp['success'] is True

    def test_ungenerate_sriov_pci_devices_for_ethernet(self):
        plugin = _make_plugin()

        from zstacklib.utils import gpu, pci as pci_mod

        gpu.get_all_gpu_infos_by_pci = MagicMock(return_value={})
        pci_mod.normalize_pci_address = MagicMock(side_effect=lambda addr: addr)

        def bash_roe_side_effect(cmd, *_args, **_kwargs):
            if "virsh nodedev-dumpxml pci_0000_00_10_0" in cmd:
                return (0, "address domain='0x0000' bus='0x00' slot='0x10' function='0x1'", "")
            if "virsh nodedev-dumpxml pci_0000_00_10_1" in cmd:
                return (1, "", "")
            if "lspci >/dev/null" in cmd:
                return (0, "", "")
            return (0, "", "")

        def exists_side_effect(path):
            if path.endswith('sriov_numvfs'):
                return True
            return False

        with patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch.object(host_plugin, 'bash_roe', side_effect=bash_roe_side_effect):
            req = _make_req({
                'pciDeviceType': 'Ethernet_Controller',
                'pciDeviceAddress': '0000:00:10.0',
                'virtPartNum': 2,
                'interfaceName': 'eth0',
                'reSplite': False,
            })
            result = plugin.ungenerate_sriov_pci_devices(req)

        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginVfioMdevHandlersDeep:
    def test_generate_vfio_mdev_devices_nvidia_legacy(self):
        plugin = _make_plugin()

        def exists_side_effect(path):
            if path.endswith('/mdev_supported_types/nvidia-1'):
                return True
            if path.endswith('/virtfn0/mdev_supported_types/nvidia-1'):
                return False
            if path.startswith('/dev/shm/pci-'):
                return False
            if path == '/usr/lib/nvidia/sriov-manage':
                return False
            return False

        def open_side_effect(path, _mode='r', *_args, **_kwargs):
            if path.endswith('available_instances'):
                return io.StringIO('2')
            return io.StringIO()

        with patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch('builtins.open', side_effect=open_side_effect):
            req = _make_req({
                'vendor': host_plugin.VendorEnum.NVIDIA,
                'pciDeviceAddress': '0000:65:00.0',
                'mdevSpecTypeId': '0x1',
                'mdevUuids': [],
            })
            result = plugin.generate_vfio_mdev_devices(req)

        rsp = json.loads(result)
        assert rsp['success'] is True
        assert len(rsp['mdevUuids']) == 2

    def test_ungenerate_vfio_mdev_devices_nvidia_legacy(self):
        plugin = _make_plugin()

        def exists_side_effect(path):
            if path.endswith('/mdev_supported_types/nvidia-1/devices'):
                return True
            if path.endswith('/virtfn0/mdev_supported_types/nvidia-1/devices'):
                return False
            return False

        def listdir_side_effect(path):
            if path.endswith('/mdev_supported_types/nvidia-1/devices'):
                return ['11111111-1111-1111-1111-111111111111']
            return []

        def bash_roe_side_effect(cmd, *_args, **_kwargs):
            if "nvidia-smi vgpu -i" in cmd and " -s " in cmd:
                return (0, "profile", "")
            if "nvidia-smi vgpu -i" in cmd and " -c " in cmd:
                return (0, "profile", "")
            return (0, "", "")

        with patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.listdir', side_effect=listdir_side_effect), \
                patch('builtins.open', side_effect=lambda *a, **k: io.StringIO()), \
                patch.object(host_plugin, 'bash_roe', side_effect=bash_roe_side_effect), \
                patch.object(host_plugin.uuid, 'UUID', side_effect=lambda v: v):
            req = _make_req({
                'vendor': host_plugin.VendorEnum.NVIDIA,
                'pciDeviceAddress': '0000:65:00.0',
                'mdevSpecTypeId': '0x1',
            })
            result = plugin.ungenerate_vfio_mdev_devices(req)

        rsp = json.loads(result)
        assert rsp['success'] is True


@pytest.mark.kvmagent
class TestHostPluginSeMdevHandlersDeep:
    def test_generate_and_ungenerate_se_vfio_mdev_devices(self):
        plugin = _make_plugin()
        mtty_uuid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        mdev_uuid = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'

        def exists_side_effect(path):
            if path.endswith('/mtty-2/'):
                return True
            if path.endswith('/mtty-2/devices'):
                return True
            if path.startswith('/dev/shm/mtty-'):
                return False
            return False

        def listdir_side_effect(path):
            if path.endswith('/mtty-2/devices'):
                return [mdev_uuid]
            return []

        with patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.listdir', side_effect=listdir_side_effect), \
                patch('builtins.open', side_effect=lambda *a, **k: io.StringIO()), \
                patch.object(host_plugin.uuid, 'UUID', side_effect=lambda v: v):
            req = _make_req({
                'mttyDeviceUuid': mtty_uuid,
                'mdevUuids': [mdev_uuid],
                'reSplite': False,
            })
            result = plugin.generate_se_vfio_mdev_devices(req)

            rsp = json.loads(result)
            assert rsp['success'] is True
            assert rsp['mdevUuids'] == [mdev_uuid]

            result = plugin.ungenerate_se_vfio_mdev_devices(_make_req({
                'mttyDeviceUuid': mtty_uuid,
            }))

        rsp = json.loads(result)
        assert rsp['success'] is True

    def test_delete_vfio_mdev_device(self):
        plugin = _make_plugin()
        mdev_uuid = str(uuid.uuid4())

        with patch('kvmagent.plugins.host_plugin.os.path.exists', return_value=True), \
                patch('builtins.open', side_effect=lambda *a, **k: io.StringIO()), \
                patch.object(host_plugin.uuid, 'UUID', side_effect=lambda v: v):
            result = plugin.delete_vfio_mdev_device(_make_req({
                'MdevDeviceUuid': mdev_uuid,
            }))

        rsp = json.loads(result)
        assert 'error' not in rsp


@pytest.mark.kvmagent
class TestHostPluginMttyInfoDeep:
    def test_get_mtty_info_parses_virtualizable(self):
        plugin = _make_plugin()

        def bash_roe_side_effect(cmd, *_args, **_kwargs):
            if cmd.startswith("ls /dev/wst-se"):
                return (0, "", "")
            if "grep -w 12" in cmd:
                return (0, "12", "")
            return (0, "", "")

        with patch.object(host_plugin, 'bash_roe', side_effect=bash_roe_side_effect), \
                patch('kvmagent.plugins.host_plugin.os.path.isdir', return_value=True), \
                patch('kvmagent.plugins.host_plugin.os.path.isfile', return_value=True):
            result = plugin.get_mtty_info(_make_req({}))

        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['mttyDeviceInfo']['virtStatus'] == 'VFIO_MDEV_VIRTUALIZABLE'


@pytest.mark.kvmagent
class TestHostPluginNvidiaMdevReconnect:
    def test_retries_sriov_manage_when_unbind_lock_is_busy(self):
        plugin = _make_plugin()
        cmd = host_plugin.GenerateVfioMdevDevicesCommand()
        cmd.pciDeviceAddress = '0000:65:00.0'
        cmd.mdevSpecTypeId = '0x123'
        cmd.mdevUuids = [str(uuid.uuid4())]
        attempts = []

        def exists(path):
            if path == '/usr/lib/nvidia/sriov-manage':
                return True
            if path.endswith('/mdev_supported_types/nvidia-291'):
                return True
            return False

        def run_sriov_manage(command, *args, **kwargs):
            attempts.append(command)
            assert kwargs.get('errorout') is True
            if len(attempts) == 1:
                class BashError(Exception):
                    pass
                raise BashError('Failed to acquire UnbindLock')
            return 0, '', ''

        with patch('kvmagent.plugins.host_plugin.os.path.exists', side_effect=exists), \
                patch.object(host_plugin, 'bash_roe', side_effect=run_sriov_manage), \
                patch.object(host_plugin.linux, 'retry', side_effect=real_retry), \
                patch('zstacklib.system.linux.decorators.time.sleep'), \
                patch('builtins.open', side_effect=lambda *a, **k: io.StringIO()), \
                patch.object(host_plugin.uuid, 'UUID', side_effect=lambda value: value):
            rsp = json.loads(plugin._generate_nvidia_vfio_mdev_devices(cmd))

        assert rsp['success'] is True
        assert len(attempts) == 2


@pytest.mark.kvmagent
class TestHostPluginNumaTopologyDeep:
    def test_get_numa_topology_parses_nodes(self):
        plugin = _make_plugin()

        cpulist = "0-3,^2"
        meminfo = "Node 0 MemTotal: 2048 kB\nNode 0 MemFree: 1024 kB\n"
        distance = "10 20\n"

        def open_side_effect(path, _mode='r', *_args, **_kwargs):
            if path.endswith('/cpulist'):
                return io.StringIO(cpulist)
            if path.endswith('/meminfo'):
                return io.StringIO(meminfo)
            if path.endswith('/distance'):
                return io.StringIO(distance)
            return io.StringIO()

        def isdir_side_effect(path):
            if path.endswith('/node0'):
                return True
            if path.endswith('/node1'):
                return False
            return False

        def filter_side_effect(func, iterable):
            return [item for item in iterable if func(item)]

        with patch('kvmagent.plugins.host_plugin.os.path.isdir', side_effect=isdir_side_effect), \
                patch('builtins.open', side_effect=open_side_effect), \
                patch('builtins.filter', side_effect=filter_side_effect):
            result = plugin.get_numa_topology(_make_req({}))

        rsp = json.loads(result)
        assert rsp['success'] is True
        assert rsp['topology']['0']['cpus'] == ['0', '1', '3']
        assert rsp['topology']['0']['size'] == 2048 * 1024
        assert rsp['topology']['0']['free'] == 1024 * 1024


@pytest.mark.kvmagent
class TestHostPluginHccnNativeFailures:
    @staticmethod
    def _output(case):
        def output(command, **kwargs):
            assert kwargs == {'stderr': -2, 'text': True, 'timeout': 10 if command[0] == 'npu-smi' else 5}
            if command == ('npu-smi', 'info', '-l'):
                if isinstance(case, Exception):
                    raise case
                return 'NPU ID: 0\nNPU ID: 1\n'
            if command[0] == 'npu-smi':
                number = command[-1]
                serial = 'card-0' if case == 'duplicate_sn' else 'card-' + number
                address = '0000:01:00.0' if case == 'duplicate_pci' else '0000:0%s:00.0' % (int(number) + 1)
                return 'Serial Number : %s\nPCIe Bus Info : %s\n' % (serial, address)
            if command[3] == '-link':
                if case == 'link_unobservable':
                    import subprocess
                    raise subprocess.TimeoutExpired(command, 5)
                return 'link status: UP\n'
            mask = '255.0.255.0' if case == 'bad_mask' else '255.255.0.0'
            return 'ipaddr:172.20.9.%s\nnetmask:%s\n' % (80 + int(command[2]), mask)
        return output

    @staticmethod
    def _invoke(output):
        import inspect
        from pathlib import Path
        from zstacklib.utils import hccn
        assert host_plugin.hccn is hccn
        assert inspect.isfunction(hccn.collect_devices)
        assert Path(hccn.collect_devices.__code__.co_filename).resolve() == Path(hccn.__file__).resolve()
        with patch.object(hccn.subprocess, 'check_output', side_effect=output):
            return json.loads(_make_plugin().get_hccn_devices(_make_req()))

    @pytest.mark.parametrize('case', ['duplicate_sn', 'duplicate_pci', 'bad_mask'])
    def test_known_invalid_configuration_keeps_collector_reason(self, case):
        from zstacklib.utils import hccn
        output = self._output(case)
        with patch.object(hccn.subprocess, 'check_output', side_effect=output):
            with pytest.raises(ValueError) as original:
                hccn.collect_devices()
        rsp = self._invoke(output)
        assert rsp['success'] is False
        assert rsp['error'] == str(original.value)
        assert rsp['nativeFailureKind'] == 'invalid'

    @pytest.mark.parametrize('kind', ['nonzero', 'timeout', 'oserror', 'subprocess'])
    def test_command_unobservable_keeps_collector_reason(self, kind):
        import subprocess
        from zstacklib.utils import hccn
        errors = {
            'nonzero': subprocess.CalledProcessError(191, ('npu-smi', 'info', '-l'), output='dcmi initialize failed -8001'),
            'timeout': subprocess.TimeoutExpired(('npu-smi', 'info', '-l'), 10),
            'oserror': OSError(2, 'npu-smi not installed'),
            'subprocess': subprocess.SubprocessError('native command channel unavailable'),
        }
        output = self._output(errors[kind])
        with patch.object(hccn.subprocess, 'check_output', side_effect=output):
            with pytest.raises((subprocess.SubprocessError, OSError)) as original:
                hccn.collect_devices()
        rsp = self._invoke(output)
        assert rsp['success'] is False
        assert rsp['error'] == str(original.value)
        assert rsp['nativeFailureKind'] == 'unobservable'

    def test_unknown_failure_keeps_original_untyped_decorator_response(self):
        rsp = self._invoke(self._output(RuntimeError('unexpected collector defect')))
        assert rsp == {'success': False, 'error': 'unexpected collector defect'}

    def test_transient_dcmi_failure_does_not_remove_a_recoverable_host(self):
        import subprocess
        normal = self._output('normal')
        failed = []

        def output(command, **kwargs):
            if command == ('npu-smi', 'info', '-l') and not failed:
                failed.append(command)
                raise subprocess.CalledProcessError(191, command, output='dcmi initialize failed -8001')
            return normal(command, **kwargs)

        rsp = self._invoke(output)
        assert rsp['success'] is True
        assert len(rsp['devices']) == 2
        assert 'nativeFailureKind' not in rsp

    @pytest.mark.parametrize('case,link', [('normal', 'UP'), ('link_unobservable', 'UNKNOWN')])
    def test_success_and_unknown_link_keep_original_success_shape(self, case, link):
        rsp = self._invoke(self._output(case))
        assert set(rsp) == {'success', 'error', 'devices'}
        assert rsp['success'] is True
        assert rsp['error'] == ''
        assert rsp['devices'] == [
            {'pciDeviceAddress': '0000:01:00.0', 'serialNumber': 'card-0',
             'address': '172.20.9.80', 'netmask': '255.255.0.0', 'linkStatus': link},
            {'pciDeviceAddress': '0000:02:00.0', 'serialNumber': 'card-1',
             'address': '172.20.9.81', 'netmask': '255.255.0.0', 'linkStatus': link},
        ]



def test_pci_collection_reports_occupancy_only_for_ib(monkeypatch):
    plugin = _make_plugin()
    devices = {}
    for slot, kind in [('0000:17:00.0', 'IB_Controller'), ('0000:18:00.0', 'Ethernet_Controller')]:
        device = host_plugin.PciDeviceTO()
        device.pciDeviceAddress, device.type = slot, kind
        device.vendorId, device.deviceId = '15b3', '1017'
        devices[slot] = device
    monkeypatch.setattr(plugin, '_parse_pci_device_info', lambda rsp: (devices, {}, {}))
    monkeypatch.setattr(plugin, '_convert_pci_info_to_to', lambda slot, *args: devices[slot])
    monkeypatch.setattr(plugin, 'get_all_vm_pci_mappings', lambda: {})
    monkeypatch.setattr(plugin, 'get_all_vm_mdev_mappings', lambda: [])
    monkeypatch.setattr(plugin, '_apply_virt_status_fallback', lambda *args: None)
    evidence = {'domainUuids': ['external'], 'occupancyConfirmed': True}
    scan = MagicMock(return_value={'0000:17:00.0': evidence})
    monkeypatch.setattr(host_plugin.pci, 'collect_ib_occupancy', scan, raising=False)

    rsp = MagicMock(pciDevicesInfo=[])
    plugin._collect_format_pci_device_info(rsp, {})
    assert list(scan.call_args[0][0]) == ['0000:17:00.0']
    assert devices['0000:17:00.0'].addonInfo['ib'] == dict(evidence, deviceType='IB_Controller',
                                                          collectionStatus='Success')
    assert 'ib' not in devices['0000:18:00.0'].addonInfo


class TestGetSwapDevices:
    def test_reports_each_active_swap(self, tmp_path):
        swaps = tmp_path / 'swaps'
        swaps.write_text(
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
            "/dev/nvme0n1p1                          partition\t250057724\t1024\t\t-2\n"
            "/swapfile                               file\t\t1048572\t\t0\t\t-3\n"
            "/dev/zram0                              partition\t8192\t0\t\t100\n")

        assert host_plugin.get_swap_devices(str(swaps)) == \
            '/dev/nvme0n1p1|partition|256059109376|-2;/swapfile|file|1073737728|-3;/dev/zram0|partition|8388608|100'

    def test_no_swap_is_empty(self, tmp_path):
        swaps = tmp_path / 'swaps'
        swaps.write_text("Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n")

        assert host_plugin.get_swap_devices(str(swaps)) == ''

    def test_unreadable_is_unknown(self, tmp_path):
        assert host_plugin.get_swap_devices(str(tmp_path / 'missing')) is None

    @pytest.mark.parametrize('row', [
        '/dev/bad partition 1024',
        '/dev/bad partition invalid-size 0 -1',
        '/tmp/swap;backup file 1024 0 -1',
        '/swapfile file -1024 0 -1',
    ])
    def test_malformed_swap_data_is_unknown(self, tmp_path, row):
        swaps = tmp_path / 'swaps'
        swaps.write_text(
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
            + row + "\n")

        assert host_plugin.get_swap_devices(str(swaps)) is None
