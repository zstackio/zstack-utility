import json
import logging
import subprocess
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock

from kvmagent.crypto.ceph import operations as ceph
from kvmagent.crypto import http_error, qemu_volume
from kvmagent.crypto.volume_request import EncryptionMode


KEY = dict(encryptedDek='wrapped', cipher='luks', keyVersion=1, keyProviderUuid='provider')


def target(path='rbd:pool/target', size=None):
    return SimpleNamespace(activePath=path, size=size, targetExists=False, primaryStorageUuid='ps-uuid')


def source(path='rbd:pool/source'):
    return SimpleNamespace(activePath=path, format='raw', imageInstallPath='zstore://name/id',
                           backupStorageHostname='imagestore')


class CephCryptoTest(unittest.TestCase):
    def setUp(self):
        client_conf = mock.patch.object(
            ceph.ceph_utils, 'get_ceph_client_conf',
            side_effect=lambda ps_uuid, manufacturer: (None, None,
                                                        None if manufacturer == 'xsky' else 'client.zstack'))
        client_conf.start()
        self.addCleanup(client_conf.stop)
        usage = mock.patch.object(ceph, 'actual_size', return_value=4096)
        usage.start()
        self.addCleanup(usage.stop)
        probe = mock.patch.object(qemu_volume, 'validate_plain_raw_source')
        probe.start()
        self.addCleanup(probe.stop)

    def test_rbd_probe_distinguishes_missing_image_from_permission_error(self):
        with mock.patch.object(ceph, '_rbd_command', return_value=['rbd', 'info', 'pool/image']), \
                mock.patch.object(ceph.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess(['rbd'], 2, stderr=b'No such file or directory')
            self.assertFalse(ceph._rbd_exists('pool/image', 'config'))
            run.return_value = subprocess.CompletedProcess(['rbd'], 13, stderr=b'Permission denied')
            with self.assertRaises(subprocess.CalledProcessError):
                ceph._rbd_exists('pool/image', 'config')

    def test_losing_publish_does_not_remove_the_concurrent_rbd(self):
        request_target = target(size=8 * 1024 * 1024)
        for operation, args in ((ceph.create, (request_target, KEY)),
                                (ceph.convert, (target(), KEY, source(), None))):
            with self.subTest(operation=operation.__name__), mock.patch.multiple(ceph, _config=mock.DEFAULT,
                    _uri=mock.DEFAULT, _rbd_exists=mock.DEFAULT, _rbd_rename=mock.DEFAULT,
                    _rbd_remove=mock.DEFAULT, _info=mock.DEFAULT, _verified_state=mock.DEFAULT) as backend:
                target_image = 'pool/target'
                images = {'pool/source': 'template'}
                backend['_uri'].side_effect = lambda image, config: image
                backend['_rbd_exists'].side_effect = lambda image, config: image in images
                backend['_rbd_remove'].side_effect = lambda image, config: images.pop(image)
                backend['_info'].return_value = {'format': 'raw'}

                def write(command):
                    image = command[-2] if command[1] == 'create' else command[-1]
                    images[target_image] = 'other request'
                    if image == target_image:
                        raise FileExistsError(target_image)
                    images[image] = 'this request'

                def publish(source, destination, config):
                    self.assertEqual(target_image, destination)
                    self.assertEqual('this request', images[source])
                    raise FileExistsError(destination)

                backend['_rbd_rename'].side_effect = publish
                with mock.patch.object(ceph.secret, 'luks_secret_channel', return_value=nullcontext('/tmp/test-secret')), \
                     mock.patch.object(qemu_volume, 'run_checked', side_effect=write):
                    with self.assertRaises(FileExistsError):
                        operation(*args)
                self.assertEqual({'pool/source': 'template', target_image: 'other request'}, images)

    def test_encrypted_clone_passes_snapshot_as_rbd_option(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
                mock.patch.object(ceph, '_username', return_value='client.zstack'), \
                mock.patch.object(ceph, '_rbd_exists', return_value=False), \
                mock.patch.object(ceph, '_verified_state'), \
                mock.patch.object(ceph, '_rbd_rename') as publish, \
                mock.patch.object(ceph.secret, 'luks_secret_channel', side_effect=nullcontext) as channel, \
                mock.patch.object(qemu_volume, 'run_checked') as convert:
            self.assertEqual(4096, ceph.convert(target(), KEY, source('rbd:pool/source@snap'),
                                                {'encryptedDek': 'source-key'}))
        args = convert.call_args.args[0]
        publish.assert_called_once_with(args[-1].split(':')[1], 'pool/target', '/etc/ceph.conf')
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
            self.assertEqual(['--id', 'zstack'], ceph._rbd_command('/var/lib/zstack/ceph/ps/ceph.conf')[3:])
        with mock.patch.object(ceph.ceph_utils, 'get_ceph_manufacturer', return_value='xsky'):
            self.assertNotIn(':id=', ceph._uri('pool/disk', '/var/lib/zstack/ceph/ps/ceph.conf'))

    def test_failed_clone_conversion_removes_only_new_target(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
             mock.patch.object(ceph, '_rbd_exists', side_effect=[False, True]):
            with mock.patch.object(ceph, '_info', return_value={'format': 'raw'}):
                with mock.patch.object(ceph.secret, 'luks_secret_channel') as channel:
                    channel.return_value.__enter__.return_value = '/tmp/secret'
                    with mock.patch.object(qemu_volume, 'run_checked', side_effect=RuntimeError('convert failed')):
                        with mock.patch.object(ceph, '_rbd_remove') as remove:
                            with self.assertRaisesRegex(RuntimeError, 'convert failed'):
                                ceph.convert(target(), KEY, source(), None)
        remove.assert_called_once()
        self.assertTrue(remove.call_args.args[0].startswith('pool/target-converting-'))

    def test_failed_conversion_format_verification_removes_new_target(self):
        with mock.patch.object(ceph, '_config', return_value='/etc/ceph.conf'), \
             mock.patch.object(ceph, '_rbd_exists', side_effect=[False, True]):
            with mock.patch.object(ceph, '_info', return_value={'format': 'raw'}):
                with mock.patch.object(ceph.secret, 'luks_secret_channel') as channel:
                    channel.return_value.__enter__.return_value = '/tmp/secret'
                    with mock.patch.object(qemu_volume, 'run_checked') as convert:
                        with mock.patch.object(ceph, '_rbd_remove') as remove:
                            with self.assertRaisesRegex(RuntimeError, 'format verification failed'):
                                ceph.convert(target(), KEY, source(), None)
        convert.assert_called_once()
        remove.assert_called_once_with(convert.call_args.args[0][-1].split(':')[1], '/etc/ceph.conf')

    def test_failed_create_key_verification_removes_new_target(self):
        with mock.patch.object(ceph.os.path, 'isfile', return_value=True):
            with mock.patch.object(ceph, '_rbd_exists', side_effect=[False, True]):
                with mock.patch.object(ceph, '_info', return_value={'format': 'luks'}):
                    with mock.patch.object(ceph.secret, 'luks_secret_channel') as channel:
                        channel.return_value.__enter__.return_value = '/tmp/secret'
                        with mock.patch.object(qemu_volume, 'run_checked') as create:
                            with mock.patch.object(ceph.subprocess, 'check_output', side_effect=RuntimeError('key verification failed')):
                                with mock.patch.object(ceph, '_rbd_remove') as remove:
                                    with self.assertRaisesRegex(RuntimeError, 'key verification failed'):
                                        ceph.create(target(size=8 * 1024 * 1024), KEY)
        create.assert_called_once()
        remove.assert_called_once_with(create.call_args.args[0][-2].split(':')[1], mock.ANY)

    def test_failed_clone_resize_cleans_the_staged_image_without_publishing(self):
        request_target = target(size=16 * 1024 * 1024)
        with mock.patch.multiple(ceph, _config=mock.DEFAULT, _rbd_exists=mock.DEFAULT,
                                 _resize=mock.DEFAULT, _rbd_rename=mock.DEFAULT, _rbd_remove=mock.DEFAULT) as backend, \
                mock.patch.object(qemu_volume, 'convert_to_raw_luks') as convert:
            backend['_config'].return_value = '/etc/ceph.conf'
            backend['_rbd_exists'].side_effect = [False, True]
            backend['_resize'].side_effect = RuntimeError('resize failed')
            with self.assertRaisesRegex(RuntimeError, 'resize failed'):
                ceph.convert(request_target, KEY, source(), None)

        staged_image = convert.call_args.args[4].split(':')[1]
        backend['_resize'].assert_called_once_with(staged_image, '/etc/ceph.conf', request_target.size, 'wrapped')
        backend['_rbd_remove'].assert_called_once_with(staged_image, '/etc/ceph.conf')
        backend['_rbd_rename'].assert_not_called()

    def test_stage_cleanup_failure_reports_owned_rbd_and_preserves_original_error(self):
        error = RuntimeError('private business detail')
        with mock.patch.object(ceph, '_rbd_exists', return_value=True), \
                mock.patch.object(ceph, '_rbd_remove', side_effect=OSError('private cleanup detail')) as remove, \
                mock.patch.object(http_error, 'logger', logging.getLogger('ceph-stage-test')), \
                self.assertLogs('ceph-stage-test', level='ERROR') as logs:
            with self.assertRaises(RuntimeError) as caught:
                with ceph._stage_rbd('pool/target', '/etc/ceph.conf') as temporary:
                    raise error

        self.assertIs(error, caught.exception)
        remove.assert_called_once_with(temporary, '/etc/ceph.conf')
        diagnostic, = logs.output
        for detail in ('rollback_unresolved', 'pool/target', temporary, '/etc/ceph.conf'):
            self.assertIn(detail, diagnostic)
        self.assertNotIn('private cleanup detail', diagnostic)

    def test_existing_target_is_never_removed(self):
        with mock.patch.object(ceph, '_rbd_exists', return_value=True):
            with mock.patch.object(ceph, '_rbd_remove') as remove:
                with mock.patch.object(qemu_volume, 'run_checked') as write:
                    with mock.patch.object(ceph.os.path, 'isfile', return_value=True):
                        with self.assertRaises(FileExistsError):
                            ceph.convert(target(), KEY, source(), None)
                        with self.assertRaises(FileExistsError):
                            ceph.create(target(size=8 * 1024 * 1024), KEY)
        write.assert_not_called()
        remove.assert_not_called()

    def test_missing_ceph_config_fails_before_any_qemu_write(self):
        with mock.patch.object(ceph.os.path, 'isfile', return_value=False):
            with mock.patch.object(qemu_volume, 'run_checked') as call:
                with self.assertRaises(FileNotFoundError):
                    ceph.create(target(size=8 * 1024 * 1024), KEY)
        call.assert_not_called()

    def test_source_equal_target_is_rejected_before_qemu_write(self):
        with mock.patch.object(ceph, '_config'), mock.patch.object(ceph, '_rbd_exists', return_value=False), \
                mock.patch.object(qemu_volume, 'run_checked') as call:
            with self.assertRaisesRegex(ValueError, 'must differ'):
                ceph.convert(target('rbd:pool/same'), KEY, source('rbd:pool/same'), None)
        call.assert_not_called()

    def test_encrypted_download_removes_both_json_files_after_failure(self):
        client = mock.Mock(ZSTORE_CLI_BIN='/usr/bin/zstcli', ZSTORE_DEF_PORT=8000)
        client._parse_image_reference.return_value = ('name', 'id')
        client._build_registry_url.return_value = 'imagestore:8000'
        paths = []

        def fail_pull(command, env):
            paths.extend([command[command.index(flag) + 1] for flag in
                          ('-target-encryption-json-file', '-encryption-json-file')])
            for path in paths:
                with open(path) as stream:
                    self.assertIn('wrapped', stream.read())
            self.assertNotIn('wrapped', ' '.join(command))
            raise subprocess.CalledProcessError(1, command)

        with mock.patch.object(ceph.os.path, 'isfile', return_value=True), \
                mock.patch.object(ceph, '_rbd_exists', return_value=False):
            with mock.patch.object(ceph, 'run_checked', side_effect=fail_pull), \
                    mock.patch('kvmagent.plugins.imagestore.ImageStoreClient', return_value=client):
                with self.assertRaises(subprocess.CalledProcessError):
                    ceph.pull(target(), KEY, source(), KEY)
        self.assertEqual(2, len(paths))
        self.assertTrue(all(not ceph.os.path.exists(path) for path in paths))

    def test_download_publishes_only_verified_image_and_cleans_owned_resources(self):
        unlink = ceph.os.unlink
        for source_encrypted in (False, True):
            for outcome in ('success', 'pull_failed', 'json_cleanup_failed', 'pull_and_cleanup_failed', 'format_failed',
                            'key_failed', 'existing', 'concurrent'):
                with self.subTest(source_encrypted=source_encrypted, outcome=outcome), \
                        mock.patch.multiple(ceph, _config=mock.DEFAULT, _rbd_exists=mock.DEFAULT,
                                            _rbd_remove=mock.DEFAULT, _rbd_rename=mock.DEFAULT,
                                            _info=mock.DEFAULT) as backend:
                    request_target = target()
                    target_image = 'pool/target'
                    original_target = vars(request_target).copy()
                    images = {'pool/source': 'source data'}
                    if outcome == 'existing':
                        images[target_image] = 'other request'
                    paths, verified = [], []
                    client = mock.Mock(ZSTORE_CLI_BIN='/usr/bin/zstcli', ZSTORE_DEF_PORT=8000)
                    client._parse_image_reference.return_value = ('name', 'id')
                    client._build_registry_url.return_value = 'imagestore:8000'
                    backend['_config'].return_value = '/etc/ceph.conf'
                    backend['_rbd_exists'].side_effect = lambda name, _: name in images
                    backend['_rbd_remove'].side_effect = lambda name, _: images.pop(name)
                    backend['_info'].side_effect = lambda name, _: {'format': images[name]}

                    cleanup_failed = outcome in ('json_cleanup_failed', 'pull_and_cleanup_failed')
                    succeeds = outcome in ('success', 'json_cleanup_failed')
                    pull_error = RuntimeError('pull interrupted after write')

                    def remove(path):
                        if cleanup_failed and path in paths:
                            raise PermissionError('wrapped ' + path)
                        unlink(path)

                    def pull(command, env):
                        install_path = command[command.index('-installpath') + 1]
                        self.assertTrue(install_path.startswith('ceph://pool/target-converting-'))
                        self.assertEqual('rbd:pool/target', request_target.activePath)
                        self.assertEqual('name:id', command[-1])
                        self.assertEqual('imagestore:8000', command[command.index('-url') + 1])
                        self.assertEqual(ceph.imagestore.KEY_AGENT_PROVIDER,
                                         command[command.index('-secret-channel-provider') + 1])
                        self.assertEqual('/etc/ceph.conf', env['CEPH_CONF'])
                        self.assertEqual('--conf /etc/ceph.conf', env['CEPH_ARGS'])
                        flags = ['-target-encryption-json-file']
                        if source_encrypted:
                            flags.append('-encryption-json-file')
                        else:
                            self.assertNotIn('-encryption-json-file', command)
                        for flag in flags:
                            path = command[command.index(flag) + 1]
                            paths.append(path)
                            if cleanup_failed:
                                self.addCleanup(unlink, path)
                            with open(path) as stream:
                                self.assertEqual(dict(encrypted=True, encryptedDek='wrapped',
                                                      keyProviderUuid='provider', keyVersion=1,
                                                      cipher='luks'), json.load(stream))
                        self.assertNotIn('wrapped', ' '.join(command))
                        images[ceph._image_path(install_path)] = 'raw' if outcome == 'format_failed' else 'luks'
                        if outcome in ('pull_failed', 'pull_and_cleanup_failed'):
                            raise pull_error

                    def check_key(command, **kwargs):
                        self.assertEqual('map', command[1])
                        options = dict(item.split('=', 1) for item in command[-1].split(','))
                        staged = options['file.pool'] + '/' + options['file.image']
                        self.assertEqual('luks', images[staged])
                        if outcome == 'key_failed':
                            raise RuntimeError('key verification failed')
                        verified.append(staged)
                        if outcome == 'concurrent':
                            images[target_image] = 'other request'
                        return b'[]'

                    def publish(staged, destination, _):
                        self.assertEqual([staged], verified)
                        self.assertEqual(target_image, destination)
                        if destination in images:
                            raise FileExistsError(destination)
                        images[destination] = images.pop(staged)

                    backend['_rbd_rename'].side_effect = publish
                    diagnostics = logging.getLogger('ceph-download-cleanup-test')
                    capture = self.assertLogs(diagnostics, level='ERROR') if cleanup_failed else nullcontext()
                    with capture as logs, \
                            mock.patch('kvmagent.plugins.imagestore.ImageStoreClient', return_value=client), \
                            mock.patch.object(http_error, 'logger', diagnostics), \
                            mock.patch.object(ceph.os, 'unlink', side_effect=remove), \
                            mock.patch.object(ceph, 'run_checked', side_effect=pull) as write, \
                            mock.patch.object(ceph.subprocess, 'check_output', side_effect=check_key), \
                            mock.patch.object(ceph.secret, 'luks_secret_channel',
                                              return_value=nullcontext('/tmp/secret')):
                        if succeeds:
                            self.assertTrue(ceph.pull(request_target, KEY, source(), KEY if source_encrypted else None))
                        else:
                            error = FileExistsError if outcome in ('existing', 'concurrent') else RuntimeError
                            with self.assertRaises(error) as failure:
                                ceph.pull(request_target, KEY, source(), KEY if source_encrypted else None)
                            if outcome in ('pull_failed', 'pull_and_cleanup_failed'):
                                self.assertIs(pull_error, failure.exception)
                    expected = {'pool/source': 'source data'}
                    if succeeds:
                        expected[target_image] = 'luks'
                    elif outcome in ('existing', 'concurrent'):
                        expected[target_image] = 'other request'
                    self.assertEqual(expected, images)
                    self.assertEqual(original_target, vars(request_target))
                    self.assertTrue(all(ceph.os.path.exists(path) == cleanup_failed for path in paths))
                    if cleanup_failed:
                        self.assertEqual(len(paths), sum('stage=unlink_sensitive_file' in row for row in logs.output))
                        self.assertNotIn('wrapped', '\n'.join(logs.output))
                        for path in paths:
                            self.assertNotIn(path, '\n'.join(logs.output))
                    if outcome == 'existing':
                        write.assert_not_called()
                        backend['_rbd_remove'].assert_not_called()
                    else:
                        self.assertEqual(2 if source_encrypted else 1, len(paths))


if __name__ == '__main__':
    unittest.main()
