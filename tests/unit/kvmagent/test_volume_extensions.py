from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as etree

from kvmagent.crypto import vm_xml
from kvmagent.volume import disk_xml, download_verifier


def test_download_verification_without_a_matching_verifier(monkeypatch):
    monkeypatch.setattr(download_verifier, '_verifiers', {})
    cmd = object()
    assert download_verifier.verify_downloaded_volume(cmd, 'image', '/volume') is None

    verify = Mock(return_value=None)
    download_verifier.register_verifier('unmatched', verify)
    assert download_verifier.verify_downloaded_volume(cmd, 'image', '/volume') is None
    verify.assert_called_once_with(cmd, 'image', '/volume')


def test_download_verification_preserves_false_result(monkeypatch):
    monkeypatch.setattr(download_verifier, '_verifiers', {})
    download_verifier.register_verifier('unmatched', Mock(return_value=None))
    download_verifier.register_verifier('rejected', Mock(return_value=False))
    assert download_verifier.verify_downloaded_volume(object(), 'image', '/volume') is False


def test_disk_xml_extensions_reuse_existing_secret(configured_volume_extensions, monkeypatch):
    disk = etree.fromstring('<disk><source file="/volume"/></disk>')
    volume = SimpleNamespace(installPath='/volume', volumeUuid='volume')
    monkeypatch.setattr(vm_xml, '_file_chain', lambda path: iter([(path, 'qcow2', True)]))
    addons = {'volumeEncryption': {'volume': {'resourceType': 'VolumeVO', 'format': 'qcow2',
                                             'cipher': 'luks', 'keyVersion': 1, 'secretUuid': 'new-secret'}}}

    disk_xml.apply_extensions(disk, volume, 'file', addons, reuse_secret_uuid='existing-secret')

    assert disk.find('source/encryption/secret').get('uuid') == 'existing-secret'
