import importlib.util
import json
import logging
import subprocess
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from kvmagent.crypto import http_error, imagestore, qemu_volume, secret, vm_xml, volume_http
from kvmagent.crypto.ceph import operations as ceph
from kvmagent.crypto.imagestore_extension import ImageStoreEncryptionExtension
from kvmagent.crypto.shared_block import operations as block
from kvmagent.crypto.zbs import operations as zbs
from tests.unit.kvmagent.volume_crypto_fixtures import write_encryption_entry


@pytest.mark.parametrize('verified', [None, True, False], ids=['plain', 'luks-verified', 'luks-unverified'])
def test_sharedblock_empty_volume_reports_luks_verification(configured_volume_extensions, monkeypatch, verified):
    from kvmagent.volume import plain_shared_block_driver

    plugin_path = Path(__file__).parents[3] / 'kvmagent/kvmagent/plugins/shared_block_plugin.py'
    spec = importlib.util.spec_from_file_location('shared_block_create_under_test', plugin_path)
    sharedblock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sharedblock)
    monkeypatch.setattr(sharedblock, 'time', time, raising=False)
    plugin = sharedblock.SharedBlockPlugin.__new__(sharedblock.SharedBlockPlugin)
    plugin.vgs_path_and_wwid = {}
    path = '/dev/vg/volume'
    size = 1024 * 1024
    create_lv, extend_lv = Mock(), Mock()
    monkeypatch.setattr(sharedblock, 'lvm', SimpleNamespace(
        lv_exists=lambda _: False, create_lv_from_cmd=create_lv, extend_lv=extend_lv,
        OperateLv=lambda *args, **kwargs: nullcontext(), get_vg_size=lambda _: (100, 50),
        get_lun_capacities_from_vg=lambda *args: [], get_lv_size=lambda _: size))
    create_plain, create_luks = Mock(), Mock()
    monkeypatch.setattr(sharedblock, 'linux', SimpleNamespace(qcow2_virtualsize=lambda _: size), raising=False)
    monkeypatch.setattr(plain_shared_block_driver, 'linux', SimpleNamespace(qcow2_create_with_option=create_plain))
    monkeypatch.setattr(secret, 'luks_secret_channel', lambda _: nullcontext('synthetic-channel'))
    monkeypatch.setattr(qemu_volume, 'create_encrypted_qcow2_block', create_luks)
    monkeypatch.setattr(qemu_volume, 'verify_luks_open', Mock(return_value=verified))
    monkeypatch.setattr(plugin, 'calc_qcow2_option', lambda *args: '')
    cmd = dict(installPath='sharedblock://vg/volume', volumeUuid='volume', vgUuid='vg',
               hostUuid='host', size=size, volumeFormat='qcow2')
    if verified is not None:
        cmd['addons'] = {'volumeEncryption': {'volume': write_encryption_entry('synthetic-envelope')}}
    response = json.loads(plugin.create_empty_volume({sharedblock.http.REQUEST_BODY: json.dumps(cmd)}))

    assert response['success'], response
    assert response['luksVerified'] is bool(verified)
    assert create_lv.call_args.args[:2] == (path, size)
    if verified is not None:
        extend_lv.assert_called_once_with(path, size + block.LUKS_HEADER_OVERHEAD, skip_if_sufficient=True)
        create_luks.assert_called_once_with(path, size, 'synthetic-channel', options='')
        create_plain.assert_not_called()
    else:
        extend_lv.assert_not_called()
        create_plain.assert_called_once_with(path, size, '', discard_on_metadata=False)
        create_luks.assert_not_called()


def test_sharedblock_encrypted_download_verifies_before_releasing_lv(configured_volume_extensions, monkeypatch):
    plugin_path = Path(__file__).parents[3] / 'kvmagent/kvmagent/plugins/shared_block_plugin.py'
    spec = importlib.util.spec_from_file_location('shared_block_download_under_test', plugin_path)
    sharedblock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sharedblock)
    plugin = sharedblock.SharedBlockPlugin.__new__(sharedblock.SharedBlockPlugin)
    events = []

    @contextmanager
    def read_lock(path, shared):
        assert path == '/dev/vg/image' and shared
        events.append('activate')
        yield
        events.append('release')

    def verify(path, encryption):
        assert events[-1] == 'activate', 'an inactive LV cannot be opened for LUKS verification'
        assert path == '/dev/vg/image'
        assert encryption['encryptedDek'] == 'synthetic-envelope'
        events.append('verify')
        return True

    plugin.imagestore_client = SimpleNamespace(image_info=lambda *_: None,
        download_from_imagestore=lambda *args, **kwargs: events.append('download'))
    monkeypatch.setattr(sharedblock.lvm, 'OperateLv', read_lock)
    monkeypatch.setattr(sharedblock, 'verify_download', verify)
    monkeypatch.setattr(plugin, 'do_active_lv', lambda *args: events.append(('final-lock', args)))
    cmd = dict(sourceImageUuid='image', primaryStorageInstallPath='sharedblock://vg/image',
               backupStorageInstallPath='zstore://image/version', hostname='store', concurrency=1, lockType=0,
               addons={'volumeEncryption': {'image': write_encryption_entry('synthetic-envelope',
                                                                            resource_type='ImageVO')}})
    response = json.loads(plugin.download_from_imagestore({sharedblock.http.REQUEST_BODY: json.dumps(cmd)}))

    assert response['success'] and response['luksVerified'], response
    assert events == ['download', 'activate', 'verify', 'release', ('final-lock', ('sharedblock://vg/image', 0, True))]


@pytest.mark.parametrize('scenario', ['success', 'convert-failed', 'target-exists', 'different-key'])
def test_sharedblock_backing_validates_before_allocating_and_rolls_back_owned_lv(
        configured_volume_extensions, monkeypatch, scenario):
    plugin_path = Path(__file__).parents[3] / 'kvmagent/kvmagent/plugins/shared_block_plugin.py'
    spec = importlib.util.spec_from_file_location('shared_block_backed_create_under_test', plugin_path)
    sharedblock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sharedblock)
    monkeypatch.setattr(sharedblock, 'time', time, raising=False)

    source, target = '/dev/vg/template', '/dev/vg/volume'
    source_size = 8 * 1024 * 1024
    allocation_size = source_size + block.LUKS_HEADER_OVERHEAD
    plain_info = {'format': 'qcow2', 'virtual-size': source_size}
    create_lv, extend_lv, delete_lv = Mock(), Mock(), Mock()

    @contextmanager
    def operate_lv(path, *, shared, delete_when_exception):
        assert path == target and not shared and delete_when_exception
        try:
            yield
        except RuntimeError:
            delete_lv(path)
            raise

    def write_volume(cmd, backing, install, size, options, info):
        assert (backing, install, size, info) == (source, target, source_size, plain_info)
        extend_lv.assert_called_once_with(target, allocation_size, skip_if_sufficient=True)
        if scenario == 'convert-failed':
            raise RuntimeError('conversion failed')
        return True

    monkeypatch.setattr(sharedblock, 'lvm', SimpleNamespace(
        lv_exists=lambda _: scenario == 'target-exists',
        RecursiveOperateLv=lambda *args, **kwargs: nullcontext(), OperateLv=operate_lv,
        create_lv_from_cmd=create_lv, extend_lv=extend_lv, get_lv_size=lambda _: allocation_size))
    monkeypatch.setattr(sharedblock, 'linux', SimpleNamespace(qcow2_get_virtual_size=lambda _: source_size),
                        raising=False)
    if scenario == 'different-key':
        monkeypatch.setattr(qemu_volume, 'iter_image_chain',
                            lambda path: iter([(path, {'format': 'qcow2', 'encrypted': True})]))
        monkeypatch.setattr(qemu_volume, 'verify_luks_open', lambda *_: False)
    else:
        monkeypatch.setattr(block, 'plain_backing_info', lambda cmd, path: plain_info)
    monkeypatch.setattr(block, 'create_with_backing', write_volume)
    plugin = sharedblock.SharedBlockPlugin.__new__(sharedblock.SharedBlockPlugin)
    cmd = SimpleNamespace(templatePathInCache='sharedblock://vg/template', installPath='sharedblock://vg/volume',
                          volumeUuid='volume', hostUuid='host', virtualSize=4096, provisioning=None,
                          kvmHostAddons=None,
                          addons={'volumeEncryption': {'volume': write_encryption_entry()}})

    if scenario == 'target-exists':
        with pytest.raises(FileExistsError):
            plugin.create_volume_with_backing(cmd)
        create_lv.assert_not_called()
    elif scenario == 'different-key':
        with pytest.raises(ValueError, match='backing is encrypted but does not use the same key as the target'):
            plugin.create_volume_with_backing(cmd)
        create_lv.assert_not_called()
    elif scenario == 'convert-failed':
        with pytest.raises(RuntimeError, match='conversion failed'):
            plugin.create_volume_with_backing(cmd)
        delete_lv.assert_called_once_with(target)
    else:
        assert plugin.create_volume_with_backing(cmd) == (source_size, allocation_size, True)
        assert create_lv.call_args.args[:2] == (target, allocation_size)
    if scenario != 'convert-failed':
        delete_lv.assert_not_called()


@pytest.mark.parametrize('encrypted_dek, overhead', [(None, 0), ('synthetic-envelope', block.LUKS_HEADER_OVERHEAD)])
@pytest.mark.parametrize('scenario', ['grow', 'force-grow', 'force-shrink', 'resize-failed', 'verify-failed',
                                      'retain-lv', 'live-shrink'])
def test_sharedblock_restore_resize_uses_selected_driver(configured_volume_extensions, monkeypatch, encrypted_dek,
                                                        overhead, scenario):
    from kvmagent.volume import plain_shared_block_driver

    plugin_path = Path(__file__).parents[3] / 'kvmagent/kvmagent/plugins/shared_block_plugin.py'
    spec = importlib.util.spec_from_file_location('shared_block_resize_under_test', plugin_path)
    sharedblock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sharedblock)
    plugin = sharedblock.SharedBlockPlugin.__new__(sharedblock.SharedBlockPlugin)
    path = '/dev/vg/volume'
    size = 1024 * 1024
    force = scenario != 'grow'
    live = scenario == 'live-shrink'
    current_capacity = 0 if scenario in ('grow', 'force-grow') else 64 * size
    image_end = 32 * size if scenario == 'retain-lv' else size
    events = Mock()
    resize_plain = events.resize_plain
    resize_luks = events.resize_luks
    if scenario == 'resize-failed':
        resize_plain.side_effect = resize_luks.side_effect = RuntimeError('resize failed')
    verify = Mock(return_value=scenario != 'verify-failed')
    events.get_img_fmt.return_value = 'qcow2'
    linux = SimpleNamespace(get_img_fmt=events.get_img_fmt, qcow2_virtualsize=lambda _: size,
                            qemu_img_resize=resize_plain)
    monkeypatch.setattr(sharedblock, 'linux', linux, raising=False)
    monkeypatch.setattr(plain_shared_block_driver, 'linux', linux)
    monkeypatch.setattr(sharedblock, 'lvm', SimpleNamespace(
        RecursiveOperateLv=lambda *args, **kwargs: nullcontext(), extend_lv_from_cmd=events.extend_lv,
        resize_lv=events.resize_lv, calcLvReservedSize=lambda allocation: allocation + 12 * size))
    lv = Mock()
    lv.seek.return_value = current_capacity
    events.open_lv.side_effect = lambda *_: nullcontext(lv)
    monkeypatch.setattr(sharedblock, 'open', events.open_lv, raising=False)
    monkeypatch.setattr(secret, 'luks_secret_channel', lambda _: nullcontext('synthetic-channel'))
    monkeypatch.setattr(qemu_volume, 'resize_with_secret', resize_luks)
    monkeypatch.setattr(qemu_volume, 'verify_luks_open', verify)
    events.encrypted_end.return_value = image_end
    monkeypatch.setattr(qemu_volume, 'image_end_offset_with_secret', events.encrypted_end)

    cmd = dict(installPath='sharedblock://vg/volume', size=size, volumeUuid='volume')
    if encrypted_dek:
        cmd['addons'] = {'volumeEncryption': {'volume': write_encryption_entry(encrypted_dek)}}
    if force:
        cmd.update(force=force, live=live)
    response = json.loads(plugin.resize_volume({sharedblock.http.REQUEST_BODY: json.dumps(cmd)}))

    if not encrypted_dek:
        expected = ['resize_lv' if force else 'extend_lv', 'get_img_fmt']
        if not live:
            expected.append('resize_plain')
    elif not force:
        expected = ['extend_lv', 'get_img_fmt', 'resize_luks']
    else:
        expected = ['get_img_fmt', 'open_lv'] + {
            'force-grow': ['resize_lv', 'resize_luks'],
            'force-shrink': ['resize_luks', 'encrypted_end', 'resize_lv'],
            'resize-failed': ['resize_luks'],
            'verify-failed': ['resize_luks'],
            'retain-lv': ['resize_luks', 'encrypted_end'],
            'live-shrink': [],
        }[scenario]
    assert [operation for operation, _, _ in events.mock_calls] == expected
    if scenario == 'resize-failed' or (encrypted_dek and (live or scenario == 'verify-failed')):
        assert not response['success'], response
        return
    assert response['success'], response
    assert response['size'] == size
    if scenario == 'grow':
        assert events.extend_lv.call_args.args[:2] == (path, size + overhead)
    if 'resize_lv' in expected:
        events.resize_lv.assert_called_once_with(path, size + overhead, True)
    if encrypted_dek:
        mode = qemu_volume.ResizeMode.ALLOW_SHRINK if force else qemu_volume.ResizeMode.GROW_ONLY
        resize_luks.assert_called_once_with(path, size, 'synthetic-channel', mode=mode)
        verify.assert_called_once()
        resize_plain.assert_not_called()
    elif not live:
        resize_plain.assert_called_once_with(path, size, 'qcow2', True if force else None)
        resize_luks.assert_not_called()


@pytest.mark.parametrize('mode', list(qemu_volume.ResizeMode))
def test_encrypted_qcow2_resize_passes_shrink_flag_only_when_allowed(monkeypatch, mode):
    resize = Mock()
    monkeypatch.setattr(qemu_volume, 'run_checked', resize)
    monkeypatch.setattr(qemu_volume, '_source_image_options', lambda _: 'driver=qcow2')

    qemu_volume.resize_with_secret('/dev/vg/volume', 1048576, 'synthetic-channel', mode=mode)

    command = resize.call_args.args[0]
    assert ('--shrink' in command) == (mode is qemu_volume.ResizeMode.ALLOW_SHRINK)


@pytest.mark.parametrize('backend, path', [(ceph, 'rbd:pool/image'), (zbs, 'cbd:pool/group/image')])
def test_crypto_http_reports_safe_diagnostics_and_preserves_response(backend, path, caplog, monkeypatch):
    monkeypatch.setattr(http_error, 'logger', logging.getLogger(__name__))
    channel = '/tmp/synthetic-secret-channel'
    envelope = 'synthetic-request-envelope'
    stderr = 'synthetic-private-stderr'

    def backend_failure(*_):
        raise subprocess.CalledProcessError(
            17, ['/usr/bin/qemu-io', '--object', 'secret,id=luks_sec,file=' + channel],
            stderr='No space left on device: ' + stderr + ' ' + channel)

    req = {volume_http.http.REQUEST_BODY: json.dumps({
        'target': {'activePath': path, 'resourceUuid': 'volume', 'targetExists': False, 'size': 4096, 'format': 'raw'},
        'addons': {'volumeEncryption': {'volume': write_encryption_entry(envelope, volume_format='raw')}},
    })}
    with patch.object(backend, 'create', backend_failure):
        result = json.loads(volume_http.create(req))

    assert result == {'success': False, 'error': 'execute: qemu-io failed (exit code 17)'}
    diagnostic = caplog.text
    assert all(value in diagnostic for value in
               ('volume_crypto.create', 'stage=execute', 'backend_failure', 'CalledProcessError',
                'returncode=17', 'tool=qemu-io'))
    assert all(value not in diagnostic + str(result) for value in (channel, envelope, stderr))


@pytest.mark.parametrize('error', [ValueError('invalid request'), FileNotFoundError('missing volume')])
def test_crypto_http_preserves_safe_validation_errors(error):
    assert http_error.response_error('execute', error, (ValueError, FileNotFoundError)) == str(error)


@pytest.mark.parametrize('argv, stderr, expected', [
    (['/usr/bin/rbd', '--conf', 'private-config', '--id', 'private-client', 'rm', 'private-image'],
     b'image is still being used private-stderr', ('tool=rbd', 'action=rm')),
    (['/usr/bin/rbd', '--conf', 'private-config', 'info', 'private-image'],
     'error reading configuration file private-stderr', ('tool=rbd', 'action=info')),
    (['/usr/bin/qemu-img', 'convert', 'private-image'],
     "unrecognized option '--private-stderr'", ('tool=qemu-img', 'action=convert')),
    (['/usr/bin/qemu-img', 'resize', 'private-image'],
     'unmatched failure private-stderr', ('tool=qemu-img', 'action=resize')),
    (['/tmp/private-binary', 'private-action'], None,
     ('tool=unknown', 'action=unknown')),
])
def test_crypto_logs_tool_and_action_without_exposing_command_arguments(argv, stderr, expected, caplog, monkeypatch):
    monkeypatch.setattr(http_error, 'logger', logging.getLogger(__name__))
    http_error.log_failure('crypto_test', 'execute', subprocess.CalledProcessError(1, argv, stderr=stderr))
    assert all(field in caplog.text for field in expected)
    assert 'private-' not in caplog.text


@pytest.mark.parametrize('failed_tool, action, status, expected', [
    ('qemu-img', 'create', 1, 'qemu-img create failed (exit code 1)'),
    ('qemu-io', '-r', -6, 'qemu-io failed (signal 6)'),
])
def test_encrypted_create_failure_is_safe_before_replyerror(tmp_path, failed_tool, action, status, expected):
    from kvmagent.crypto.file_volume.driver import LuksFileVolumeDriver

    channel = '/tmp/synthetic-secret-channel'
    target = tmp_path / 'target'
    cmd = SimpleNamespace(volumeUuid='volume', installUrl=str(target),
                          addons={'volumeEncryption': {'volume': write_encryption_entry('synthetic-envelope')}},
                          volumeFormat='qcow2', size=4096)

    def run(command, **kwargs):
        if command[0].endswith(failed_tool) and command[1] == action:
            raise subprocess.CalledProcessError(status, command, stderr='synthetic-private-stderr')
        Path(command[-2]).touch()

    with patch.object(secret, 'luks_secret_channel', return_value=nullcontext(channel)), \
            patch.object(qemu_volume.subprocess, 'run', side_effect=run), \
            patch.object(qemu_volume, 'is_luks_encrypted_image', return_value=True), \
            patch.object(qemu_volume, '_source_image_options', return_value='synthetic-options'):
        with pytest.raises(subprocess.CalledProcessError) as raised:
            LuksFileVolumeDriver(cmd).create_empty()

    error = raised.value
    assert str(error) == expected
    assert channel not in repr(error)
    assert error.stderr is None and error.__suppress_context__
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('rows, expected', [
    ([{'name': 'volume', 'used_size': 4096}], 4096),
    ([{'name': 'volume', 'snapshot': 'snap', 'used_size': 4096},
      {'name': 'volume', 'used_size': 8192}], 12288),
    ([{'name': 'volume', 'used_size': 0}], 0),
    ([], None),
])
def test_ceph_actual_size_reads_and_sums_rbd_du_usage(rows, expected):
    with patch.object(ceph, '_config', return_value='/tmp/ceph.conf'), \
         patch.object(ceph, '_rbd_command', return_value=['rbd', 'du']), \
         patch.object(ceph.subprocess, 'check_output', return_value=json.dumps({'images': rows}).encode()):
        assert ceph.actual_size('pool/volume', '/tmp/ceph.conf') == expected


@pytest.mark.parametrize('failure', [subprocess.CalledProcessError(5, ['rbd', 'synthetic-private-argument']),
                                     ValueError('synthetic-private-json')])
def test_ceph_actual_size_failure_reports_diagnostics_without_changing_unknown_size(failure, caplog, monkeypatch):
    monkeypatch.setattr(http_error, 'logger', logging.getLogger(__name__))
    with patch.object(ceph, '_config', return_value='/tmp/ceph.conf'), \
         patch.object(ceph, '_rbd_command', return_value=['rbd', 'du']), \
         patch.object(ceph.subprocess, 'check_output', side_effect=failure):
        assert ceph.actual_size('pool/volume', '/tmp/ceph.conf') is None
    assert 'ceph.actual_size' in caplog.text
    assert 'stage=rbd_du' in caplog.text
    if isinstance(failure, subprocess.CalledProcessError):
        assert 'returncode=5 tool=rbd' in caplog.text
    else:
        assert 'exception=ValueError' in caplog.text
    assert 'synthetic-private' not in caplog.text


@pytest.mark.parametrize('bad_path', ['cbd:pool,invalid/namespace/volume',
                                      'cbd:pool/namespace,invalid/volume',
                                      'cbd:pool/namespace/volume,invalid'])
def test_cbd_clone_rejects_option_separator_before_probing_target(bad_path):
    target = SimpleNamespace(activePath=bad_path, targetExists=True)
    source = SimpleNamespace(activePath='cbd:pool/namespace/source@17', format='raw')
    with patch.object(zbs, 'check_output') as probe, \
         patch.object(zbs, 'initialize_existing_luks') as initialize:
        with pytest.raises(ValueError, match='CBD active path'):
            zbs.convert(target, {'encryptedDek': 'synthetic'}, source, None)
    probe.assert_not_called()
    initialize.assert_not_called()


@pytest.mark.parametrize('scenario', ['plain', 'encrypted', 'mixed'])
def test_backing_probes_reuse_metadata_and_preserve_encrypted_layers(scenario):
    layers = {'/top': {'format': 'qcow2'}}
    expected_encryption = [False]
    if scenario == 'encrypted':
        layers['/top']['encrypted'] = True
        expected_encryption = [True]
    elif scenario == 'mixed':
        layers['/top']['full-backing-filename'] = '/encrypted'
        layers['/encrypted'] = {'format': 'qcow2', 'full-backing-filename': '/base',
                                'format-specific': {'data': {'encrypt': {'format': 'luks'}}}}
        layers['/base'] = {'format': 'qcow2'}
        expected_encryption = [False, True, False]

    def metadata(command, **kwargs):
        if '--backing-chain' in command:
            return json.dumps(list(layers.values())).encode()
        return json.dumps(layers[command[-1]]).encode()

    with patch.object(qemu_volume.subprocess, 'check_output', side_effect=metadata) as probe:
        assert [encrypted for _, _, encrypted in vm_xml._file_chain('/top')] == expected_encryption
        assert probe.call_count == 1 and '--backing-chain' in probe.call_args.args[0]
        probe.reset_mock()
        options = qemu_volume._source_image_options('/top')
        assert probe.call_count == 1 and '--backing-chain' in probe.call_args.args[0]
        if scenario == 'mixed':
            assert 'backing.encrypt.key-secret=luks_sec' in options.split(',')
            assert 'encrypt.key-secret=luks_sec' not in options.split(',')
        else:
            assert bool(options) == (scenario == 'encrypted')


@pytest.mark.parametrize('stderr', [
    b'Permission denied', b'Input/output error', b'',
    b"unrecognized option '--backing-chain'",
    b"Parameter 'encrypt.key-secret' is required for cipher",
])
def test_chain_probe_returns_the_batch_failure_without_repeated_queries(stderr):
    error = subprocess.CalledProcessError(1, [qemu_volume.QEMU_IMG, 'info'], stderr=stderr)
    with patch.object(qemu_volume.subprocess, 'check_output', side_effect=error) as probe:
        with pytest.raises(subprocess.CalledProcessError) as exc:
            list(qemu_volume.iter_image_chain('/top'))
    assert str(exc.value) == 'qemu-img info failed (exit code 1)'
    assert exc.value.stderr is None
    probe.assert_called_once()


def test_chain_probe_does_not_silently_accept_incomplete_batch_results():
    batch = b'[{"format":"qcow2","full-backing-filename":"/base"}]'
    with patch.object(qemu_volume.subprocess, 'check_output', return_value=batch) as probe:
        with pytest.raises(RuntimeError, match='incomplete'):
            list(qemu_volume.iter_image_chain('/top'))
    probe.assert_called_once()


@pytest.mark.skipif(not all(Path(tool).exists() for tool in
                           (qemu_volume.QEMU_IMG, qemu_volume.QEMU_IO, '/usr/sbin/cryptsetup')),
                    reason='QEMU and cryptsetup are required')
def test_zbs_create_replay_preserves_luks_header_and_data(tmp_path, monkeypatch):
    target = tmp_path / 'preallocated-target'
    good_key = tmp_path / 'good-key'
    wrong_key = tmp_path / 'wrong-key'
    good_key.write_bytes(b'local-replay-test-key')
    wrong_key.write_bytes(b'different-local-test-key')
    cmd = SimpleNamespace(activePath=str(target), size=8 * 1024 * 1024, targetExists=True)
    with target.open('wb') as image:
        image.truncate(cmd.size + qemu_volume.LUKS_PAYLOAD_OFFSET)
    monkeypatch.setattr(zbs, '_validate_path', lambda _: None)
    luks_options = zbs._luks_options
    monkeypatch.setattr(zbs, '_luks_options', lambda path: luks_options(path).replace('file.driver=cbd', 'file.driver=file'))
    monkeypatch.setattr(zbs.secret, 'luks_secret_channel', nullcontext)
    # Seed the local file directly so replay coverage is independent of CBD initialization options.
    subprocess.check_call(['/usr/sbin/cryptsetup', '-q', 'luksFormat', '--type', 'luks1',
                           '--batch-mode', '--align-payload=%d' % (qemu_volume.LUKS_PAYLOAD_OFFSET // 512),
                           '--key-file', str(good_key), str(target)])
    with patch('zstacklib.utils.lock.NamedLock', return_value=threading.RLock(), create=True), \
            patch.object(zbs, 'initialize_existing_luks') as initialize:
        io = [qemu_volume.QEMU_IO, '--object', 'secret,id=luks_sec,format=raw,file=%s' % good_key,
              '--image-opts', 'driver=luks,key-secret=luks_sec,file.filename=%s' % target]
        subprocess.check_call(io + ['-c', 'write -P 85 0 512'])
        zbs.create(cmd, {'encryptedDek': str(good_key)})
        subprocess.check_call(io + ['-c', 'read -P 85 0 512'])

        with pytest.raises(subprocess.CalledProcessError):
            zbs.create(cmd, {'encryptedDek': str(wrong_key)})
        larger_size = SimpleNamespace(**dict(vars(cmd), size=cmd.size * 2))
        with pytest.raises(RuntimeError, match='capacity'):
            zbs.create(larger_size, {'encryptedDek': str(good_key)})
        subprocess.check_call(io + ['-c', 'read -P 85 0 512'])
        initialize.assert_not_called()


@pytest.mark.parametrize('artifact', ['secret', 'staged_json', 'command_json'])
@pytest.mark.parametrize('business_fails', [True, False])
def test_sensitive_cleanup_preserves_business_result(tmp_path, monkeypatch, caplog, artifact, business_fails):
    private_path = str(tmp_path / 'private-test-channel')
    envelope = 'synthetic-private-envelope'
    monkeypatch.setattr(http_error, 'logger', logging.getLogger(__name__))
    monkeypatch.setattr(secret, 'prepare_luks_secret_material_channel', lambda _: private_path)
    monkeypatch.setattr(imagestore.tempfile, 'tempdir', str(tmp_path))
    error = RuntimeError('synthetic operation error')

    if artifact == 'secret':
        manager = secret.luks_secret_channel(envelope)
    elif artifact == 'staged_json':
        manager = imagestore.temporary_json({'encryptedDek': envelope})
    else:
        manager = ImageStoreEncryptionExtension.prepare_image_add_command(
            'zstcli add', {'ImageStoreEncryption': {'encryptedDek': envelope}}, None)

    def execute():
        with manager:
            if business_fails:
                raise error

    with patch.object(secret.os, 'unlink', side_effect=PermissionError(private_path)) as unlink:
        if business_fails:
            with pytest.raises(RuntimeError) as caught:
                execute()
            assert caught.value is error
        else:
            execute()
        unlink.assert_called_once()
    assert 'stage=unlink_sensitive_file' in caplog.text
    assert private_path not in caplog.text and envelope not in caplog.text
    assert str(unlink.call_args.args[0]) not in caplog.text
