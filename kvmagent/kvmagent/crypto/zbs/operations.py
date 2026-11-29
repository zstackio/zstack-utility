import json
import os
import subprocess
import tempfile
import time
import shutil
import sys
from contextlib import contextmanager, nullcontext
from urllib.parse import quote

from kvmagent.crypto import secret
from kvmagent.crypto.http_error import check_output, log_failure, run_checked
from kvmagent.crypto import qemu_volume
from kvmagent.crypto.qemu_volume import QEMU_IMG, initialize_existing_luks
from kvmagent.crypto.volume_request import EncryptionMode
from zstacklib.utils import lock, log


CBD_RESIZE_ALIGNMENT = 1024 * 1024
QSD_DIAGNOSTIC_LIMIT = 4096
logger = log.get_logger(__name__)


class QsdStartupError(RuntimeError):
    pass


def _validate_path(path, *, snapshot_source=False):
    if not path or not path.startswith('cbd:') or ',' in path:
        raise ValueError('encrypted ZBS operation requires a CBD active path')
    _, separator, snapshot = path.rsplit('_zbs_:', 1)[0].partition('@')
    if separator and not (snapshot_source and snapshot.isascii() and snapshot.isdecimal()):
        raise ValueError('encrypted ZBS operation requires a resolved CBD path')


def _qemu_info(path, *options):
    return json.loads(check_output([QEMU_IMG, 'info', '--output=json', *options, path]))


def _raw_info(install_path):
    return _qemu_info(install_path, '-f', 'raw')


def _info(install_path):
    return _qemu_info(install_path)


def is_encrypted(install_path):
    _validate_path(install_path)
    return _info(install_path)['format'] == 'luks'


def _luks_options(path):
    return 'driver=luks,key-secret=luks_sec,file.driver=cbd,file.filename=%s' % path


def _open_info(install_path, encrypted_dek):
    with secret.luks_secret_channel(encrypted_dek) as secret_file:
        return json.loads(check_output([
            QEMU_IMG, 'info', '--output=json', '--object',
            'secret,id=luks_sec,format=raw,file=%s' % secret_file,
            '--image-opts', _luks_options(install_path)]))


def _verify(path, mode, encrypted_dek):
    encrypted = mode is EncryptionMode.LUKS
    if (_qemu_info(path)['format'] == 'luks') != encrypted:
        raise RuntimeError('CBD target encryption format verification failed')
    if encrypted:
        if not encrypted_dek:
            raise ValueError('encryptedDek is required')
        with secret.luks_secret_channel(encrypted_dek) as secret_file:
            check_output([QEMU_IMG, 'map', '--output=json', '--object',
                          'secret,id=luks_sec,format=raw,file=%s' % secret_file,
                          '--image-opts', _luks_options(path)])
    return int(_qemu_info(path, '-f', 'raw').get('actual-size') or 0)


def _resize_raw(install_path, size):
    aligned = ((int(size) + CBD_RESIZE_ALIGNMENT - 1) // CBD_RESIZE_ALIGNMENT) * CBD_RESIZE_ALIGNMENT
    if int(_raw_info(install_path)['virtual-size']) < aligned:
        run_checked([QEMU_IMG, 'resize', '-f', 'raw', install_path, str(aligned)])


def _resize_luks(install_path, size, encrypted_dek):
    requested = int(size)
    if requested <= 0 or not encrypted_dek:
        raise ValueError('positive virtualSize and encryptedDek are required')
    _verify(install_path, EncryptionMode.LUKS, encrypted_dek=encrypted_dek)
    current = int(_open_info(install_path, encrypted_dek)['virtual-size'])
    if current >= requested:
        return
    _resize_raw(install_path, int(_raw_info(install_path)['virtual-size']) + requested - current)
    current = int(_open_info(install_path, encrypted_dek)['virtual-size'])
    if current < requested:
        with secret.luks_secret_channel(encrypted_dek) as secret_file:
            run_checked([QEMU_IMG, 'resize', '--object',
                         'secret,id=luks_sec,format=raw,file=%s' % secret_file,
                         '--image-opts', _luks_options(install_path), str(requested)])
    _verify(install_path, EncryptionMode.LUKS, encrypted_dek=encrypted_dek)


def _target_path(target):
    path = target.activePath
    _validate_path(path)
    if not target.targetExists:
        raise ValueError('CBD targets require storage preallocation')
    _raw_info(path)
    return path


def create(target, encryption):
    path = _target_path(target)
    size = int(target.size)
    encrypted_dek = encryption['encryptedDek']
    with lock.NamedLock('zbs-luks-create-' + path):
        image_format = _qemu_info(path)['format']
        if image_format == 'luks':
            if int(_open_info(path, encrypted_dek)['virtual-size']) < size:
                raise RuntimeError('existing LUKS volume capacity is smaller than requested')
        elif image_format == 'raw':
            initialize_existing_luks(path, size, encrypted_dek)
        else:
            raise RuntimeError('unexpected format for a preallocated CBD volume')
        return _verify(path, EncryptionMode.LUKS, encrypted_dek)


def convert(target, encryption, source, source_encryption):
    source_path = source.activePath
    if source_path.startswith('cbd:'):
        _validate_path(source_path, snapshot_source=True)
    path = _target_path(target)
    if source_path == path:
        raise ValueError('source and target CBD paths must differ')
    encrypted_dek = encryption['encryptedDek']
    source_options = qemu_volume.luks_source_options(source_path) if source_encryption else None
    if not source_encryption and source.format == 'raw':
        qemu_volume.validate_plain_raw_source(source_path)
    if _info(path)['format'] == 'raw':
        size = target.size or qemu_volume.image_size(source_path, source_options, source_encryption)
        initialize_existing_luks(path, size, encrypted_dek)
    _verify(path, EncryptionMode.LUKS, encrypted_dek)
    if target.size:
        _resize_luks(path, target.size, encrypted_dek)
    qemu_volume.convert_to_raw_luks(source_path, source.format, source_options, source_encryption, path,
                                  encrypted_dek, target_options=_luks_options(path))
    return _verify(path, EncryptionMode.LUKS, encrypted_dek)


def resize(target, encryption):
    path = _target_path(target)
    _resize_luks(path, target.size, encryption['encryptedDek'])
    return int(_open_info(path, encryption['encryptedDek'])['virtual-size'])


def _qsd_start_failure_reason(log_path):
    try:
        with open(log_path, 'rb') as stream:
            log_size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, log_size - QSD_DIAGNOSTIC_LIMIT))
            diagnostic = stream.read(QSD_DIAGNOSTIC_LIMIT).lower()
    except OSError:
        return 'unknown'

    # QSD can echo its command options. Only publish fixed diagnostic labels.
    if b'invalid password, cannot unlock any keyslot' in diagnostic:
        return 'source_key_rejected'
    if b'failed to connect' in diagnostic:
        return 'source_nbd_connection_failed'
    if b'image is not in qcow2 format' in diagnostic:
        return 'source_not_qcow2'
    return 'unknown'


def _qsd_start_failure(stage, returncode, log_path):
    reason = _qsd_start_failure_reason(log_path)
    details = 'stage=%s returncode=%s tool=qemu-storage-daemon reason=%s' % (stage, returncode, reason)
    logger.error('crypto operation=zbs.download_encrypted_imagestore %s', details)
    return QsdStartupError('ImageStore NBD source failed (%s)' % details)


def _cleanup_qsd(process, workspace):
    failure = None
    stopped = process is None
    if process is not None:
        try:
            stopped = process.poll() is not None
        except Exception as error:
            log_failure('zbs.download_encrypted_imagestore', 'qsd_poll', error)
            failure = error
        if not stopped:
            for action in ('terminate', 'kill'):
                try:
                    getattr(process, action)()
                except Exception as error:
                    log_failure('zbs.download_encrypted_imagestore', 'qsd_' + action, error)
                    failure = failure or error
                try:
                    process.wait(timeout=10)
                    stopped = True
                    break
                except Exception as error:
                    if action == 'terminate' and isinstance(error, subprocess.TimeoutExpired):
                        continue
                    log_failure('zbs.download_encrypted_imagestore', 'qsd_' + action + '_wait', error)
                    failure = failure or error
    if stopped:
        try:
            shutil.rmtree(workspace)
        except Exception as error:
            log_failure('zbs.download_encrypted_imagestore', 'qsd_workspace_cleanup', error)
            failure = failure or error
    else:
        logger.error('crypto operation=zbs.download_encrypted_imagestore stage=qsd_unreaped pid=%s workspace=%s',
                     process.pid, workspace)
    if failure is not None:
        raise failure


@contextmanager
def _imagestore_nbd_source(host, port, exports, source_envelope):
    workspace = tempfile.mkdtemp(prefix='zbs-imagestore-nbd-')
    socket_path = os.path.join(workspace, 'source.sock')
    qsd_log_path = os.path.join(workspace, 'qsd.log')
    process = None
    try:
        secret_context = secret.luks_secret_channel(source_envelope) if source_envelope else nullcontext()
        with secret_context as source_secret:
            command = ['/usr/bin/qemu-storage-daemon']
            if source_secret:
                command.extend(['--object', 'secret,id=luks_sec,format=raw,file=%s' % source_secret])
            backing = None
            for index in reversed(range(len(exports))):
                nbd_node = 'source-nbd-%d' % index
                qcow_node = 'source-qcow2-%d' % index
                command.extend(['--blockdev', json.dumps({
                    'driver': 'nbd', 'node-name': nbd_node,
                    'server': {'type': 'inet', 'host': str(host), 'port': str(port)},
                    'export': str(exports[index]), 'read-only': True}, separators=(',', ':'))])
                qcow_options = {'driver': 'qcow2', 'node-name': qcow_node,
                                'file': nbd_node, 'backing': backing, 'read-only': True}
                if source_secret:
                    qcow_options['encrypt'] = {'format': 'luks', 'key-secret': 'luks_sec'}
                command.extend(['--blockdev', json.dumps(qcow_options, separators=(',', ':'))])
                backing = qcow_node
            command.extend(['--nbd-server', 'addr.type=unix,addr.path=%s' % socket_path,
                            '--export', json.dumps({'type': 'nbd', 'id': 'logical-top',
                                                    'node-name': backing, 'name': 'top',
                                                    'writable': False}, separators=(',', ':'))])
            with open(qsd_log_path, 'w') as qsd_log:
                process = subprocess.Popen(command, stdout=qsd_log, stderr=subprocess.STDOUT,
                                           close_fds=True)
            for _ in range(100):
                if os.path.exists(socket_path):
                    break
                returncode = process.poll()
                if returncode is not None:
                    raise _qsd_start_failure('qsd_startup', returncode, qsd_log_path)
                time.sleep(0.1)
            else:
                raise _qsd_start_failure('qsd_startup_timeout', process.poll(), qsd_log_path)

        yield 'nbd+unix:///top?socket=%s' % quote(socket_path, safe='/')
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            _cleanup_qsd(process, workspace)
        except Exception:
            if not failed:
                raise


def _imagestore_source(source, source_encryption):
    host = source.backupStorageHostname
    port = int(getattr(source, 'backupStorageNbdPort', 0) or 0)
    exports = list(getattr(source, 'backupStorageNbdExportNames', ()) or ())
    if not host or port <= 0 or not exports:
        raise ValueError('ImageStore NBD source is required')
    return _imagestore_nbd_source(host, port, exports, source_encryption['encryptedDek'] if source_encryption else None)


def pull(target, encryption, source, source_encryption):
    nbd_source = _imagestore_source(source, source_encryption)
    path = _target_path(target)
    encrypted_dek = encryption['encryptedDek']
    with nbd_source as source_uri:
        if _info(path)['format'] == 'raw':
            size = target.size or qemu_volume.image_size(source_uri, None, None)
            initialize_existing_luks(path, size, encrypted_dek)
        _verify(path, EncryptionMode.LUKS, encrypted_dek)
        qemu_volume.convert_to_raw_luks(source_uri, 'raw', None, None, path,
                                      encrypted_dek, target_options=_luks_options(path))
        return _verify(path, EncryptionMode.LUKS, encrypted_dek)
