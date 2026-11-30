import json
import logging
import os
import tempfile
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock

from kvmagent.crypto import http_error, imagestore_nbd, qemu_volume, volume_http
from kvmagent.crypto.zbs import operations as zbs
from tests.unit.kvmagent.volume_crypto_fixtures import write_encryption_entry
from zstacklib.utils import http, jsonobject


KEY = write_encryption_entry('d3JhcHBlZA==', volume_format='raw')
BARE_TARGET_PATH = 'cbd:physical/logical/target'
TARGET_PATH = BARE_TARGET_PATH + '_zbs_:/etc/zbs/client.conf'


def target(path=TARGET_PATH, size=None):
    return SimpleNamespace(activePath=path, size=size, targetExists=True, format='raw', resourceUuid='target')


def image_source(top_to_bottom_exports=('leaf',)):
    return SimpleNamespace(backupStorageHostname='imagestore', imageInstallPath='zstore://name/id',
                           backupStorageNbdPort=10809, backupStorageNbdExportNames=list(top_to_bottom_exports),
                           resourceUuid='source')


def request(destination, source=None):
    cmd = dict(target=vars(destination), addons={'volumeEncryption': {
        'target': KEY, 'source': write_encryption_entry(KEY['encryptedDek'], resource_type='ImageVO')}})
    if source:
        cmd['source'] = vars(source)
    return {http.REQUEST_BODY: jsonobject.dumps(cmd)}


class ZbsCryptoTest(unittest.TestCase):
    def test_initialize_cleanup_preserves_business_failure_and_logs_safely(self):
        real_unlink = os.unlink
        for stage in ('cryptsetup', 'convert', 'success'):
            with self.subTest(stage=stage):
                business_error = RuntimeError('wrapped /tmp/one-shot-secret')
                cleanup_error = OSError('wrapped /tmp/one-shot-secret')
                commands = []

                def run(command, **kwargs):
                    commands.append(command)
                    if stage == 'cryptsetup' or (stage == 'convert' and command[1] == 'convert'):
                        raise business_error

                try:
                    with tempfile.NamedTemporaryFile() as key_file, \
                            mock.patch.object(zbs.secret, 'luks_secret_channel',
                                              return_value=nullcontext(key_file.name)), \
                            mock.patch.object(qemu_volume, 'run_checked', side_effect=run), \
                            mock.patch.object(zbs, '_verify') as verify, \
                            mock.patch.object(os, 'unlink', side_effect=cleanup_error) as unlink, \
                            mock.patch.object(http_error, 'logger', logging.getLogger('zbs-initialize-test')), \
                            self.assertLogs('zbs-initialize-test', level='ERROR') as logs:
                        with self.assertRaises(Exception) as raised:
                            zbs.initialize_existing_luks('cbd:physical/logical/volume', 4096, 'wrapped')
                        self.assertIs(cleanup_error if stage == 'success' else business_error, raised.exception)
                        unlink.assert_called_once_with(commands[0][-1])
                        verify.assert_not_called()
                    self.assertIn('stage=temporary_file_cleanup', '\n'.join(logs.output))
                    self.assertNotIn('wrapped', '\n'.join(logs.output))
                    self.assertNotIn('/tmp/one-shot-secret', '\n'.join(logs.output))
                finally:
                    if commands and os.path.exists(commands[0][-1]):
                        real_unlink(commands[0][-1])

    def test_public_format_query_preserves_luks_detection(self):
        for image_format, path, expected in (
                ('luks', BARE_TARGET_PATH, TARGET_PATH),
                ('raw', TARGET_PATH, TARGET_PATH),
                ('raw', BARE_TARGET_PATH + '_custom_:/etc/zbs/alternate.conf',
                 BARE_TARGET_PATH + '_custom_:/etc/zbs/alternate.conf')):
            with self.subTest(image_format=image_format, path=path):
                with mock.patch.object(zbs, '_info', return_value={'format': image_format}) as info:
                    self.assertEqual(image_format == 'luks', zbs.is_encrypted(path))
                info.assert_called_once_with(expected)

    def test_public_format_query_rejects_vhost_before_qemu_probe(self):
        with mock.patch.object(zbs, 'check_output') as probe:
            with self.assertRaisesRegex(ValueError, 'CBD'):
                zbs.is_encrypted('/var/run/zbs/vhost-volume.sock')
        probe.assert_not_called()

    def test_vhost_path_is_rejected_before_any_write(self):
        with self.assertRaisesRegex(ValueError, 'CBD'):
            zbs._cbd_open_path('/var/run/zbs/vhost-volume.sock')
        with self.assertRaisesRegex(ValueError, 'CBD'):
            zbs._cbd_open_path('cbd:pool/logical/volume@snapshot')

    def test_create_formats_local_luks1_header_then_copies_to_precreated_cbd(self):

        key = b'binary\nkey\x00suffix'

        def run(command, **kwargs):
            if command[1] == '-q':
                self.assertEqual(key, kwargs['stdin'].read())

        with tempfile.NamedTemporaryFile() as key_file, \
                mock.patch.object(zbs.lock, 'NamedLock', return_value=nullcontext(), create=True), \
                mock.patch.object(zbs, '_qemu_info', return_value={'format': 'raw'}), \
                mock.patch.object(zbs.secret, 'luks_secret_channel',
                                  return_value=nullcontext(key_file.name)), \
                mock.patch.object(qemu_volume, 'run_checked', side_effect=run) as call, \
                mock.patch.object(zbs, '_verify', return_value=4096):
            key_file.write(key)
            key_file.flush()
            self.assertEqual(4096, zbs.create(target(BARE_TARGET_PATH, size=8 * 1024 * 1024), KEY))
            commands = [item.args[0] for item in call.call_args_list]
            self.assertNotIn(key_file.name, commands[0])

        self.assertEqual('/usr/sbin/cryptsetup', commands[0][0])
        self.assertIn('--align-payload=16384', commands[0])
        self.assertEqual(['--key-file', '-'], commands[0][-3:-1])
        self.assertIn(TARGET_PATH, commands[1])
        self.assertNotIn('wrapped', str(commands))
        self.assertTrue(call.call_args_list[0].kwargs['stdin'].closed)
        self.assertFalse(os.path.exists(commands[0][-1]))

    def test_missing_secret_channel_does_not_leak_path_in_create_response(self):
        with tempfile.TemporaryDirectory() as workspace:
            missing_path = os.path.join(workspace, 'missing-channel')
            with mock.patch.object(zbs.lock, 'NamedLock', return_value=nullcontext(), create=True), \
                    mock.patch.object(zbs, '_qemu_info', return_value={'format': 'raw'}), \
                    mock.patch.object(zbs.secret, 'prepare_luks_secret_material_channel', return_value=missing_path) as prepare_channel, \
                    mock.patch.object(qemu_volume, 'run_checked') as run:
                rsp = volume_http.create(request(target(size=4096)))
        self.assertFalse(jsonobject.loads(rsp).success)
        self.assertNotIn(missing_path, rsp)
        prepare_channel.assert_called_once()
        run.assert_not_called()

    def test_clone_reads_resolved_snapshot_into_separate_target(self):
        bare_snapshot = 'cbd:physical/logical/source@17'
        expected_source = bare_snapshot + '_zbs_:/etc/zbs/client.conf'
        for encrypted, path in ((False, bare_snapshot), (True, expected_source)):
            source = SimpleNamespace(activePath=path, format='raw')
            with self.subTest(encrypted=encrypted), \
                    mock.patch.object(zbs, '_raw_info') as probe, \
                    mock.patch.object(zbs, '_info', return_value={'format': 'raw'}), \
                    mock.patch.object(zbs, 'initialize_existing_luks') as initialize, \
                    mock.patch.object(zbs, '_verify', return_value=1024), \
                    mock.patch.object(qemu_volume, 'image_size', return_value=4096), \
                    mock.patch.object(qemu_volume, 'validate_plain_raw_source'), \
                    mock.patch.object(qemu_volume, 'run_checked') as convert, \
                    mock.patch.object(zbs.secret, 'luks_secret_channel', side_effect=nullcontext):
                self.assertEqual(1024, zbs.convert(target(), KEY, source, KEY if encrypted else None))
                probe.assert_called_once_with(TARGET_PATH)
                initialize.assert_called_once_with(TARGET_PATH, 4096, KEY['encryptedDek'])
                command = convert.call_args.args[0]
                self.assertIn('-n', command)
                self.assertIn('file.filename=%s' % TARGET_PATH, command[-1])
                if encrypted:
                    self.assertIn('file.filename=%s' % expected_source, command[command.index('--image-opts') + 1])
                else:
                    self.assertIn(expected_source, command)

    def test_clone_rejects_unresolved_source_and_any_snapshot_target(self):
        with mock.patch.object(zbs, 'check_output') as probe:
            for source, destination in (('source@snapshot-name', 'target'),
                                        ('source@17_label_zbs_:/etc/zbs/client.conf', 'target'),
                                        ('source', 'target@17'),
                                        ('source', 'target@17_custom_:/etc/zbs/alternate.conf')):
                with self.subTest(source=source, target=destination):
                    with self.assertRaisesRegex(ValueError, 'resolved CBD path'):
                        zbs.convert(target('cbd:physical/logical/' + destination), KEY,
                                    SimpleNamespace(activePath='cbd:physical/logical/' + source, format='raw'), None)
            with self.assertRaisesRegex(ValueError, 'resolved CBD path'):
                zbs.is_encrypted('cbd:physical/logical/source@17')
        probe.assert_not_called()

    def test_pull_prepares_target_for_larger_of_source_and_requested_capacity(self):
        source_uri = 'nbd+unix:///top?socket=/tmp/source.sock'
        mib = 1024 * 1024
        for image_format, current in (('raw', 0), ('luks', 8 * mib), ('luks', 16 * mib)):
            for requested in (8 * mib, 16 * mib):
                with self.subTest(image_format=image_format, current=current, requested=requested), \
                        mock.patch.object(imagestore_nbd, '_imagestore_nbd_source',
                                          return_value=nullcontext(source_uri)), \
                        mock.patch.object(zbs, '_raw_info'), \
                        mock.patch.object(zbs, '_info', return_value={'format': image_format}), \
                        mock.patch.object(zbs, '_open_info', return_value={'virtual-size': current}), \
                        mock.patch.object(zbs, '_verify', return_value=4096), \
                        mock.patch.object(qemu_volume, 'image_size',
                                          return_value=(16 if requested == 8 * mib else 8) * mib), \
                        mock.patch.object(zbs, 'initialize_existing_luks') as initialize, \
                        mock.patch.object(zbs, '_resize_luks') as resize, \
                        mock.patch.object(qemu_volume, 'convert_to_raw_luks') as write:
                    calls = mock.Mock()
                    calls.attach_mock(initialize, 'initialize')
                    calls.attach_mock(resize, 'resize')
                    calls.attach_mock(write, 'write')
                    self.assertEqual(4096, zbs.pull(target(size=requested), KEY, image_source(), None))
                    expected = ['write']
                    if image_format == 'raw':
                        initialize.assert_called_once_with(TARGET_PATH, 16 * mib, KEY['encryptedDek'])
                        expected.insert(0, 'initialize')
                    elif current < 16 * mib:
                        resize.assert_called_once_with(TARGET_PATH, 16 * mib, KEY['encryptedDek'])
                        expected.insert(0, 'resize')
                    self.assertEqual(expected, [call[0] for call in calls.mock_calls])

    def test_encrypted_nbd_chain_download_closes_qsd_and_removes_workspace(self):
        source = image_source(('leaf', 'base'))
        with mock.patch.object(zbs, '_verify', return_value=4096), \
                mock.patch.object(zbs, '_open_info', return_value={'virtual-size': 4096}), \
                mock.patch.object(qemu_volume, 'image_size', return_value=4096), \
                mock.patch.object(zbs, '_raw_info'), mock.patch.object(zbs, '_info', return_value={'format': 'luks'}):
            with mock.patch.object(zbs.secret, 'luks_secret_channel') as channel:
                channel.return_value.__enter__.return_value = '/tmp/one-shot-secret'
                with mock.patch.object(imagestore_nbd.subprocess, 'Popen') as popen:
                    popen.return_value.poll.return_value = None

                    def launch(command, stdout, **kwargs):
                        pidfile = command[command.index('--pidfile') + 1]
                        self.assertEqual(os.path.join(os.path.dirname(stdout.name), 'qsd.pid'), pidfile)
                        with open(pidfile, 'w') as pid:
                            pid.write('12345\n')
                        return popen.return_value

                    popen.side_effect = launch
                    with mock.patch.object(qemu_volume, 'run_checked') as call:
                        self.assertEqual(4096, zbs.pull(target(BARE_TARGET_PATH), KEY, source, KEY))
        daemon_command = popen.call_args.args[0]
        self.assertIn('secret,id=luks_sec,format=raw,file=/tmp/one-shot-secret', daemon_command)
        self.assertEqual(2, daemon_command.count('--blockdev') // 2)
        block_nodes = {}
        for index, option in enumerate(daemon_command):
            if option == '--blockdev':
                node = json.loads(daemon_command[index + 1])
                block_nodes[node['node-name']] = node
        qcow2_nodes = [node for node in block_nodes.values() if node['driver'] == 'qcow2']
        self.assertEqual(len(source.backupStorageNbdExportNames), len(qcow2_nodes))
        for node in qcow2_nodes:
            self.assertEqual({'format': 'luks', 'key-secret': 'luks_sec'}, node['encrypt'])
        top_export = json.loads(daemon_command[daemon_command.index('--export') + 1])
        top_node = block_nodes[top_export['node-name']]
        self.assertEqual(source.backupStorageNbdExportNames[0], block_nodes[top_node['file']]['export'])
        target_command = call.call_args.args[0]
        self.assertIn('--target-image-opts', target_command)
        self.assertIn('file.filename=%s' % TARGET_PATH, target_command[-1])
        self.assertIn('nbd+unix:///top?socket=', ' '.join(target_command))
        popen.return_value.terminate.assert_called_once()
        pidfile = daemon_command[daemon_command.index('--pidfile') + 1]
        self.assertFalse(os.path.exists(os.path.dirname(pidfile)))

    def test_nbd_source_waits_for_nonempty_pidfile_even_if_socket_exists(self):
        with mock.patch.object(imagestore_nbd, 'time') as clock, \
                mock.patch.object(imagestore_nbd.subprocess, 'Popen') as popen:
            clock.monotonic.side_effect = lambda: clock.sleep.call_count * 0.1
            popen.return_value.poll.return_value = None

            def launch(command, stdout, **kwargs):
                workspace = os.path.dirname(stdout.name)
                with open(os.path.join(workspace, 'source.sock'), 'w'):
                    pass
                pidfile = os.path.join(workspace, 'qsd.pid')

                def write_pidfile(_seconds):
                    with open(pidfile, 'w') as pid:
                        if clock.sleep.call_count == 2:
                            pid.write('12345\n')

                clock.sleep.side_effect = write_pidfile
                return popen.return_value

            popen.side_effect = launch
            with imagestore_nbd._imagestore_nbd_source('imagestore', 10809, ['leaf'], None) as uri:
                self.assertTrue(uri.startswith('nbd+unix:///top?socket='))
                self.assertEqual(2, clock.sleep.call_count)
            daemon_command = popen.call_args.args[0]
            block_nodes = [json.loads(daemon_command[index + 1])
                           for index, option in enumerate(daemon_command) if option == '--blockdev']
            qcow2_nodes = [node for node in block_nodes if node['driver'] == 'qcow2']
            self.assertEqual(1, len(qcow2_nodes))
            self.assertNotIn('encrypt', qcow2_nodes[0])

    def test_nbd_startup_allows_time_to_unlock_each_encrypted_backup_layer(self):
        exports = ['increment-2', 'increment-1', 'full']
        for envelope in (KEY['encryptedDek'], None):
            with self.subTest(encrypted=bool(envelope)), \
                    mock.patch.object(imagestore_nbd, 'time') as clock, \
                    mock.patch.object(zbs.secret, 'luks_secret_channel', return_value=nullcontext('/tmp/test-key')), \
                    mock.patch.object(imagestore_nbd.subprocess, 'Popen') as popen:
                clock.monotonic.side_effect = lambda: clock.sleep.call_count * 0.1
                popen.return_value.poll.return_value = None

                def pidfile_size(_path):
                    if clock.monotonic() < 25:
                        raise FileNotFoundError
                    return len('12345\n')

                with mock.patch.object(imagestore_nbd.os.path, 'getsize', side_effect=pidfile_size):
                    source = imagestore_nbd._imagestore_nbd_source('imagestore', 10809, exports, envelope)
                    if envelope:
                        with source as uri:
                            self.assertIn('nbd+unix:///top', uri)
                    else:
                        with self.assertRaisesRegex(imagestore_nbd.QsdStartupError, 'qsd_startup_timeout'), source:
                            self.fail('an unresponsive plain source must time out')
                        self.assertAlmostEqual(10, clock.monotonic(), delta=0.1)
                popen.return_value.terminate.assert_called_once()
                self.assertFalse(os.path.exists(os.path.dirname(popen.call_args.kwargs['stdout'].name)))

    def test_nbd_teardown_preserves_business_errors_and_unreaped_workspace(self):
        source = image_source()
        real_rmtree = imagestore_nbd.shutil.rmtree
        for body in ('success', 'convert', 'verify'):
            for stage in ('normal', 'timeout', 'terminate', 'wait', 'kill', 'final_wait', 'final_timeout', 'rmtree', 'poll'):
                with self.subTest(body=body, stage=stage), \
                        mock.patch.object(zbs, '_verify', return_value=4096) as verify, \
                        mock.patch.object(zbs, '_open_info', return_value={'virtual-size': 4096}), \
                        mock.patch.object(qemu_volume, 'image_size', return_value=4096), \
                        mock.patch.object(zbs, '_raw_info'), \
                        mock.patch.object(zbs, '_info', return_value={'format': 'luks'}), \
                        mock.patch.object(zbs.secret, 'luks_secret_channel') as channel, \
                        mock.patch.object(imagestore_nbd.subprocess, 'Popen') as popen, \
                        mock.patch.object(qemu_volume, 'run_checked') as convert, \
                        mock.patch.object(imagestore_nbd.shutil, 'rmtree', side_effect=real_rmtree) as remove, \
                        mock.patch.object(imagestore_nbd, 'logger', logging.getLogger(imagestore_nbd.__name__)), \
                        mock.patch.object(http_error, 'logger', logging.getLogger(imagestore_nbd.__name__)):
                    channel.return_value.__enter__.return_value = '/tmp/sensitive-channel'
                    process = popen.return_value
                    process.poll.return_value = None
                    process.pid = 12345
                    failure = OSError('wrapped /tmp/sensitive-channel cleanup failed')
                    business = RuntimeError('wrapped /tmp/sensitive-channel business failed')
                    timeout = imagestore_nbd.subprocess.TimeoutExpired(['qemu-storage-daemon', 'wrapped', '/tmp/sensitive-channel'], 10)
                    if stage == 'final_timeout':
                        failure = timeout
                    if stage in ('timeout', 'terminate', 'kill', 'final_wait', 'final_timeout'):
                        process.wait.side_effect = [timeout, failure if stage in ('final_wait', 'final_timeout') else 0]
                    if stage == 'wait':
                        process.wait.side_effect = [failure, 0]
                    if stage in ('terminate', 'kill', 'poll'):
                        getattr(process, stage).side_effect = failure
                    if stage == 'rmtree':
                        remove.side_effect = failure
                    if body == 'convert':
                        convert.side_effect = business
                    elif body == 'verify':
                        verify.side_effect = [4096, business]
                    workspaces = []

                    def launch(command, stdout, **kwargs):
                        workspace = os.path.dirname(stdout.name)
                        workspaces.append(workspace)
                        self.addCleanup(real_rmtree, workspace, ignore_errors=True)
                        stdout.write('QSD diagnostic output')
                        with open(os.path.join(workspace, 'qsd.pid'), 'w') as pid:
                            pid.write('12345\n')
                        return process

                    popen.side_effect = launch
                    expected = business if body != 'success' else (
                        None if stage in ('normal', 'timeout') else failure)
                    with mock.patch.object(logging.getLogger(imagestore_nbd.__name__), 'error') as logs:
                        if expected is None:
                            self.assertEqual(4096, zbs.pull(target(), KEY, source, None))
                        else:
                            with self.assertRaises(type(expected)) as raised:
                                zbs.pull(target(), KEY, source, None)
                            self.assertIs(expected, raised.exception)
                    retained = stage in ('final_wait', 'final_timeout', 'rmtree')
                    self.assertEqual(retained, os.path.exists(workspaces[0]))
                    if retained:
                        self.assertTrue(os.path.exists(os.path.join(workspaces[0], 'qsd.log')))
                    for call in process.wait.call_args_list:
                        self.assertEqual(mock.call(timeout=10), call)
                    if stage in ('timeout', 'terminate', 'wait', 'kill', 'final_wait', 'final_timeout'):
                        process.kill.assert_called_once_with()
                        self.assertEqual(2, process.wait.call_count)
                    if stage not in ('normal', 'timeout'):
                        self.assertTrue(logs.called)
                    messages = str(logs.call_args_list)
                    self.assertNotIn('wrapped', messages)
                    self.assertNotIn('/tmp/sensitive-channel', messages)
                    if stage in ('final_wait', 'final_timeout'):
                        self.assertIn(workspaces[0], messages)
                        self.assertIn('12345', messages)

    def test_nbd_startup_failure_is_diagnosed_before_workspace_cleanup(self):
        cases = (
            (b'Invalid password, cannot unlock any keyslot', 1, 'qsd_startup', 'source_key_rejected'),
            (b'Failed to connect to host: Connection refused', 2, 'qsd_startup', 'source_nbd_connection_failed'),
            (b'Image is not in qcow2 format', 3, 'qsd_startup', 'source_not_qcow2'),
            (b'Unrecognized error', 4, 'qsd_startup', 'unknown'),
            (b'', None, 'qsd_startup_timeout', 'unknown'),
        )
        for diagnostic, returncode, stage, reason in cases:
            with self.subTest(stage=stage, reason=reason), \
                    mock.patch.object(imagestore_nbd, 'logger', logging.getLogger(imagestore_nbd.__name__)), \
                    mock.patch.object(zbs, '_raw_info'), mock.patch.object(imagestore_nbd, 'time') as clock, \
                    mock.patch.object(zbs.secret, 'luks_secret_channel') as channel, \
                    mock.patch.object(imagestore_nbd.subprocess, 'Popen') as popen, \
                    mock.patch.object(qemu_volume, 'run_checked') as convert:
                channel.return_value.__enter__.return_value = '/tmp/sensitive-channel'
                clock.monotonic.side_effect = lambda: clock.sleep.call_count * 0.1
                popen.return_value.poll.return_value = returncode
                workspaces = []

                def launch(command, stdout, **kwargs):
                    stdout.write('x' * 4096 + ' /tmp/sensitive-channel wrapped: ' + diagnostic.decode())
                    workspace = os.path.dirname(stdout.name)
                    workspaces.append(workspace)
                    with open(os.path.join(workspace, 'source.sock'), 'w'):
                        pass
                    return popen.return_value

                popen.side_effect = launch
                with self.assertLogs(imagestore_nbd.__name__, level='ERROR') as logs:
                    rsp = jsonobject.loads(volume_http.pull(request(target(), image_source())))
                self.assertFalse(rsp.success)
                for message in (logs.output[0], rsp.error):
                    self.assertIn(stage, message)
                    self.assertIn('returncode=%s' % returncode, message)
                    self.assertIn('reason=%s' % reason, message)
                    self.assertNotIn('/tmp/sensitive-channel', message)
                    self.assertNotIn('wrapped', message)
                    self.assertNotIn('Connection refused', message)
                self.assertFalse(os.path.exists(workspaces[0]))
                if returncode is None:
                    self.assertAlmostEqual(20, clock.monotonic(), delta=0.1)
                    popen.return_value.terminate.assert_called_once()
                else:
                    clock.sleep.assert_not_called()
                convert.assert_not_called()


if __name__ == '__main__':
    unittest.main()
