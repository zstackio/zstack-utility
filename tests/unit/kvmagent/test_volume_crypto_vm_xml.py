import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from xml.etree import ElementTree as etree

import pytest

from kvmagent.crypto import qemu_volume as volume
from kvmagent.crypto import vm_xml
from kvmagent.plugins import vm_plugin


VM_ADDONS = {'volumeEncryption': {'volume': {'resourceType': 'VolumeVO', 'cipher': 'luks', 'format': 'qcow2',
                                             'keyVersion': 1, 'secretUuid': 'luks-uuid'}}}


class VolumeCryptoXmlTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.key = os.path.join(self.directory.name, 'key')
        with open(self.key, 'wb') as stream:
            stream.write(b'same-key-for-all-encrypted-layers')

    def _path(self, name):
        return os.path.join(self.directory.name, name)

    def _disk(self, path):
        disk = etree.Element('disk', type='file', device='disk')
        etree.SubElement(disk, 'driver', name='qemu', type='qcow2')
        etree.SubElement(disk, 'source', file=path)
        return disk

    def test_plain_qcow2_over_raw_luks_uses_raw_backing_format(self):
        layers = [(self._path('leaf.qcow2'), {'format': 'qcow2'}),
                  (self._path('backing.luks'), {'format': 'luks'})]
        leaf = layers[0][0]
        with patch.object(vm_xml, 'iter_image_chain', return_value=iter(layers)):
            disk = vm_xml.apply_volume_encryption(self._disk(leaf),
                SimpleNamespace(installPath=leaf, volumeUuid='volume'), 'file', VM_ADDONS)

        self.assertIsNone(disk.find('source/encryption'))
        self.assertEqual('raw', disk.find('backingStore/format').get('type'))
        self.assertEqual('luks', disk.find('backingStore/source/encryption').get('format'))
        self.assertEqual('luks-uuid', disk.find('backingStore/source/encryption/secret').get('uuid'))

    @unittest.skipUnless(os.path.exists(volume.QEMU_IMG), 'qemu-img is required')
    def test_plain_leaf_over_encrypted_backing_references_secret_only_on_backing(self):
        backing = self._path('backing.qcow2')
        leaf = self._path('leaf.qcow2')
        volume.create_encrypted_qcow2(backing, 16 * 1024 * 1024, self.key)
        subprocess.check_call([volume.QEMU_IMG, 'create', '-u', '-f', 'qcow2', '-F', 'qcow2', '-b', backing, leaf, '16M'])
        disk = vm_xml.apply_volume_encryption(self._disk(leaf),
                                        SimpleNamespace(installPath=leaf, volumeUuid='volume'), 'file', VM_ADDONS)
        self.assertIsNone(disk.find('encryption'))
        self.assertEqual('luks-uuid', disk.find('backingStore/source/encryption/secret').get('uuid'))
        self.assertIsNone(disk.find('source/encryption'))

    @unittest.skipUnless(os.path.exists(volume.QEMU_IMG), 'qemu-img is required')
    def test_missing_uuid_for_encrypted_backing_is_rejected(self):
        backing = self._path('backing.qcow2')
        leaf = self._path('leaf.qcow2')
        volume.create_encrypted_qcow2(backing, 16 * 1024 * 1024, self.key)
        subprocess.check_call([volume.QEMU_IMG, 'create', '-u', '-f', 'qcow2', '-F', 'qcow2', '-b', backing, leaf, '16M'])
        with self.assertRaisesRegex(ValueError, 'LUKS secret UUID'):
            vm_xml.apply_volume_encryption(self._disk(leaf), SimpleNamespace(installPath=leaf), 'file')

    def test_ceph_auth_and_volume_secret_are_distinct(self):
        disk = etree.Element('disk', type='network', device='disk')
        auth = etree.SubElement(disk, 'auth', username='zstack')
        etree.SubElement(auth, 'secret', type='ceph', uuid='ceph-uuid')
        etree.SubElement(disk, 'source', protocol='rbd', name='pool/volume')
        with patch.object(vm_xml.ceph, 'is_encrypted', return_value=True) as query_format:
            vm_xml.apply_volume_encryption(disk, SimpleNamespace(
                volumeUuid='volume', primaryStorageUuid='ps-uuid',
                installPath='ceph://pool/volume'), 'ceph', VM_ADDONS)
        query_format.assert_called_once_with('ceph://pool/volume', 'ps-uuid')
        self.assertEqual('ceph-uuid', disk.find('auth/secret').get('uuid'))
        self.assertEqual('luks-uuid', disk.find('source/encryption/secret').get('uuid'))

    def test_ceph_encryption_rejects_plain_target(self):
        disk = etree.Element('disk', type='network', device='disk')
        etree.SubElement(disk, 'source', protocol='rbd', name='pool/volume')
        with patch.object(vm_xml.ceph, 'is_encrypted', return_value=False):
            with self.assertRaisesRegex(ValueError, 'unencrypted'):
                vm_xml.apply_volume_encryption(disk, SimpleNamespace(
                    volumeUuid='volume', primaryStorageUuid='ps-uuid',
                    installPath='ceph://pool/volume'), 'ceph', VM_ADDONS)

    def test_cbd_xml_uses_public_storage_format_query(self):
        disk = etree.Element('disk', type='network', device='disk')
        etree.SubElement(disk, 'source', protocol='cbd', name='pool/volume')
        with patch.object(vm_xml.zbs, 'is_encrypted', return_value=True) as query_format:
            vm_xml.apply_volume_encryption(disk, SimpleNamespace(
                volumeUuid='volume', installPath='cbd:pool/volume'), 'cbd', VM_ADDONS)
        query_format.assert_called_once_with('cbd:pool/volume')
        self.assertEqual('luks-uuid', disk.find('source/encryption/secret').get('uuid'))

    def test_vhost_rejects_encrypted_volume(self):
        with self.assertRaisesRegex(ValueError, 'vhost'):
            vm_xml.apply_volume_encryption(etree.Element('disk'),
                                     SimpleNamespace(volumeUuid='volume'), 'vhost', VM_ADDONS)


@pytest.mark.parametrize('device_type, source_attr', [('file', 'file'), ('block', 'dev')])
def test_rebuild_plain_disk_skips_image_chain_probe(device_type, source_attr):
    old_disk = etree.fromstring('<disk><driver queues="2"/><source/><target dev="vda"/></disk>')
    target = SimpleNamespace(deviceType=device_type, installPath='/target', format='qcow2',
                             cacheMode='none', backing_store=None, is_cdrom=False)

    with patch.object(volume.subprocess, 'check_output') as probe:
        disk = vm_plugin.VmPlugin._get_new_disk(old_disk, target)

    probe.assert_not_called()
    assert disk.find('source').attrib == {source_attr: '/target'}
    assert disk.find('target').attrib == {'dev': 'vda'}
    assert disk.find('driver').get('queues') == '2'
    assert disk.find('.//encryption') is None


@pytest.mark.parametrize('encrypted_layer', ['source', 'backingStore/source'])
def test_rebuild_encrypted_disk_keeps_secret_uuid(configured_volume_extensions, encrypted_layer):
    old_disk = etree.fromstring('<disk><driver/><source/><backingStore><source/></backingStore></disk>')
    encrypted_source = old_disk.find(encrypted_layer)
    encryption = etree.SubElement(encrypted_source, 'encryption', format='luks')
    etree.SubElement(encryption, 'secret', type='passphrase', uuid='existing-luks-secret')
    target = SimpleNamespace(deviceType='file', installPath='/target', format='qcow2',
                             cacheMode='none', backing_store=None, is_cdrom=False)
    leaf = {'format': 'qcow2', 'encrypted': encrypted_layer == 'source'}
    layers = [leaf]
    if encrypted_layer != 'source':
        leaf['full-backing-filename'] = '/backing'
        layers.append({'format': 'qcow2', 'encrypted': True})

    with patch.object(volume.subprocess, 'check_output', return_value=json.dumps(layers).encode()):
        disk = vm_plugin.VmPlugin._get_new_disk(old_disk, target)

    assert disk.find(encrypted_layer + '/encryption/secret').get('uuid') == 'existing-luks-secret'


if __name__ == '__main__':
    unittest.main()
