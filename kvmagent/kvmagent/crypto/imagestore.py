import json
import os
import shlex
import tempfile
from contextlib import contextmanager

from kvmagent.crypto import secret
from kvmagent.crypto.volume_request import normalize_key_version


KEY_AGENT_PROVIDER = 'unix:///var/run/key-agent/key-agent.sock'


@contextmanager
def temporary_json(content):
    descriptor, path = tempfile.mkstemp(prefix='zstcli-encryption-', suffix='.json')
    try:
        with os.fdopen(descriptor, 'w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(content, stream)
        yield path
    finally:
        secret.remove_sensitive_file(path, 'imagestore.temporary_json')


@contextmanager
def with_encryption_json(command_line, content):
    if content is None:
        yield command_line
        return
    with temporary_json(content) as path:
        yield '%s -encryption-json-file %s -secret-channel-provider %s' % (
            command_line, shlex.quote(path), KEY_AGENT_PROVIDER)


def encryption_spec(encryption):
    spec = {field: encryption[field] for field in ('encryptedDek', 'keyProviderUuid', 'keyVersion', 'cipher')
            if encryption.get(field) is not None}
    if 'keyVersion' in spec:
        spec['keyVersion'] = normalize_key_version(spec['keyVersion'])
    spec['encrypted'] = True
    return spec


@contextmanager
def local_pull_source(source, encryption, directory=None):
    from kvmagent.plugins.imagestore import ImageStoreClient

    with tempfile.TemporaryDirectory(prefix='luks-pull-', dir=directory) as workspace:
        image = os.path.join(workspace, 'source.qcow2')
        ImageStoreClient().download_from_imagestore(
            None, source.backupStorageHostname, source.imageInstallPath, image, encryption=encryption)
        yield image
