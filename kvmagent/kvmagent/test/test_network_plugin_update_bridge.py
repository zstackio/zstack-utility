import json
import sys
import types
import unittest

try:
    from unittest import mock
except ImportError:
    import mock


class _StubModule(types.ModuleType):
    def __init__(self, name):
        super(_StubModule, self).__init__(name)
        self.__path__ = []

    def __getattr__(self, item):
        if item.startswith('__') and item.endswith('__'):
            raise AttributeError(item)
        val = mock.MagicMock()
        setattr(self, item, val)
        return val


def _ensure_stub_modules():
    try:
        __import__('simplejson')
    except ImportError:
        stub = _StubModule('simplejson')
        stub.loads = json.loads
        stub.dumps = json.dumps
        stub.JSONDecodeError = getattr(json, 'JSONDecodeError', ValueError)
        sys.modules['simplejson'] = stub
    for optional_mod in (
        'imp', 'jinja2', 'configobj', 'xxhash', 'libvirt', 'pyudev', 'netaddr', 'netifaces',
        'cherrypy', 'routes', 'pyroute2', 'pyroute2.ndb', 'pyroute2.netns',
        'pyroute2.iproute', 'pyroute2.netlink', 'pyroute2.netlink.exceptions',
        'pyroute2.netlink.rtnl', 'pyroute2.netlink.rtnl.ifinfmsg',
        'psutil', 'yaml', 'requests', 'urllib3', 'six',
        'dateutil', 'dateutil.parser', 'IPy', 'distro', 'xmltodict', 'xmlbuilder',
    ):
        if optional_mod in sys.modules:
            continue
        try:
            __import__(optional_mod)
        except ImportError:
            sys.modules[optional_mod] = _StubModule(optional_mod)


_ensure_stub_modules()

from zstacklib.utils import jsonobject  # noqa: E402
from zstacklib.utils import linux  # noqa: E402
from kvmagent.plugins import network_plugin  # noqa: E402


class _FakeCmd(object):
    def __init__(self, **kwargs):
        self.physicalInterfaceName = kwargs.get('physicalInterfaceName', '')
        self.bridgeName = kwargs.get('bridgeName', 'br_vx_29852')
        self.oldVlan = kwargs.get('oldVlan', '29852')
        self.newVlan = kwargs.get('newVlan', '20367')
        self.l2NetworkUuid = kwargs.get('l2NetworkUuid', 'cbe9ebf664384c2e8bbb0077c8a725fd')
        self.peers = kwargs.get('peers', ['10.80.0.187', '10.80.0.153', '10.80.0.228'])


class TestNetworkPluginUpdateBridge(unittest.TestCase):
    def setUp(self):
        self.plugin = network_plugin.NetworkPlugin()

    def test_update_bridge_vxlan_rejects_static_config_without_mutating_host(self):
        cmd = _FakeCmd()
        rsp = network_plugin.CreateBridgeResponse()

        with mock.patch.object(linux, 'check_bridge_with_interface', return_value=None), \
             mock.patch.object(linux, 'check_interface_configuration_exist', return_value=['vxlan29852']), \
             mock.patch.object(linux, 'get_device_ip', return_value=None), \
             mock.patch.object(linux, 'delete_vxlan_fdbs') as mock_del_fdb, \
             mock.patch.object(linux, 'change_vxlan_interface') as mock_change, \
             mock.patch.object(linux, 'ip_link_set_net_device_nomaster') as mock_nomaster, \
             mock.patch.object(linux, 'ip_link_set_net_device_master') as mock_master, \
             mock.patch.object(linux, 'populate_vxlan_fdbs') as mock_pop_fdb, \
             mock.patch.object(linux, 'delete_vxlan_interface') as mock_del_vxlan:
            raw = self.plugin.update_bridge_vxlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertFalse(result.success)
        self.assertIn('Detected static config files for interfaces: [vxlan29852]', result.error)
        self.assertEqual(mock_del_fdb.call_count, 0)
        self.assertEqual(mock_change.call_count, 0)
        self.assertEqual(mock_nomaster.call_count, 0)
        self.assertEqual(mock_master.call_count, 0)
        self.assertEqual(mock_pop_fdb.call_count, 0)
        self.assertEqual(mock_del_vxlan.call_count, 0)

    def test_update_bridge_vxlan_rejects_bridge_ip_without_mutating_host(self):
        cmd = _FakeCmd()
        rsp = network_plugin.CreateBridgeResponse()

        with mock.patch.object(linux, 'check_bridge_with_interface', return_value=None), \
             mock.patch.object(linux, 'check_interface_configuration_exist', return_value=[]), \
             mock.patch.object(linux, 'get_device_ip', return_value='192.168.1.10'), \
             mock.patch.object(linux, 'delete_vxlan_fdbs') as mock_del_fdb, \
             mock.patch.object(linux, 'change_vxlan_interface') as mock_change:
            raw = self.plugin.update_bridge_vxlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertFalse(result.success)
        self.assertIn('currently assigned an IP address', result.error)
        self.assertEqual(mock_del_fdb.call_count, 0)
        self.assertEqual(mock_change.call_count, 0)

    def test_update_bridge_vxlan_rejects_missing_old_vxlan_details_without_deleting_fdb(self):
        cmd = _FakeCmd()
        rsp = network_plugin.CreateBridgeResponse()

        with mock.patch.object(linux, 'validate_bridge_interface_configuration', return_value=None), \
             mock.patch.object(linux, 'get_vxlan_details', return_value=(None, None)), \
             mock.patch.object(linux, 'delete_vxlan_fdbs') as mock_del_fdb, \
             mock.patch.object(linux, 'change_vxlan_interface') as mock_change:
            raw = self.plugin.update_bridge_vxlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertFalse(result.success)
        self.assertIn('Failed to get details for VXLAN interface: vxlan29852', result.error)
        self.assertEqual(mock_del_fdb.call_count, 0)
        self.assertEqual(mock_change.call_count, 0)

    def test_update_bridge_vxlan_rolls_back_when_bridge_master_switch_fails(self):
        cmd = _FakeCmd()
        rsp = network_plugin.CreateBridgeResponse()
        master_calls = []

        def fake_set_master(dev, br):
            master_calls.append((dev, br))
            if dev == 'vxlan20367':
                raise Exception('simulated master failure')

        with mock.patch.object(linux, 'validate_bridge_interface_configuration', return_value=None), \
             mock.patch.object(linux, 'get_vxlan_details', return_value=('10.80.0.250', '8472')), \
             mock.patch.object(linux, 'is_network_device_existing', return_value=False), \
             mock.patch.object(linux, 'is_network_device_up', return_value=True), \
             mock.patch.object(linux, 'delete_vxlan_fdbs', return_value=True), \
             mock.patch.object(linux, 'change_vxlan_interface', return_value=None), \
             mock.patch.object(linux, 'ip_link_set_net_device_nomaster', return_value=None), \
             mock.patch.object(linux, 'ip_link_set_net_device_master', side_effect=fake_set_master), \
             mock.patch.object(network_plugin.shell, 'call') as mock_shell_call, \
             mock.patch.object(linux, 'delete_vxlan_interface') as mock_del_vxlan, \
             mock.patch.object(linux, 'populate_vxlan_fdbs', return_value=True) as mock_pop_fdb:
            raw = self.plugin.update_bridge_vxlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertFalse(result.success)
        self.assertIn('simulated master failure', result.error)
        self.assertEqual(master_calls, [('vxlan20367', 'br_vx_29852'), ('vxlan29852', 'br_vx_29852')])
        mock_shell_call.assert_any_call('ip link set vxlan29852 up')
        mock_del_vxlan.assert_called_once_with('vxlan20367')
        mock_pop_fdb.assert_called_once_with(['vxlan29852'], cmd.peers)

    def test_update_bridge_vxlan_rolls_back_when_populate_new_fdb_fails(self):
        cmd = _FakeCmd()
        rsp = network_plugin.CreateBridgeResponse()

        with mock.patch.object(linux, 'validate_bridge_interface_configuration', return_value=None), \
             mock.patch.object(linux, 'get_vxlan_details', return_value=('10.80.0.250', '8472')), \
             mock.patch.object(linux, 'is_network_device_existing', return_value=False), \
             mock.patch.object(linux, 'is_network_device_up', return_value=True), \
             mock.patch.object(linux, 'delete_vxlan_fdbs', return_value=True) as mock_del_fdb, \
             mock.patch.object(linux, 'change_vxlan_interface', return_value=None), \
             mock.patch.object(linux, 'ip_link_set_net_device_nomaster', return_value=None) as mock_nomaster, \
             mock.patch.object(linux, 'ip_link_set_net_device_master', return_value=None) as mock_master, \
             mock.patch.object(linux, 'set_device_uuid_alias', return_value=None) as mock_alias, \
             mock.patch.object(linux, 'populate_vxlan_fdbs', side_effect=[False, True]) as mock_pop_fdb, \
             mock.patch.object(network_plugin.shell, 'call') as mock_shell_call, \
             mock.patch.object(linux, 'delete_vxlan_interface') as mock_del_vxlan:
            raw = self.plugin.update_bridge_vxlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertFalse(result.success)
        self.assertIn('failed to populate vxlan fdbs for interface[vxlan20367]', result.error)
        mock_del_fdb.assert_any_call(['vxlan20367'], cmd.peers)
        mock_nomaster.assert_any_call('vxlan20367')
        mock_master.assert_any_call('vxlan29852', 'br_vx_29852')
        mock_alias.assert_any_call('vxlan29852', cmd.l2NetworkUuid)
        mock_shell_call.assert_any_call('ip link set vxlan29852 up')
        mock_del_vxlan.assert_called_once_with('vxlan20367')
        mock_pop_fdb.assert_any_call(['vxlan29852'], cmd.peers)

    def test_update_bridge_vxlan_success_deletes_detached_old_vxlan(self):
        cmd = _FakeCmd()
        rsp = network_plugin.CreateBridgeResponse()

        with mock.patch.object(linux, 'validate_bridge_interface_configuration', return_value=None), \
             mock.patch.object(linux, 'get_vxlan_details', return_value=('10.80.0.250', '8472')), \
             mock.patch.object(linux, 'is_network_device_existing', return_value=False), \
             mock.patch.object(linux, 'is_network_device_up', return_value=True), \
             mock.patch.object(linux, 'delete_vxlan_fdbs', return_value=True), \
             mock.patch.object(linux, 'change_vxlan_interface', return_value=None), \
             mock.patch.object(linux, 'update_bridge_interface_configuration', return_value=None), \
             mock.patch.object(linux, 'populate_vxlan_fdbs', return_value=True), \
             mock.patch.object(linux, 'delete_vxlan_interface') as mock_del_vxlan:
            raw = self.plugin.update_bridge_vxlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertTrue(result.success)
        mock_del_vxlan.assert_called_once_with('vxlan29852')

    def test_update_bridge_vlan_validates_before_create_and_cleans_up_on_failure(self):
        cmd = _FakeCmd(physicalInterfaceName='eth0', bridgeName='br_eth0_100', oldVlan='100', newVlan='200')
        rsp = network_plugin.CreateBridgeResponse()

        with mock.patch.object(self.plugin, '_ifup_device_if_down', return_value=None), \
             mock.patch.object(linux, 'check_bridge_with_interface', return_value=None), \
             mock.patch.object(linux, 'check_interface_configuration_exist', return_value=['eth0.100']), \
             mock.patch.object(linux, 'get_device_ip', return_value=None), \
             mock.patch.object(linux, 'create_vlan_eth') as mock_create_vlan, \
             mock.patch.object(linux, 'delete_vlan_eth') as mock_del_vlan:
            raw = self.plugin.update_bridge_vlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertFalse(result.success)
        self.assertIn('Detected static config files for interfaces: [eth0.100]', result.error)
        self.assertEqual(mock_create_vlan.call_count, 0)
        self.assertEqual(mock_del_vlan.call_count, 0)

        rsp2 = network_plugin.CreateBridgeResponse()
        with mock.patch.object(self.plugin, '_ifup_device_if_down', return_value=None), \
             mock.patch.object(linux, 'validate_bridge_interface_configuration', return_value=None), \
             mock.patch.object(linux, 'is_network_device_existing', return_value=False), \
             mock.patch.object(linux, 'create_vlan_eth', return_value='eth0.200'), \
             mock.patch.object(linux, 'update_bridge_interface_configuration', side_effect=Exception('bind failed')), \
             mock.patch.object(linux, 'delete_vlan_eth') as mock_del_vlan:
            raw2 = self.plugin.update_bridge_vlan(cmd, rsp2)

        result2 = jsonobject.loads(raw2)
        self.assertFalse(result2.success)
        self.assertIn('bind failed', result2.error)
        mock_del_vlan.assert_called_once_with('eth0.200')

    def test_update_bridge_vxlan_rollback_preserves_preexisting_new_interface(self):
        cmd = _FakeCmd()
        rsp = network_plugin.CreateBridgeResponse()

        with mock.patch.object(linux, 'validate_bridge_interface_configuration', return_value=None), \
             mock.patch.object(linux, 'get_vxlan_details', return_value=('10.80.0.250', '8472')), \
             mock.patch.object(linux, 'is_network_device_existing', return_value=True), \
             mock.patch.object(linux, 'is_network_device_up', return_value=True), \
             mock.patch.object(linux, 'delete_vxlan_fdbs', return_value=True), \
             mock.patch.object(linux, 'change_vxlan_interface', side_effect=Exception('up failed')), \
             mock.patch.object(network_plugin.shell, 'call') as mock_shell_call, \
             mock.patch.object(linux, 'delete_vxlan_interface') as mock_del_vxlan, \
             mock.patch.object(linux, 'populate_vxlan_fdbs', return_value=True) as mock_pop_fdb:
            raw = self.plugin.update_bridge_vxlan(cmd, rsp)

        result = jsonobject.loads(raw)
        self.assertFalse(result.success)
        mock_shell_call.assert_any_call('ip link set vxlan29852 up')
        self.assertEqual(mock_del_vxlan.call_count, 0)
        mock_pop_fdb.assert_called_once_with(['vxlan29852'], cmd.peers)

    def test_delete_vxlan_interface_guards_bridge_slave_and_missing(self):
        with mock.patch.object(linux, 'is_network_device_existing', return_value=False), \
             mock.patch.object(linux.shell, 'ShellCmd') as mock_shell_cmd:
            linux.delete_vxlan_interface('vxlan20367')
        self.assertEqual(mock_shell_cmd.call_count, 0)

        with mock.patch.object(linux, 'is_network_device_existing', return_value=True), \
             mock.patch.object(linux, 'is_bridge_slave', return_value=True), \
             mock.patch.object(linux.shell, 'ShellCmd') as mock_shell_cmd:
            linux.delete_vxlan_interface('vxlan20367')
        self.assertEqual(mock_shell_cmd.call_count, 0)

        with mock.patch.object(linux, 'is_network_device_existing', return_value=True), \
             mock.patch.object(linux, 'is_bridge_slave', return_value=False), \
             mock.patch.object(linux.shell, 'ShellCmd') as mock_shell_cmd:
            linux.delete_vxlan_interface('vxlan20367')
        mock_shell_cmd.assert_called_once_with('ip link del vxlan20367')


if __name__ == '__main__':
    unittest.main()
