import json
import os

from kvmagent.crypto import imagestore_nbd, secret
from kvmagent.crypto.http_error import check_output, run_checked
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


def _target(target):
    image = _image_path(target.activePath)
    if '@' in image:
        raise ValueError('RBD target must be an active image path')
    return image, _config(target.primaryStorageUuid)


def create(target, encryption):
    image, config = _target(target)
    encrypted_dek = encryption['encryptedDek']
    path = _uri(image, config)
    if target.targetExists:
        if _info(image, config)['format'] == 'raw':
            qemu_volume.initialize_existing_luks(path, target.size, encrypted_dek)
        elif _logical_size(image, config, encrypted_dek) < target.size:
            raise RuntimeError('existing LUKS volume capacity is smaller than requested')
    else:
        qemu_volume.create_raw_luks(path, target.size, encrypted_dek)
    _verified_state(image, config, EncryptionMode.LUKS, encrypted_dek)
    return None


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
    if target.targetExists or target.size is not None:
        source_size = qemu_volume.image_size(source_path, source_options, source_encryption)
        if not target.targetExists and target.size < source_size:
            raise ValueError('requested target capacity is smaller than source virtual size')
    if target.targetExists:
        _prepare_existing_target(image, config, target.size, source_size, encrypted_dek)
    qemu_volume.convert_to_raw_luks(
        source_path, source.format, source_options, source_encryption, _uri(image, config),
        encrypted_dek, target_options=_image_options(image, config) if target.targetExists else None)
    if not target.targetExists and target.size is not None and target.size > _logical_size(image, config, encrypted_dek):
        _resize(image, config, target.size, encrypted_dek)
    _verified_state(image, config, EncryptionMode.LUKS, encrypted_dek)
    return None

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


def _prepare_existing_target(image, config, requested_size, source_size, encrypted_dek):
    if _info(image, config)['format'] == 'raw':
        qemu_volume.initialize_existing_luks(_uri(image, config), requested_size or source_size, encrypted_dek)
    _verified_state(image, config, EncryptionMode.LUKS, encrypted_dek)
    current_size = _logical_size(image, config, encrypted_dek)
    if requested_size is not None and current_size < requested_size:
        _resize(image, config, requested_size, encrypted_dek)
        current_size = _logical_size(image, config, encrypted_dek)
    if current_size < source_size:
        raise ValueError('existing LUKS volume capacity is smaller than source virtual size')
    if requested_size is not None and current_size < requested_size:
        raise ValueError('existing LUKS volume capacity is smaller than requested')


def resize(target, encryption):
    image, config = _target(target)
    _resize(image, config, target.size, encryption['encryptedDek'])
    return _logical_size(image, config, encryption['encryptedDek'])


def pull(target, encryption, source, source_encryption):
    nbd_source = imagestore_nbd.imagestore_nbd_source(source, source_encryption)
    image, config = _target(target)
    encrypted_dek = encryption['encryptedDek']
    path = _uri(image, config)
    with nbd_source as source_uri:
        target_options = None
        if target.targetExists:
            source_size = qemu_volume.image_size(source_uri, None, None)
            _prepare_existing_target(image, config, target.size, source_size, encrypted_dek)
            target_options = _image_options(image, config)
        qemu_volume.convert_to_raw_luks(source_uri, 'raw', None, None, path, encrypted_dek,
                                      target_options=target_options)
        if not target.targetExists and target.size and qemu_volume.image_size(source_uri, None, None) < target.size:
            _resize(image, config, target.size, encrypted_dek)
    _verified_state(image, config, EncryptionMode.LUKS, encrypted_dek)
    return None
