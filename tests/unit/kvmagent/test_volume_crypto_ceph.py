import subprocess
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock

from kvmagent.crypto.ceph import operations as ceph
from kvmagent.crypto import imagestore_nbd, qemu_volume
from kvmagent.crypto.volume_request import EncryptionMode


KEY = dict(encryptedDek='wrapped', cipher='luks', keyVersion=1, keyProviderUuid='provider')


def target(path='rbd:pool/target', size=None):
    return SimpleNamespace(activePath=path, size=size, targetExists=False, primaryStorageUuid='ps-uuid')


def source(path='rbd:pool/source'):
    return SimpleNamespace(activePath=path, format='raw', imageInstallPath='zstore://name/id',
                           backupStorageHostname='imagestore', backupStorageNbdPort=10809,
                           backupStorageNbdExportNames=['leaf'])


class CephCryptoTest(unittest.TestCase):
    def setUp(self):
        client_conf = mock.patch.object(
            ceph.ceph_utils, 'get_ceph_client_conf',
            side_effect=lambda ps_uuid, manufacturer: (None, None,
                                                        None if manufacturer == 'xsky' else 'client.zstack'))
        client_conf.start()
        self.addCleanup(client_conf.stop)
        probe = mock.patch.object(qemu_volume, 'validate_plain_raw_source')
        probe.start()
        self.addCleanup(probe.stop)

    def test_create_writes_final_path_and_verifies_luks_without_rbd_cli(self):
        size = 8 * 1024 * 1024
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(ceph.secret, 'luks_secret_channel', return_value=nullcontext('/tmp/secret')), \
                mock.patch.object(subprocess, 'run') as write, \
                mock.patch.object(subprocess, 'check_output', side_effect=[b'{"format":"luks"}', b'[]']) as read:
            self.assertIsNone(ceph.create(target(size=size), KEY))

        command = write.call_args.args[0]
        self.assertEqual((qemu_volume.QEMU_IMG, 'create'), tuple(command[:2]))
        self.assertEqual(['rbd:pool/target:id=zstack:conf=/etc/ceph.conf', str(size)], command[-2:])
        write.assert_called_once()
        self.assertEqual([(qemu_volume.QEMU_IMG, 'info'), (qemu_volume.QEMU_IMG, 'map')],
                         [tuple(call.args[0][:2]) for call in read.call_args_list])
        self.assertEqual(command[-2], read.call_args_list[0].args[0][-1])
        self.assertIn('file.image=target', read.call_args_list[1].args[0][-1])

    def test_encrypted_clone_passes_snapshot_as_rbd_option(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(ceph, '_username', return_value='client.zstack'), \
                mock.patch.object(ceph, '_verified_state') as verify, \
                mock.patch.object(ceph.secret, 'luks_secret_channel', side_effect=nullcontext) as channel, \
                mock.patch.object(qemu_volume, 'run_checked') as convert:
            self.assertIsNone(ceph.convert(target(), KEY, source('rbd:pool/source@snap'),
                                                {'encryptedDek': 'source-key'}))
        args = convert.call_args.args[0]
        self.assertEqual([qemu_volume.QEMU_IMG, 'convert'], args[:2])
        self.assertEqual('rbd:pool/target:id=zstack:conf=/etc/ceph.conf', args[-1])
        self.assertNotIn('-n', args)
        convert.assert_called_once()
        verify.assert_called_once_with('pool/target', '/etc/ceph.conf', EncryptionMode.LUKS, 'wrapped')
        self.assertEqual([mock.call('source-key'), mock.call('wrapped')], channel.call_args_list)
        self.assertEqual('driver=luks,key-secret=source_luks_sec,file.driver=rbd,file.pool=pool,'
                         'file.image=source,file.snapshot=snap,file.conf=/etc/ceph.conf,file.user=zstack',
                         args[args.index('--image-opts') + 1])

    def test_ceph_image_options_without_snapshot_remain_unchanged(self):
        with mock.patch.object(ceph, '_username', return_value=None):
            self.assertEqual('driver=luks,key-secret=luks_sec,file.driver=rbd,file.pool=pool,'
                             'file.image=source,file.conf=/etc/ceph.conf',
                             ceph._image_options('pool/source', '/etc/ceph.conf'))

    def test_public_format_query_keeps_storage_config_before_image_probe(self):
        for image_format in ('luks', 'raw'):
            with self.subTest(image_format=image_format):
                events = []

                def config(ps_uuid):
                    events.append(('config', ps_uuid))
                    return '/etc/ceph.conf'

                def image_path(install_path):
                    events.append(('path', install_path))
                    return 'pool/disk'

                def info(image, config_path):
                    events.append(('info', image, config_path))
                    return {'format': image_format}

                with mock.patch.object(ceph, '_config', side_effect=config):
                    with mock.patch.object(ceph, '_image_path', side_effect=image_path):
                        with mock.patch.object(ceph, '_info', side_effect=info):
                            self.assertEqual(image_format == 'luks',
                                             ceph.is_encrypted('ceph://pool/disk', 'ps-uuid'))
                self.assertEqual([('config', 'ps-uuid'), ('path', 'ceph://pool/disk'),
                                  ('info', 'pool/disk', '/etc/ceph.conf')], events)

    def test_public_format_query_rejects_missing_storage_before_probe(self):
        with mock.patch.object(ceph, '_info') as info:
            with self.assertRaisesRegex(ValueError, 'primaryStorageUuid'):
                ceph.is_encrypted('ceph://pool/disk', None)
        info.assert_not_called()

    def test_ceph_commands_use_existing_client_identity(self):
        with mock.patch.object(ceph.ceph_utils, 'get_ceph_manufacturer', return_value='open-source'):
            self.assertIn(':id=zstack:conf=', ceph._uri('pool/disk', '/var/lib/zstack/ceph/ps/ceph.conf'))
            self.assertIn('file.user=zstack', ceph._image_options('pool/disk', '/var/lib/zstack/ceph/ps/ceph.conf'))
        with mock.patch.object(ceph.ceph_utils, 'get_ceph_manufacturer', return_value='xsky'):
            self.assertNotIn(':id=', ceph._uri('pool/disk', '/var/lib/zstack/ceph/ps/ceph.conf'))

    def test_failed_clone_conversion_leaves_cleanup_to_mn(self):
        error = RuntimeError('convert failed')
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(ceph.secret, 'luks_secret_channel', return_value=nullcontext('/tmp/secret')), \
                mock.patch.object(subprocess, 'run', side_effect=error) as run, \
                mock.patch.object(subprocess, 'check_output') as read:
            with self.assertRaises(RuntimeError) as caught:
                ceph.convert(target(), KEY, source(), None)

        self.assertIs(error, caught.exception)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual([qemu_volume.QEMU_IMG, 'convert'], command[:2])
        self.assertEqual('rbd:pool/target:id=zstack:conf=/etc/ceph.conf', command[-1])
        read.assert_not_called()

    def test_failed_conversion_format_verification_returns_error(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(ceph, '_info', return_value={'format': 'raw'}) as info, \
                mock.patch.object(ceph.secret, 'luks_secret_channel', return_value=nullcontext('/tmp/secret')), \
                mock.patch.object(qemu_volume, 'run_checked') as convert:
            with self.assertRaisesRegex(RuntimeError, 'format verification failed'):
                ceph.convert(target(), KEY, source(), None)
        convert.assert_called_once()
        info.assert_called_once_with('pool/target', '/etc/ceph.conf')

    def test_failed_create_key_verification_returns_error(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(ceph, '_info', return_value={'format': 'luks'}), \
                mock.patch.object(ceph.secret, 'luks_secret_channel', return_value=nullcontext('/tmp/secret')), \
                mock.patch.object(qemu_volume, 'run_checked') as create, \
                mock.patch.object(ceph, 'check_output', side_effect=RuntimeError('key verification failed')):
            with self.assertRaisesRegex(RuntimeError, 'key verification failed'):
                ceph.create(target(size=8 * 1024 * 1024), KEY)
        create.assert_called_once()

    def test_failed_clone_resize_uses_final_path_and_returns_error(self):
        request_target = target(size=16 * 1024 * 1024)
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(qemu_volume, 'image_size', return_value=8 * 1024 * 1024), \
                mock.patch.object(ceph, '_resize', side_effect=RuntimeError('resize failed')) as resize, \
                mock.patch.object(qemu_volume, 'convert_to_raw_luks') as convert:
            with self.assertRaisesRegex(RuntimeError, 'resize failed'):
                ceph.convert(request_target, KEY, source(), None)

        self.assertEqual('rbd:pool/target:id=zstack:conf=/etc/ceph.conf', convert.call_args.args[4])
        resize.assert_called_once_with('pool/target', '/etc/ceph.conf', request_target.size, 'wrapped')

    def test_convert_rejects_new_target_smaller_than_source_before_write(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(qemu_volume, 'image_size', return_value=4096), \
                mock.patch.object(qemu_volume, 'convert_to_raw_luks') as write, \
                mock.patch.object(ceph, '_resize') as resize:
            with self.assertRaisesRegex(ValueError, 'requested.*smaller than source'):
                ceph.convert(target(size=2048), KEY, source(), None)
        write.assert_not_called()
        resize.assert_not_called()

    def test_convert_does_not_resize_new_target_that_already_meets_request(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(qemu_volume, 'image_size', side_effect=[4096, 8192]), \
                mock.patch.object(qemu_volume, 'convert_to_raw_luks') as write, \
                mock.patch.object(ceph, '_verified_state'), \
                mock.patch.object(ceph, '_resize') as resize:
            ceph.convert(target(size=8192), KEY, source(), None)
        write.assert_called_once()
        resize.assert_not_called()

    def test_existing_luks_copy_checks_capacity_after_expansion(self):
        destination = target(size=8192)
        destination.targetExists = True
        for copy in (ceph.convert, ceph.pull):
            for expanded_size in (2048, 4096, 8192):
                with self.subTest(copy=copy.__name__, expanded_size=expanded_size), \
                        mock.patch.object(imagestore_nbd, '_imagestore_nbd_source',
                                          return_value=nullcontext('nbd+unix:///top?socket=/tmp/source.sock')), \
                        mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                        mock.patch.object(ceph, '_info', return_value={'format': 'luks'}), \
                        mock.patch.object(ceph, '_verified_state'), \
                        mock.patch.object(qemu_volume, 'image_size', return_value=4096), \
                        mock.patch.object(ceph, '_logical_size', side_effect=[1024, expanded_size]) as capacity, \
                        mock.patch.object(ceph, '_resize') as resize, \
                        mock.patch.object(qemu_volume, 'convert_to_raw_luks') as write:
                    calls = mock.Mock()
                    calls.attach_mock(capacity, 'capacity')
                    calls.attach_mock(resize, 'resize')
                    calls.attach_mock(write, 'write')
                    if expanded_size < 8192:
                        reason = 'source' if expanded_size < 4096 else 'requested'
                        with self.assertRaisesRegex(ValueError, 'smaller than ' + reason):
                            copy(destination, KEY, source(), None)
                        write.assert_not_called()
                    else:
                        copy(destination, KEY, source(), None)
                        write.assert_called_once()
                    self.assertEqual(['capacity', 'resize', 'capacity'],
                                     [call[0] for call in calls.mock_calls[:3]])
                    resize.assert_called_once_with('pool/target', '/etc/ceph.conf', 8192, 'wrapped')

    def test_missing_ceph_config_fails_before_any_qemu_write(self):
        with mock.patch.object(ceph.os.path, 'isfile', return_value=False):
            with mock.patch.object(qemu_volume, 'run_checked') as call:
                with self.assertRaises(FileNotFoundError):
                    ceph.create(target(size=8 * 1024 * 1024), KEY)
        call.assert_not_called()

    def test_source_equal_target_is_rejected_before_qemu_write(self):
        with mock.patch.object(ceph, '_config'), \
                mock.patch.object(qemu_volume, 'run_checked') as call:
            with self.assertRaisesRegex(ValueError, 'must differ'):
                ceph.convert(target('rbd:pool/same'), KEY, source('rbd:pool/same'), None)
        call.assert_not_called()

    def test_pull_uses_only_qemu_img_to_write_and_verify_rbd(self):
        source_uri = 'nbd+unix:///top?socket=/tmp/source.sock'
        for source_encryption in (None, {'encryptedDek': 'source-key'}):
            with self.subTest(source_encryption=source_encryption), \
                    mock.patch.object(imagestore_nbd, '_imagestore_nbd_source',
                                      return_value=nullcontext(source_uri)) as open_source, \
                    mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                    mock.patch.object(ceph.secret, 'luks_secret_channel',
                                      return_value=nullcontext('/tmp/secret')) as channel, \
                    mock.patch('kvmagent.volume.imagestore_commands.new_client') as new_client, \
                    mock.patch.object(subprocess, 'run') as write, \
                    mock.patch.object(subprocess, 'check_output',
                                      side_effect=[b'{"format":"luks"}', b'[]']) as read:
                self.assertIsNone(ceph.pull(target(), KEY, source(), source_encryption))

            new_client.assert_not_called()
            open_source.assert_called_once_with('imagestore', 10809, ['leaf'],
                                                'source-key' if source_encryption else None)
            self.assertEqual([mock.call('wrapped'), mock.call('wrapped')], channel.call_args_list)
            write.assert_called_once()
            command = write.call_args.args[0]
            self.assertEqual([qemu_volume.QEMU_IMG, 'convert'], command[:2])
            self.assertEqual(['-f', 'raw', source_uri, '-O', 'luks', '-o', 'key-secret=luks_sec',
                              'rbd:pool/target:id=zstack:conf=/etc/ceph.conf'], command[command.index('-f'):])
            self.assertEqual([(qemu_volume.QEMU_IMG, 'info'), (qemu_volume.QEMU_IMG, 'map')],
                             [tuple(call.args[0][:2]) for call in read.call_args_list])

    def test_pull_grows_new_target_only_when_requested_size_exceeds_source(self):
        source_uri = 'nbd+unix:///top?socket=/tmp/source.sock'
        for requested in (2048, 4096, 8192):
            with self.subTest(size=requested), \
                    mock.patch.object(imagestore_nbd, '_imagestore_nbd_source',
                                      return_value=nullcontext(source_uri)), \
                    mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                    mock.patch.object(ceph, '_verified_state'), \
                    mock.patch.object(qemu_volume, 'image_size', return_value=4096), \
                    mock.patch.object(qemu_volume, 'convert_to_raw_luks') as convert, \
                    mock.patch.object(ceph, '_resize') as resize:
                self.assertIsNone(ceph.pull(target(size=requested), KEY, source(), None))

            convert.assert_called_once()
            if requested > 4096:
                resize.assert_called_once_with('pool/target', '/etc/ceph.conf', requested, 'wrapped')
            else:
                resize.assert_not_called()


if __name__ == '__main__':
    unittest.main()
