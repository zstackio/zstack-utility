# -*- coding: utf-8 -*-
"""Exercise the real XML builder; this does not certify guest/host support."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

with patch("platform.freedesktop_os_release", return_value={"ID": "centos", "VERSION_ID": "7"}):
    from kvmagent.plugins import vm_plugin


def nic(backend, driver):
    return SimpleNamespace(
        type=backend, driverType=driver, useVirtio=False,
        pciDeviceAddress=None, srcPath=None, mac='fa:16:3e:00:00:01',
        nicInternalName='vnic1.0', mtu=1500, state='enable',
        physicalInterface='eth0', vlanId=None, bridgeName='br_eth0',
        pci=None, cleanTraffic=False, bootOrder=None,
        vHostAddOn=SimpleNamespace(queueNum=1, rxBufferSize=None, txBufferSize=None))


@pytest.mark.parametrize('backend,interface_type', [('VNIC', 'bridge'), ('TFVNIC', 'ethernet'), ('MACVLAN', 'direct')])
@pytest.mark.parametrize('driver', ['virtio', 'e1000', 'rtl8139', 'pcnet'])
@pytest.mark.parametrize('with_devices', [False, True])
def test_emulated_backend_preserves_explicit_model(backend, interface_type, driver, with_devices):
    devices = vm_plugin.etree.Element('devices') if with_devices else None
    if devices is not None:
        vm_plugin.etree.SubElement(devices, 'disk')  # a non-empty parent, as at VM startup
    xml = vm_plugin.Vm._build_interface_xml(nic(backend, driver), devices, action='Update')
    assert xml.get('type') == interface_type
    assert xml.find('model').get('type') == driver


@pytest.mark.parametrize('backend', ['dpdkvhostuserclient', 'vDPA', 'VNIC'])
def test_vhost_backend_preserves_virtio(backend):
    xml = vm_plugin.Vm._build_interface_xml(nic(backend, 'virtio'), vhostSrcPath='/tmp/test.sock', action='Update')
    assert xml.get('type') == 'vhostuser'
    assert xml.find('model').get('type') == 'virtio'


def test_dpdk_single_queue_restore_does_not_change_boot_ring_defaults():
    device = nic('dpdkvhostuserclient', 'virtio')
    device.uuid = 'dpdk-nic'
    current = vm_plugin.etree.fromstring('<domain><devices/></domain>')
    iface = vm_plugin.Vm._build_interface_xml(device, vhostSrcPath='/new', action='Update')
    current.find('devices').append(iface)
    defaults = {'rx_queue_size': '1024', 'tx_queue_size': '1024'}
    assert iface.find('driver').attrib == defaults
    saved = vm_plugin.etree.fromstring(vm_plugin.etree.tostring(current))
    old = saved.find('devices/interface')
    old.remove(old.find('driver'))
    vm = vm_plugin.Vm.__new__(vm_plugin.Vm)
    assert vm._patch_vhost_user_queues(current, saved, [device], [device])
    assert iface.find('driver') is None
    assert not vm._patch_vhost_user_queues(current, saved, [device], [device])
    rebuilt = vm_plugin.Vm._build_interface_xml(device, vhostSrcPath='/new', action='Update')
    assert rebuilt.find('driver').attrib == defaults


def test_dpdk_restore_uses_saved_single_queue_ring_sizes_and_current_socket():
    device = nic('dpdkvhostuserclient', 'virtio')
    device.uuid = 'dpdk-nic'
    saved = vm_plugin.etree.fromstring('<domain><devices/></domain>')
    current = vm_plugin.etree.fromstring('<domain><devices/></domain>')
    device.vHostAddOn.rxBufferSize = 512
    saved.find('devices').append(vm_plugin.Vm._build_interface_xml(device, vhostSrcPath='/old', action='Update'))
    device.vHostAddOn.rxBufferSize = 1024
    device.vHostAddOn.queueNum = 8
    current.find('devices').append(vm_plugin.Vm._build_interface_xml(device, vhostSrcPath='/new', action='Update'))
    iface = current.find('devices/interface')
    assert iface.find('driver').get('queues') == '8'
    vm = vm_plugin.Vm.__new__(vm_plugin.Vm)
    assert vm._patch_vhost_user_queues(current, saved, [device], [device])
    assert iface.find('driver').attrib == {'rx_queue_size': '512', 'tx_queue_size': '1024'}
    assert iface.find('source').get('path') == '/new'
    assert device.vHostAddOn.queueNum == 8


def test_hostdev_has_no_emulated_model():
    device = nic('VF', None)
    device.pciDeviceAddress = '0000:01:00.0'
    xml = vm_plugin.Vm._build_interface_xml(device, action='Update')
    assert xml.get('type') == 'hostdev'
    assert xml.find('model') is None
    assert xml.find('driver').get('name') == 'vfio'


@pytest.mark.parametrize('appliance', [False, True])
@pytest.mark.parametrize('bond', [False, True])
def test_zstac_90099_attach_vf_mac_and_slave_alias(appliance, bond):
    import importlib.util
    from pathlib import Path
    from unittest.mock import MagicMock
    from zstacklib.utils import jsonobject

    xmlobject_path = Path(__file__).resolve().parents[3] / 'zstacklib' / 'zstacklib' / 'utils' / 'xmlobject.py'
    spec = importlib.util.spec_from_file_location('_real_xmlobject', str(xmlobject_path))
    real_xmlobject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real_xmlobject)

    channel = "<channel><target name='applianceVm.vport'/></channel>" if appliance else ""
    domain_xml = "<domain><devices><channel><target name='org.qemu.guest_agent.0'/></channel>%s</devices></domain>" % channel
    vm = vm_plugin.Vm()
    vm.uuid = '22222222222222222222222222222222'
    vm.state = vm_plugin.Vm.VM_STATE_RUNNING
    vm.domain_xml = domain_xml
    vm.domain_xmlobject = real_xmlobject.loads(domain_xml)
    vm.refresh = lambda: None
    vm.domain = MagicMock()
    vm._has_qemu_commandline_devices = lambda: False

    cmd = jsonobject.loads(jsonobject.dumps({
        'vmUuid': vm.uuid,
        'addons': None,
        'nic': {
            'uuid': 'bond-vf-uuid',
            'mac': 'fa:16:3e:88:99:aa',
            'nicInternalName': 'vnic10.2',
            'type': 'VF',
            'pciDeviceAddress': '0000:3b:02.0',
            'extraPciDeviceAddresses': ['0000:af:02.0'] if bond else [],
            'isolated': False,
            'cleanTraffic': False,
        }
    }))

    bash_calls = []
    pf_map = {'0000:3b:02.0': 'enp59s0f0', '0000:af:02.0': 'enp175s0f0'}
    vf_idx_map = {'0000:3b:02.0': 0, '0000:af:02.0': 1}
    with patch('kvmagent.plugins.vm_plugin.linux.wait_callback_success', return_value=True), \
         patch('kvmagent.plugins.vm_plugin.linux.get_pf_name_by_vf_pci_address', side_effect=lambda p: pf_map.get(p)), \
         patch('kvmagent.plugins.vm_plugin.linux.get_vf_index_by_pci_address', side_effect=lambda p: vf_idx_map.get(p)), \
         patch('kvmagent.plugins.vm_plugin.bash.bash_roe', side_effect=lambda c: (bash_calls.append(c) or 0, '', '')):
        vm._attach_nic(cmd)

    expected = [
        'ip link set enp59s0f0 vf 0 mac fa:16:3e:88:99:aa',
        'ip link set enp175s0f0 vf 1 mac fa:16:3e:88:99:aa',
    ]
    count = 2 if bond else 1
    assert bash_calls == (expected[:count] if appliance else [])
    assert vm.domain.attachDeviceFlags.call_count == count
    primary_xml = vm_plugin.etree.fromstring(vm.domain.attachDeviceFlags.call_args_list[0][0][0])
    assert primary_xml.find('alias').get('name') == 'net2'
    if bond:
        slave_xml = vm_plugin.etree.fromstring(vm.domain.attachDeviceFlags.call_args_list[1][0][0])
        assert slave_xml.find('alias').get('name') == 'ua-net2-slave1'


@pytest.mark.parametrize('appliance', [False, True])
def test_zstac_89956_reboot_reapplies_only_appliance_vf_macs_before_start(appliance):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    xmlobject_path = Path(__file__).resolve().parents[3] / 'zstacklib' / 'zstacklib' / 'utils' / 'xmlobject.py'
    spec = importlib.util.spec_from_file_location('_real_xmlobject', str(xmlobject_path))
    real_xmlobject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real_xmlobject)

    domain_xml = """
    <domain type='kvm'>
      <name>vr-sriov</name>
      <uuid>33333333333333333333333333333333</uuid>
      <os><type>hvm</type><boot dev='hd'/></os>
      <devices>
        <channel><target name='%s'/></channel>
        <interface type='bridge'>
          <mac address='fa:16:3e:00:00:01'/>
          <source bridge='br_eth0'/>
          <target dev='vnic9.0'/>
        </interface>
        <interface type='hostdev' managed='yes'>
          <mac address='fa:16:3e:77:88:99'/>
          <source><address type='pci' domain='0x0000' bus='0x3b' slot='0x02' function='0x0'/></source>
        </interface>
        <interface type='hostdev' managed='yes'>
          <mac address='fa:16:3e:77:88:99'/>
          <source><address type='pci' domain='0x0000' bus='0xaf' slot='0x02' function='0x0'/></source>
        </interface>
      </devices>
    </domain>
    """.strip() % ('applianceVm.vport' if appliance else 'org.qemu.guest_agent.0')

    vm = vm_plugin.Vm()
    vm.uuid = '33333333333333333333333333333333'
    vm.domain_xml = domain_xml
    vm.domain_xmlobject = real_xmlobject.loads(domain_xml)

    events = []
    vm.stop = lambda timeout=None: events.append('stop')
    vm.start = lambda timeout=None: events.append('start')

    pf_map = {'0000:3b:02.0': 'enp59s0f0', '0000:af:02.0': 'enp175s0f0'}
    vf_idx_map = {'0000:3b:02.0': 0, '0000:af:02.0': 1}
    cmd = SimpleNamespace(timeout=60, bootDev=['hd'])

    with patch.object(vm_plugin, 'xmlobject', real_xmlobject), \
         patch('kvmagent.plugins.vm_plugin.linux.get_pf_name_by_vf_pci_address', side_effect=lambda p: pf_map.get(p)), \
         patch('kvmagent.plugins.vm_plugin.linux.get_vf_index_by_pci_address', side_effect=lambda p: vf_idx_map.get(p)), \
         patch('kvmagent.plugins.vm_plugin.bash.bash_roe', side_effect=lambda c: (events.append(c) or 0, '', '')):
        vm.reboot(cmd)

    assert events == ([
        'stop',
        'ip link set enp59s0f0 vf 0 mac fa:16:3e:77:88:99',
        'ip link set enp175s0f0 vf 1 mac fa:16:3e:77:88:99',
        'start',
    ] if appliance else ['stop', 'start'])


def test_same_mac_multi_nic_device_info_update_and_detach():
    import importlib.util
    from pathlib import Path
    from unittest.mock import MagicMock
    from zstacklib.utils import jsonobject

    xmlobject_path = Path(__file__).resolve().parents[3] / 'zstacklib' / 'zstacklib' / 'utils' / 'xmlobject.py'
    spec = importlib.util.spec_from_file_location('_real_xmlobject', str(xmlobject_path))
    real_xmlobject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real_xmlobject)

    domain_xml = """
    <domain type='kvm'>
      <name>vm-same-mac</name>
      <uuid>11111111111111111111111111111111</uuid>
      <os><type>hvm</type></os>
      <devices>
        <interface type='bridge'>
          <mac address='fa:11:22:33:44:55'/>
          <source bridge='br_eth0'/>
          <target dev='vnic1.0'/>
          <model type='virtio'/>
          <mtu size='1500'/>
          <alias name='net0'/>
          <address type='pci' domain='0x0000' bus='0x00' slot='0x03' function='0x0'/>
        </interface>
        <interface type='bridge'>
          <mac address='fa:11:22:33:44:55'/>
          <source bridge='br_eth1'/>
          <target dev='vnic1.1'/>
          <model type='virtio'/>
          <mtu size='9000'/>
          <alias name='net1'/>
          <address type='pci' domain='0x0000' bus='0x00' slot='0x04' function='0x0'/>
        </interface>
        <interface type='hostdev' managed='yes'>
          <mac address='fa:11:22:33:44:55'/>
          <source>
            <address type='pci' domain='0x0000' bus='0x3b' slot='0x02' function='0x1'/>
          </source>
          <alias name='net2'/>
          <address type='pci' domain='0x0000' bus='0x00' slot='0x05' function='0x0'/>
        </interface>
      </devices>
    </domain>
    """
    vm = vm_plugin.Vm()
    vm.uuid = '11111111111111111111111111111111'
    vm.state = vm_plugin.Vm.VM_STATE_RUNNING
    vm.domain_xml = domain_xml.strip()
    vm.domain_xmlobject = real_xmlobject.loads(domain_xml.strip())
    vm.refresh = lambda: None
    vm.domain = MagicMock()

    plugin = vm_plugin.VmPlugin.__new__(vm_plugin.VmPlugin)
    plugin.config = {}
    with patch('kvmagent.plugins.vm_plugin.get_vm_by_uuid', return_value=vm):
        device_info = plugin.get_vm_device_info(vm.uuid)
    assert device_info['memBalloonInfo'] is None
    nic_infos = device_info['nicInfos']
    assert len(nic_infos) == 3
    assert nic_infos[0].nicInternalName == 'vnic1.0'
    assert nic_infos[0].deviceAddress.slot == '0x03'
    assert nic_infos[1].nicInternalName == 'vnic1.1'
    assert nic_infos[1].deviceAddress.slot == '0x04'
    assert nic_infos[2].nicInternalName is None
    assert nic_infos[2].pciDeviceAddress == '0000:3b:02.1'
    assert nic_infos[2].deviceAddress.slot == '0x05'

    nic1 = jsonobject.loads(jsonobject.dumps({
        'uuid': 'nic-1-uuid',
        'mac': 'fa:11:22:33:44:55',
        'nicInternalName': 'vnic1.1',
        'bridgeName': 'br_eth1',
        'driverType': 'virtio',
        'mtu': 1500,
        'type': 'VNIC',
        'state': 'disable',
        'cleanTraffic': False,
        'isolated': False,
        'vHostAddOn': {'queueNum': 1}
    }))
    update_cmd = jsonobject.JsonObject()
    update_cmd.nics = [nic1]
    update_cmd.addons = None
    with patch('kvmagent.plugins.vm_plugin.linux.wait_callback_success', return_value=True):
        vm._update_nic(update_cmd)
    updated_xml = vm.domain.updateDeviceFlags.call_args[0][0]
    updated_root = vm_plugin.etree.fromstring(updated_xml)
    assert updated_root.find('target').get('dev') == 'vnic1.1'
    assert updated_root.find('address').get('slot') == '0x04'
    assert updated_root.find('mtu').get('size') == '9000'
    assert updated_root.find('link').get('state') == 'down'

    nic1_detach = jsonobject.loads(jsonobject.dumps({
        'uuid': 'nic-1-uuid',
        'mac': 'fa:11:22:33:44:55',
        'nicInternalName': 'vnic1.1',
        'bridgeName': 'br_eth1',
        'driverType': 'virtio',
        'mtu': 9000,
        'type': 'VNIC',
        'cleanTraffic': False,
        'isolated': False,
        'vHostAddOn': {'queueNum': 1}
    }))
    detach_cmd = jsonobject.JsonObject()
    detach_cmd.nic = nic1_detach
    detach_cmd.addons = None
    vm.libvirt = MagicMock()
    vm.libvirt.libvirtError = Exception
    with patch('kvmagent.plugins.vm_plugin.linux.wait_callback_success', return_value=True):
        vm._detach_nic(detach_cmd)
    detached_xml = vm.domain.detachDeviceFlags.call_args[0][0]
    detached_root = vm_plugin.etree.fromstring(detached_xml)
    assert detached_root.find('target').get('dev') == 'vnic1.1'
    assert detached_root.find('address').get('slot') == '0x04'

    attach_req_body = jsonobject.dumps({
        'vmUuid': vm.uuid,
        'nic': {
            'uuid': 'nic-1-uuid',
            'mac': 'fa:11:22:33:44:55',
            'nicInternalName': 'vnic1.1',
            'bridgeName': 'br_eth1',
            'driverType': 'virtio',
            'type': 'VNIC',
        }
    })
    vm.attach_nic = MagicMock()
    with patch('kvmagent.plugins.vm_plugin.get_vm_by_uuid', return_value=vm):
        attach_rsp = jsonobject.loads(plugin.attach_nic({vm_plugin.http.REQUEST_BODY: attach_req_body}))
    assert len(attach_rsp.virtualDeviceInfoList) == 1
    assert attach_rsp.virtualDeviceInfoList[0].resourceUuid == 'nic-1-uuid'
    assert attach_rsp.virtualDeviceInfoList[0].deviceAddress.slot == '0x04'


def _vf_test_vm(addresses, include_bridge=True):
    import importlib.util
    from pathlib import Path
    from unittest.mock import MagicMock

    path = Path(__file__).resolve().parents[3] / 'zstacklib' / 'zstacklib' / 'utils' / 'xmlobject.py'
    spec = importlib.util.spec_from_file_location('_vf_test_xmlobject', str(path))
    xmlobject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(xmlobject)
    vm = vm_plugin.Vm()
    vm.uuid = 'vf-test-vm'
    vm.state = vm_plugin.Vm.VM_STATE_RUNNING
    vm.domain = MagicMock()
    vm.timeout_object = MagicMock()
    vm._has_qemu_commandline_devices = lambda: False

    def refresh():
        interfaces = ["<interface type='bridge'><mac address='fa:16:3e:88:99:aa'/><target dev='vnic10.0'/><address type='pci' domain='0x0000' bus='0x00' slot='0x03' function='0x0'/></interface>"]
        if not include_bridge:
            interfaces = []
        for index, addr in enumerate(addresses):
            domain, bus, slot_fn = addr.split(':')
            slot, function = slot_fn.split('.')
            interfaces.append("<interface type='hostdev'><mac address='fa:16:3e:88:99:aa'/><source><address domain='0x%s' bus='0x%s' slot='0x%s' function='0x%s'/></source><address type='pci' domain='0x0000' bus='0x00' slot='0x%02x' function='0x0'/></interface>" % (domain, bus, slot, function, index + 4))
        vm.domain_xml = '<domain><devices>%s</devices></domain>' % ''.join(interfaces)
        vm.domain_xmlobject = xmlobject.loads(vm.domain_xml)
    vm.refresh = refresh
    refresh()
    return vm


def _vf_test_command():
    from zstacklib.utils import jsonobject
    return jsonobject.loads(jsonobject.dumps({
        'vmUuid': 'vf-test-vm', 'addons': None,
        'nic': {'uuid': 'vf-nic', 'mac': 'fa:16:3e:88:99:aa', 'type': 'VF',
                'pciDeviceAddress': '0000:3b:02.0', 'nicInternalName': None,
                'extraPciDeviceAddresses': ['0000:af:02.0'],
                'cleanTraffic': False, 'isolated': False}}))


def test_vf_attach_does_not_match_same_mac_bridge():
    addresses = []
    vm = _vf_test_vm(addresses)
    cmd = _vf_test_command()
    cmd.nic.extraPciDeviceAddresses = []

    def attach(xml, flags):
        root = vm_plugin.etree.fromstring(xml)
        assert root.get('type') == 'hostdev'
        address = vm_plugin.normalize_pci_attrs(root.find('source/address').attrib)
        assert address == vm_plugin.normalize_pci_address(cmd.nic.pciDeviceAddress)
        addresses.append(address)

    vm.domain.attachDeviceFlags.side_effect = attach
    with patch.object(vm_plugin.Vm, '_sync_vf_nic_mac_for_nic'), \
         patch.object(vm_plugin.linux, 'wait_callback_success', side_effect=lambda callback, **kwargs: callback(None)), \
         patch.object(vm_plugin, 'get_vm_by_uuid', return_value=vm):
        vm._attach_nic(cmd)
        vm.domain.attachDeviceFlags.assert_called_once()
        plugin = vm_plugin.VmPlugin.__new__(vm_plugin.VmPlugin)
        vm.attach_nic = lambda _: None
        rsp = vm_plugin.jsonobject.loads(plugin.attach_nic({vm_plugin.http.REQUEST_BODY: vm_plugin.jsonobject.dumps(cmd)}))
    assert len(rsp.virtualDeviceInfoList) == 1
    assert rsp.virtualDeviceInfoList[0].resourceUuid == 'vf-nic'
    assert rsp.virtualDeviceInfoList[0].deviceAddress.slot == '0x04'


def test_vf_identity_rejects_missing_source_but_preserves_srcpath_backend():
    vm = _vf_test_vm([])
    bridge = vm.domain_xmlobject.devices.interface
    cmd = _vf_test_command()
    assert not vm_plugin.Vm._iface_matches_nic(bridge, cmd.nic)
    bridge.type_ = 'hostdev'
    assert not vm_plugin.Vm._iface_matches_nic(bridge, cmd.nic)
    bridge.type_ = 'bridge'
    cmd.nic.srcPath = '/run/vhost.sock'
    cmd.nic.nicInternalName = 'vnic10.0'
    assert vm_plugin.Vm._iface_matches_nic(bridge, cmd.nic)


@pytest.mark.parametrize('failure_mode', ['exception', 'timeout'])
def test_vf_detach_retries_slave_after_primary_disappears(failure_mode):
    class DetachError(Exception):
        pass

    primary, secondary, unrelated = '0000:3b:02.0', '0000:af:02.0', '0000:cd:02.0'
    addresses = [primary, secondary, unrelated]
    vm = _vf_test_vm(addresses, include_bridge=False)
    cmd = _vf_test_command()
    fail_slave = [True]
    detached = []

    def detach(xml, flags):
        root = vm_plugin.etree.fromstring(xml)
        addr = vm_plugin.normalize_pci_attrs(root.find('source/address').attrib)
        detached.append(addr)
        if addr == secondary and fail_slave[0]:
            if failure_mode == 'exception':
                raise DetachError('slave busy')
            return
        addresses.remove(addr)

    vm.domain.detachDeviceFlags.side_effect = detach
    with patch.object(vm_plugin.libvirt, 'libvirtError', DetachError), \
         patch.object(vm_plugin.iproute, 'is_device_ifname_exists', return_value=False), \
         patch.object(vm_plugin.linux, 'wait_callback_success', side_effect=lambda callback, **kwargs: callback(None)):
        with pytest.raises(Exception, match='still attached'):
            vm._detach_nic(cmd)
        assert addresses == [secondary, unrelated]
        fail_slave[0] = False
        vm._detach_nic(cmd)
        assert addresses == [unrelated]
        assert detached == [secondary, primary, secondary]
        vm._detach_nic(cmd)
        assert detached == [secondary, primary, secondary]


@pytest.mark.parametrize('pci_address', ['', None])
def test_vf_detach_without_pci_preserves_legacy_mac_lookup(pci_address):
    addresses = ['0000:3b:02.0']
    vm = _vf_test_vm(addresses, include_bridge=False)
    cmd = _vf_test_command()
    cmd.nic.pciDeviceAddress = pci_address
    cmd.nic.extraPciDeviceAddresses = []

    def detach(xml, flags):
        root = vm_plugin.etree.fromstring(xml)
        assert root.get('type') == 'hostdev'
        addresses.remove(vm_plugin.normalize_pci_attrs(root.find('source/address').attrib))

    vm.domain.detachDeviceFlags.side_effect = detach
    with patch.object(vm_plugin.iproute, 'is_device_ifname_exists', return_value=False), \
         patch.object(vm_plugin.linux, 'wait_callback_success', side_effect=lambda callback, **kwargs: callback(None)):
        vm._detach_nic(cmd)
    vm.domain.detachDeviceFlags.assert_called_once()
    assert addresses == []
