import unittest

from kvmagent.plugins import vm_plugin
from zstacklib.utils import jsonobject


class TestVmNicMtu(unittest.TestCase):
    def test_only_emit_configured_mtu(self):
        nic = jsonobject.loads('{"mac":"52:54:00:12:34:56","nicInternalName":"vnic1.0","bridgeName":"br0"}')
        self.assertIsNone(vm_plugin.Vm._build_interface_xml(nic).find('mtu'))

        nic.mtu = None
        self.assertIsNone(vm_plugin.Vm._build_interface_xml(nic).find('mtu'))

        nic.mtu = 9000
        self.assertEqual('9000', vm_plugin.Vm._build_interface_xml(nic).find('mtu').get('size'))
