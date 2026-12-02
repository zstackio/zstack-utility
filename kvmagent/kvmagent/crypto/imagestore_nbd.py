import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from urllib.parse import quote

from kvmagent.crypto import secret
from kvmagent.crypto.http_error import log_failure
from zstacklib.utils import log


QSD_DIAGNOSTIC_LIMIT = 4096
QSD_STARTUP_TIMEOUT_SECONDS = 10
QSD_LUKS_OPEN_SECONDS_PER_LAYER = 10
logger = log.get_logger(__name__)


class QsdStartupError(RuntimeError):
    pass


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
    pidfile_path = os.path.join(workspace, 'qsd.pid')
    qsd_log_path = os.path.join(workspace, 'qsd.log')
    process = None
    try:
        secret_context = secret.luks_secret_channel(source_envelope) if source_envelope else nullcontext()
        with secret_context as source_secret:
            command = ['/usr/bin/qemu-storage-daemon', '--pidfile', pidfile_path]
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
            deadline = time.monotonic() + QSD_STARTUP_TIMEOUT_SECONDS
            if source_envelope:
                deadline += len(exports) * QSD_LUKS_OPEN_SECONDS_PER_LAYER
            while True:
                try:
                    if os.path.getsize(pidfile_path) > 0:
                        break
                except FileNotFoundError:
                    pass
                returncode = process.poll()
                if returncode is not None:
                    raise _qsd_start_failure('qsd_startup', returncode, qsd_log_path)
                if time.monotonic() >= deadline:
                    raise _qsd_start_failure('qsd_startup_timeout', returncode, qsd_log_path)
                time.sleep(0.1)

        yield 'nbd+unix:///top?socket=%s' % quote(socket_path, safe='/')
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            _cleanup_qsd(process, workspace)
        except Exception:
            if not failed:
                raise


def imagestore_nbd_source(source, source_encryption):
    host = source.backupStorageHostname
    port = int(getattr(source, 'backupStorageNbdPort', 0) or 0)
    exports = getattr(source, 'backupStorageNbdExportNames', None)
    if exports is not None and (not isinstance(exports, (list, tuple)) or any(
            not isinstance(name, str) or not name for name in exports)):
        raise ValueError('backupStorageNbdExportNames must be a list or tuple of non-empty strings')
    if not host or port <= 0 or not exports:
        raise ValueError('ImageStore NBD source is required')
    if host.startswith('[') and host.endswith(']') and ':' in host:
        host = host[1:-1]
    return _imagestore_nbd_source(host, port, list(exports), source_encryption['encryptedDek'] if source_encryption else None)
