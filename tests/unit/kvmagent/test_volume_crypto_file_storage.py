import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest import mock

import pytest

from kvmagent.crypto.file_volume import operations as file_storage
from kvmagent.crypto import qemu_volume as volume
from kvmagent.crypto.shared_block import operations as shared_block
from tests.unit.kvmagent.volume_crypto_fixtures import write_encryption_entry


class FileStorageCryptoTest(unittest.TestCase):
    @unittest.skipUnless(os.path.exists('/usr/bin/qemu-img'), 'qemu-img is required')
    def test_local_empty_volume_uses_crypto_handler_and_reports_format(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'volume.qcow2')
            secret_file = os.path.join(directory, 'secret')
            with open(secret_file, 'wb') as stream:
                stream.write(b'volume-passphrase')
            cmd = SimpleNamespace(volumeUuid='volume', volumeFormat='qcow2',
                                  addons={'volumeEncryption': {'volume': write_encryption_entry()}},
                                  installUrl=target, size=8 * 1024 * 1024,
                                  backingFile=None, kvmHostAddons=None)

            @contextmanager
            def channel(_):
                yield secret_file

            with mock.patch.object(file_storage.secret, 'luks_secret_channel', channel):
                actual_encrypted = file_storage.create_empty(cmd)

            self.assertTrue(actual_encrypted)
            self.assertTrue(volume.is_luks_encrypted_image(target))

    def test_encrypted_raw_request_rejects_before_plain_create(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, 'volume.raw')
            cmd = SimpleNamespace(volumeUuid='volume', volumeFormat='raw',
                                  addons={'volumeEncryption': {'volume': write_encryption_entry(volume_format='raw')}},
                                  installUrl=target, size=8 * 1024 * 1024, backingFile=None)
            with self.assertRaisesRegex(ValueError, 'qcow2'):
                file_storage.create_empty(cmd)
            self.assertFalse(os.path.exists(target))


@pytest.mark.skipif(not all(os.path.exists(tool) for tool in (volume.QEMU_IMG, volume.QEMU_IO)),
                    reason='qemu-img and qemu-io are required')
@pytest.mark.parametrize('storage', ['file', 'shared-block'])
@pytest.mark.parametrize('scenario, requested_mib', [
    ('plain', 4), ('plain', 12), ('linked', 8), ('inherited-key', 8), ('different-key', 8),
])
def test_create_encrypted_volume_with_backing(storage, scenario, requested_mib, tmp_path, monkeypatch):
    base = str(tmp_path / 'base.qcow2')
    template = str(tmp_path / 'template.qcow2')
    target = str(tmp_path / 'volume.qcow2')
    secret_file = tmp_path / 'secret'
    secret_file.write_bytes(b'volume-passphrase')
    options = '-o encrypt.iter-time=10'
    entry = write_encryption_entry()
    entries = {'volume': entry}
    size = requested_mib * 1024 * 1024
    cmd = SimpleNamespace(volumeUuid='volume', addons={'volumeEncryption': entries},
                          virtualSize=size, kvmHostAddons=SimpleNamespace(qcow2Options=options))
    secret_files = {entry['encryptedDek']: str(secret_file)}
    monkeypatch.setattr(file_storage.secret, 'luks_secret_channel',
                        lambda encrypted_dek: nullcontext(secret_files[encrypted_dek]))
    if scenario == 'plain':
        subprocess.check_call([volume.QEMU_IMG, 'create', '-f', 'qcow2', base, '8M'])
        subprocess.check_call([volume.QEMU_IO, '-f', 'qcow2', '-c', 'write -P 0x5a 1M 4k', base])
        subprocess.check_call([volume.QEMU_IMG, 'create', '-f', 'qcow2', '-F', 'qcow2', '-b', base, template])
    else:
        backing_secret_file = secret_file
        if scenario == 'different-key':
            backing_secret_file = tmp_path / 'backing-secret'
            backing_secret_file.write_bytes(b'different-passphrase')
        volume.create_encrypted_qcow2(template, size, str(backing_secret_file), options[3:])
        if scenario == 'linked':
            entries['template'] = entry

    def create():
        if storage == 'file':
            return file_storage.create_with_backing(cmd, template, target)
        # Use a regular file for QEMU in place of the preallocated LV.
        monkeypatch.setattr(volume, 'stat', SimpleNamespace(S_ISBLK=lambda _: True))
        if scenario != 'different-key':
            with open(target, 'wb') as stream:
                stream.truncate(24 * 1024 * 1024)
        return shared_block.create_with_backing(cmd, template, target, size, options)

    if scenario == 'different-key':
        with pytest.raises(ValueError, match='backing is encrypted but does not use the same key as the target'):
            create()
        assert not os.path.exists(target)
        assert list(tmp_path.glob('*.creating.*')) == []
        return

    assert create() is True
    info = json.loads(subprocess.check_output([volume.QEMU_IMG, 'info', '--output=json', target]))
    assert info['format'] == 'qcow2' and volume.is_luks_image_info(info)
    assert info['virtual-size'] == max(requested_mib, 8) * 1024 * 1024
    assert volume.verify_luks_open(target, str(secret_file)) is True
    if scenario != 'plain':
        assert info['full-backing-filename'] == template
    else:
        assert 'backing-filename' not in info
        assert not volume.is_luks_encrypted_image(template)
        os.unlink(template)
        os.unlink(base)
        subprocess.check_call([volume.QEMU_IO, '-r', '--object',
                               'secret,id=luks_sec,format=raw,file=%s' % secret_file,
                               '--image-opts', '-c', 'read -P 0x5a 1M 4k',
                               'driver=qcow2,encrypt.key-secret=luks_sec,file.filename=' + target])
