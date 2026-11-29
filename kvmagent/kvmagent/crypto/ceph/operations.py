import errno
import json
import os
import subprocess
import uuid
from contextlib import contextmanager

from kvmagent.crypto import secret
from kvmagent.crypto import imagestore
from kvmagent.crypto.conversion_rollback import conversion_rollback
from kvmagent.crypto.http_error import check_output, log_failure, run_checked
from zstacklib.utils import ceph as ceph_utils
from kvmagent.crypto import qemu_volume
from kvmagent.crypto.qemu_volume import QEMU_IMG
from kvmagent.crypto.volume_request import EncryptionMode


CEPH_CLIENT_CONF_ROOT = '/var/lib/zstack/ceph'


def _image_path(install_path):
    if not install_path:
        raise ValueError('Ceph install path is required')
    if install_path.startswith('rbd:'):
        image = install_path[4:]
    elif install_path.startswith('ceph://'):
        image = install_path[7:]
    else:
        raise ValueError('Ceph install path is required')
    if '/' not in image or any(char in image for char in ',:'):
        raise ValueError('Ceph install path must contain pool and image')
    return image


def _config(ps_uuid):
    if not ps_uuid or os.path.basename(ps_uuid) != ps_uuid or ps_uuid in ('.', '..'):
        raise ValueError('primaryStorageUuid is required for Ceph LUKS operation')
    path = os.path.join(CEPH_CLIENT_CONF_ROOT, ps_uuid, 'ceph.conf')
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    return path


def _uri(image, config):
    username = _username(config)
    identity = ':id=%s' % username.split('.')[-1] if username else ''
    return 'rbd:%s%s:conf=%s' % (image, identity, config)


def _username(config):
    ps_uuid = os.path.basename(os.path.dirname(config))
    _, _, username = ceph_utils.get_ceph_client_conf(ps_uuid, ceph_utils.get_ceph_manufacturer())
    return username


def _rbd_command(config, *args):
    command = ['/usr/bin/rbd', '--conf', config]
    username = _username(config)
    if username:
        command.extend(['--id', username.split('.')[-1]])
    return command + list(args)


def _image_options(image, config):
    pool, name = image.split('/', 1)
    name, separator, snapshot = name.partition('@')
    options = 'driver=luks,key-secret=luks_sec,file.driver=rbd,file.pool=%s,file.image=%s' % (pool, name)
    if separator:
        options += ',file.snapshot=%s' % snapshot
    options += ',file.conf=%s' % config
    username = _username(config)
    return options + (',file.user=%s' % username.split('.')[-1] if username else '')


def _info(image, config):
    return json.loads(check_output([QEMU_IMG, 'info', '--output=json', _uri(image, config)]))


def is_encrypted(install_path, primary_storage_uuid):
    config = _config(primary_storage_uuid)
    return _info(_image_path(install_path), config)['format'] == 'luks'


def _rbd_exists(image, config):
    result = subprocess.run(_rbd_command(config, 'info', image),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode == errno.ENOENT:
        return False
    result.check_returncode()
    return True


def _rbd_rename(source, target, config):
    # RBD rejects an existing destination, including one created during staging.
    run_checked(_rbd_command(config, 'mv', source, target))


def _rbd_remove(image, config):
    run_checked(_rbd_command(config, 'rm', image))


def actual_size(image, config):
    try:
        usage = json.loads(check_output(
            _rbd_command(config, 'du', image, '--format', 'json')))
        sizes = [int(item['used_size']) for item in usage.get('images', ())]
        return sum(sizes) if sizes else None
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        log_failure('ceph.actual_size', 'rbd_du', error)
        return None


def _verified_state(image, config, target_mode, encrypted_dek=None):
    actual = _info(image, config)['format'] == 'luks'
    if actual != (target_mode is EncryptionMode.LUKS):
        raise RuntimeError('RBD target encryption format verification failed')
    if target_mode is EncryptionMode.LUKS:
        if not encrypted_dek:
            raise ValueError('encryptedDek is required')
        with secret.luks_secret_channel(encrypted_dek) as secret_file:
            check_output([QEMU_IMG, 'map', '--output=json', '--object',
                          'secret,id=luks_sec,format=raw,file=%s' % secret_file,
                          '--image-opts', _image_options(image, config)])
    return actual


def _staged_image_path(target):
    if '@' in target:
        raise ValueError('RBD target must be an active image path')
    return '%s-converting-%s' % (target, uuid.uuid4().hex)


def _remove_staged_image(image, config):
    if _rbd_exists(image, config):
        _rbd_remove(image, config)


@contextmanager
def _stage_rbd(target, config):
    staged_image = _staged_image_path(target)
    with conversion_rollback('ceph.stage_rbd') as (remove, _):
        remove('remove_temporary_image', _remove_staged_image, staged_image, config,
               target=target, temporary=staged_image, config=config)
        yield staged_image


def _target(target):
    image = _image_path(target.activePath)
    if '@' in image:
        raise ValueError('RBD target must be an active image path')
    config = _config(target.primaryStorageUuid)
    if _rbd_exists(image, config) != target.targetExists:
        raise FileNotFoundError(image) if target.targetExists else FileExistsError(image)
    return image, config


@contextmanager
def _destination(image, config, exists):
    if exists:
        yield image
    else:
        with _stage_rbd(image, config) as staged_image:
            yield staged_image
            _rbd_rename(staged_image, image, config)


def create(target, encryption):
    image, config = _target(target)
    encrypted_dek = encryption['encryptedDek']
    with _destination(image, config, target.targetExists) as destination:
        path = _uri(destination, config)
        if target.targetExists:
            if _info(destination, config)['format'] == 'raw':
                qemu_volume.initialize_existing_luks(path, target.size, encrypted_dek)
            elif _logical_size(destination, config, encrypted_dek) < target.size:
                raise RuntimeError('existing LUKS volume capacity is smaller than requested')
        else:
            qemu_volume.create_raw_luks(path, target.size, encrypted_dek)
        _verified_state(destination, config, EncryptionMode.LUKS, encrypted_dek)
    return actual_size(image, config)


def convert(target, encryption, source, source_encryption):
    image, config = _target(target)
    if source.activePath.startswith('rbd:'):
        source_image = _image_path(source.activePath)
        if source_image == image:
            raise ValueError('source and target RBD paths must differ')
        source_path = _uri(source_image, config)
        source_options = _image_options(source_image, config) if source_encryption else None
    else:
        source_path = source.activePath
        source_options = qemu_volume.luks_source_options(source_path) if source_encryption else None
    if not source_encryption and source.format == 'raw':
        qemu_volume.validate_plain_raw_source(source_path)
    encrypted_dek = encryption['encryptedDek']
    with _destination(image, config, target.targetExists) as destination:
        if target.targetExists:
            if _info(destination, config)['format'] == 'raw':
                size = target.size or qemu_volume.image_size(source_path, source_options, source_encryption)
                qemu_volume.initialize_existing_luks(_uri(destination, config), size, encrypted_dek)
            _verified_state(destination, config, EncryptionMode.LUKS, encrypted_dek)
            if target.size and _logical_size(destination, config, encrypted_dek) < target.size:
                _resize(destination, config, target.size, encrypted_dek)
        qemu_volume.convert_to_raw_luks(
            source_path, source.format, source_options, source_encryption, _uri(destination, config),
            encrypted_dek, target_options=_image_options(destination, config) if target.targetExists else None)
        if target.size and not target.targetExists:
            _resize(destination, config, target.size, encrypted_dek)
        _verified_state(destination, config, EncryptionMode.LUKS, encrypted_dek)
    return actual_size(image, config)

def _resize(image, config, size, encrypted_dek):
    if int(size) <= 0 or not encrypted_dek:
        raise ValueError('positive virtualSize and encryptedDek are required')
    _verified_state(image, config, EncryptionMode.LUKS, encrypted_dek)
    with secret.luks_secret_channel(encrypted_dek) as secret_file:
        run_checked([QEMU_IMG, 'resize', '--object',
                     'secret,id=luks_sec,format=raw,file=%s' % secret_file,
                     '--image-opts', _image_options(image, config), str(size)])
    _verified_state(image, config, EncryptionMode.LUKS, encrypted_dek)


def _logical_size(image, config, encrypted_dek):
    return qemu_volume.image_size(_uri(image, config), _image_options(image, config),
                                  {'encryptedDek': encrypted_dek})


def resize(target, encryption):
    image, config = _target(target)
    _resize(image, config, target.size, encryption['encryptedDek'])
    return _logical_size(image, config, encryption['encryptedDek'])


def pull(target, encryption, source, source_encryption):
    from kvmagent.plugins.imagestore import ImageStoreClient

    image, config = _target(target)
    encrypted_dek = encryption['encryptedDek']
    client = ImageStoreClient()
    client._check_zstore_cli()
    host = source.backupStorageHostname
    if not host:
        raise ValueError('backupStorageHostname is required')
    name, image_id = client._parse_image_reference(source.imageInstallPath)
    with _destination(image, config, target.targetExists) as destination:
        with imagestore.temporary_json(imagestore.encryption_spec(encryption)) as target_file:
            command = [client.ZSTORE_CLI_BIN, '-rootca',
                       '/var/lib/zstack/imagestorebackupstorage/package/certs/ca.pem',
                       '-url', client._build_registry_url(host), 'pull',
                       '-target-encryption-json-file', target_file,
                       '-secret-channel-provider', imagestore.KEY_AGENT_PROVIDER]
            if target.targetExists:
                _verified_state(destination, config, EncryptionMode.LUKS, encrypted_dek)
                command.append('-precreated')
            if source_encryption:
                with imagestore.temporary_json(imagestore.encryption_spec(source_encryption)) as source_file:
                    _run_pull(command + ['-encryption-json-file', source_file], name, image_id, config, destination)
            else:
                _run_pull(command, name, image_id, config, destination)
        _verified_state(destination, config, EncryptionMode.LUKS, encrypted_dek)
    return actual_size(image, config)


def _run_pull(command, name, image_id, config, image):
    command.extend(['-installpath', 'ceph://' + image, '%s:%s' % (name, image_id)])
    environment = os.environ.copy()
    environment['CEPH_CONF'] = config
    environment['CEPH_ARGS'] = '--conf %s' % config
    run_checked(command, env=environment)
