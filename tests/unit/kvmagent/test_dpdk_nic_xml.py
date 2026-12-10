# -*- coding: utf-8 -*-
"""Unit tests for DPDK vhost-user NIC Libvirt XML ring depth generation (ZCF-7368)."""
from types import SimpleNamespace
from unittest.mock import patch

with patch("platform.freedesktop_os_release", return_value={"ID": "centos", "VERSION_ID": "7"}):
    from kvmagent.plugins import vm_plugin


def _nic(backend, driver='virtio', queue_num=1, rx_size=None, tx_size=None):
    return SimpleNamespace(
        type=backend, driverType=driver, useVirtio=True,
        pciDeviceAddress=None, srcPath=None, mac='fa:16:3e:00:00:01',
        nicInternalName='vnic1.0', mtu=1500, state='enable',
        physicalInterface='eth0', vlanId=None, bridgeName='br-int',
        pci=None, cleanTraffic=False, bootOrder=None,
        vHostAddOn=SimpleNamespace(queueNum=queue_num, rxBufferSize=rx_size, txBufferSize=tx_size),
    )


def test_zcf_7368_dpdkvhostuserclient_single_queue_emits_1024_ring_depth():
    device = _nic('dpdkvhostuserclient', queue_num=1)
    xml = vm_plugin.Vm._build_interface_xml(
        device, vhostSrcPath='/var/run/openvswitch/vnic1.0', action='Update'
    )
    driver = xml.find('driver')
    assert driver is not None
    assert driver.get('queues') is None
    assert driver.get('rx_queue_size') == '1024'
    assert driver.get('tx_queue_size') == '1024'


def test_zcf_7368_dpdkvhostuserclient_single_queue_respects_vring_buffer_override():
    device = _nic('dpdkvhostuserclient', queue_num=1, rx_size='512', tx_size='2048')
    xml = vm_plugin.Vm._build_interface_xml(
        device, vhostSrcPath='/var/run/openvswitch/vnic1.0', action='Update'
    )
    driver = xml.find('driver')
    assert driver is not None
    assert driver.get('queues') is None
    assert driver.get('rx_queue_size') == '512'
    assert driver.get('tx_queue_size') == '2048'


def test_zcf_7368_dpdkvhostuserclient_multiqueue_emits_queues_and_1024_ring_depth():
    device = _nic('dpdkvhostuserclient', queue_num=8)
    xml = vm_plugin.Vm._build_interface_xml(
        device, vhostSrcPath='/var/run/openvswitch/vnic1.0', action='Update'
    )
    driver = xml.find('driver')
    assert driver is not None
    assert driver.get('queues') == '8'
    assert driver.get('rx_queue_size') == '1024'
    assert driver.get('tx_queue_size') == '1024'


def test_zcf_7368_kernel_vnic_single_queue_without_custom_ring_omits_driver_element():
    device = _nic('VNIC', queue_num=1)
    xml = vm_plugin.Vm._build_interface_xml(device, action='Update')
    assert xml.find('driver') is None


def test_zcf_7368_kernel_vnic_single_queue_with_custom_ring_preserves_legacy_behavior():
    device = _nic('VNIC', queue_num=1, rx_size='512', tx_size='512')
    xml = vm_plugin.Vm._build_interface_xml(device, action='Update')
    assert xml.find('driver') is None


def test_zcf_7368_kernel_vnic_multiqueue_preserves_vhost_driver_and_custom_ring():
    device = _nic('VNIC', queue_num=4, rx_size='512', tx_size='2048')
    xml = vm_plugin.Vm._build_interface_xml(device, action='Update')
    driver = xml.find('driver')
    assert driver is not None
    assert driver.get('name') == 'vhost'
    assert driver.get('queues') == '4'
    assert driver.get('rx_queue_size') == '512'
    assert driver.get('tx_queue_size') == '2048'
