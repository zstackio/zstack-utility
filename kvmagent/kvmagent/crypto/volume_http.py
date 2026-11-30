import os

from kvmagent import kvmagent
from kvmagent.crypto.ceph import operations as ceph
from kvmagent.crypto.file_volume import raw as file_volume
from kvmagent.crypto.http_error import log_failure, response_error
from kvmagent.crypto.imagestore_nbd import QsdStartupError
from kvmagent.crypto.volume_request import get_volume_encryption
from kvmagent.crypto.zbs import operations as zbs
from zstacklib.utils import http, jsonobject


def _backend(path):
    if path.startswith('rbd:'):
        return ceph
    if path.startswith('cbd:'):
        return zbs
    if os.path.isabs(path):
        return file_volume
    raise ValueError('unsupported LUKS activePath')


def _operation(req, action):
    rsp = kvmagent.AgentResponse()
    stage = 'decode_request'
    try:
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        stage = 'validate_request'
        target = cmd.target
        if not target or not target.resourceUuid or not target.activePath:
            raise ValueError('target resourceUuid and activePath are required')
        if not isinstance(target.targetExists, bool):
            raise ValueError('targetExists must be a boolean')
        if target.format != 'raw':
            raise ValueError('LUKS target format must be raw')
        if action == 'resize' and not target.targetExists:
            raise ValueError('resize requires an existing target')
        if target.size is None:
            if action in ('create', 'resize'):
                raise ValueError('target size is required')
        elif type(target.size) is not int or target.size <= 0:
            raise ValueError('target size must be a positive integer')
        encryption = get_volume_encryption(cmd, target.resourceUuid)
        if encryption is None:
            raise ValueError('target volumeEncryption entry is required')
        backend = _backend(target.activePath)
        args = [target, encryption]
        if action in ('convert', 'pull'):
            source = cmd.source
            if not source:
                raise ValueError('source is required')
            if action == 'convert':
                if not source.activePath:
                    raise ValueError('source activePath is required')
                _backend(source.activePath)
                if source.format not in ('raw', 'qcow2'):
                    raise ValueError('unsupported source format')
            elif backend is file_volume and (not source.backupStorageHostname or not source.imageInstallPath):
                raise ValueError('backupStorageHostname and imageInstallPath are required')
            source_encryption = get_volume_encryption(cmd, source.resourceUuid) if source.resourceUuid else None
            args.extend((source, source_encryption))
        stage = 'execute'
        size = getattr(backend, action)(*args)
        if action == 'resize':
            rsp.size = size
        else:
            rsp.actualSize = size
            rsp.luksVerified = True
    except Exception as error:
        log_failure('volume_crypto.' + action, stage, error)
        rsp.success = False
        rsp.error = response_error(stage, error, (ValueError, FileNotFoundError, FileExistsError, QsdStartupError))
    return jsonobject.dumps(rsp)


def create(req):
    return _operation(req, 'create')


def convert(req):
    return _operation(req, 'convert')


def resize(req):
    return _operation(req, 'resize')


def pull(req):
    return _operation(req, 'pull')


def register_http_handlers(http_server):
    http_server.register_async_uri('/kvmhost/luks/create', create)
    http_server.register_async_uri('/kvmhost/luks/convert', convert)
    http_server.register_async_uri('/kvmhost/luks/resize', resize)
    http_server.register_async_uri('/kvmhost/imagestore/pull', pull)
