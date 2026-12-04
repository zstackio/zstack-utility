from __future__ import annotations

import importlib
import json
import pytest
import io
import sys
from unittest.mock import MagicMock, call, patch
from typing import Callable, Protocol, cast
from types import SimpleNamespace


class _HttpModule(Protocol):
    REQUEST_BODY: str
    REQUEST_HEADER: str


class _OvsDpdkCtl(Protocol):
    getBondFromFile: Callable[[str], object]


class _OvsModule(Protocol):
    OvsDpdkCtl: _OvsDpdkCtl


class _LinuxModule(Protocol):
    is_network_device_existing: Callable[[str], bool]
    is_bridge: Callable[[str], bool]
    create_bridge: Callable[..., None]
    delete_vlan_bridge: Callable[..., None]
    vlan_eth_exists: Callable[..., bool]
    read_file: Callable[..., str]
    find_process_by_command: Callable[..., object]
    get_hostname: Callable[[], str]
    create_vlan_bridge: Callable[..., None]
    set_bridge_alias_using_phy_nic_name: Callable[..., None]
    set_device_uuid_alias: Callable[..., None]
    create_vlan_eth: Callable[..., None]
    create_vxlan_interface: Callable[..., None]
    create_vxlan_bridge: Callable[..., None]
    update_bridge_interface_configuration: Callable[..., None]
    move_dev_route: Callable[..., None]
    change_vxlan_interface: Callable[..., None]
    get_nics_by_cidr: Callable[..., list[dict[str, str]]]
    get_interfs_from_uuids: Callable[..., list[str]]
    populate_vxlan_fdbs: Callable[..., bool]
    delete_vxlan_fdbs: Callable[..., bool]
    delete_vxlan_bridge: Callable[..., None]
    delete_vlan_eth: Callable[..., None]
    write_file: Callable[..., None]
    is_vif_on_bridge: Callable[..., bool]
    check_interface_configuration_exist: Callable[..., list[str]]
    get_device_ip: Callable[[str], str | None]


class _OsPathModule(Protocol):
    exists: Callable[[str], bool]


class _OsModule(Protocol):
    path: _OsPathModule






class _IprouteModule(Protocol):
    query_link: Callable[..., object]
    set_link_attribute: Callable[..., None]
    set_link_up: Callable[[str], None]
    config_link_isolated: Callable[..., None]




class _ShellModule(Protocol):
    call: Callable[..., str]
    run: Callable[[str], int]
    check_run: Callable[[str], int]
    ShellCmd: Callable[..., object]


class _NetworkPluginProto(Protocol):
    config: dict[str, object]
    _ifup_device_if_down: Callable[[str], None]

    _has_vlan_or_bridge: Callable[[str], bool]
    _get_interface_mtu: Callable[[str], int]
    _add_interface_to_collectd_conf: Callable[..., None]
    _remove_interface_from_collectd_conf: Callable[..., None]
    _restart_collectd: Callable[..., None]
    _update_lldp_conf: Callable[..., None]
    _get_interface_lldp: Callable[..., object]
    _configure_bridge: Callable[..., None]
    _configure_bridge_mtu: Callable[..., None]
    _configure_bridge_learning: Callable[..., None]
    _enable_bridge_igmp_snooping: Callable[..., None]
    _configure_bridge_multicast: Callable[..., None]
    update_bridge_vlan: Callable[..., object]
    update_bridge_vlan_with_nm: Callable[..., object]
    update_bridge_vxlan: Callable[..., object]
    create_single_vxlan_bridge: Callable[..., None]

    def check_physical_network_interface(self, req: dict[str, object]) -> str: ...
    def add_interface_to_bridge(self, req: dict[str, object]) -> str: ...
    def check_bridge(self, req: dict[str, object]) -> str: ...
    def check_vlan_bridge(self, req: dict[str, object]) -> str: ...
    def check_macvlan_vlan_eth(self, req: dict[str, object]) -> str: ...
    def create_bridge(self, req: dict[str, object]) -> str: ...
    def delete_vlan_bridge(self, req: dict[str, object]) -> str: ...
    def create_vxlan_bridge(self, req: dict[str, object]) -> str: ...
    def create_bonding(self, req: dict[str, object]) -> str: ...
    def update_bonding(self, req: dict[str, object]) -> str: ...
    def attach_nic_to_bonding(self, req: dict[str, object]) -> str: ...
    def detach_nic_from_bonding(self, req: dict[str, object]) -> str: ...
    def delete_bonding(self, req: dict[str, object]) -> str: ...
    def change_lldp_mode(self, req: dict[str, object]) -> str: ...
    def get_lldp_info(self, req: dict[str, object]) -> str: ...
    def apply_lldp_config(self, req: dict[str, object]) -> str: ...
    def update_vlan_bridge(self, req: dict[str, object]) -> str: ...
    def update_vxlan_bridge(self, req: dict[str, object]) -> str: ...
    def create_vlan_bridge(self, req: dict[str, object]) -> str: ...
    def create_mac_vlan_eth(self, req: dict[str, object]) -> str: ...
    def check_vxlan_cidr(self, req: dict[str, object]) -> str: ...
    def create_vxlan_bridges(self, req: dict[str, object]) -> str: ...
    def delete_vxlan_bridge(self, req: dict[str, object]) -> str: ...
    def populate_vxlan_fdb(self, req: dict[str, object]) -> str: ...
    def populate_vxlan_fdbs(self, req: dict[str, object]) -> str: ...
    def delete_vxlan_fdbs(self, req: dict[str, object]) -> str: ...
    def set_bridge_router_port(self, req: dict[str, object]) -> str: ...
    def delete_novlan_bridge(self, req: dict[str, object]) -> str: ...
    def delete_macvlan_vlan_eth(self, req: dict[str, object]) -> str: ...
    def attach_nic_to_ipset_path(self, req: dict[str, object]) -> str: ...
    def detach_nic_to_ipset_path(self, req: dict[str, object]) -> str: ...
    def sync_ipset_path(self, req: dict[str, object]) -> str: ...


class _NetworkPluginModule(Protocol):
    NetworkPlugin: type[_NetworkPluginProto]


from collections.abc import MutableSet

collections = importlib.import_module("collections")
if not hasattr(collections, "MutableSet"):
    setattr(collections, "MutableSet", MutableSet)

_ = sys.modules.setdefault("pyparsing", MagicMock())

try:
    network_plugin = cast(
        _NetworkPluginModule,
        cast(object, importlib.import_module("kvmagent.plugins.network_plugin")),
    )
except (ImportError, ModuleNotFoundError) as e:
    pytest.skip(f"Cannot import network_plugin: {e}", allow_module_level=True)


def _make_req(body_dict: dict[str, object] | None = None) -> dict[str, object]:
    http = cast(_HttpModule, cast(object, importlib.import_module("zstacklib.utils.http")))
    body = json.dumps(body_dict or {})
    return {http.REQUEST_BODY: body, http.REQUEST_HEADER: {}}


def _reload_network_plugin() -> _NetworkPluginModule:
    lock_mod = cast(object, importlib.import_module("zstacklib.utils.lock"))
    plugin_mod = cast(object, importlib.import_module("zstacklib.utils.plugin"))

    from tests.conftest import passthrough_lock

    _orig_lock = getattr(lock_mod, "lock", None)
    _orig_completetask = getattr(plugin_mod, "completetask", None)

    setattr(lock_mod, "lock", passthrough_lock)
    setattr(plugin_mod, "completetask", passthrough_lock)

    module = cast(
        _NetworkPluginModule,
        cast(object, importlib.reload(importlib.import_module("kvmagent.plugins.network_plugin"))),
    )

    # Restore originals so module-level attrs don't leak across tests
    if _orig_lock is not None:
        setattr(lock_mod, "lock", _orig_lock)
    if _orig_completetask is not None:
        setattr(plugin_mod, "completetask", _orig_completetask)

    setattr(module, "http", importlib.import_module("zstacklib.utils.http"))
    setattr(module, "linux", importlib.import_module("zstacklib.utils.linux"))
    setattr(module, "shell", importlib.import_module("zstacklib.utils.shell"))
    setattr(module, "iproute", importlib.import_module("zstacklib.utils.iproute"))
    return module


def _make_plugin() -> _NetworkPluginProto:
    plugin_mod = _reload_network_plugin()
    plugin = plugin_mod.NetworkPlugin.__new__(plugin_mod.NetworkPlugin)
    plugin.config = {}
    plugin_mod.kvmagent.get_host_distribution = MagicMock(return_value='centos')
    return plugin






def _snapshot_modules(*modules: object) -> list[tuple[object, dict[str, object]]]:
    """Capture module __dict__ for later restoration.

    MagicMock modules (injected by conftest) are skipped because their
    internal ``_mock_children`` dict cannot be safely restored via setattr.
    """
    return [
        (m, dict(vars(m)))
        for m in modules
        if m is not None and not isinstance(m, MagicMock)
    ]


def _restore_modules(snapshots: list[tuple[object, dict[str, object]]]) -> None:
    """Restore module attributes to their snapshotted state."""
    for mod, snap in snapshots:
        for key in set(vars(mod)) - set(snap):
            try:
                delattr(mod, key)
            except (AttributeError, TypeError):
                pass
        for key, val in snap.items():
            if vars(mod).get(key) is not val:
                try:
                    setattr(mod, key, val)
                except (AttributeError, TypeError):
                    pass


@pytest.fixture(autouse=True)
def _isolate_shared_modules():
    """Snapshot/restore shared module attrs to prevent test-to-test leakage."""
    snapshots = _snapshot_modules(
        importlib.import_module("zstacklib.utils.linux"),
        importlib.import_module("zstacklib.utils.shell"),
        importlib.import_module("os").path,
        importlib.import_module("zstacklib.utils.iproute"),
        importlib.import_module("zstacklib.utils.ovs"),
        importlib.import_module("kvmagent.kvmagent"),
    )
    yield
    _restore_modules(snapshots)


def _load_rsp(result: str) -> dict[str, object]:
    return cast(dict[str, object], json.loads(result))


def _make_open(data: str) -> Callable[..., object]:
    def _open(*_args: object, **_kwargs: object) -> object:
        return io.StringIO(data)

    return _open


@pytest.fixture
def nm_environment(tmp_path, monkeypatch):
    """Mock NM calls and config reads; no VLAN parent state or real traffic is simulated."""
    plugin = _make_plugin()
    plugin_mod = importlib.import_module('kvmagent.plugins.network_plugin')
    linux = importlib.import_module('zstacklib.utils.linux')
    shell = importlib.import_module('zstacklib.utils.shell')
    state = SimpleNamespace(
        active=True,
        ready=True,
        ready_after_start=True,
        managed={'eth0'},
        existing={'eth0'},
        calls=[],
        stop_error=False,
        start_error=False,
        reload_errors=0,
        default_route_devices=set(),
        l3_devices=set(),
        resolved=False,
        resolved_links={},
        upper_links={},
    )

    monkeypatch.setattr(plugin_mod, 'NM_CONF_DIR', str(tmp_path))
    original_isdir = plugin_mod.os.path.isdir
    original_listdir = plugin_mod.os.listdir

    def isdir(path):
        if str(path).startswith('/sys/class/net/'):
            return str(path).rsplit('/', 1)[1] in state.existing
        return original_isdir(path)

    def listdir(path):
        if str(path).startswith('/sys/class/net/'):
            device = str(path).rsplit('/', 1)[1]
            return ['upper_' + upper for upper in state.upper_links.get(device, [])]
        return original_listdir(path)

    monkeypatch.setattr(plugin_mod.os.path, 'isdir', isdir)
    monkeypatch.setattr(plugin_mod.os, 'listdir', listdir)
    monkeypatch.setattr(
        plugin_mod.os.path, 'islink',
        lambda path: state.resolved if path == '/etc/resolv.conf' else False)
    plugin._get_root_uplink_devices = MagicMock(return_value=('eth0', ['eth0']))
    monkeypatch.setattr(
        linux, 'is_network_device_existing',
        MagicMock(side_effect=lambda name: name in state.existing))
    monkeypatch.setattr(
        linux, 'is_network_ip_using',
        MagicMock(side_effect=lambda name: name in state.l3_devices))
    monkeypatch.setattr(
        linux, 'wait_callback_success',
        MagicMock(side_effect=lambda fn, data=None, **kwargs: fn(data)))

    def read_file(path):
        if path == '/etc/resolv.conf':
            return 'nameserver 198.51.100.53\n'
        if plugin_mod.os.path.isfile(path):
            with open(path) as stream:
                return stream.read()
        return None

    monkeypatch.setattr(linux, 'read_file', MagicMock(side_effect=read_file))
    monkeypatch.setattr(linux, 'write_file', MagicMock())

    def load_rules():
        for path in tmp_path.glob('*.conf'):
            for line in path.read_text().splitlines():
                if not line.startswith('unmanaged-devices+='):
                    continue
                for spec in line.split('=', 1)[1].split(';'):
                    state.managed.discard(spec.removeprefix('interface-name:'))

    def run(command, **_kwargs):
        state.calls.append(command)
        if command == 'systemctl is-active --quiet NetworkManager':
            return 0 if state.active else 3
        if command == 'nmcli -t -f RUNNING general >/dev/null 2>&1':
            return 0 if state.active and state.ready else 1
        if command.startswith('ip route show default dev '):
            device = command.split()[5]
            return 0 if device in state.default_route_devices else 1
        raise AssertionError('unexpected command: %s' % command)

    def call(command, **_kwargs):
        state.calls.append(command)
        if command.startswith('nmcli -g GENERAL.NM-MANAGED device show '):
            device = command.rsplit(' ', 1)[1]
            return 'yes' if device in state.managed else 'no'
        if command.startswith('nmcli device set ') and command.endswith(' managed no'):
            device = command.split()[3]
            state.managed.discard(device)
            if state.resolved and device in state.resolved_links:
                state.resolved_links[device].update(
                    dns='', domain='', default_route='no')
            return ''
        if command == 'systemctl stop NetworkManager':
            if state.stop_error:
                raise RuntimeError('stop failed')
            state.active = False
            state.ready = False
            return ''
        if command == 'systemctl start NetworkManager':
            if state.start_error:
                raise RuntimeError('start failed')
            state.active = True
            state.ready = state.ready_after_start
            load_rules()
            return ''
        if command == 'nmcli general reload 1':
            if state.reload_errors:
                state.reload_errors -= 1
                raise RuntimeError('reload failed')
            load_rules()
            return ''
        if command.startswith('ip link set dev '):
            return ''
        raise AssertionError('unexpected command: %s' % command)

    def bash_r(command, **_kwargs):
        try:
            call(command)
            return 0
        except RuntimeError:
            return 1

    def get_dns_config(devices, preserve_resolv_conf=False):
        state.calls.append('get dns config %s' % ','.join(devices))
        return {
            'resolv_conf': ('nameserver 198.51.100.53\n'
                            if preserve_resolv_conf and not state.resolved else None),
            'resolved_links': {
                device: dict(state.resolved_links[device])
                for device in devices if state.resolved and device in state.resolved_links
            },
        }

    def restore_dns_config(config):
        state.calls.append('restore dns config')
        if config['resolv_conf'] is not None:
            linux.write_file(
                '/etc/resolv.conf', config['resolv_conf'], create_if_not_exist=True)
        for device, link in config['resolved_links'].items():
            state.resolved_links[device] = dict(link)

    monkeypatch.setattr(shell, 'run', MagicMock(side_effect=run))
    monkeypatch.setattr(shell, 'call', MagicMock(side_effect=call))
    monkeypatch.setattr(linux, 'get_dns_config', MagicMock(side_effect=get_dns_config))
    monkeypatch.setattr(linux, 'restore_dns_config', MagicMock(side_effect=restore_dns_config))
    monkeypatch.setattr(plugin_mod, 'bash_errorout', MagicMock(side_effect=call))
    monkeypatch.setattr(plugin_mod, 'bash_r', MagicMock(side_effect=bash_r))
    return plugin, state, tmp_path


@pytest.mark.kvmagent
class TestNetworkPluginNmL2:
    def test_write_nm_conf_uses_device_name(self, tmp_path):
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        original_dir = plugin_mod.NM_CONF_DIR
        plugin_mod.NM_CONF_DIR = str(tmp_path)
        shell.call = MagicMock()
        shell.run = MagicMock(return_value=0)
        try:
            plugin._write_nm_conf('br_eth0_100', ['br_eth0_100', 'eth0.100'])
        finally:
            plugin_mod.NM_CONF_DIR = original_dir

        config = (tmp_path / 'zstack-l2-br_eth0_100.conf').read_text()
        assert config == (
            '[keyfile]\nunmanaged-devices+='
            'interface-name:br_eth0_100;interface-name:eth0.100\n')
        shell.call.assert_not_called()

    def test_nm_conf_path_rejects_slash_without_regular_expression(self):
        plugin = _make_plugin()

        with pytest.raises(Exception, match='invalid uplink name'):
            plugin._get_nm_conf_path('../br0')

    @pytest.mark.parametrize('uplink_name', [None, '', '   '])
    def test_nm_conf_path_rejects_empty_name(self, uplink_name):
        plugin = _make_plugin()

        with pytest.raises(ValueError, match='invalid uplink name'):
            plugin._get_nm_conf_path(uplink_name)

    @pytest.mark.parametrize('physical_device', [None, '', '   '])
    def test_root_uplink_rejects_empty_device(self, physical_device):
        plugin = _make_plugin()

        with pytest.raises(ValueError, match='cannot be empty'):
            plugin._get_root_uplink_devices(physical_device)

    def test_root_uplink_rejects_missing_sysfs_device(self):
        plugin = _make_plugin()

        with patch('os.path.isdir', return_value=False):
            with pytest.raises(RuntimeError, match='cannot find sysfs path'):
                plugin._get_root_uplink_devices('eth0')

    def test_conf_write_does_not_reload_nm(self, tmp_path):
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        original_dir = plugin_mod.NM_CONF_DIR
        plugin_mod.NM_CONF_DIR = str(tmp_path)
        shell.run = MagicMock(return_value=1)
        shell.call = MagicMock()
        try:
            plugin._write_nm_conf('eth0', ['eth0'])
        finally:
            plugin_mod.NM_CONF_DIR = original_dir

        assert (tmp_path / 'zstack-l2-eth0.conf').exists()
        shell.call.assert_not_called()

    def test_write_nm_conf_replaces_vlan_for_same_bridge(self, tmp_path):
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin = _make_plugin()
        original_dir = plugin_mod.NM_CONF_DIR
        plugin_mod.NM_CONF_DIR = str(tmp_path)
        try:
            plugin._write_nm_conf('br0', ['br0', 'eth0.100'])
            plugin._write_nm_conf('br0', ['br0', 'eth0.200'])
        finally:
            plugin_mod.NM_CONF_DIR = original_dir

        assert (tmp_path / 'zstack-l2-br0.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+='
            'interface-name:br0;interface-name:eth0.200\n')

    def test_write_nm_conf_does_not_rewrite_identical_file(self, tmp_path):
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin = _make_plugin()
        original_dir = plugin_mod.NM_CONF_DIR
        plugin_mod.NM_CONF_DIR = str(tmp_path)
        try:
            plugin._write_nm_conf('eth0', ['eth0'])
            plugin._write_nm_conf_content = MagicMock()
            plugin._write_nm_conf('eth0', ['eth0'])
        finally:
            plugin_mod.NM_CONF_DIR = original_dir

        plugin._write_nm_conf_content.assert_not_called()

    def test_is_nm_running_uses_nmcli(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        shell.run = MagicMock(return_value=0)

        assert plugin._is_nm_running()
        shell.run.assert_called_once_with(
            'nmcli -t -f RUNNING general >/dev/null 2>&1')


    def test_bond_uplink_contains_root_and_slaves(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.read_file_strip = MagicMock(return_value='eth1 eth2')

        def is_file(path):
            return path == '/sys/class/net/bond0/bonding/slaves'

        with patch('os.path.isfile', side_effect=is_file), \
                patch('os.path.isdir', return_value=True), patch('os.listdir') as listdir:
            root, devices = plugin._get_root_uplink_devices('bond0')

        assert root == 'bond0'
        assert devices == ['bond0', 'eth1', 'eth2']
        listdir.assert_not_called()

    def test_physical_uplink_contains_only_physical_device(self):
        plugin = _make_plugin()

        with patch('os.path.isfile', return_value=False), patch('os.path.isdir', return_value=True):
            root, devices = plugin._get_root_uplink_devices('eth0')

        assert root == 'eth0'
        assert devices == ['eth0']

    def test_prebuilt_vlan_uses_its_lower_bond_as_root(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.read_file_strip = MagicMock(return_value='eth1 eth2')

        def is_file(path):
            return path in (
                '/proc/net/vlan/bond0.200',
                '/sys/class/net/bond0/bonding/slaves',
            )

        with patch('os.path.isfile', side_effect=is_file), patch('os.path.isdir', return_value=True), \
                patch('os.listdir', return_value=['lower_bond0']):
            root, devices = plugin._get_root_uplink_devices('bond0.200')

        assert root == 'bond0'
        assert devices == ['bond0', 'eth1', 'eth2']

    def test_novlan_restarts_nm_before_writing_configs(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        state.existing.add('unrelated0.2000')
        state.managed.add('unrelated0.2000')
        state.default_route_devices.add('eth0')
        original_write = plugin._write_nm_conf

        def write_while_stopped(*args, **kwargs):
            assert state.active is False
            return original_write(*args, **kwargs)

        plugin._write_nm_conf = MagicMock(side_effect=write_while_stopped)

        devices = plugin._write_l2_nm_conf(
            'eth0', 'br_novlan', ['br_novlan'])

        assert devices == ['eth0', 'br_novlan']
        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1
        assert 'nmcli general reload 1' not in state.calls
        assert not any(command.startswith('nmcli device set ') for command in state.calls)
        assert not any('unrelated0.2000' in command for command in state.calls)
        assert plugin._write_nm_conf.call_args_list == [
            call('eth0', ['eth0'], preserve_dns=True),
            call('br_novlan', ['br_novlan']),
        ]
        assert (conf_dir / 'zstack-l2-eth0.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+=interface-name:eth0\n\n'
            '[main]\nrc-manager=unmanaged\n')
        assert (conf_dir / 'zstack-l2-br_novlan.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+=interface-name:br_novlan\n')
        linux.get_dns_config.assert_called_once_with(
            ['eth0'], preserve_resolv_conf=True)
        linux.restore_dns_config.assert_called_once()
        linux.write_file.assert_called_once_with(
            '/etc/resolv.conf', 'nameserver 198.51.100.53\n',
            create_if_not_exist=True)

    def test_vlan_without_ip_restarts_nm_on_first_handoff(self, nm_environment):
        plugin, state, _ = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        state.existing.add('unrelated0.2000')
        state.managed.add('unrelated0.2000')

        plugin._write_l2_nm_conf('eth0', 'br_vlan', ['br_vlan', 'eth0.100'])

        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1
        assert not any(command.startswith('nmcli device set ') for command in state.calls)
        assert 'nmcli general reload 1' not in state.calls
        assert not any('unrelated0.2000' in command for command in state.calls)
        linux.get_dns_config.assert_called_once_with(['eth0'], preserve_resolv_conf=True)

    @pytest.mark.parametrize('uppers,l3_devices', [
        ({'bond0': ['br_mgmt']}, {'br_mgmt'}),
        ({'bond0': ['bond0.25', 'bond0.26']}, {'bond0.25', 'bond0.26'}),
        ({'bond0': ['bond0.25'], 'bond0.25': ['br_mgmt']}, {'br_mgmt'}),
        ({'bond0': ['bond0.25'], 'bond0.25': ['br_mgmt']}, set()),
    ])
    def test_shared_uplink_only_hands_off_current_l2(
            self, nm_environment, uppers, l3_devices):
        plugin, state, conf_dir = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        base = ['bond0', 'eth1', 'eth2']
        upper_devices = {dev for devices in uppers.values() for dev in devices}
        plugin._get_root_uplink_devices = MagicMock(return_value=('bond0', base))
        state.upper_links = dict(uppers, eth1=['bond0'], eth2=['bond0'])
        state.existing = set(base) | upper_devices | {'unrelated0'}
        state.managed = set(state.existing)
        state.l3_devices = l3_devices
        state.default_route_devices = l3_devices

        devices = plugin._write_l2_nm_conf(
            'bond0', 'br_bond0_29', ['br_bond0_29', 'bond0.29'])

        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1
        assert not any(command.startswith('nmcli device set ') for command in state.calls)
        assert devices == base + ['br_bond0_29', 'bond0.29']
        assert set(linux.get_dns_config.call_args.args[0]) == set(base) | upper_devices
        assert sorted(path.name for path in conf_dir.iterdir()) == [
            'zstack-l2-bond0.conf', 'zstack-l2-br_bond0_29.conf']
        base_config = (conf_dir / 'zstack-l2-bond0.conf').read_text()
        current_config = (conf_dir / 'zstack-l2-br_bond0_29.conf').read_text()
        assert 'rc-manager' not in base_config
        assert 'rc-manager' not in current_config
        for dev in upper_devices:
            assert 'interface-name:%s;' % dev not in base_config
            assert 'interface-name:%s\n' % dev not in base_config
            assert 'interface-name:%s;' % dev not in current_config
            assert 'interface-name:%s\n' % dev not in current_config
            assert 'nmcli -g GENERAL.NM-MANAGED device show %s' % dev not in state.calls
            assert 'ip link set dev %s up' % dev not in state.calls
        assert linux.get_dns_config.call_args.kwargs['preserve_resolv_conf'] is True
        assert not any('unrelated0' in command for command in state.calls)

    def test_upper_traversal_deduplicates_seeds_and_cycles(self, nm_environment):
        plugin, state, _ = nm_environment
        state.existing.update(['eth0.100', 'br0'])
        state.upper_links = {'eth0': ['eth0.100'], 'eth0.100': ['br0'], 'br0': ['eth0']}

        uppers = plugin._get_upper_devices(['eth0', 'br0', 'missing0'])

        assert set(uppers) == {'eth0', 'eth0.100', 'br0'}
        assert len(uppers) == 3

    def test_bond_slaves_without_ip_use_the_same_handoff(self, nm_environment):
        plugin, state, _ = nm_environment
        base = ['bond0', 'eth1', 'eth2']
        plugin._get_root_uplink_devices = MagicMock(return_value=('bond0', base))
        state.existing = set(base)
        state.managed = set(base)
        state.upper_links = {'eth1': ['bond0'], 'eth2': ['bond0']}

        plugin._write_l2_nm_conf('bond0', 'br_bond0_29', ['br_bond0_29', 'bond0.29'])

        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert not any(command.startswith('nmcli device set ') for command in state.calls)

    def test_managed_upper_on_unmanaged_uplink_does_not_require_handoff(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        state.existing.add('br_mgmt')
        state.managed = {'br_mgmt'}
        state.upper_links = {'eth0': ['br_mgmt']}
        plugin._get_upper_devices = MagicMock()

        devices = plugin._write_l2_nm_conf('eth0', 'br_vlan', ['br_vlan', 'eth0.100'])

        assert devices == ['eth0', 'br_vlan', 'eth0.100']
        assert 'systemctl stop NetworkManager' not in state.calls
        assert 'systemctl start NetworkManager' not in state.calls
        assert state.calls.count('nmcli general reload 1') == 1
        assert 'nmcli -g GENERAL.NM-MANAGED device show br_mgmt' not in state.calls
        assert 'ip link set dev br_mgmt up' not in state.calls
        assert not (conf_dir / 'zstack-l2-br_mgmt.conf').exists()
        plugin._get_upper_devices.assert_not_called()
        linux.get_dns_config.assert_called_once_with([], preserve_resolv_conf=False)

    def test_current_managed_bridge_on_unmanaged_uplink_requires_handoff(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        state.existing.update(['br_vlan', 'eth0.100', 'br_mgmt'])
        state.managed = {'br_vlan', 'br_mgmt'}
        state.upper_links = {'eth0': ['br_mgmt']}

        plugin._write_l2_nm_conf('eth0', 'br_vlan', ['br_vlan', 'eth0.100'])

        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1
        assert 'nmcli -g GENERAL.NM-MANAGED device show br_mgmt' not in state.calls
        assert not (conf_dir / 'zstack-l2-br_mgmt.conf').exists()
        assert 'br_vlan' not in state.managed
        assert 'br_mgmt' in state.managed

    def test_shared_upper_resolved_dns_is_saved_before_restart(self, nm_environment):
        plugin, state, _ = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        state.existing.update(['eth0.25', 'br_mgmt'])
        state.managed.update(['eth0.25', 'br_mgmt'])
        state.upper_links = {'eth0': ['eth0.25'], 'eth0.25': ['br_mgmt']}
        state.resolved = True
        dns = {'dns': '2001:db8::53', 'domain': '~.', 'default_route': 'yes'}
        state.resolved_links['br_mgmt'] = dict(dns)
        original_write = plugin._set_device_keyfile

        def write_and_clear_dns(*args, **kwargs):
            original_write(*args, **kwargs)
            state.resolved_links['br_mgmt']['dns'] = ''

        plugin._set_device_keyfile = MagicMock(side_effect=write_and_clear_dns)
        plugin._write_l2_nm_conf('eth0', 'br_vlan', ['br_vlan', 'eth0.100'])

        linux.get_dns_config.assert_called_once_with(
            ['eth0', 'eth0.25', 'br_mgmt'], preserve_resolv_conf=True)
        assert state.resolved_links['br_mgmt'] == dns
        assert state.calls.index('get dns config eth0,eth0.25,br_mgmt') < state.calls.index(
            'systemctl stop NetworkManager')

    def test_same_uplink_second_l2_does_not_restart_for_managed_upper(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        base = ['bond0', 'eth1', 'eth2']
        plugin._get_root_uplink_devices = MagicMock(return_value=('bond0', base))
        state.existing = set(base + ['bond0.25', 'br_management'])
        state.managed = set(state.existing)
        state.upper_links = {'bond0': ['bond0.25'], 'bond0.25': ['br_management']}

        plugin._write_l2_nm_conf('bond0', 'br_data29', ['br_data29', 'bond0.29'])
        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert not (conf_dir / 'zstack-l2-br_management.conf').exists()
        assert not (conf_dir / 'zstack-l2-bond0.25.conf').exists()

        # Unit simulation: Cloud creates the current VLAN/bridge after the rules are written.
        state.existing.update(['bond0.29', 'br_data29'])
        state.upper_links['bond0'].append('bond0.29')
        state.upper_links['bond0.29'] = ['br_data29']
        state.calls.clear()
        plugin._get_upper_devices = MagicMock()
        plugin._write_l2_nm_conf('bond0', 'br_data30', ['br_data30', 'bond0.30'])

        assert 'systemctl stop NetworkManager' not in state.calls
        assert 'systemctl start NetworkManager' not in state.calls
        assert state.calls.count('nmcli general reload 1') == 1
        assert not any('GENERAL.NM-MANAGED device show br_management' in cmd for cmd in state.calls)
        plugin._get_upper_devices.assert_not_called()
        assert sorted(path.name for path in conf_dir.iterdir()) == [
            'zstack-l2-bond0.conf', 'zstack-l2-br_data29.conf',
            'zstack-l2-br_data30.conf']

        plugin._remove_l2_nm_conf('br_data29')
        assert not (conf_dir / 'zstack-l2-br_data29.conf').exists()
        assert (conf_dir / 'zstack-l2-br_data30.conf').exists()
        assert (conf_dir / 'zstack-l2-bond0.conf').exists()

    def test_stopped_nm_writes_only_current_l2_rules(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        state.active = False
        state.ready = False
        state.existing.update(['eth0.25', 'br_management'])
        state.managed = set(state.existing)
        state.upper_links = {'eth0': ['eth0.25'], 'eth0.25': ['br_management']}
        plugin._get_upper_devices = MagicMock()

        devices = plugin._write_l2_nm_conf('eth0', 'br_data29', ['br_data29', 'eth0.29'])

        assert devices == ['eth0', 'br_data29', 'eth0.29']
        assert sorted(path.name for path in conf_dir.iterdir()) == [
            'zstack-l2-br_data29.conf', 'zstack-l2-eth0.conf']
        assert 'systemctl start NetworkManager' not in state.calls
        assert 'nmcli general reload 1' not in state.calls
        assert not any(command.startswith('nmcli -g ') for command in state.calls)
        assert 'ip link set dev eth0.25 up' not in state.calls
        assert 'ip link set dev br_management up' not in state.calls
        plugin._get_upper_devices.assert_not_called()

    def test_prebuilt_parent_vlan_is_in_current_l2_config(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        state.existing.add('eth0.100')
        state.managed.add('eth0.100')
        state.upper_links = {'eth0': ['eth0.100']}

        devices = plugin._write_l2_nm_conf(
            'eth0.100', 'br_child', ['br_child', 'eth0.100.29'])

        assert devices == ['eth0', 'eth0.100', 'br_child', 'eth0.100.29']
        assert (conf_dir / 'zstack-l2-br_child.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+=interface-name:eth0.100;'
            'interface-name:br_child;interface-name:eth0.100.29\n')
        assert not (conf_dir / 'zstack-l2-eth0.100.conf').exists()

    def test_vlan_move_keeps_existing_other_l2_config(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        state.existing.update(['eth0.25', 'br_management', 'eth0.29', 'br_data'])
        state.managed = set(state.existing)
        state.upper_links = {'eth0': ['eth0.25', 'eth0.29'],
                             'eth0.25': ['br_management'], 'eth0.29': ['br_data']}
        management_path = conf_dir / 'zstack-l2-br_management.conf'
        management_config = (
            '[keyfile]\nunmanaged-devices+=interface-name:br_management;'
            'interface-name:eth0.25\n')
        management_path.write_text(management_config)

        plugin._write_l2_nm_conf('eth0', 'br_data', ['br_data', 'eth0.29', 'eth0.30'])
        assert management_path.read_text() == management_config
        transition = (conf_dir / 'zstack-l2-br_data.conf').read_text()
        assert 'interface-name:eth0.29' in transition
        assert 'interface-name:eth0.30' in transition
        assert not (conf_dir / 'zstack-l2-eth0.29.conf').exists()

        state.existing.remove('eth0.29')
        state.existing.add('eth0.30')
        state.upper_links['eth0'] = ['eth0.25', 'eth0.30']
        del state.upper_links['eth0.29']
        state.upper_links['eth0.30'] = ['br_data']
        plugin._write_l2_nm_conf('eth0', 'br_data', ['br_data', 'eth0.30'])
        final = (conf_dir / 'zstack-l2-br_data.conf').read_text()
        assert 'interface-name:eth0.29' not in final
        assert 'interface-name:eth0.30' in final
        assert management_path.read_text() == management_config

    @pytest.mark.parametrize('l3_device', ['eth0', 'eth0.100'])
    def test_vlan_with_l3_configuration_restarts_nm(self, nm_environment, l3_device):
        plugin, state, conf_dir = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        state.existing.add('eth0.100')
        state.managed.add('eth0.100')
        state.l3_devices.add(l3_device)

        plugin._write_l2_nm_conf('eth0', 'br_vlan', ['br_vlan', 'eth0.100'])

        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1
        assert not any(command.startswith('nmcli device set ') for command in state.calls)
        assert 'nmcli general reload 1' not in state.calls
        assert (conf_dir / 'zstack-l2-eth0.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+=interface-name:eth0\n')
        linux.write_file.assert_called_once_with(
            '/etc/resolv.conf', 'nameserver 198.51.100.53\n', create_if_not_exist=True)

    @pytest.mark.parametrize(
        'physical_device,base_devices',
        [('eth0', ['eth0']), ('bond0', ['bond0', 'eth1', 'eth2'])])
    def test_vlan_preserves_resolved_dns_during_nm_restart(
            self, nm_environment, physical_device, base_devices):
        plugin, state, _ = nm_environment
        plugin._get_root_uplink_devices = MagicMock(
            return_value=(physical_device, base_devices))
        state.existing = set(base_devices)
        state.managed = set(base_devices)
        state.resolved = True
        state.resolved_links[physical_device] = {
            'dns': '198.51.100.53 2001:db8::53',
            'domain': 'example.test ~.',
            'default_route': 'yes',
        }

        plugin._write_l2_nm_conf(
            physical_device, 'br_vlan', ['br_vlan', '%s.100' % physical_device])

        assert state.resolved_links[physical_device] == {
            'dns': '198.51.100.53 2001:db8::53',
            'domain': 'example.test ~.',
            'default_route': 'yes',
        }
        query_index = state.calls.index('get dns config %s' % ','.join(base_devices))
        stop_index = state.calls.index('systemctl stop NetworkManager')
        start_index = state.calls.index('systemctl start NetworkManager')
        restore_index = state.calls.index('restore dns config')
        unmanaged_checks = [
            index for index, command in enumerate(state.calls)
            if command == 'nmcli -g GENERAL.NM-MANAGED device show %s' % physical_device
        ]
        assert query_index < stop_index < start_index < restore_index
        assert restore_index > max(unmanaged_checks)
        assert 'nmcli general reload 1' not in state.calls

    def test_vlan_start_failure_attempts_to_restore_resolved_dns(self, nm_environment):
        plugin, state, _ = nm_environment
        state.resolved = True
        state.start_error = True
        state.resolved_links['eth0'] = {
            'dns': '198.51.100.53',
            'domain': '~.',
            'default_route': 'yes',
        }

        plugin._write_l2_nm_conf('eth0', 'br_vlan', ['br_vlan', 'eth0.100'])

        assert state.resolved_links['eth0'] == {
            'dns': '198.51.100.53',
            'domain': '~.',
            'default_route': 'yes',
        }
        assert 'restore dns config' in state.calls

    def test_novlan_on_unmanaged_uplink_only_reloads_nm(self, nm_environment):
        plugin, state, _ = nm_environment
        state.managed.clear()

        plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert 'systemctl stop NetworkManager' not in state.calls
        assert 'systemctl start NetworkManager' not in state.calls
        assert state.calls.count('nmcli general reload 1') == 1

    def test_identical_configs_still_reload_without_restarting_nm(self, nm_environment):
        plugin, state, _ = nm_environment
        plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])
        state.calls.clear()

        plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert 'systemctl stop NetworkManager' not in state.calls
        assert 'systemctl start NetworkManager' not in state.calls
        assert state.calls.count('nmcli general reload 1') == 1

    def test_inactive_nm_writes_configs_without_start_or_reload(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        state.active = False
        state.ready = False
        state.default_route_devices.add('eth0')

        plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert (conf_dir / 'zstack-l2-eth0.conf').exists()
        assert (conf_dir / 'zstack-l2-br0.conf').exists()
        assert 'systemctl stop NetworkManager' not in state.calls
        assert 'systemctl start NetworkManager' not in state.calls
        assert 'nmcli general reload 1' not in state.calls
        assert not any(command.startswith('nmcli -g ') for command in state.calls)
        linux.get_dns_config.assert_not_called()
        linux.restore_dns_config.assert_not_called()
        linux.write_file.assert_not_called()

    def test_existing_configs_do_not_hide_managed_runtime_state(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        (conf_dir / 'zstack-l2-eth0.conf').write_text(
            '[keyfile]\nunmanaged-devices+=interface-name:eth0\n')
        (conf_dir / 'zstack-l2-br0.conf').write_text(
            '[keyfile]\nunmanaged-devices+=interface-name:br0\n')

        plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1
        assert 'nmcli general reload 1' not in state.calls
        linux.get_dns_config.assert_called_once_with(
            ['eth0'], preserve_resolv_conf=True)
        linux.write_file.assert_called_once_with(
            '/etc/resolv.conf', 'nameserver 198.51.100.53\n', create_if_not_exist=True)

    def test_bond_writes_base_and_current_l2_to_separate_configs(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        plugin._get_root_uplink_devices = MagicMock(
            return_value=('bond0', ['bond0', 'eth1', 'eth2']))
        state.existing = {'bond0', 'eth1', 'eth2', 'unrelated0.2000'}
        state.managed = set(state.existing)

        devices = plugin._write_l2_nm_conf(
            'bond0', 'br_vlan', ['br_vlan', 'bond0.100'])

        assert devices == ['bond0', 'eth1', 'eth2', 'br_vlan', 'bond0.100']
        assert (conf_dir / 'zstack-l2-bond0.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+='
            'interface-name:bond0;interface-name:eth1;interface-name:eth2\n')
        assert (conf_dir / 'zstack-l2-br_vlan.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+='
            'interface-name:br_vlan;interface-name:bond0.100\n')
        assert not any('unrelated0.2000' in command for command in state.calls)
        assert not any(command.startswith('nmcli device set ') for command in state.calls)
        assert 'nmcli general reload 1' not in state.calls
        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1

    def test_novlan_on_managed_bond_leaves_unrelated_vlan_untouched(
            self, nm_environment):
        plugin, state, conf_dir = nm_environment
        plugin._get_root_uplink_devices = MagicMock(
            return_value=('bond0', ['bond0', 'eth1', 'eth2']))
        state.existing = {'bond0', 'eth1', 'eth2', 'unrelated0.2000'}
        state.managed = set(state.existing)

        devices = plugin._write_l2_nm_conf(
            'bond0', 'br_novlan', ['br_novlan'])

        assert devices == ['bond0', 'eth1', 'eth2', 'br_novlan']
        assert (conf_dir / 'zstack-l2-bond0.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+='
            'interface-name:bond0;interface-name:eth1;interface-name:eth2\n')
        assert (conf_dir / 'zstack-l2-br_novlan.conf').read_text() == (
            '[keyfile]\nunmanaged-devices+=interface-name:br_novlan\n')
        assert not any('unrelated0.2000' in command for command in state.calls)
        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1

    def test_base_write_failure_skips_l2_config_and_starts_nm(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        base_path = conf_dir / 'zstack-l2-eth0.conf'
        old_base = '[keyfile]\nunmanaged-devices+=interface-name:old0\n'
        base_path.write_text(old_base)
        original_write = plugin._write_nm_conf

        def fail_base_write(conf_name, devices, preserve_dns=False):
            if conf_name == 'eth0':
                raise RuntimeError('write failed')
            return original_write(conf_name, devices, preserve_dns=preserve_dns)

        plugin._write_nm_conf = MagicMock(side_effect=fail_base_write)

        with pytest.raises(RuntimeError, match='write failed'):
            plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert base_path.read_text() == old_base
        assert not (conf_dir / 'zstack-l2-br0.conf').exists()
        assert state.active is True
        assert state.calls.count('systemctl stop NetworkManager') == 1
        assert state.calls.count('systemctl start NetworkManager') == 1
        assert 'nmcli -t -f RUNNING general >/dev/null 2>&1' not in state.calls

    def test_l2_write_failure_starts_nm_with_root_rule_present(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        original_write = plugin._write_nm_conf

        def fail_l2_write(name, devices, preserve_dns=False):
            assert state.active is False
            if name == 'br_data':
                raise RuntimeError('L2 rule write failed')
            return original_write(name, devices, preserve_dns=preserve_dns)

        plugin._write_nm_conf = MagicMock(side_effect=fail_l2_write)
        with pytest.raises(RuntimeError, match='L2 rule write failed'):
            plugin._write_l2_nm_conf('eth0', 'br_data', ['br_data', 'eth0.29'])

        assert plugin._write_nm_conf.call_args_list[0].args == ('eth0', ['eth0'])
        assert (conf_dir / 'zstack-l2-eth0.conf').exists()
        assert not (conf_dir / 'zstack-l2-br_data.conf').exists()
        assert state.active is True
        assert 'eth0' not in state.managed
        assert 'restore dns config' in state.calls

    def test_config_read_failure_does_not_change_nm_or_files(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        base_path = conf_dir / 'zstack-l2-eth0.conf'
        old_base = '[keyfile]\nunmanaged-devices+=interface-name:old0\n'
        base_path.write_text(old_base)
        original_open = open

        def fail_base_read(path, *args, **kwargs):
            if str(path) == str(base_path) and not args:
                raise IOError('read failed')
            return original_open(path, *args, **kwargs)

        with patch('builtins.open', side_effect=fail_base_read):
            with pytest.raises(IOError, match='read failed'):
                plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert base_path.read_text() == old_base
        assert not (conf_dir / 'zstack-l2-br0.conf').exists()
        assert 'systemctl stop NetworkManager' not in state.calls
        assert 'systemctl start NetworkManager' not in state.calls

    def test_stop_failure_still_attempts_to_start_nm(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        state.stop_error = True

        with pytest.raises(RuntimeError, match='stop failed'):
            plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert not (conf_dir / 'zstack-l2-eth0.conf').exists()
        assert not (conf_dir / 'zstack-l2-br0.conf').exists()
        assert state.calls.count('systemctl start NetworkManager') == 1

    def test_reload_failure_keeps_configs_and_retry_reloads(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        linux = importlib.import_module('zstacklib.utils.linux')
        state.reload_errors = 1
        state.managed.clear()
        state.default_route_devices.add('eth0')

        with pytest.raises(RuntimeError, match='reload failed'):
            plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert (conf_dir / 'zstack-l2-eth0.conf').exists()
        assert (conf_dir / 'zstack-l2-br0.conf').exists()
        assert state.calls.count('nmcli general reload 1') == 1
        linux.write_file.assert_called_once_with(
            '/etc/resolv.conf', 'nameserver 198.51.100.53\n',
            create_if_not_exist=True)

        state.calls.clear()
        plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])
        assert state.calls.count('nmcli general reload 1') == 1

    def test_unmanaged_base_write_failure_skips_l2_config_without_reload(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        state.managed.clear()
        original_write = plugin._write_nm_conf

        def fail_base_write(conf_name, devices, preserve_dns=False):
            if conf_name == 'eth0':
                raise RuntimeError('write failed')
            return original_write(conf_name, devices, preserve_dns=preserve_dns)

        plugin._write_nm_conf = MagicMock(side_effect=fail_base_write)

        with pytest.raises(RuntimeError, match='write failed'):
            plugin._write_l2_nm_conf('eth0', 'br0', ['br0'])

        assert not (conf_dir / 'zstack-l2-eth0.conf').exists()
        assert not (conf_dir / 'zstack-l2-br0.conf').exists()
        assert 'nmcli general reload 1' not in state.calls

    def test_nm_start_failure_does_not_block_bridge_creation(self, nm_environment):
        plugin, state, _ = nm_environment
        state.start_error = True
        plugin.create_novlan_bridge = MagicMock()

        plugin.create_novlan_bridge_with_nm(
            SimpleNamespace(physicalInterfaceName='eth0', bridgeName='br0'),
            SimpleNamespace(success=True))

        plugin.create_novlan_bridge.assert_called_once()
        assert state.active is False
        assert 'restore dns config' in state.calls

    def test_nm_not_ready_after_start_does_not_block_bridge_creation(self, nm_environment):
        plugin, state, conf_dir = nm_environment
        state.ready_after_start = False
        plugin.create_novlan_bridge = MagicMock()

        plugin.create_novlan_bridge_with_nm(
            SimpleNamespace(physicalInterfaceName='eth0', bridgeName='br0'),
            SimpleNamespace(success=True))

        plugin.create_novlan_bridge.assert_called_once()
        assert (conf_dir / 'zstack-l2-eth0.conf').exists()
        assert (conf_dir / 'zstack-l2-br0.conf').exists()
        assert state.calls.count('systemctl start NetworkManager') == 1

    @pytest.mark.parametrize('vlan', [None, 0, 25])
    def test_bridge_conflict_fails_before_nm_changes(self, nm_environment, monkeypatch, vlan):
        plugin, state, conf_dir = nm_environment
        plugin_mod = importlib.import_module('kvmagent.plugins.network_plugin')
        linux = importlib.import_module('zstacklib.utils.linux')
        monkeypatch.setattr(plugin_mod.kvmagent, 'get_host_distribution', lambda: 'kylin')
        check = MagicMock(side_effect=RuntimeError('occupied by bridge[br_mgmt]'))
        monkeypatch.setattr(linux, 'check_bridge_with_interface', check)
        plugin._get_interface_mtu = MagicMock(return_value=1500)
        req = _make_req({'physicalInterfaceName': 'eth0', 'bridgeName': 'br_cloud',
                         'vlan': vlan, 'mtu': 1500})

        rsp = _load_rsp(plugin.create_bridge(req) if vlan is None else plugin.create_vlan_bridge(req))

        assert rsp['success'] is False
        assert 'occupied by bridge[br_mgmt]' in rsp['error']
        check.assert_called_once_with('eth0.25' if vlan else 'eth0', 'br_cloud')
        assert state.calls == []
        assert list(conf_dir.iterdir()) == []

    def test_remove_l2_conf_does_not_remove_base_conf(self):
        plugin = _make_plugin()
        plugin._get_nm_conf_path = MagicMock(side_effect=lambda name: '/run/NetworkManager/conf.d/zstack-l2-%s.conf' % name)
        plugin._is_nm_running = MagicMock(return_value=True)
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        shell.call = MagicMock()

        with patch('os.path.exists', return_value=True), patch('os.unlink') as unlink:
            plugin._remove_l2_nm_conf('br0')

        unlink.assert_called_once_with('/run/NetworkManager/conf.d/zstack-l2-br0.conf')
        assert '/run/NetworkManager/conf.d/zstack-l2-bond0.conf' not in [
            call.args[0] for call in unlink.call_args_list]
        shell.call.assert_called_once_with('nmcli general reload 1')

    def test_remove_l2_conf_does_not_manage_devices(self, tmp_path):
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        plugin._is_nm_running = MagicMock(return_value=True)
        shell.call = MagicMock()
        original_dir = plugin_mod.NM_CONF_DIR
        plugin_mod.NM_CONF_DIR = str(tmp_path)
        conf_path = tmp_path / 'zstack-l2-br0.conf'
        conf_path.write_text(
            '[keyfile]\nunmanaged-devices+='
            'interface-name:eth0.2000;interface-name:br0\n')

        try:
            plugin._remove_l2_nm_conf('br0')
        finally:
            plugin_mod.NM_CONF_DIR = original_dir

        assert not conf_path.exists()
        shell.call.assert_called_once_with('nmcli general reload 1')

    def test_remove_l2_conf_does_not_start_stopped_nm(self, tmp_path):
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        plugin._is_nm_running = MagicMock(return_value=False)
        shell.call = MagicMock()
        original_dir = plugin_mod.NM_CONF_DIR
        plugin_mod.NM_CONF_DIR = str(tmp_path)
        conf_path = tmp_path / 'zstack-l2-br0.conf'
        conf_path.write_text(
            '[keyfile]\nunmanaged-devices+='
            'interface-name:eth0.2000;interface-name:br0\n')

        try:
            plugin._remove_l2_nm_conf('br0')
        finally:
            plugin_mod.NM_CONF_DIR = original_dir

        assert not conf_path.exists()
        shell.call.assert_not_called()

    def test_remove_l2_conf_reload_failure_keeps_file_removed_for_retry(self, tmp_path):
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        plugin._is_nm_running = MagicMock(return_value=True)
        reload_count = [0]

        def shell_call(command, **_kwargs):
            if command == 'nmcli general reload 1':
                reload_count[0] += 1
                if reload_count[0] == 1:
                    raise RuntimeError('reload failed')
            return ''

        shell.call = MagicMock(side_effect=shell_call)
        original_dir = plugin_mod.NM_CONF_DIR
        plugin_mod.NM_CONF_DIR = str(tmp_path)
        conf_path = tmp_path / 'zstack-l2-br0.conf'
        conf_path.write_text(
            '[keyfile]\nunmanaged-devices+='
            'interface-name:eth0.2000;interface-name:br0\n')

        try:
            with pytest.raises(RuntimeError, match='reload failed'):
                plugin._remove_l2_nm_conf('br0')
            assert not conf_path.exists()

            plugin._remove_l2_nm_conf('br0')
        finally:
            plugin_mod.NM_CONF_DIR = original_dir

        assert not conf_path.exists()
        assert shell.call.call_args_list == [
            call('nmcli general reload 1'),
            call('nmcli general reload 1'),
        ]

    def test_set_devices_up_uses_one_command_per_existing_device(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        linux.is_network_device_existing = MagicMock(return_value=True)
        shell.call = MagicMock()

        plugin._set_devices_up(['br0', 'eth0.100', 'eth0'])

        commands = []
        for item in shell.call.call_args_list:
            commands.append(item.args[0])
        assert commands == [
            'ip link set dev br0 up',
            'ip link set dev eth0.100 up',
            'ip link set dev eth0 up',
        ]

    def test_update_legacy_branch_does_not_enter_nm_logic(self):
        plugin = _make_plugin()
        plugin.update_bridge_vlan = MagicMock()

        req = _make_req({
            'bridgeName': 'br0', 'physicalInterfaceName': 'eth0',
            'oldVlan': 100, 'newVlan': 200, 'l2NetworkUuid': 'l2-uuid',
        })
        rsp = _load_rsp(plugin.update_vlan_bridge(req))

        assert rsp['success'] is True
        plugin.update_bridge_vlan.assert_called_once()

    def test_create_vlan_uses_nm_branch(self):
        plugin = _make_plugin()
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin_mod.kvmagent.get_host_distribution = MagicMock(return_value='kylin')
        plugin.create_vlan_bridge_with_nm = MagicMock()
        plugin._get_interface_mtu = MagicMock(return_value=1500)

        req = _make_req({
            'bridgeName': 'br_eth0_100', 'physicalInterfaceName': 'eth0',
            'vlan': 100, 'l2NetworkUuid': 'l2-uuid', 'mtu': 1500,
        })
        rsp = _load_rsp(plugin.create_vlan_bridge(req))

        assert rsp['success'] is True
        assert plugin.create_vlan_bridge_with_nm.call_args.args[2] == 1500

    @pytest.mark.parametrize(('current_mtu', 'expected_mtu_calls'), [
        (1300, [(None, 'eth0', 1500), ('br0', 'eth0.100', 1500)]),
        (9000, [('br0', 'eth0.100', 1500)]),
    ])
    def test_create_vlan_nm_keeps_uplink_at_least_target_mtu(
            self, current_mtu, expected_mtu_calls):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        plugin._write_l2_nm_conf = MagicMock(return_value=['eth0', 'eth0.100', 'br0'])
        plugin._get_interface_mtu = MagicMock(return_value=current_mtu)
        plugin._configure_bridge_mtu = MagicMock()
        plugin._configure_bridge = MagicMock()
        plugin._configure_bridge_learning = MagicMock()
        plugin._configure_bridge_multicast = MagicMock()
        plugin._check_unmanaged_devices = MagicMock()
        linux.create_vlan_bridge = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', vlan=100,
            l2NetworkUuid='l2-uuid', disableIptables=False)

        plugin.create_vlan_bridge_with_nm(cmd, 'eth0.100', 1500)

        mtu_calls = [item.args for item in plugin._configure_bridge_mtu.call_args_list]
        assert mtu_calls == expected_mtu_calls

    def test_update_nm_branch_rejects_persistent_profile_before_changes(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.check_interface_configuration_exist = MagicMock(
            return_value=['eth0.100'])
        plugin._write_l2_nm_conf = MagicMock()
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', oldVlan=100,
            newVlan=200, l2NetworkUuid='l2-uuid')

        with pytest.raises(RuntimeError, match=r'profiles exist.*eth0.100'):
            plugin.update_bridge_vlan_with_nm(cmd)

        linux.check_interface_configuration_exist.assert_called_once_with(
            ['eth0.200', 'eth0.100'])
        plugin._write_l2_nm_conf.assert_not_called()

    def test_update_nm_branch_rejects_bridge_with_ip_before_changes(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        monkeypatch.setattr(
            linux, 'check_interface_configuration_exist', MagicMock(return_value=[]))
        bridge_ip_check = MagicMock(return_value='2.2.3.3')
        monkeypatch.setattr(linux, 'get_device_ip', bridge_ip_check)
        plugin._write_l2_nm_conf = MagicMock()
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', oldVlan=100,
            newVlan=200, l2NetworkUuid='l2-uuid')

        with pytest.raises(
                RuntimeError,
                match=r'bridge\[br0\] is currently assigned an IP address\[2.2.3.3\]'):
            plugin.update_bridge_vlan_with_nm(cmd)

        bridge_ip_check.assert_called_once_with('br0')
        plugin._write_l2_nm_conf.assert_not_called()

    def test_update_nm_branch_adds_new_device_before_removing_old_device(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.check_interface_configuration_exist = MagicMock(return_value=[])
        monkeypatch.setattr(linux, 'get_device_ip', MagicMock(return_value=None))
        plugin._write_l2_nm_conf = MagicMock(side_effect=[['transition'], ['final']])
        plugin._check_unmanaged_devices = MagicMock()
        plugin._ifup_device_if_down = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=True)
        linux.is_network_ip_using = MagicMock(return_value=False)
        linux.create_vlan_eth = MagicMock()
        linux.check_bridge_with_interface = MagicMock()
        linux.ip_link_set_net_device_nomaster = MagicMock()
        linux.ip_link_set_net_device_master = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.delete_vlan_eth = MagicMock()
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', oldVlan=100,
            newVlan=200, l2NetworkUuid='l2-uuid')

        plugin.update_bridge_vlan_with_nm(cmd)

        assert plugin._write_l2_nm_conf.call_args_list[0].args == (
            'eth0', 'br0', ['br0', 'eth0.100', 'eth0.200'])
        assert plugin._write_l2_nm_conf.call_args_list[0].kwargs == {}
        assert plugin._write_l2_nm_conf.call_args_list[1].args == (
            'eth0', 'br0', ['br0', 'eth0.200'])
        assert plugin._write_l2_nm_conf.call_args_list[1].kwargs == {}
        linux.delete_vlan_eth.assert_called_once_with('eth0.100')
        plugin._check_unmanaged_devices.assert_called_once_with(['final'])

    def test_update_nm_branch_from_novlan_to_vlan_keeps_nm_conf(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.check_interface_configuration_exist = MagicMock(return_value=[])
        monkeypatch.setattr(linux, 'get_device_ip', MagicMock(return_value=None))
        devices = ['br0', 'eth0.100', 'eth0']
        plugin._write_l2_nm_conf = MagicMock(return_value=devices)
        plugin._check_unmanaged_devices = MagicMock()
        plugin._ifup_device_if_down = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=True)
        linux.is_network_ip_using = MagicMock(return_value=False)
        linux.create_vlan_eth = MagicMock()
        linux.check_bridge_with_interface = MagicMock()
        linux.ip_link_set_net_device_nomaster = MagicMock()
        linux.ip_link_set_net_device_master = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.move_dev_route = MagicMock()
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', oldVlan=None,
            newVlan=100, l2NetworkUuid='l2-uuid')

        plugin.update_bridge_vlan_with_nm(cmd)

        plugin._write_l2_nm_conf.assert_called_once_with(
            'eth0', 'br0', ['br0', 'eth0.100'])
        linux.ip_link_set_net_device_nomaster.assert_called_once_with('eth0')
        linux.ip_link_set_net_device_master.assert_called_once_with('eth0.100', 'br0')
        linux.move_dev_route.assert_called_once_with('br0', 'eth0')
        plugin._check_unmanaged_devices.assert_called_once_with(devices)

    def test_update_nm_branch_from_vlan_to_novlan_removes_old_vlan_only(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.check_interface_configuration_exist = MagicMock(return_value=[])
        monkeypatch.setattr(linux, 'get_device_ip', MagicMock(return_value=None))
        plugin._write_l2_nm_conf = MagicMock(side_effect=[['transition'], ['final']])
        plugin._check_unmanaged_devices = MagicMock()
        plugin._ifup_device_if_down = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=True)
        linux.check_bridge_with_interface = MagicMock()
        linux.ip_link_set_net_device_nomaster = MagicMock()
        linux.ip_link_set_net_device_master = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.move_dev_route = MagicMock()
        linux.delete_vlan_eth = MagicMock()
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', oldVlan=100,
            newVlan=None, l2NetworkUuid='l2-uuid')

        plugin.update_bridge_vlan_with_nm(cmd)

        assert plugin._write_l2_nm_conf.call_args_list[0].args == (
            'eth0', 'br0', ['br0', 'eth0.100'])
        assert plugin._write_l2_nm_conf.call_args_list[0].kwargs == {}
        assert plugin._write_l2_nm_conf.call_args_list[1].args == (
            'eth0', 'br0', ['br0'])
        assert plugin._write_l2_nm_conf.call_args_list[1].kwargs == {}
        linux.ip_link_set_net_device_nomaster.assert_called_once_with('eth0.100')
        linux.ip_link_set_net_device_master.assert_called_once_with('eth0', 'br0')
        linux.move_dev_route.assert_called_once_with('eth0', 'br0')
        linux.delete_vlan_eth.assert_called_once_with('eth0.100')
        plugin._check_unmanaged_devices.assert_called_once_with(['final'])

    def test_update_nm_branch_rejects_target_vlan_with_ip(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.check_interface_configuration_exist = MagicMock(return_value=[])
        monkeypatch.setattr(linux, 'get_device_ip', MagicMock(return_value=None))
        plugin._write_l2_nm_conf = MagicMock()
        linux.is_network_ip_using = MagicMock(return_value=True)
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', oldVlan=100,
            newVlan=200, l2NetworkUuid='l2-uuid')

        with pytest.raises(RuntimeError, match=r'VLAN device\[eth0.200\] with IP'):
            plugin.update_bridge_vlan_with_nm(cmd)

        plugin._write_l2_nm_conf.assert_not_called()

    def test_update_nm_branch_skips_missing_old_vlan(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.check_interface_configuration_exist = MagicMock(return_value=[])
        monkeypatch.setattr(linux, 'get_device_ip', MagicMock(return_value=None))
        plugin._write_l2_nm_conf = MagicMock(side_effect=[['transition'], ['final']])
        plugin._check_unmanaged_devices = MagicMock()
        plugin._ifup_device_if_down = MagicMock()
        linux.create_vlan_eth = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=False)
        linux.is_network_ip_using = MagicMock(return_value=False)
        linux.check_bridge_with_interface = MagicMock()
        linux.ip_link_set_net_device_nomaster = MagicMock()
        linux.ip_link_set_net_device_master = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.delete_vlan_eth = MagicMock()
        cmd = SimpleNamespace(
            bridgeName='br0', physicalInterfaceName='eth0', oldVlan=100,
            newVlan=200, l2NetworkUuid='l2-uuid')

        plugin.update_bridge_vlan_with_nm(cmd)

        linux.check_bridge_with_interface.assert_not_called()
        linux.ip_link_set_net_device_nomaster.assert_not_called()
        linux.ip_link_set_net_device_master.assert_called_once_with('eth0.200', 'br0')
        plugin._check_unmanaged_devices.assert_called_once_with(['final'])

    def test_delete_novlan_removes_bridge_from_nm_conf(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin_mod.kvmagent.get_host_distribution = MagicMock(return_value='kylin')
        plugin._remove_l2_nm_conf = MagicMock()
        linux.delete_novlan_bridge = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=False)

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0'})
        rsp = _load_rsp(plugin.delete_novlan_bridge(req))

        assert rsp['success'] is True
        plugin._remove_l2_nm_conf.assert_called_once_with('br0')

    def test_delete_novlan_keeps_conf_when_bridge_is_still_in_use(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin_mod.kvmagent.get_host_distribution = MagicMock(return_value='kylin')
        plugin._remove_l2_nm_conf = MagicMock()
        linux.delete_novlan_bridge = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=True)

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0'})
        rsp = _load_rsp(plugin.delete_novlan_bridge(req))

        assert rsp['success'] is True
        plugin._remove_l2_nm_conf.assert_not_called()

    def test_delete_vlan_keeps_conf_when_bridge_is_still_in_use(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin_mod.kvmagent.get_host_distribution = MagicMock(return_value='kylin')
        plugin._remove_l2_nm_conf = MagicMock()
        plugin._delete_isolated = MagicMock()
        linux.delete_vlan_bridge = MagicMock()
        linux.delete_vlan_eth = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=True)

        req = _make_req({
            'bridgeName': 'br0', 'physicalInterfaceName': 'eth0', 'vlan': 100,
        })
        rsp = _load_rsp(plugin.delete_vlan_bridge(req))

        assert rsp['success'] is True
        plugin._remove_l2_nm_conf.assert_not_called()
        linux.delete_vlan_eth.assert_not_called()

    def test_delete_vlan_removes_conf_without_extra_vlan_delete(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        plugin_mod = importlib.import_module("kvmagent.plugins.network_plugin")
        plugin_mod.kvmagent.get_host_distribution = MagicMock(return_value='kylin')
        plugin._remove_l2_nm_conf = MagicMock()
        plugin._delete_isolated = MagicMock()
        linux.delete_vlan_bridge = MagicMock()
        linux.delete_vlan_eth = MagicMock()
        linux.is_network_device_existing = MagicMock(return_value=False)

        req = _make_req({
            'bridgeName': 'br0', 'physicalInterfaceName': 'eth0', 'vlan': 100,
        })
        rsp = _load_rsp(plugin.delete_vlan_bridge(req))

        assert rsp['success'] is True
        plugin._remove_l2_nm_conf.assert_called_once_with('br0')
        linux.delete_vlan_eth.assert_not_called()


@pytest.mark.kvmagent
class TestNetworkPluginCheckPhysicalNetworkInterface:
    def test_check_physical_network_interface_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        ovs = cast(_OvsModule, cast(object, importlib.import_module("zstacklib.utils.ovs")))

        linux.is_network_device_existing = MagicMock(return_value=True)
        ovs.OvsDpdkCtl.getBondFromFile = MagicMock(return_value=None)
        setattr(plugin, "_ifup_device_if_down", MagicMock())

        req = _make_req({
            'interfaceNames': ['eth0'],
        })

        result = plugin.check_physical_network_interface(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_check_physical_network_interface_skips_bonded(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        ovs = cast(_OvsModule, cast(object, importlib.import_module("zstacklib.utils.ovs")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))
        iproute.set_link_up = MagicMock()

        def _is_existing(name: str) -> bool:
            return name == "eth1"

        def _bond_for(name: str) -> str | None:
            return "bond0" if name == "eth0" else None

        linux.is_network_device_existing = MagicMock(side_effect=_is_existing)
        ovs.OvsDpdkCtl.getBondFromFile = MagicMock(side_effect=_bond_for)
        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))
        os_module.path.exists = MagicMock(return_value=True)
        with patch("builtins.open", new=_make_open("down")):
            req = _make_req({'interfaceNames': ['eth0', 'eth1']})
            result = plugin.check_physical_network_interface(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        iproute.set_link_up.assert_called_once_with('eth1')


@pytest.mark.kvmagent
class TestNetworkPluginAddInterfaceToBridge:
    def test_add_interface_to_bridge_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        shell.call = MagicMock(return_value='')
        shell.run = MagicMock(return_value=0)
        shell.check_run = MagicMock(return_value=0)

        req = _make_req({
            'physicalInterfaceName': 'eth0',
            'bridgeName': 'br-test',
        })

        result = plugin.add_interface_to_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_add_interface_to_bridge_moves_from_old_bridge(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        shell.call = MagicMock(return_value='br-old')
        shell.run = MagicMock(return_value=0)
        shell.check_run = MagicMock(return_value=0)

        req = _make_req({
            'physicalInterfaceName': 'eth0',
            'bridgeName': 'br-new',
        })
        result = plugin.add_interface_to_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        shell.run.assert_called_once_with('brctl delif br-old eth0')
        shell.check_run.assert_called_once_with('brctl addif br-new eth0')


@pytest.mark.kvmagent
class TestNetworkPluginCheckBridge:
    def test_check_bridge_when_exists(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.is_bridge = MagicMock(return_value=True)
        setattr(plugin, "_ifup_device_if_down", MagicMock())

        req = _make_req({
            'bridgeName': 'br-test',
            'physicalInterfaceName': 'eth0',
        })

        result = plugin.check_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_check_bridge_missing_sets_error(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.is_bridge = MagicMock(return_value=False)

        req = _make_req({
            'bridgeName': 'br-missing',
            'physicalInterfaceName': 'eth0',
        })
        result = plugin.check_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'can not find bridge' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginCheckBridgeMissing:
    def test_check_bridge_missing(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.is_bridge = MagicMock(return_value=False)

        req = _make_req({'bridgeName': 'br-missing', 'physicalInterfaceName': 'eth0'})
        result = plugin.check_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False


@pytest.mark.kvmagent
class TestNetworkPluginCheckVlanBridge:
    def test_check_vlan_bridge_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.is_bridge = MagicMock(return_value=True)
        setattr(plugin, "_ifup_device_if_down", MagicMock())

        req = _make_req({'bridgeName': 'br-vlan', 'physicalInterfaceName': 'eth0'})
        result = plugin.check_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_check_vlan_bridge_missing_sets_error(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.is_bridge = MagicMock(return_value=False)

        req = _make_req({'bridgeName': 'br-vlan', 'physicalInterfaceName': 'eth0'})
        result = plugin.check_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'can not find vlan bridge' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginCheckMacvlanVlanEth:
    def test_check_macvlan_vlan_eth_missing(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.vlan_eth_exists = MagicMock(return_value=False)

        req = _make_req({'physicalInterfaceName': 'eth0', 'vlan': 100})
        result = plugin.check_macvlan_vlan_eth(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False

    def test_check_macvlan_vlan_eth_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.vlan_eth_exists = MagicMock(return_value=True)
        ifup = MagicMock()
        setattr(plugin, "_ifup_device_if_down", ifup)

        req = _make_req({'physicalInterfaceName': 'eth0', 'vlan': 100})
        result = plugin.check_macvlan_vlan_eth(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        ifup.assert_called_once_with('eth0')


@pytest.mark.kvmagent
class TestNetworkPluginMulticastSnooping:
    @pytest.mark.parametrize(
        "snooping, querier, expected",
        [
            (True, True, ("1", "1")),
            (True, False, ("1", "0")),
            (False, True, ("0", "0")),
            (False, False, ("0", "0")),
        ],
    )
    def test_zstac_88822_configures_bridge_multicast(self, snooping, querier, expected):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.write_file = MagicMock(return_value="written")

        cmd = SimpleNamespace(
            bridgeName="br0",
            enableMulticastSnooping=snooping,
            enableMulticastQuerier=querier,
        )
        plugin._configure_bridge_multicast(cmd)

        snooping_path = "/sys/class/net/br0/bridge/multicast_snooping"
        querier_path = "/sys/class/net/br0/bridge/multicast_querier"
        expected_calls = (
            [call(snooping_path, expected[0]), call(querier_path, expected[1])]
            if snooping else
            [call(querier_path, expected[1]), call(snooping_path, expected[0])]
        )
        assert linux.write_file.call_args_list == expected_calls

    def test_zstac_88822_legacy_command_keeps_previous_behavior(self):
        plugin = _make_plugin()
        enable = MagicMock()
        setattr(plugin, "_enable_bridge_igmp_snooping", enable)

        plugin._configure_bridge_multicast(SimpleNamespace(bridgeName="br0", enableMulticastQuerier=False))
        enable.assert_not_called()
        plugin._configure_bridge_multicast(SimpleNamespace(bridgeName="br0", enableMulticastQuerier=True))
        enable.assert_called_once_with("br0", 0, 0)

    def test_zstac_88822_reports_snooping_write_failure(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.write_file = MagicMock(side_effect=["written", None])

        with pytest.raises(Exception, match="multicast_snooping"):
            plugin._configure_bridge_multicast(SimpleNamespace(
                bridgeName="br0", enableMulticastSnooping=False, enableMulticastQuerier=True,
            ))

    def test_zstac_88822_bridge_creation_reports_multicast_failure(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.create_vlan_bridge = MagicMock()
        linux.write_file = MagicMock(side_effect=OSError("read-only bridge setting"))
        setattr(plugin, "_get_interface_mtu", MagicMock(return_value=1500))
        setattr(plugin, "_configure_bridge", MagicMock())
        setattr(plugin, "_configure_bridge_mtu", MagicMock())
        setattr(plugin, "_configure_bridge_learning", MagicMock())

        result = plugin.create_vlan_bridge(_make_req({
            "bridgeName": "br0", "physicalInterfaceName": "eth0", "vlan": 100,
            "mtu": 1500, "disableIptables": False, "l2NetworkUuid": "l2-uuid",
            "enableMulticastSnooping": False, "enableMulticastQuerier": True,
        }))
        rsp = _load_rsp(result)

        assert rsp["success"] is False
        assert "multicast_querier" in cast(str, rsp["error"])
        assert "read-only bridge setting" in cast(str, rsp["error"])


@pytest.mark.kvmagent
class TestNetworkPluginKylinMulticastCapacity:
    bridge_path = "/sys/class/net/br0/bridge/"

    @pytest.fixture
    def state(self, monkeypatch):
        plugin = _make_plugin()
        module = importlib.import_module("kvmagent.plugins.network_plugin")
        values = {"hash_max": "512", "hash_elasticity": "4", "multicast_snooping": "0", "multicast_querier": "0"}
        def write_file(path, value):
            values[path.rsplit("/", 1)[1]] = value
            return path
        write = MagicMock(side_effect=write_file)
        monkeypatch.setattr(module.kvmagent, "get_host_distribution", lambda: "kylin")
        monkeypatch.setattr(module.os.path, "exists", lambda path: path.startswith(self.bridge_path))
        monkeypatch.setattr(module.linux, "read_file_strip", lambda path: values[path.rsplit("/", 1)[1]])
        monkeypatch.setattr(module.linux, "write_file", write)
        monkeypatch.setattr(module.time, "sleep", write.sleep)
        return plugin, values, write

    @pytest.mark.parametrize("hash_max, elasticity, snooping, querier", [
        ("512", "4", "0", True), ("512", "4", "1", True), ("4096", "4", "0", True),
        ("8192", "4", "0", True), ("512", "4", "0", False),
        ("4096", "16", "0", True), ("8192", "32", "0", True)])
    def test_capacity_and_reconnect(self, state, hash_max, elasticity, snooping, querier):
        plugin, values, write = state
        values["hash_max"], values["multicast_snooping"] = hash_max, snooping
        values["hash_elasticity"] = elasticity
        cmd = SimpleNamespace(bridgeName="br0", enableMulticastSnooping=True, enableMulticastQuerier=querier)
        plugin._configure_bridge_multicast(cmd)
        expected = []
        if int(elasticity) < 16:
            expected.append(call(self.bridge_path + "hash_elasticity", "16"))
        if int(hash_max) < 4096:
            expected.append(call(self.bridge_path + "hash_max", "4096"))
            expected.append(call.sleep(1))
        if snooping == "0":
            expected.append(call(self.bridge_path + "multicast_snooping", "1"))
        if querier:
            expected.append(call(self.bridge_path + "multicast_querier", "1"))
        assert write.mock_calls == expected
        plugin._configure_bridge_multicast(cmd)
        assert write.mock_calls == expected

    @pytest.mark.parametrize("distribution, snooping", [("centos", True), ("kylin", False), ("kylin", None)])
    def test_original_scope(self, state, monkeypatch, distribution, snooping):
        plugin, values, write = state
        module = importlib.import_module("kvmagent.plugins.network_plugin")
        monkeypatch.setattr(module.kvmagent, "get_host_distribution", lambda: distribution)
        legacy = MagicMock()
        monkeypatch.setattr(plugin, "_enable_bridge_igmp_snooping", legacy)
        values["multicast_snooping"] = values["multicast_querier"] = "1"
        plugin._configure_bridge_multicast(SimpleNamespace(
            bridgeName="br0", enableMulticastSnooping=snooping, enableMulticastQuerier=True))
        assert values["hash_max"] == "512"
        assert values["hash_elasticity"] == "4"
        write.sleep.assert_not_called()
        if snooping is None:
            legacy.assert_called_once_with("br0", 0, 0)
        else:
            assert values["multicast_snooping"] == str(int(snooping))

    @pytest.mark.parametrize("attribute, value", [("hash_max", "4096"), ("hash_elasticity", "16")])
    def test_hash_write_failure(self, state, attribute, value):
        plugin, values, write = state
        if attribute == "hash_max":
            values["hash_elasticity"] = "16"
        write.side_effect = lambda path, value: None
        with pytest.raises(Exception, match=r"bridge\[br0\] %s to %s" % (attribute, value)):
            plugin._configure_bridge_multicast(SimpleNamespace(bridgeName="br0", enableMulticastSnooping=True))
        write.assert_called_once_with(self.bridge_path + attribute, value)
        write.sleep.assert_not_called()


@pytest.mark.kvmagent
class TestNetworkPluginCreateBridge:
    def test_create_bridge_success(self):
        plugin = _make_plugin()
        setattr(plugin, "create_novlan_bridge", MagicMock())

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0', 'mtu': 1500})
        result = plugin.create_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_create_bridge_runs_internal_config(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        linux.create_bridge = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.write_file = MagicMock(return_value=True)
        iproute.query_link = MagicMock(return_value=SimpleNamespace(mtu=1600))
        iproute.set_link_attribute = MagicMock()
        iproute.set_link_up = MagicMock()
        shell_call = MagicMock()
        shell.call = shell_call

        def _exists(path: str) -> bool:
            return path.endswith('/operstate')

        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))
        os_module.path.exists = MagicMock(side_effect=_exists)
        with patch("builtins.open", new=_make_open("down")):
            req = _make_req({
                'bridgeName': 'br0',
                'physicalInterfaceName': 'eth0',
                'mtu': 1500,
                'disableIptables': True,
                'l2NetworkUuid': 'l2-uuid',
            })
            result = plugin.create_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.create_bridge.assert_called_once_with('br0', 'eth0')
        iproute.set_link_attribute.assert_called_once_with('eth0', mtu=1600)
        shell.call.assert_any_call('modprobe br_netfilter || true')


@pytest.mark.kvmagent
class TestNetworkPluginDeleteVlanBridge:
    def test_delete_vlan_bridge_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.delete_vlan_bridge = MagicMock()
        setattr(plugin, "_delete_isolated", MagicMock())

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0', 'vlan': 100})
        result = plugin.delete_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_delete_vlan_bridge_for_novlan(self):
        plugin = _make_plugin()
        delete_bridge = cast(MagicMock, importlib.import_module("kvmagent.plugins.network_plugin"))

        delete_bridge.del_novlan_bridge = MagicMock()

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0', 'vlan': 0})
        result = plugin.delete_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        cast(MagicMock, delete_bridge.del_novlan_bridge).assert_called_once()


@pytest.mark.kvmagent
class TestNetworkPluginCreateVxlanBridge:
    def test_create_vxlan_bridge_missing_params(self):
        plugin = _make_plugin()

        req = _make_req({'vni': None, 'vtepIp': None})
        result = plugin.create_vxlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False

    def test_create_vxlan_bridge_runs_internal(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))

        linux.create_vxlan_interface = MagicMock()
        linux.create_vxlan_bridge = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        iproute.query_link = MagicMock(return_value=SimpleNamespace(mtu=1400))
        iproute.set_link_attribute = MagicMock()

        req = _make_req({
            'bridgeName': 'br-vxlan',
            'vni': 10,
            'vtepIp': '10.0.0.1',
            'peers': ['10.0.0.2'],
            'mtu': 1300,
            'l2NetworkUuid': 'l2-uuid',
            'dstport': None,
        })
        result = plugin.create_vxlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.create_vxlan_interface.assert_called_once_with(10, '10.0.0.1', 8472)
        linux.create_vxlan_bridge.assert_called_once_with('vxlan10', 'br-vxlan', ['10.0.0.2'])
        iproute.set_link_attribute.assert_called_once_with('vxlan10', mtu=1400)


@pytest.mark.kvmagent
class TestNetworkPluginCreateBonding:
    def test_create_bonding_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=False))
        setattr(plugin, "_get_interface_mtu", MagicMock(return_value=1500))
        setattr(plugin, "_add_interface_to_collectd_conf", MagicMock())
        setattr(plugin, "_restart_collectd", MagicMock())
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({
            'bondName': 'bond0',
            'slaves': [{'interfaceName': 'eth0'}, {'interfaceName': 'eth1'}],
            'mode': 'active-backup',
            'xmitHashPolicy': None,
        })
        result = plugin.create_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert shell_call.called

    def test_create_bonding_8023ad_uses_min_mtu(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=False))
        setattr(plugin, "_get_interface_mtu", MagicMock(side_effect=[9000, 1400]))
        setattr(plugin, "_add_interface_to_collectd_conf", MagicMock())
        setattr(plugin, "_restart_collectd", MagicMock())
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({
            'bondName': 'bond1',
            'slaves': [{'interfaceName': 'eth0'}, {'interfaceName': 'eth1'}],
            'mode': '802.3ad',
            'xmitHashPolicy': 'layer2+3',
        })
        result = plugin.create_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert any('xmit_hash_policy layer2+3' in call.args[0] for call in shell_call.mock_calls)
        assert any('zs-bond -u bond1 mtu 1400' in call.args[0] for call in shell_call.mock_calls)


@pytest.mark.kvmagent
class TestNetworkPluginUpdateBonding:
    def test_update_bonding_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=False))
        linux.read_file = MagicMock(side_effect=['mode active-backup', 'layer2', 'layer2'])
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({
            'bondName': 'bond0',
            'oldSlaves': [{'interfaceName': 'eth0'}],
            'slaves': [{'interfaceName': 'eth0'}, {'interfaceName': 'eth1'}],
            'mode': 'active-backup',
            'xmitHashPolicy': None,
        })
        result = plugin.update_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert shell_call.called

    def test_update_bonding_updates_mode_and_slaves(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=False))
        linux.read_file = MagicMock(side_effect=['mode active-backup', 'layer2', 'layer2'])
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({
            'bondName': 'bond0',
            'oldSlaves': [{'interfaceName': 'eth0'}, {'interfaceName': 'eth1'}],
            'slaves': [{'interfaceName': 'eth1'}, {'interfaceName': 'eth2'}],
            'mode': '802.3ad',
            'xmitHashPolicy': 'layer2+3',
        })
        result = plugin.update_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert any('zs-bond -u bond0 mode 802.3ad' in call.args[0] for call in shell_call.mock_calls)
        assert any('xmit_hash_policy layer2+3' in call.args[0] for call in shell_call.mock_calls)
        assert not any('xmitHashPolicy' in call.args[0] for call in shell_call.mock_calls)
        assert any('zs-nic-to-bond -a bond0 eth2' in call.args[0] for call in shell_call.mock_calls)
        assert any('zs-nic-to-bond -d bond0 eth0' in call.args[0] for call in shell_call.mock_calls)

    def test_update_bonding_hash_only_uses_current_mode(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.read_file = MagicMock(side_effect=['802.3ad 4', 'layer2 0'])
        shell.call = MagicMock()

        req = _make_req({
            'bondName': 'bond0',
            'oldSlaves': [{'interfaceName': 'eth0'}],
            'slaves': [{'interfaceName': 'eth0'}],
            'mode': None,
            'xmitHashPolicy': 'layer3+4',
        })
        rsp = _load_rsp(plugin.update_bonding(req))

        assert rsp['success'] is True
        shell.call.assert_called_once_with(
            '/usr/local/bin/zs-bond -u bond0 mode 802.3ad xmit_hash_policy layer3+4')


@pytest.mark.kvmagent
class TestNetworkPluginAttachNicToBonding:
    def test_attach_nic_to_bonding_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=False))
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({'bondName': 'bond0', 'slaves': [{'interfaceName': 'eth2'}]})
        result = plugin.attach_nic_to_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert shell_call.called

    def test_attach_nic_to_bonding_rejects_vlan_slave(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=True))
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({'bondName': 'bond0', 'slaves': [{'interfaceName': 'eth2'}]})
        result = plugin.attach_nic_to_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        shell_call.assert_not_called()


@pytest.mark.kvmagent
class TestNetworkPluginDetachNicFromBonding:
    def test_detach_nic_from_bonding_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        shell_call = MagicMock()
        shell.call = shell_call
        req = _make_req({'bondName': 'bond0', 'slaves': [{'interfaceName': 'eth2'}]})
        result = plugin.detach_nic_from_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert shell_call.called

    def test_detach_nic_from_bonding_handles_error(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        shell.call = MagicMock(side_effect=Exception("detach error"))

        req = _make_req({'bondName': 'bond0', 'slaves': [{'interfaceName': 'eth2'}]})
        result = plugin.detach_nic_from_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'unable to detach nic from bonding' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginDeleteBonding:
    def test_delete_bonding_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=False))
        setattr(plugin, "_remove_interface_from_collectd_conf", MagicMock())
        setattr(plugin, "_restart_collectd", MagicMock())
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({'bondName': 'bond0'})
        result = plugin.delete_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_delete_bonding_rejects_vlan(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        setattr(plugin, "_has_vlan_or_bridge", MagicMock(return_value=True))
        setattr(plugin, "_remove_interface_from_collectd_conf", MagicMock())
        setattr(plugin, "_restart_collectd", MagicMock())
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({'bondName': 'bond0'})
        result = plugin.delete_bonding(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        shell_call.assert_not_called()


@pytest.mark.kvmagent
class TestNetworkPluginChangeLldpMode:
    def test_change_lldp_mode_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))

        linux.find_process_by_command = MagicMock(return_value=True)
        os_module.path.exists = MagicMock(return_value=True)
        setattr(plugin, "_update_lldp_conf", MagicMock())

        req = _make_req({'physicalInterfaceNames': ['eth0'], 'mode': 'rx_only'})
        result = plugin.change_lldp_mode(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert cast(MagicMock, getattr(plugin, "_update_lldp_conf")).called

    def test_change_lldp_mode_initializes_lldpd(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        linux.find_process_by_command = MagicMock(return_value=False)
        linux.get_hostname = MagicMock(return_value='host')
        iproute.set_link_up = MagicMock()
        shell_call = MagicMock()
        shell.call = shell_call
        setattr(plugin, "_update_lldp_conf", MagicMock())

        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))

        def _exists_first(path: str) -> bool:
            if path.endswith("/etc/lldpd.d/lldpd.conf"):
                return False
            if path.endswith("command"):
                return True
            return False

        os_module.path.exists = MagicMock(side_effect=_exists_first)
        with patch("kvmagent.plugins.network_plugin.bash_ro", return_value=(0, "0000:00:00.0 Ethernet controller")), \
                patch("builtins.open", new=_make_open("")), \
                patch("kvmagent.plugins.network_plugin.NetworkPlugin._restart_lldpd", MagicMock()), \
                patch("kvmagent.plugins.network_plugin.NetworkPlugin._init_lldpd", MagicMock()):
            req = _make_req({'physicalInterfaceNames': ['eth0'], 'mode': 'rx_only'})
            result = plugin.change_lldp_mode(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        cast(MagicMock, getattr(plugin, "_update_lldp_conf")).assert_called_once()


@pytest.mark.kvmagent
class TestNetworkPluginGetLldpInfo:
    def test_get_lldp_info_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))

        linux.find_process_by_command = MagicMock(return_value=True)
        os_module.path.exists = MagicMock(return_value=True)
        setattr(plugin, "_get_interface_lldp", MagicMock())
        setattr(plugin, "_get_interface_lldp", MagicMock(return_value={'lldp': 'info'}))

        req = _make_req({'physicalInterfaceName': 'eth0'})
        result = plugin.get_lldp_info(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert rsp['lldpInfo'] == {'lldp': 'info'}

    def test_get_lldp_info_parses_json(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))

        linux.find_process_by_command = MagicMock(return_value=True)
        os_module.path.exists = MagicMock(return_value=True)

        lldp_json = json.dumps({
            "lldp": {
                "interface": {
                    "eth0": {
                        "chassis": {
                            "sw1": {
                                "id": {"value": "00:11"},
                                "descr": "desc\nline",
                                "mgmt-ip": "10.0.0.1",
                                "capability": [{"type": "bridge", "enabled": True}],
                            }
                        },
                        "port": {
                            "ttl": 100,
                            "id": {"value": "p1"},
                            "descr": "port-desc",
                            "aggregation": "lag1",
                            "mfs": 1500,
                        },
                        "vlan": {"vlan-id": 100},
                    }
                }
            }
        })

        with patch("kvmagent.plugins.network_plugin.bash_ro", return_value=(0, lldp_json)):
            req = _make_req({'physicalInterfaceName': 'eth0'})
            result = plugin.get_lldp_info(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        cast(MagicMock, getattr(plugin, "_get_interface_lldp")).assert_called_once_with('eth0')


@pytest.mark.kvmagent
class TestNetworkPluginApplyLldpConfig:
    def test_apply_lldp_config_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))

        linux.find_process_by_command = MagicMock(return_value=True)
        os_module.path.exists = MagicMock(return_value=True)
        setattr(plugin, "_update_lldp_conf", MagicMock())

        req = _make_req({'lldpConfig': [{'physicalInterfaceName': 'eth0', 'mode': 'rx_only'}]})
        result = plugin.apply_lldp_config(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert cast(MagicMock, getattr(plugin, "_update_lldp_conf")).called

    def test_apply_lldp_config_updates_multiple(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))

        linux.find_process_by_command = MagicMock(return_value=True)
        os_module.path.exists = MagicMock(return_value=True)
        setattr(plugin, "_update_lldp_conf", MagicMock())

        req = _make_req({
            'lldpConfig': [
                {'physicalInterfaceName': 'eth0', 'mode': 'rx_only'},
                {'physicalInterfaceName': 'eth1', 'mode': 'tx_only'},
            ]
        })
        result = plugin.apply_lldp_config(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert cast(MagicMock, getattr(plugin, "_update_lldp_conf")).call_count == 2


@pytest.mark.kvmagent
class TestNetworkPluginUpdateVlanBridge:
    def test_update_vlan_bridge_success(self):
        plugin = _make_plugin()
        update_vlan = MagicMock()
        plugin.update_bridge_vlan = update_vlan

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0', 'oldVlan': 0, 'newVlan': 100})
        result = plugin.update_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert update_vlan.called

    def test_update_vlan_bridge_updates_routes(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.create_vlan_eth = MagicMock()
        linux.update_bridge_interface_configuration = MagicMock()
        linux.move_dev_route = MagicMock()
        ifup = MagicMock()
        setattr(plugin, "_ifup_device_if_down", ifup)

        req = _make_req({
            'bridgeName': 'br0',
            'physicalInterfaceName': 'eth0',
            'oldVlan': 100,
            'newVlan': 0,
            'l2NetworkUuid': 'l2-uuid',
        })
        result = plugin.update_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.update_bridge_interface_configuration.assert_called_once_with('eth0.100', 'eth0', 'br0', 'l2-uuid')
        linux.move_dev_route.assert_called_once_with('eth0', 'br0')


@pytest.mark.kvmagent
class TestNetworkPluginUpdateVxlanBridge:
    def test_update_vxlan_bridge_success(self):
        plugin = _make_plugin()
        update_vxlan = MagicMock()
        plugin.update_bridge_vxlan = update_vxlan

        req = _make_req({'bridgeName': 'br0', 'oldVlan': 1, 'newVlan': 2, 'peers': []})
        result = plugin.update_vxlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert update_vxlan.called

    def test_update_vxlan_bridge_updates_interfaces(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.delete_vxlan_fdbs = MagicMock()
        linux.change_vxlan_interface = MagicMock()
        linux.update_bridge_interface_configuration = MagicMock()
        linux.populate_vxlan_fdbs = MagicMock()

        req = _make_req({
            'bridgeName': 'br0',
            'oldVlan': 1,
            'newVlan': 2,
            'peers': ['1.1.1.1'],
            'l2NetworkUuid': 'l2-uuid',
        })
        result = plugin.update_vxlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.delete_vxlan_fdbs.assert_called_once_with(['vxlan1'], ['1.1.1.1'])
        linux.populate_vxlan_fdbs.assert_called_once_with(['vxlan2'], ['1.1.1.1'])

    def test_update_vxlan_bridge_missing_vlan_error(self):
        plugin = _make_plugin()

        req = _make_req({
            'bridgeName': 'br0',
            'oldVlan': None,
            'newVlan': 2,
            'peers': [],
        })
        result = plugin.update_vxlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'both oldVlan and newVlan' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginCreateVlanBridge:
    def test_create_vlan_bridge_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        setattr(plugin, "_get_interface_mtu", MagicMock(return_value=1500))
        setattr(plugin, "_configure_bridge", MagicMock())
        setattr(plugin, "_configure_bridge_mtu", MagicMock())
        setattr(plugin, "_configure_bridge_learning", MagicMock())
        setattr(plugin, "_enable_bridge_igmp_snooping", MagicMock())
        linux.create_vlan_bridge = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.set_device_uuid_alias = MagicMock()

        req = _make_req({
            'bridgeName': 'br0',
            'physicalInterfaceName': 'eth0',
            'vlan': 100,
            'l2NetworkUuid': 'l2-uuid',
            'disableIptables': False,
            'mtu': 1500,
        })
        result = plugin.create_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_create_vlan_bridge_isolated(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        iptables = cast(MagicMock, importlib.import_module("zstacklib.utils.iptables_v2"))

        setattr(plugin, "_get_interface_mtu", MagicMock(return_value=1500))
        linux.create_vlan_bridge = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.write_file = MagicMock(return_value=True)
        shell_call = MagicMock()
        shell.call = shell_call

        forward_chain = MagicMock()
        isolated_chain = MagicMock()
        filter_table_v4 = MagicMock()
        filter_table_v6 = MagicMock()

        def _get_chain(name: str) -> object | None:
            if name == getattr(iptables, "FORWARD_CHAIN_NAME", "FORWARD"):
                return forward_chain
            return None

        filter_table_v4.get_chain_by_name = MagicMock(side_effect=_get_chain)
        filter_table_v6.get_chain_by_name = MagicMock(side_effect=_get_chain)
        filter_table_v4.add_chain_if_not_exist = MagicMock(return_value=isolated_chain)
        filter_table_v6.add_chain_if_not_exist = MagicMock(return_value=isolated_chain)
        iptables.from_iptables_save = MagicMock(side_effect=[filter_table_v4, filter_table_v6])

        req = _make_req({
            'bridgeName': 'br0',
            'physicalInterfaceName': 'eth0',
            'vlan': 100,
            'l2NetworkUuid': 'l2-uuid',
            'disableIptables': False,
            'mtu': 1500,
            'isolated': True,
        })
        result = plugin.create_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.create_vlan_bridge.assert_called_once_with('br0', 'eth0', 100)
        assert shell_call.called

    def test_create_vlan_bridge_zero_vlan_uses_novlan_path(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        linux.create_bridge = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.write_file = MagicMock(return_value=True)
        iproute.query_link = MagicMock(return_value=SimpleNamespace(mtu=1450))
        iproute.set_link_attribute = MagicMock()
        iproute.set_link_up = MagicMock()
        shell_call = MagicMock()
        shell.call = shell_call

        def _exists(path: str) -> bool:
            return path.endswith('/operstate')

        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))
        os_module.path.exists = MagicMock(side_effect=_exists)
        with patch("builtins.open", new=_make_open("down")):
            req = _make_req({
                'bridgeName': 'br0',
                'physicalInterfaceName': 'eth0',
                'vlan': 0,
                'l2NetworkUuid': 'l2-uuid',
                'disableIptables': False,
                'mtu': 1400,
            })
            result = plugin.create_vlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.create_bridge.assert_called_once_with('br0', 'eth0')


@pytest.mark.kvmagent
class TestNetworkPluginCreateMacVlanEth:
    def test_create_mac_vlan_eth_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        setattr(plugin, "_get_interface_mtu", MagicMock(return_value=1500))
        linux.create_vlan_eth = MagicMock()
        linux.set_device_uuid_alias = MagicMock()

        req = _make_req({
            'physicalInterfaceName': 'eth0',
            'vlan': 100,
            'l2NetworkUuid': 'l2-uuid',
            'mtu': 1500,
        })
        result = plugin.create_mac_vlan_eth(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_create_mac_vlan_eth_uses_larger_mtu(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        setattr(plugin, "_get_interface_mtu", MagicMock(return_value=1600))
        linux.create_vlan_eth = MagicMock()
        linux.set_device_uuid_alias = MagicMock()

        req = _make_req({
            'physicalInterfaceName': 'eth0',
            'vlan': 200,
            'l2NetworkUuid': 'l2-uuid',
            'mtu': 1500,
        })
        result = plugin.create_mac_vlan_eth(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.create_vlan_eth.assert_called_once_with('eth0', 200)

    def test_create_mac_vlan_eth_reuses_existing_vlan_with_ip(self):
        plugin = _make_plugin()
        plugin_mod = importlib.import_module('kvmagent.plugins.network_plugin')
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        plugin_mod.kvmagent.get_host_distribution = MagicMock(return_value='kylin')
        plugin._get_interface_mtu = MagicMock(return_value=1500)
        plugin._write_l2_nm_conf = MagicMock(return_value=['eth0', 'eth0.100'])
        plugin._check_unmanaged_devices = MagicMock()
        linux.is_network_ip_using = MagicMock(return_value=True)
        linux.create_vlan_eth = MagicMock()
        linux.set_device_uuid_alias = MagicMock()

        rsp = _load_rsp(plugin.create_mac_vlan_eth(_make_req({
            'physicalInterfaceName': 'eth0',
            'vlan': 100,
            'l2NetworkUuid': 'l2-uuid',
            'mtu': 1500,
        })))

        assert rsp['success'] is True
        plugin._write_l2_nm_conf.assert_called_once_with(
            'eth0', 'eth0.100', ['eth0.100'])
        linux.create_vlan_eth.assert_called_once_with('eth0', 100)


@pytest.mark.kvmagent
class TestNetworkPluginCheckVxlanCidr:
    def test_check_vxlan_cidr_success(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        class _LegacyDict:
            _data: dict[str, str]

            def __init__(self, data: dict[str, str]):
                self._data = data

            def values(self) -> list[str]:
                return list(self._data.values())

            def keys(self) -> list[str]:
                return list(self._data.keys())

        monkeypatch.setattr(linux, "get_nics_by_cidr", MagicMock(return_value=[_LegacyDict({'eth0': '10.0.0.1'})]))
        monkeypatch.setattr(linux, "is_vif_on_bridge", MagicMock(return_value=False))

        req = _make_req({'cidr': '10.0.0.0/24', 'physicalInterfaceName': None, 'vtepip': None})
        result = plugin.check_vxlan_cidr(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert rsp['vtepIp'] == '10.0.0.1'

    def test_check_vxlan_cidr_multiple_interfaces_error(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        class _LegacyDict:
            _data: dict[str, str]

            def __init__(self, data: dict[str, str]):
                self._data = data

            def values(self) -> list[str]:
                return list(self._data.values())

            def keys(self) -> list[str]:
                return list(self._data.keys())

        monkeypatch.setattr(linux, "get_nics_by_cidr", MagicMock(return_value=[
            _LegacyDict({'eth0': '10.0.0.1'}),
            _LegacyDict({'eth1': '10.0.0.1'}),
        ]))
        monkeypatch.setattr(linux, "is_vif_on_bridge", MagicMock(return_value=False))

        req = _make_req({'cidr': '10.0.0.0/24', 'physicalInterfaceName': None, 'vtepip': None})
        result = plugin.check_vxlan_cidr(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'multiple interfaces' in cast(str, rsp['error'])

    def test_check_vxlan_cidr_filters_by_interface(self, monkeypatch):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        class _LegacyDict:
            _data: dict[str, str]

            def __init__(self, data: dict[str, str]):
                self._data = data

            def values(self) -> list[str]:
                return list(self._data.values())

            def keys(self) -> list[str]:
                return list(self._data.keys())

        monkeypatch.setattr(linux, "get_nics_by_cidr", MagicMock(return_value=[
            _LegacyDict({'eth0': '10.0.0.2'}),
            _LegacyDict({'eth1': '10.0.0.3'}),
        ]))
        monkeypatch.setattr(linux, "is_vif_on_bridge", MagicMock(return_value=False))

        req = _make_req({'cidr': '10.0.0.0/24', 'physicalInterfaceName': 'eth1', 'vtepip': None})
        result = plugin.check_vxlan_cidr(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert rsp['physicalInterfaceName'] == 'eth1'


@pytest.mark.kvmagent
class TestNetworkPluginCreateVxlanBridges:
    def test_create_vxlan_bridges_success(self):
        plugin = _make_plugin()
        create_single = MagicMock()
        plugin.create_single_vxlan_bridge = create_single

        req = _make_req({
            'bridgeCmds': [
                {'bridgeName': 'br0', 'vni': 10, 'vtepIp': '10.0.0.1', 'peers': [], 'mtu': 1450, 'l2NetworkUuid': 'l2-uuid'},
            ]
        })
        result = plugin.create_vxlan_bridges(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert create_single.called

    def test_create_vxlan_bridges_runs_internal(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))

        linux.create_vxlan_interface = MagicMock()
        linux.create_vxlan_bridge = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        iproute.query_link = MagicMock(return_value=SimpleNamespace(mtu=1450))
        iproute.set_link_attribute = MagicMock()

        req = _make_req({
            'bridgeCmds': [
                {'bridgeName': 'br0', 'vni': 10, 'vtepIp': '10.0.0.1', 'peers': [], 'mtu': 1400, 'l2NetworkUuid': 'l2-uuid'},
                {'bridgeName': 'br1', 'vni': 11, 'vtepIp': '10.0.0.2', 'peers': ['10.0.0.3'], 'mtu': 1400, 'l2NetworkUuid': 'l2-uuid'},
            ]
        })
        result = plugin.create_vxlan_bridges(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert linux.create_vxlan_interface.call_count == 2


@pytest.mark.kvmagent
class TestNetworkPluginDeleteVxlanBridge:
    def test_delete_vxlan_bridge_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.delete_vxlan_bridge = MagicMock()

        req = _make_req({'bridgeName': 'br0', 'vni': 10, 'vtepIp': '10.0.0.1'})
        result = plugin.delete_vxlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_delete_vxlan_bridge_missing_params(self):
        plugin = _make_plugin()

        req = _make_req({'bridgeName': 'br0', 'vni': None, 'vtepIp': None})
        result = plugin.delete_vxlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False


@pytest.mark.kvmagent
class TestNetworkPluginPopulateVxlanFdb:
    def test_populate_vxlan_fdb_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.populate_vxlan_fdbs = MagicMock(return_value=True)

        req = _make_req({'vni': 10, 'peers': ['1.1.1.1']})
        result = plugin.populate_vxlan_fdb(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_populate_vxlan_fdb_failure_sets_error(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.populate_vxlan_fdbs = MagicMock(return_value=False)

        req = _make_req({'vni': 10, 'peers': ['1.1.1.1']})
        result = plugin.populate_vxlan_fdb(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'error on populate fdb' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginPopulateVxlanFdbs:
    def test_populate_vxlan_fdbs_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.get_interfs_from_uuids = MagicMock(return_value=['vxlan10'])
        linux.populate_vxlan_fdbs = MagicMock(return_value=True)

        req = _make_req({'networkUuids': ['net-1'], 'peers': ['1.1.1.1']})
        result = plugin.populate_vxlan_fdbs(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_populate_vxlan_fdbs_no_interfaces(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.get_interfs_from_uuids = MagicMock(return_value=[])
        linux.populate_vxlan_fdbs = MagicMock(return_value=True)

        req = _make_req({'networkUuids': ['net-1'], 'peers': ['1.1.1.1']})
        result = plugin.populate_vxlan_fdbs(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.populate_vxlan_fdbs.assert_not_called()


@pytest.mark.kvmagent
class TestNetworkPluginDeleteVxlanFdbs:
    def test_delete_vxlan_fdbs_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.get_interfs_from_uuids = MagicMock(return_value=['vxlan10'])
        linux.delete_vxlan_fdbs = MagicMock(return_value=True)

        req = _make_req({'networkUuids': ['net-1'], 'peers': ['1.1.1.1']})
        result = plugin.delete_vxlan_fdbs(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_delete_vxlan_fdbs_failure(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.get_interfs_from_uuids = MagicMock(return_value=['vxlan10'])
        linux.delete_vxlan_fdbs = MagicMock(return_value=False)

        req = _make_req({'networkUuids': ['net-1'], 'peers': ['1.1.1.1']})
        result = plugin.delete_vxlan_fdbs(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'error on delete fdb' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginSetBridgeRouterPort:
    def test_set_bridge_router_port_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.write_file = MagicMock()

        req = _make_req({'nicNames': ['vnic0'], 'enable': True})
        result = plugin.set_bridge_router_port(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert linux.write_file.called

    def test_set_bridge_router_port_disable(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.write_file = MagicMock()

        req = _make_req({'nicNames': ['vnic0'], 'enable': False})
        result = plugin.set_bridge_router_port(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.write_file.assert_called_once_with(
            '/sys/devices/virtual/net/vnic0/brport/multicast_router', '1'
        )


@pytest.mark.kvmagent
class TestNetworkPluginDeleteNovlanBridge:
    def test_delete_novlan_bridge_success(self):
        plugin = _make_plugin()
        delete_bridge = cast(MagicMock, importlib.import_module("kvmagent.plugins.network_plugin"))
        delete_bridge.del_novlan_bridge = MagicMock()

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0'})
        result = plugin.delete_novlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True

    def test_delete_novlan_bridge_error(self):
        plugin = _make_plugin()
        delete_bridge = cast(MagicMock, importlib.import_module("kvmagent.plugins.network_plugin"))
        delete_bridge.del_novlan_bridge = MagicMock(side_effect=Exception("fail"))

        req = _make_req({'bridgeName': 'br0', 'physicalInterfaceName': 'eth0'})
        result = plugin.delete_novlan_bridge(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'failed to delete bridge' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginDeleteMacvlanVlanEth:
    def test_delete_macvlan_vlan_eth_success(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        linux.delete_vlan_eth = MagicMock()
        linux.is_network_ip_using = MagicMock(return_value=False)

        req = _make_req({'physicalInterfaceName': 'eth0', 'vlan': 100})
        result = plugin.delete_macvlan_vlan_eth(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        linux.delete_vlan_eth.assert_called_once_with('eth0.100')

    @pytest.mark.parametrize('has_ip', [True, False])
    def test_nm_delete_preserves_host_vlan_and_conf_only_when_in_use(
            self, nm_environment, monkeypatch, has_ip):
        plugin, state, conf_dir = nm_environment
        plugin_mod = importlib.import_module('kvmagent.plugins.network_plugin')
        linux = importlib.import_module('zstacklib.utils.linux')
        monkeypatch.setattr(plugin_mod.kvmagent, 'get_host_distribution', lambda: 'kylin')
        state.existing.add('eth0.25')
        if has_ip:
            state.l3_devices.add('eth0.25')
        plugin._write_nm_conf('eth0.25', ['eth0.25'])
        path = conf_dir / 'zstack-l2-eth0.25.conf'
        before = path.read_text()
        delete = MagicMock()
        monkeypatch.setattr(linux, 'delete_vlan_eth', delete)

        rsp = _load_rsp(plugin.delete_macvlan_vlan_eth(
            _make_req({'physicalInterfaceName': 'eth0', 'vlan': 25})))

        assert rsp['success'] is True
        if has_ip:
            delete.assert_not_called()
            assert path.read_text() == before
            assert state.calls == []
        else:
            delete.assert_called_once_with('eth0.25')
            assert not path.exists()
            assert 'nmcli general reload 1' in state.calls

    def test_delete_macvlan_vlan_eth_error(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))

        linux.delete_vlan_eth = MagicMock(side_effect=Exception("fail"))
        linux.is_network_ip_using = MagicMock(return_value=False)

        req = _make_req({'physicalInterfaceName': 'eth0', 'vlan': 100})
        result = plugin.delete_macvlan_vlan_eth(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'failed to delete vlan eth' in cast(str, rsp['error'])


@pytest.mark.kvmagent
class TestNetworkPluginAttachNicToIpsetPath:
    def test_attach_nic_to_ipset_path_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({
            'l2MacMap': {'l2-1': ['aa:bb:cc:dd:ee:ff']},
            'interfaceMap': {'l2-1': 'eth0'},
            'vlanMap': {'l2-1': 100},
        })
        result = plugin.attach_nic_to_ipset_path(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert shell_call.called

    def test_attach_nic_to_ipset_path_no_macs(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        shell_call = MagicMock()
        shell.call = shell_call

        req = _make_req({
            'l2MacMap': None,
            'interfaceMap': None,
            'vlanMap': None,
        })
        result = plugin.attach_nic_to_ipset_path(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        shell_call.assert_not_called()


@pytest.mark.kvmagent
class TestNetworkPluginDetachNicToIpsetPath:
    def test_detach_nic_to_ipset_path_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))

        shell_call = MagicMock()
        shell.call = shell_call
        iproute.config_link_isolated = MagicMock()

        req = _make_req({
            'l2MacMap': {'l2-1': ['aa:bb:cc:dd:ee:ff']},
            'interfaceMap': {'l2-1': 'eth0'},
            'vlanMap': {'l2-1': 100},
            'nicList': ['vnic0'],
        })
        result = plugin.detach_nic_to_ipset_path(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        iproute.config_link_isolated.assert_called()

    def test_detach_nic_to_ipset_path_no_macs(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))

        shell_call = MagicMock()
        shell.call = shell_call
        iproute.config_link_isolated = MagicMock()

        req = _make_req({
            'l2MacMap': None,
            'interfaceMap': None,
            'vlanMap': None,
            'nicList': [],
        })
        result = plugin.detach_nic_to_ipset_path(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        shell_call.assert_not_called()
        iproute.config_link_isolated.assert_not_called()


@pytest.mark.kvmagent
class TestNetworkPluginSyncIpsetPath:
    def test_sync_ipset_path_success(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        shell_call = MagicMock()
        shell.call = shell_call
        list_cmd = MagicMock()
        list_cmd.return_code = 0
        shell.ShellCmd = MagicMock(return_value=list_cmd)

        req = _make_req({
            'l2MacMap': {'l2-1': ['aa:bb:cc:dd:ee:ff']},
            'interfaceMap': {'l2-1': 'eth0'},
            'vlanMap': {'l2-1': 100},
        })
        result = plugin.sync_ipset_path(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert shell_call.called

    def test_sync_ipset_path_existing_list(self):
        plugin = _make_plugin()
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))

        shell_call = MagicMock()
        shell.call = shell_call
        list_cmd = MagicMock()
        list_cmd.return_code = 0
        shell.ShellCmd = MagicMock(return_value=list_cmd)

        req = _make_req({
            'l2MacMap': {'l2-1': ['aa:bb:cc:dd:ee:ff']},
            'interfaceMap': {'l2-1': 'eth0'},
            'vlanMap': {'l2-1': 100},
        })
        result = plugin.sync_ipset_path(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        assert any('ipset destroy isolated_eth0.100' in call.args[0] for call in shell_call.mock_calls)


@pytest.mark.kvmagent
class TestNetworkPluginCreateVlanBridgesBatch:
    def test_create_vlan_bridges_mixed_vlan0_and_isolated_batch(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        iptables = importlib.import_module("zstacklib.utils.iptables_v2")

        linux.create_bridge = MagicMock()
        linux.create_vlan_bridge = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.write_file = MagicMock(return_value=True)
        linux.get_devices_with_ip = MagicMock(return_value={'eth0.100'})
        iproute.query_link = MagicMock(return_value=SimpleNamespace(mtu=1500))
        iproute.set_link_attribute = MagicMock()
        iproute.set_link_up = MagicMock()

        shell_call = MagicMock()
        shell.call = shell_call
        list_cmd = MagicMock()
        list_cmd.return_code = 1
        shell.ShellCmd = MagicMock(return_value=list_cmd)

        filter_table_v4 = MagicMock()
        filter_table_v6 = MagicMock()
        forward_chain = MagicMock()
        isolated_chain = MagicMock()

        def _get_chain(name: str) -> object:
            if name == iptables.FORWARD_CHAIN_NAME:
                return forward_chain
            return None

        filter_table_v4.get_chain_by_name = MagicMock(side_effect=_get_chain)
        filter_table_v6.get_chain_by_name = MagicMock(side_effect=_get_chain)
        filter_table_v4.add_chain_if_not_exist = MagicMock(return_value=isolated_chain)
        filter_table_v6.add_chain_if_not_exist = MagicMock(return_value=isolated_chain)
        iptables.from_iptables_save = MagicMock(side_effect=[filter_table_v4, filter_table_v6])

        os_module = cast(_OsModule, cast(object, importlib.import_module("os")))
        os_module.path.exists = MagicMock(side_effect=lambda p: p.endswith('/operstate'))

        configure_bridge_spy = MagicMock(wraps=plugin._configure_bridge)
        plugin._configure_bridge = configure_bridge_spy

        with patch("builtins.open", new=_make_open("up")):
            req = _make_req({
                'bridgeCmds': [
                    {
                        'bridgeName': 'br_eth0_0',
                        'physicalInterfaceName': 'eth0',
                        'vlan': 0,
                        'l2NetworkUuid': 'l2-vlan0',
                        'disableIptables': False,
                        'mtu': 1500,
                    },
                    {
                        'bridgeName': 'br_eth0_100',
                        'physicalInterfaceName': 'eth0',
                        'vlan': 100,
                        'l2NetworkUuid': 'l2-100',
                        'disableIptables': False,
                        'mtu': 1500,
                        'isolated': True,
                        'enableMulticastSnooping': True,
                        'enableMulticastQuerier': True,
                    },
                    {
                        'bridgeName': 'br_eth0_200',
                        'physicalInterfaceName': 'eth0',
                        'vlan': 200,
                        'l2NetworkUuid': 'l2-200',
                        'disableIptables': False,
                        'mtu': 1500,
                        'isolated': True,
                        'enableMulticastSnooping': False,
                        'enableMulticastQuerier': False,
                    },
                ]
            })
            result = plugin.create_vlan_bridges(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is True
        # vlan 0 called create_bridge, while vlan 100 & 200 called create_vlan_bridge
        linux.create_bridge.assert_called_once_with('br_eth0_0', 'eth0')
        assert linux.create_vlan_bridge.call_args_list == [
            call('br_eth0_100', 'eth0', 100),
            call('br_eth0_200', 'eth0', 200, move_route=False),
        ]
        # _configure_bridge called once for the non-zero VLAN batch + once inside create_novlan_bridge for vlan 0
        assert configure_bridge_spy.call_count == 2
        # iptables_restore called once for IPv4 and once for IPv6 across both isolated bridges
        filter_table_v4.iptables_restore.assert_called_once()
        filter_table_v6.iptables_restore.assert_called_once()
        assert isolated_chain.add_rule.call_count == 4

    def test_create_vlan_bridges_fail_fast_commits_preceding_isolated_and_reports_failed_bridge(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute = cast(_IprouteModule, cast(object, importlib.import_module("zstacklib.utils.iproute")))
        shell = cast(_ShellModule, cast(object, importlib.import_module("zstacklib.utils.shell")))
        iptables = importlib.import_module("zstacklib.utils.iptables_v2")

        def _create_vlan_bridge(br_name, nic, vlan, **_kwargs):
            if vlan == 200:
                raise RuntimeError("mock vlan 200 failure")

        linux.create_vlan_bridge = MagicMock(side_effect=_create_vlan_bridge)
        linux.set_device_uuid_alias = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.write_file = MagicMock(return_value=True)
        linux.get_devices_with_ip = MagicMock(return_value=set())
        iproute.query_link = MagicMock(return_value=SimpleNamespace(mtu=1500))
        iproute.set_link_attribute = MagicMock()

        shell.call = MagicMock()
        list_cmd = MagicMock()
        list_cmd.return_code = 1
        shell.ShellCmd = MagicMock(return_value=list_cmd)

        filter_table_v4 = MagicMock()
        filter_table_v6 = MagicMock()
        forward_chain = MagicMock()
        isolated_chain = MagicMock()
        filter_table_v4.get_chain_by_name = MagicMock(return_value=isolated_chain)
        filter_table_v6.get_chain_by_name = MagicMock(return_value=isolated_chain)
        iptables.from_iptables_save = MagicMock(side_effect=[filter_table_v4, filter_table_v6])

        req = _make_req({
            'bridgeCmds': [
                {
                    'bridgeName': 'br_eth0_100',
                    'physicalInterfaceName': 'eth0',
                    'vlan': 100,
                    'l2NetworkUuid': 'l2-100',
                    'disableIptables': False,
                    'mtu': 1500,
                    'isolated': True,
                },
                {
                    'bridgeName': 'br_eth0_200',
                    'physicalInterfaceName': 'eth0',
                    'vlan': 200,
                    'l2NetworkUuid': 'l2-200',
                    'disableIptables': False,
                    'mtu': 1500,
                    'isolated': True,
                },
                {
                    'bridgeName': 'br_eth0_300',
                    'physicalInterfaceName': 'eth0',
                    'vlan': 300,
                    'l2NetworkUuid': 'l2-300',
                    'disableIptables': False,
                    'mtu': 1500,
                },
            ]
        })
        result = plugin.create_vlan_bridges(req)
        rsp = _load_rsp(result)

        assert rsp['success'] is False
        assert 'br_eth0_200' in cast(str, rsp['error'])
        assert 'vlan:200' in cast(str, rsp['error'])
        # Stopped at 2nd bridge, 3rd bridge never executed
        assert linux.create_vlan_bridge.call_count == 2
        # Preceding isolated bridge eth0.100 still committed in finally block
        filter_table_v4.iptables_restore.assert_called_once()
        filter_table_v6.iptables_restore.assert_called_once()

    def test_vxlan_batch_prefetches_vteps_and_if_nametoindex_fast_path(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute_mod = importlib.import_module("zstacklib.utils.iproute")

        linux.get_vxlan_interfaces_vtep_map = MagicMock(return_value={'vxlan10': '10.0.0.1'})
        linux.create_vxlan_interface = MagicMock()
        linux.create_vxlan_bridge = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        iproute_mod.query_link = MagicMock(return_value=SimpleNamespace(mtu=1450))
        iproute_mod.set_link_attribute = MagicMock()

        req = _make_req({
            'bridgeCmds': [
                {'bridgeName': 'br_vx_10', 'vni': 10, 'vtepIp': '10.0.0.1', 'peers': ['10.0.0.2'], 'mtu': 1450, 'l2NetworkUuid': 'u10'},
                {'bridgeName': 'br_vx_11', 'vni': 11, 'vtepIp': '10.0.0.1', 'peers': ['10.0.0.2'], 'mtu': 1450, 'l2NetworkUuid': 'u11'},
            ]
        })
        rsp = _load_rsp(plugin.create_vxlan_bridges(req))
        assert rsp['success'] is True
        linux.get_vxlan_interfaces_vtep_map.assert_called_once()
        assert linux.create_vxlan_interface.call_args_list == [
            call(10, '10.0.0.1', 8472, existing_vxlan_vteps={'vxlan10': '10.0.0.1'}),
            call(11, '10.0.0.1', 8472, existing_vxlan_vteps={'vxlan10': '10.0.0.1'}),
        ]

        # Verify real linux.create_vxlan_interface with pre-fetched vteps and real iproute._query_index_by_ifname
        from pathlib import Path
        from tests.unit.zstacklib.real_linux import load_real_linux

        real_linux = load_real_linux()
        executed_cmds = []

        class _FakeShellCmd:
            def __init__(self, cmd_str: str):
                self.cmd_str = cmd_str
                self.return_code = 0
                self.stdout = ""

            def __call__(self, is_exception: bool = True) -> str:
                executed_cmds.append(self.cmd_str)
                return self.stdout

        with patch.object(real_linux.shell, "ShellCmd", _FakeShellCmd), \
             patch.object(real_linux, "is_network_device_up", return_value=False):
            # Matching VTEP IP in pre-fetched map -> only sets link up
            assert real_linux.create_vxlan_interface(10, '10.0.0.1', 8472, existing_vxlan_vteps={'vxlan10': '10.0.0.1'}) is True
            assert executed_cmds == ['ip link set vxlan10 up']

            # Missing or mismatched VTEP IP -> deletes, recreates, and sets link up
            executed_cmds.clear()
            assert real_linux.create_vxlan_interface(11, '10.0.0.1', 8472, existing_vxlan_vteps={'vxlan10': '10.0.0.1'}) is True
            assert len(executed_cmds) == 3
            assert 'ip link del vxlan11' in executed_cmds[0]
            assert 'ip link add vxlan11 type vxlan id 11' in executed_cmds[1]
            assert 'ip link set vxlan11 up' in executed_cmds[2]

        # Verify fallback behavior when batch queries fail or return empty output
        with patch.object(real_linux.shell, "call", MagicMock(return_value="")):
            assert real_linux.get_devices_with_ip() is None

        class _FailedShellCmd(_FakeShellCmd):
            def __init__(self, cmd_str: str):
                super().__init__(cmd_str)
                self.return_code = 1

        with patch.object(real_linux.shell, "ShellCmd", _FailedShellCmd):
            assert real_linux.get_vxlan_interfaces_vtep_map() is None
        with patch.object(real_linux.shell, "ShellCmd", _FakeShellCmd):
            assert real_linux.get_vxlan_interfaces_vtep_map() == {}

        executed_cmds.clear()
        with patch.object(real_linux.shell, "ShellCmd", _FakeShellCmd):
            assert real_linux.get_interfs_from_uuids([]) == []
        assert any("ip link | grep ''" in c for c in executed_cmds)

        repo_root = Path(__file__).resolve().parents[3]
        iproute_path = repo_root / 'zstacklib' / 'zstacklib' / 'utils' / 'iproute.py'
        spec = importlib.util.spec_from_file_location('zstacklib_utils_iproute_under_test', str(iproute_path))
        assert spec is not None and spec.loader is not None
        real_iproute = importlib.util.module_from_spec(spec)
        pyroute2_mock = MagicMock()
        pyroute2_mock.__path__ = []
        pyroute2_stubs = {
            'pyroute2': pyroute2_mock,
            'pyroute2.netns': MagicMock(),
            'pyroute2.netlink': MagicMock(),
            'pyroute2.netlink.rtnl': MagicMock(),
        }
        with patch.dict(sys.modules, pyroute2_stubs):
            spec.loader.exec_module(real_iproute)

        class _DummyIPRoute:
            def link_lookup(self, **_kwargs: object) -> list[int]:
                return [99]

        dummy_ipr = _DummyIPRoute()
        dummy_ipr.link_lookup = MagicMock(return_value=[99])
        with patch.object(real_iproute.pyroute2, 'IPRoute', _DummyIPRoute), \
             patch.object(real_iproute.socket, 'if_nametoindex', return_value=42) as mock_nametoindex:
            assert real_iproute._query_index_by_ifname('eth0', dummy_ipr) == 42
            mock_nametoindex.assert_called_once_with('eth0')
            dummy_ipr.link_lookup.assert_not_called()

    def test_500_vlan_and_500_vxlan_bridges_batch_scaling(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute_mod = importlib.import_module("zstacklib.utils.iproute")

        linux.create_vlan_bridge = MagicMock()
        linux.set_device_uuid_alias = MagicMock()
        linux.set_bridge_alias_using_phy_nic_name = MagicMock()
        linux.write_file = MagicMock(return_value=True)
        linux.get_devices_with_ip = MagicMock(return_value=set())
        iproute_mod.query_link = MagicMock(return_value=SimpleNamespace(mtu=1500))
        iproute_mod.set_link_attribute = MagicMock()

        configure_bridge_spy = MagicMock()
        plugin._configure_bridge = configure_bridge_spy

        # 500 VLAN bridges split into 5 batches of 100
        for batch_idx in range(5):
            cmds = [
                {
                    'bridgeName': f'br_eth0_{vlan}',
                    'physicalInterfaceName': 'eth0',
                    'vlan': vlan,
                    'l2NetworkUuid': f'uuid-{vlan}',
                    'disableIptables': False,
                    'mtu': 1500,
                    'isolated': False,
                }
                for vlan in range(batch_idx * 100 + 1, (batch_idx + 1) * 100 + 1)
            ]
            rsp = _load_rsp(plugin.create_vlan_bridges(_make_req({'bridgeCmds': cmds})))
            assert rsp['success'] is True

        assert linux.create_vlan_bridge.call_count == 500
        assert configure_bridge_spy.call_count == 5
        assert linux.get_devices_with_ip.call_count == 5

        # 500 VXLAN bridges split into 5 batches of 100
        vxlan_map = {f'vxlan{vni}': '10.0.0.1' for vni in range(1, 501)}
        linux.get_vxlan_interfaces_vtep_map = MagicMock(return_value=vxlan_map)
        linux.create_vxlan_interface = MagicMock()
        linux.create_vxlan_bridge = MagicMock()

        for batch_idx in range(5):
            cmds = [
                {
                    'bridgeName': f'br_vx_{vni}',
                    'vni': vni,
                    'vtepIp': '10.0.0.1',
                    'peers': ['10.0.0.2'],
                    'mtu': 1450,
                    'l2NetworkUuid': f'vx-uuid-{vni}',
                }
                for vni in range(batch_idx * 100 + 1, (batch_idx + 1) * 100 + 1)
            ]
            rsp = _load_rsp(plugin.create_vxlan_bridges(_make_req({'bridgeCmds': cmds})))
            assert rsp['success'] is True

        assert linux.create_vxlan_interface.call_count == 500
        assert linux.get_vxlan_interfaces_vtep_map.call_count == 5

    def test_read_compare_repair_skips_unchanged_and_heals_drift_on_real_linux(self):
        from tests.unit.zstacklib.real_linux import load_real_linux

        real_linux = load_real_linux()
        shell_calls: list[str] = []
        shell_cmds: list[str] = []
        written_files: list[tuple[str, str]] = []
        link_up_calls: list[str] = []

        class _FakeShellCmd:
            def __init__(self, cmd_str: str):
                self.cmd_str = cmd_str
                self.return_code = 0
                self.stdout = ""
                if "ip link | grep" in cmd_str and "vx-200-uuid" in cmd_str:
                    self.stdout = "vxlan200\n"

            def __call__(self, is_exception: bool = True) -> str:
                shell_cmds.append(self.cmd_str)
                return self.stdout

        sysfs_state: dict[str, str] = {
            "/sys/class/net/eth0": "dir",
            "/sys/class/net/eth0.100": "dir",
            "/sys/class/net/eth0.100/flags": "0x1003",
            "/sys/class/net/eth0.100/address": "52:54:00:11:22:33",
            "/sys/class/net/eth0.100/ifalias": "uuid: vlan-100-uuid",
            "/sys/class/net/eth0.100/brport": "dir",
            "/sys/class/net/eth0.100/master/uevent": "INTERFACE=br_eth0_100\n",
            "/sys/class/net/br_eth0_100": "dir",
            "/sys/class/net/br_eth0_100/bridge": "dir",
            "/sys/class/net/br_eth0_100/brif": "dir",
            "/sys/class/net/br_eth0_100/brif/eth0.100": "dir",
            "/sys/class/net/br_eth0_100/flags": "0x1003",
            "/sys/class/net/br_eth0_100/address": "52:54:00:11:22:33",
            "/sys/class/net/br_eth0_100/addr_assign_type": "3",
            "/sys/class/net/br_eth0_100/ifalias": "phy_nic: eth0",
            "/sys/class/net/br_eth0_100/bridge/stp_state": "0",
            "/sys/class/net/br_eth0_100/bridge/forward_delay": "0",
            "/sys/class/net/vxlan100": "dir",
            "/sys/class/net/vxlan100/flags": "0x1003",
            "/sys/class/net/vxlan100/address": "aa:bb:cc:dd:ee:ff",
            "/sys/class/net/vxlan100/ifalias": "uuid: vx-100-uuid",
            "/sys/class/net/br_vx_100": "dir",
            "/sys/class/net/br_vx_100/bridge": "dir",
            "/sys/class/net/br_vx_100/brif": "dir",
            "/sys/class/net/br_vx_100/brif/vxlan100": "dir",
            "/sys/class/net/br_vx_100/flags": "0x1003",
            "/sys/class/net/br_vx_100/address": "aa:bb:cc:dd:ee:ff",
            "/sys/class/net/br_vx_100/addr_assign_type": "3",
            "/sys/class/net/br_vx_100/bridge/stp_state": "0",
            "/sys/class/net/br_vx_100/bridge/forward_delay": "0",
        }

        def _write_file(p: str, content: object, *_a: object, **_kw: object) -> str:
            val = str(content).strip()
            sysfs_state[p] = val
            written_files.append((p, val))
            return p

        with patch.object(real_linux.shell, "ShellCmd", _FakeShellCmd), \
             patch.object(real_linux.shell, "call", MagicMock(side_effect=lambda cmd, *a, **kw: shell_calls.append(cmd) or "")), \
             patch.object(real_linux.iproute, "set_link_up", MagicMock(side_effect=lambda dev: link_up_calls.append(dev))), \
             patch.object(real_linux, "read_file_strip", MagicMock(side_effect=lambda p: sysfs_state.get(p))), \
             patch.object(real_linux, "read_file_lines", MagicMock(side_effect=lambda p: sysfs_state[p].splitlines() if p in sysfs_state else [])), \
             patch.object(real_linux, "write_file", MagicMock(side_effect=_write_file)), \
             patch.object(real_linux.os.path, "exists", side_effect=lambda p: p in sysfs_state), \
             patch.object(real_linux.os.path, "isdir", side_effect=lambda p: p == "/sys/class/net" or sysfs_state.get(p) == "dir"), \
             patch.object(real_linux.os, "listdir", side_effect=lambda p: ["eth0", "eth0.100", "br_eth0_100", "vxlan100", "br_vx_100"] if p == "/sys/class/net" else []):
            # 1. All VLAN and VXLAN states match desired state -> 0 shell calls, 0 link_up calls, 0 sysfs writes
            real_linux.create_vlan_bridge("br_eth0_100", "eth0", 100, move_route=False)
            real_linux.set_bridge_alias_using_phy_nic_name("br_eth0_100", "eth0")
            real_linux.set_device_uuid_alias("eth0.100", "vlan-100-uuid")
            real_linux.create_vxlan_interface(100, "10.0.0.1", 8472, existing_vxlan_vteps={"vxlan100": "10.0.0.1"})
            real_linux.create_vxlan_bridge("vxlan100", "br_vx_100", None)
            real_linux.set_device_uuid_alias("vxlan100", "vx-100-uuid")
            assert real_linux.get_interfs_from_uuids(["vx-100-uuid"]) == ["vxlan100"]

            assert shell_calls == []
            assert shell_cmds == []
            assert written_files == []
            assert link_up_calls == []

            # Partial sysfs match falls through to fallback and merges both interfaces
            assert real_linux.get_interfs_from_uuids(["vx-100-uuid", "vx-200-uuid"]) == ["vxlan100", "vxlan200"]
            shell_cmds.clear()

            # 2. Drift injection: VLAN & VXLAN devices DOWN, MAC drifted, STP=1, forward_delay=200, alias drifted, master detached
            sysfs_state["/sys/class/net/eth0.100/flags"] = "0x1002"
            sysfs_state["/sys/class/net/br_eth0_100/flags"] = "0x1002"
            sysfs_state["/sys/class/net/br_eth0_100/address"] = "00:11:22:33:44:55"
            sysfs_state["/sys/class/net/br_eth0_100/bridge/stp_state"] = "1"
            sysfs_state["/sys/class/net/br_eth0_100/bridge/forward_delay"] = "200"
            sysfs_state["/sys/class/net/br_eth0_100/ifalias"] = "phy_nic: wrong"
            sysfs_state["/sys/class/net/vxlan100/flags"] = "0x1002"
            sysfs_state["/sys/class/net/br_vx_100/flags"] = "0x1002"
            sysfs_state["/sys/class/net/br_vx_100/address"] = "00:11:22:33:44:55"
            sysfs_state["/sys/class/net/br_vx_100/bridge/stp_state"] = "1"
            sysfs_state["/sys/class/net/br_vx_100/bridge/forward_delay"] = "200"
            sysfs_state["/sys/class/net/vxlan100/ifalias"] = "uuid: wrong"
            del sysfs_state["/sys/class/net/br_vx_100/brif/vxlan100"]

            with patch.object(real_linux, "ip_link_set_net_device_master", MagicMock()) as mock_set_master:
                real_linux.create_vlan_bridge("br_eth0_100", "eth0", 100, move_route=False)
                real_linux.set_bridge_alias_using_phy_nic_name("br_eth0_100", "eth0")
                real_linux.create_vxlan_interface(100, "10.0.0.1", 8472, existing_vxlan_vteps={"vxlan100": "10.0.0.1"})
                real_linux.create_vxlan_bridge("vxlan100", "br_vx_100", None)
                real_linux.set_device_uuid_alias("vxlan100", "vx-100-uuid")
                mock_set_master.assert_called_once_with("vxlan100", "br_vx_100")

        assert link_up_calls == ["eth0.100"]
        assert "ip link set br_eth0_100 up" in shell_calls
        assert "ip link set br_eth0_100 address 52:54:00:11:22:33" in shell_calls
        assert "ip link set vxlan100 up" in shell_cmds
        assert "ip link set br_vx_100 up" in shell_calls
        assert "ip link set br_vx_100 address aa:bb:cc:dd:ee:ff" in shell_calls
        assert ("/sys/class/net/br_eth0_100/bridge/stp_state", "0") in written_files
        assert ("/sys/class/net/br_eth0_100/bridge/forward_delay", "0") in written_files
        assert ("/sys/class/net/br_vx_100/bridge/stp_state", "0") in written_files
        assert ("/sys/class/net/br_vx_100/bridge/forward_delay", "0") in written_files
        assert ("/sys/class/net/br_eth0_100/ifalias", "phy_nic: eth0") in written_files
        assert ("/sys/class/net/vxlan100/ifalias", "uuid: vx-100-uuid") in written_files

    def test_bridge_mac_pinning_checks_addr_assign_type_on_real_linux(self):
        from tests.unit.zstacklib.real_linux import load_real_linux

        real_linux = load_real_linux()
        shell_calls: list[str] = []

        sysfs_state: dict[str, str] = {
            "/sys/class/net/zsn0": "dir",
            "/sys/class/net/zsn0/address": "fa:44:15:81:ad:00",
            "/sys/class/net/zsn0/brport": "dir",
            "/sys/class/net/zsn0/master/uevent": "INTERFACE=br_zsn0\n",
            "/sys/class/net/br_zsn0": "dir",
            "/sys/class/net/br_zsn0/bridge": "dir",
            "/sys/class/net/br_zsn0/flags": "0x1003",
            "/sys/class/net/br_zsn0/address": "fa:44:15:81:ad:00",
            "/sys/class/net/br_zsn0/addr_assign_type": "1",
            "/sys/class/net/br_zsn0/bridge/stp_state": "0",
            "/sys/class/net/br_zsn0/bridge/forward_delay": "0",
            "/sys/class/net/vxlan100": "dir",
            "/sys/class/net/vxlan100/address": "aa:bb:cc:dd:ee:ff",
            "/sys/class/net/br_vx_100": "dir",
            "/sys/class/net/br_vx_100/bridge": "dir",
            "/sys/class/net/br_vx_100/brif": "dir",
            "/sys/class/net/br_vx_100/brif/vxlan100": "dir",
            "/sys/class/net/br_vx_100/flags": "0x1003",
            "/sys/class/net/br_vx_100/address": "aa:bb:cc:dd:ee:ff",
            "/sys/class/net/br_vx_100/addr_assign_type": "1",
            "/sys/class/net/br_vx_100/bridge/stp_state": "0",
            "/sys/class/net/br_vx_100/bridge/forward_delay": "0",
        }

        with patch.object(real_linux.shell, "call", MagicMock(side_effect=lambda cmd, *a, **kw: shell_calls.append(cmd) or "")), \
             patch.object(real_linux, "read_file_strip", MagicMock(side_effect=lambda p: sysfs_state.get(p))), \
             patch.object(real_linux, "read_file_lines", MagicMock(side_effect=lambda p: sysfs_state[p].splitlines() if p in sysfs_state else [])), \
             patch.object(real_linux.os.path, "exists", side_effect=lambda p: p in sysfs_state):
            # 1. Unpinned bridge (addr_assign_type=1) with matching MAC must still pin MAC
            real_linux.create_bridge("br_zsn0", "zsn0", move_route=False)
            real_linux.create_vxlan_bridge("vxlan100", "br_vx_100", None)
            assert shell_calls == [
                "ip link set br_zsn0 address fa:44:15:81:ad:00",
                "ip link set br_vx_100 address aa:bb:cc:dd:ee:ff",
            ]

            # 2. Missing addr_assign_type sysfs file falls back to setting MAC
            shell_calls.clear()
            del sysfs_state["/sys/class/net/br_zsn0/addr_assign_type"]
            del sysfs_state["/sys/class/net/br_vx_100/addr_assign_type"]
            real_linux.create_bridge("br_zsn0", "zsn0", move_route=False)
            real_linux.create_vxlan_bridge("vxlan100", "br_vx_100", None)
            assert shell_calls == [
                "ip link set br_zsn0 address fa:44:15:81:ad:00",
                "ip link set br_vx_100 address aa:bb:cc:dd:ee:ff",
            ]

            # 3. Explicitly pinned bridge (addr_assign_type=3) with matching MAC (case-insensitive) skips ip link set
            shell_calls.clear()
            sysfs_state["/sys/class/net/br_zsn0/addr_assign_type"] = "3"
            sysfs_state["/sys/class/net/br_zsn0/address"] = "FA:44:15:81:AD:00"
            sysfs_state["/sys/class/net/br_vx_100/addr_assign_type"] = "3"
            sysfs_state["/sys/class/net/br_vx_100/address"] = "AA:BB:CC:DD:EE:FF"
            real_linux.create_bridge("br_zsn0", "zsn0", move_route=False)
            real_linux.create_vxlan_bridge("vxlan100", "br_vx_100", None)
            assert shell_calls == []

            # 4. Explicitly pinned bridge whose MAC differs from interface MAC is repaired
            sysfs_state["/sys/class/net/br_zsn0/address"] = "12:e7:b3:95:31:34"
            sysfs_state["/sys/class/net/br_vx_100/address"] = "12:e7:b3:95:31:35"
            real_linux.create_bridge("br_zsn0", "zsn0", move_route=False)
            real_linux.create_vxlan_bridge("vxlan100", "br_vx_100", None)
            assert shell_calls == [
                "ip link set br_zsn0 address fa:44:15:81:ad:00",
                "ip link set br_vx_100 address aa:bb:cc:dd:ee:ff",
            ]

    def test_network_plugin_sysfs_mtu_learning_multicast_skip_and_repair(self):
        plugin = _make_plugin()
        linux = cast(_LinuxModule, cast(object, importlib.import_module("zstacklib.utils.linux")))
        iproute_mod = importlib.import_module("zstacklib.utils.iproute")
        os_mod = importlib.import_module("os")

        sysfs_values = {
            "/sys/class/net/eth0.100/mtu": "1500",
            "/sys/class/net/eth0.100/brport/learning": "1",
            "/sys/class/net/br_eth0_100/bridge/multicast_snooping": "1",
            "/sys/class/net/br_eth0_100/bridge/multicast_querier": "1",
        }
        os_mod.path.exists = MagicMock(side_effect=lambda p: p in sysfs_values)
        linux.read_file_strip = MagicMock(side_effect=lambda p: sysfs_values.get(p))
        linux.write_file = MagicMock(return_value=True)
        iproute_mod.query_link = MagicMock()
        iproute_mod.set_link_attribute = MagicMock()

        assert plugin._get_interface_mtu("eth0.100") == 1500
        plugin._configure_bridge_mtu("br_eth0_100", "eth0.100", 1500)
        plugin._configure_bridge_learning("br_eth0_100", "eth0.100", "on")
        plugin._configure_bridge_multicast(SimpleNamespace(
            bridgeName="br_eth0_100",
            enableMulticastSnooping=True,
            enableMulticastQuerier=True,
        ))

        # When sysfs already matches, query_link, set_link_attribute, and write_file are skipped
        iproute_mod.query_link.assert_not_called()
        iproute_mod.set_link_attribute.assert_not_called()
        linux.write_file.assert_not_called()

        # Drift MTU, learning, and multicast -> repaired via set_link_attribute and write_file
        sysfs_values["/sys/class/net/eth0.100/mtu"] = "1400"
        sysfs_values["/sys/class/net/eth0.100/brport/learning"] = "0"
        sysfs_values["/sys/class/net/br_eth0_100/bridge/multicast_querier"] = "0"
        plugin._configure_bridge_mtu("br_eth0_100", "eth0.100", 1500)
        plugin._configure_bridge_learning("br_eth0_100", "eth0.100", "on")
        plugin._configure_bridge_multicast(SimpleNamespace(
            bridgeName="br_eth0_100",
            enableMulticastSnooping=True,
            enableMulticastQuerier=True,
        ))
        iproute_mod.set_link_attribute.assert_called_once_with("eth0.100", mtu=1500)
        assert linux.write_file.call_args_list == [
            call("/sys/class/net/eth0.100/brport/learning", "1"),
            call("/sys/class/net/br_eth0_100/bridge/multicast_querier", "1"),
        ]
