import ast
import errno
import functools
import json
import pprint
import shlex
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def ceph():
    # Load the actual handlers and response wrapper without importing the Python 2 Ceph bindings.
    path = Path(__file__).resolve().parents[3] / 'cephprimarystorage/cephprimarystorage/cephagent.py'
    tree = ast.parse(path.read_bytes())
    agent = next(node for node in tree.body if getattr(node, 'name', None) == 'CephAgent')
    methods = {'_normalize_install_path', '_rbd_exists', 'check_bits', 'download_from_remote_target',
               '_ensure_existing_volume_has_no_snapshot'}
    agent.body = [node for node in agent.body if getattr(node, 'name', None) in methods]
    agent.bases = []
    names = {'AgentResponse', 'CheckIsBitsExistingRsp', 'DownloadBitsFromRemoteTargetRsp', 'replyerror', 'CephAgent'}
    tree.body = [node for node in tree.body if getattr(node, 'name', None) in names]
    shell = Mock()
    info = shell.ShellCmd.return_value
    info.return_code = errno.ENOENT
    remote = Mock()
    scope = dict(errno=errno, functools=functools, traceback=traceback, pprint=pprint, logger=Mock(),
                 linux=SimpleNamespace(shellquote=shlex.quote), shell=shell, remotetarget=remote,
                 http=SimpleNamespace(REQUEST_BODY='body'),
                 jsonobject=SimpleNamespace(loads=lambda body: SimpleNamespace(**json.loads(body)),
                                            dumps=lambda rsp: json.dumps(vars(rsp))))
    exec(compile(tree, str(path), 'exec'), scope)
    handler = scope['CephAgent']()
    handler._get_snapshots = Mock(return_value=[])
    handler._get_watcher = Mock(return_value=None)
    handler._get_file_size = Mock(return_value=2048)
    driver = Mock()
    handler.get_driver = Mock(return_value=driver)

    def download(name='vol-001'):
        body = dict(remoteTargetUri='nbd://source/export', primaryStorageInstallPath='ceph://pool/' + name)
        return json.loads(handler.download_from_remote_target({'body': json.dumps(body)}))

    return SimpleNamespace(agent=handler, info=info, target=remote.get_remote_target_from_uri.return_value,
                           resolve=remote.get_remote_target_from_uri, delete=driver.do_deletion, download=download)


@pytest.mark.parametrize('rc,existing', [(0, True), (errno.ENOENT, False), (errno.EACCES, None)])
def test_check_bits(ceph, rc, existing):
    ceph.info.return_code = rc
    ceph.info.raise_error.side_effect = RuntimeError('permission denied')
    rsp = json.loads(ceph.agent.check_bits({'body': json.dumps({'installPath': 'ceph://pool/vol-001'})}))
    if existing is None:
        assert not rsp['success'] and rsp['error'] == 'permission denied'
    else:
        assert rsp['success'] and rsp['existing'] is existing


@pytest.mark.parametrize('name', ['image-001', 'data-volume-001'])
def test_existing_target_is_preserved(ceph, name):
    ceph.info.return_code = 0
    rsp = ceph.download(name)
    assert not rsp['success'] and rsp['error'] == 'File exists: pool/' + name
    ceph.target.download.assert_not_called()
    ceph.delete.assert_not_called()


@pytest.mark.parametrize('name', ['image-001', 'data-volume-001'])
def test_successful_download(ceph, name):
    rsp = ceph.download(name)
    assert rsp['success'] and rsp['diskSize'] == 2048
    ceph.target.download.assert_called_once_with('rbd:pool/' + name)
    ceph.agent._get_snapshots.assert_not_called()
    ceph.delete.assert_not_called()


@pytest.mark.parametrize('name', ['image-001', 'data-volume-001'])
@pytest.mark.parametrize('error', ['NBD connection lost', 'Disk quota exceeded'])
def test_partial_target_is_removed(ceph, name, error):
    ceph.target.download.side_effect = RuntimeError(error)
    rsp = ceph.download(name)
    assert not rsp['success'] and rsp['error'] == error
    ceph.delete.assert_called_once()
    assert ceph.delete.call_args[0][1] == 'pool/' + name
    ceph.agent._get_file_size.assert_not_called()


@pytest.mark.parametrize('blocked', ['snapshot', 'watcher', 'inspection', 'delete', 'no target'])
def test_cleanup_preserves_original_error(ceph, blocked):
    ceph.target.download.side_effect = RuntimeError('download failed')
    if blocked == 'snapshot':
        ceph.agent._get_snapshots.return_value = ['snap-001']
    elif blocked == 'watcher':
        ceph.agent._get_watcher.return_value = 'watcher=client.1'
    elif blocked == 'inspection':
        ceph.agent._get_snapshots.side_effect = RuntimeError('cannot reach monitors')
    elif blocked == 'no target':
        ceph.agent._get_snapshots.side_effect = RuntimeError('No such file or directory')
    else:
        ceph.delete.side_effect = RuntimeError('deletion failed')
    rsp = ceph.download()
    assert not rsp['success'] and rsp['error'] == 'download failed'
    if blocked == 'delete':
        ceph.delete.assert_called_once()
    else:
        ceph.delete.assert_not_called()


@pytest.mark.parametrize('failed', ['resolve', 'lookup'])
def test_preflight_error_skips_download_and_cleanup(ceph, failed):
    if failed == 'resolve':
        ceph.resolve.side_effect = RuntimeError('preflight failed')
    else:
        ceph.info.return_code = errno.EACCES
        ceph.info.raise_error.side_effect = RuntimeError('preflight failed')
    rsp = ceph.download()
    assert not rsp['success'] and rsp['error'] == 'preflight failed'
    ceph.target.download.assert_not_called()
    ceph.delete.assert_not_called()


def test_retry_after_failed_download(ceph):
    def interrupt(path):
        ceph.info.return_code = 0  # The failed download has created a partial RBD.
        raise RuntimeError('NBD disconnected')

    ceph.target.download.side_effect = interrupt
    ceph.delete.side_effect = lambda cmd, path: setattr(ceph.info, 'return_code', errno.ENOENT)
    failed = ceph.download()
    assert not failed['success'] and failed['error'] == 'NBD disconnected'
    ceph.delete.assert_called_once()
    assert ceph.info.return_code == errno.ENOENT

    ceph.target.download.side_effect = None
    retried = ceph.download()
    assert retried['success'] and retried['diskSize'] == 2048
    assert ceph.target.download.call_count == 2
    ceph.delete.assert_called_once()
