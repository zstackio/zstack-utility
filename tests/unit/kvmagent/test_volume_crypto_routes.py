import importlib
import json
import shutil
import subprocess
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from kvmagent.crypto import imagestore, qemu_volume, volume_http, volume_request
from kvmagent.plugins.volume_crypto_plugin import VolumeCryptoPlugin
from tests.unit.kvmagent.volume_crypto_fixtures import write_encryption_entry


KEY = write_encryption_entry('target-key', volume_format='raw')
SOURCE_KEY = write_encryption_entry('source-key', resource_type='ImageVO')
VM_KEY = {'resourceType': 'VolumeVO', 'cipher': 'luks', 'format': 'qcow2', 'keyVersion': 1,
          'secretUuid': 'data-secret'}
ROUTES = {
    'create': '/kvmhost/luks/create',
    'convert': '/kvmhost/luks/convert',
    'resize': '/kvmhost/luks/resize',
    'pull': '/kvmhost/imagestore/pull',
}


@pytest.fixture
def routes(monkeypatch):
    handlers = {}
    monkeypatch.setattr(volume_http.kvmagent, 'get_http_server',
                        lambda: Mock(register_async_uri=lambda path, handler: handlers.setdefault(path, handler)))
    VolumeCryptoPlugin().start()
    assert set(handlers) == set(ROUTES.values())
    return handlers


def request(path, target_exists):
    return {
        'target': {'resourceUuid': 'target', 'primaryStorageUuid': 'ps', 'activePath': path,
                   'format': 'raw', 'size': 8 * 1024 * 1024, 'targetExists': target_exists},
        'source': {'resourceUuid': 'source', 'activePath': '/source', 'format': 'qcow2',
                   'backupStorageHostname': 'store', 'imageInstallPath': 'zstore://name/id'},
        'addons': {'volumeEncryption': {'target': KEY.copy(), 'source': SOURCE_KEY.copy()}},
    }


def call(routes, action, cmd):
    return json.loads(routes[ROUTES[action]]({volume_http.http.REQUEST_BODY: json.dumps(cmd)}))


@pytest.mark.parametrize('action', ROUTES)
@pytest.mark.parametrize('backend, path, exists', [
    (volume_http.ceph, 'rbd:pool/disk', False),
    (volume_http.zbs, 'cbd:pool/group/disk_zbs_:/etc/zbs/client.conf', True),
    (volume_http.file_volume, '/images/disk', False),
])
def test_registered_routes_dispatch_by_target_path(routes, monkeypatch, action, backend, path, exists):
    method = Mock(return_value=1234)
    monkeypatch.setattr(backend, action, method)
    cmd = request(path, exists or action == 'resize')
    rsp = call(routes, action, cmd)
    assert rsp['success'], rsp
    expected = ({'size': 1234} if action == 'resize' else {'actualSize': 1234, 'luksVerified': True})
    assert {key: value for key, value in rsp.items() if key not in ('success', 'error')} == expected
    target, encryption, *source = method.call_args.args
    assert (target.activePath, target.primaryStorageUuid, encryption) == (path, 'ps', KEY)
    if action in ('convert', 'pull'):
        assert (source[0].resourceUuid, source[1]) == ('source', SOURCE_KEY)
    else:
        assert not source


@pytest.mark.parametrize('requested, actual', [(True, False), (False, True)])
def test_rbd_rejects_target_existence_mismatch_before_writing(routes, monkeypatch, requested, actual):
    monkeypatch.setattr(volume_http.ceph, '_config', lambda uuid: '/ceph/' + uuid)
    exists = Mock(return_value=actual)
    monkeypatch.setattr(volume_http.ceph, '_rbd_exists', exists)
    write = Mock()
    monkeypatch.setattr(qemu_volume, 'create_raw_luks', write)
    rsp = call(routes, 'create', request('rbd:pool/disk', requested))
    assert not rsp['success']
    assert 'luksVerified' not in rsp
    exists.assert_called_once_with('pool/disk', '/ceph/ps')
    write.assert_not_called()


@pytest.mark.parametrize('entry, error', [
    ({'cipher': 'luks'}, 'encryptedDek'),
    ({'encryptedDek': 'key'}, 'cipher'),
    ({'cipher': 'qcow2', 'encryptedDek': 'key'}, 'cipher'),
    (None, 'volumeEncryption entry'),
])
def test_invalid_target_addon_cannot_fall_back_to_plain(routes, monkeypatch, entry, error):
    cmd = request('rbd:pool/disk', False)
    cmd['encryptedDek'] = 'obsolete-top-level-key'
    if entry is None:
        del cmd['addons']['volumeEncryption']['target']
    else:
        cmd['addons']['volumeEncryption']['target'] = entry
    write = Mock()
    monkeypatch.setattr(volume_http.ceph, 'create', write)
    rsp = call(routes, 'create', cmd)
    assert not rsp['success'] and error in rsp['error']
    write.assert_not_called()


def test_vm_addon_requires_secret_uuid_for_the_selected_volume():
    addons = {'volumeEncryption': {'root': KEY, 'data': VM_KEY}}
    command = {'addons': addons}
    assert volume_request.get_volume_encryption(command, 'missing', 'secretUuid') is None
    assert volume_request.get_volume_encryption(command, 'data', 'secretUuid')['secretUuid'] == 'data-secret'
    with pytest.raises(ValueError, match='secretUuid'):
        volume_request.get_volume_encryption(command, 'root', 'secretUuid')


@pytest.mark.parametrize('field', ['resourceType', 'format', 'keyProviderUuid', 'keyVersion', 'sealedForHostUuid'])
def test_write_routes_reject_missing_encryption_metadata(routes, monkeypatch, field):
    cmd = request('rbd:pool/disk', False)
    del cmd['addons']['volumeEncryption']['target'][field]
    write = Mock()
    monkeypatch.setattr(volume_http.ceph, 'create', write)
    rsp = call(routes, 'create', cmd)
    assert not rsp['success'] and field in rsp['error']
    write.assert_not_called()


@pytest.mark.parametrize('key_version', [1, 1.0])
def test_create_passes_integer_key_version_to_storage(routes, monkeypatch, key_version):
    cmd = request('rbd:pool/disk', False)
    cmd['addons']['volumeEncryption']['target']['keyVersion'] = key_version
    create = Mock(return_value=4096)
    monkeypatch.setattr(volume_http.ceph, 'create', create)

    rsp = call(routes, 'create', cmd)

    assert rsp['success'], rsp
    version = create.call_args.args[1]['keyVersion']
    assert type(version) is int and version == 1


@pytest.mark.parametrize('key_version', [1.5, True, '1', -1, -1.0])
def test_create_rejects_invalid_key_version_before_writing(routes, monkeypatch, key_version):
    cmd = request('rbd:pool/disk', False)
    cmd['addons']['volumeEncryption']['target']['keyVersion'] = key_version
    create = Mock()
    monkeypatch.setattr(volume_http.ceph, 'create', create)

    rsp = call(routes, 'create', cmd)

    assert not rsp['success'] and 'keyVersion' in rsp['error']
    create.assert_not_called()


@pytest.mark.parametrize('field', ['cipher', 'secretUuid', 'resourceType', 'format', 'keyVersion'])
def test_vm_addon_rejects_missing_encryption_metadata(field):
    entry = VM_KEY.copy()
    del entry[field]
    cmd = {'addons': {'volumeEncryption': {'data': entry}}}
    with pytest.raises(ValueError, match=field):
        volume_request.get_volume_encryption(cmd, 'data', 'secretUuid')


@pytest.mark.parametrize('nbd_fields', [
    {},
    {'backupStorageNbdPort': 10809},
    {'backupStorageNbdExportNames': ['leaf']},
])
def test_cbd_pull_rejects_missing_nbd_fields_before_accessing_storage(routes, monkeypatch, nbd_fields):
    cmd = request('cbd:pool/group/disk_zbs_:/etc/zbs/client.conf', True)
    cmd['source'].update(nbd_fields)
    target_probe = Mock()
    local_pull = Mock(return_value=nullcontext('/downloaded/source'))
    monkeypatch.setattr(volume_http.zbs, '_raw_info', target_probe)
    monkeypatch.setattr(volume_http.zbs, '_info', lambda _: {'format': 'luks'})
    monkeypatch.setattr(volume_http.zbs, '_verify', Mock(return_value=4096))
    monkeypatch.setattr(imagestore, 'local_pull_source', local_pull)
    monkeypatch.setattr(qemu_volume, 'luks_source_options', Mock(return_value='source-options'))
    monkeypatch.setattr(qemu_volume, 'convert_to_raw_luks', Mock())
    rsp = call(routes, 'pull', cmd)
    assert not rsp['success'] and 'ImageStore NBD source is required' in rsp['error']
    target_probe.assert_not_called()
    local_pull.assert_not_called()


def test_cbd_pull_with_contract_fields_writes_to_preallocated_active_path(routes, monkeypatch):
    path = 'cbd:pool/group/disk_zbs_:/etc/zbs/client.conf'
    cmd = request(path, True)
    cmd['source'].pop('activePath')
    cmd['source'].pop('format')
    cmd['source'].update(backupStorageNbdPort=10809, backupStorageNbdExportNames=['leaf'])
    monkeypatch.setattr(volume_http.zbs, '_raw_info', Mock())
    monkeypatch.setattr(volume_http.zbs, '_info', lambda _: {'format': 'luks'})
    monkeypatch.setattr(volume_http.zbs, '_verify', Mock(return_value=4096))
    source_uri = 'nbd+unix:///top?socket=/tmp/source.sock'
    open_source = Mock(return_value=nullcontext(source_uri))
    monkeypatch.setattr(volume_http.zbs, '_imagestore_nbd_source', open_source)
    convert = Mock()
    monkeypatch.setattr(qemu_volume, 'convert_to_raw_luks', convert)
    rsp = call(routes, 'pull', cmd)
    assert rsp['success'] and rsp['luksVerified']
    open_source.assert_called_once_with('store', 10809, ['leaf'], 'source-key')
    assert convert.call_args.args == (source_uri, 'raw', None, None, path, 'target-key')
    assert convert.call_args.kwargs['target_options'].endswith(path)


@pytest.mark.skipif(not all(shutil.which(tool) for tool in ('qemu-img', 'qemu-io')), reason='QEMU tools required')
@pytest.mark.parametrize('existing', [False, True])
def test_file_convert_reads_and_writes_with_distinct_keys(routes, monkeypatch, tmp_path, existing):
    src_key, dst_key = tmp_path / 'src-key', tmp_path / 'dst-key'
    src_key.write_bytes(b'file-convert-source-test-key')
    dst_key.write_bytes(b'file-convert-target-test-key')
    monkeypatch.setattr(qemu_volume.secret, 'luks_secret_channel',
                        lambda envelope: nullcontext(str({'source-key': src_key, 'target-key': dst_key}[envelope])))
    source, target = tmp_path / 'source', tmp_path / 'target'
    qemu_volume.create_raw_luks(str(source), 8 * 1024 * 1024, 'source-key')
    src_args = ['--object', 'secret,id=luks_sec,format=raw,file=%s' % src_key,
                '--image-opts', 'driver=luks,key-secret=luks_sec,file.filename=%s' % source]
    subprocess.check_call([qemu_volume.QEMU_IO, '-c', 'write -P 85 0 512', *src_args])
    if existing:
        qemu_volume.create_raw_luks(str(target), 8 * 1024 * 1024, 'target-key')
    cmd = request(str(target), existing)
    cmd['target'].pop('size')
    cmd['source'].update(activePath=str(source), format='raw')
    rsp = call(routes, 'convert', cmd)
    assert rsp['success'] and rsp['luksVerified']
    dst_args = ['--object', 'secret,id=luks_sec,format=raw,file=%s' % dst_key,
                '--image-opts', 'driver=luks,key-secret=luks_sec,file.filename=%s' % target]
    subprocess.check_call([qemu_volume.QEMU_IO, '-r', '-c', 'read -P 85 0 512', *dst_args])
    subprocess.check_call([qemu_volume.QEMU_IO, '-r', '-c', 'read -P 85 0 512', *src_args])


def test_cbd_rejects_unallocated_targets(routes, monkeypatch):
    probe = Mock()
    monkeypatch.setattr(volume_http.zbs, '_raw_info', probe)
    rsp = call(routes, 'create', request('cbd:pool/group/disk', False))
    assert not rsp['success'] and 'preallocation' in rsp['error']
    probe.assert_not_called()


def test_rbd_pull_writes_existing_volume_without_staging(routes, monkeypatch):
    ceph = volume_http.ceph
    cmd = request('rbd:pool/disk', True)
    client = Mock(ZSTORE_CLI_BIN='zstcli')
    client._parse_image_reference.return_value = ('name', 'id')
    client._build_registry_url.return_value = 'store:8000'
    imagestore = importlib.import_module('kvmagent.plugins.imagestore')
    monkeypatch.setattr(imagestore, 'ImageStoreClient', lambda: client)
    monkeypatch.setattr(ceph, '_config', lambda _: '/ceph.conf')
    monkeypatch.setattr(ceph, '_rbd_exists', lambda *args: True)
    verify, write, publish = Mock(), Mock(), Mock()
    monkeypatch.setattr(ceph, '_verified_state', verify)
    monkeypatch.setattr(ceph, 'run_checked', write)
    monkeypatch.setattr(ceph, '_rbd_rename', publish)
    monkeypatch.setattr(ceph, 'actual_size', lambda *args: 4096)
    rsp = call(routes, 'pull', cmd)
    assert rsp['success'] and rsp['luksVerified']
    assert '-precreated' in write.call_args.args[0]
    assert write.call_args.args[0][-2:] == ['ceph://pool/disk', 'name:id']
    assert verify.call_count == 2
    publish.assert_not_called()
