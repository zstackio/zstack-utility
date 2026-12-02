import json

from kvmagent.crypto import imagestore_nbd, secret
from kvmagent.crypto.http_error import check_output, run_checked
from kvmagent.crypto import qemu_volume
from kvmagent.crypto.qemu_volume import QEMU_IMG, initialize_existing_luks
from kvmagent.crypto.volume_request import EncryptionMode
from zstacklib.utils import lock


CBD_RESIZE_ALIGNMENT = 1024 * 1024


def _cbd_open_path(path, *, snapshot_source=False):
    if not path or not path.startswith('cbd:') or ',' in path:
        raise ValueError('encrypted ZBS operation requires a CBD active path')
    _, separator, snapshot = path.rsplit('_zbs_:', 1)[0].partition('@')
    if separator and not (snapshot_source and snapshot.isascii() and snapshot.isdecimal()):
        raise ValueError('encrypted ZBS operation requires a resolved CBD path')
    return path if ':' in path[len('cbd:'):] else path + '_zbs_:/etc/zbs/client.conf'


def _qemu_info(path, *options):
    return json.loads(check_output([QEMU_IMG, 'info', '--output=json', *options, path]))


def _raw_info(install_path):
    return _qemu_info(install_path, '-f', 'raw')


def _info(install_path):
    return _qemu_info(install_path)


def is_encrypted(install_path):
    return _info(_cbd_open_path(install_path))['format'] == 'luks'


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
    path = _cbd_open_path(target.activePath)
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
        source_path = _cbd_open_path(source_path, snapshot_source=True)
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


def pull(target, encryption, source, source_encryption):
    nbd_source = imagestore_nbd.imagestore_nbd_source(source, source_encryption)
    path = _target_path(target)
    encrypted_dek = encryption['encryptedDek']
    with nbd_source as source_uri:
        size = max(qemu_volume.image_size(source_uri, None, None), target.size or 0)
        image_format = _info(path)['format']
        if image_format == 'raw':
            initialize_existing_luks(path, size, encrypted_dek)
        _verify(path, EncryptionMode.LUKS, encrypted_dek)
        if image_format == 'luks' and int(_open_info(path, encrypted_dek)['virtual-size']) < size:
            _resize_luks(path, size, encrypted_dek)
        qemu_volume.convert_to_raw_luks(source_uri, 'raw', None, None, path,
                                      encrypted_dek, target_options=_luks_options(path))
        return _verify(path, EncryptionMode.LUKS, encrypted_dek)
