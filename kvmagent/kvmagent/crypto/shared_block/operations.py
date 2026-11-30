from kvmagent.crypto import secret
from kvmagent.crypto import qemu_volume
from kvmagent.crypto.volume_request import get_backing_encryption, get_volume_encryption, should_use_luks_driver


LUKS_HEADER_OVERHEAD = 8 * 1024 * 1024
BACKING_NOT_CHECKED = object()


def validate_create_request(cmd):
    encrypted = should_use_luks_driver(cmd)
    if encrypted and getattr(cmd, 'volumeFormat', None) == 'raw':
        raise ValueError('encrypted SharedBlock volume requires qcow2 format')
    return encrypted


def allocation_size(cmd, size):
    return int(size) + (LUKS_HEADER_OVERHEAD if should_use_luks_driver(cmd) else 0)


def _verify(encrypted_dek, path):
    if path:
        return qemu_volume.verify_luks_open(path, lambda: secret.luks_secret_channel(encrypted_dek))


def _with_secret(cmd, source, target, operation):
    encrypted_dek = get_volume_encryption(cmd, cmd.volumeUuid)['encryptedDek']
    if source and not _verify(encrypted_dek, source):
        raise ValueError('backing encryption does not match volumeEncryption')
    with secret.luks_secret_channel(encrypted_dek) as secret_file:
        operation(secret_file)
    return _verify(encrypted_dek, target)


def _qcow2_options(options):
    return options[3:].strip() if options.startswith('-o ') else ''


def create_empty(cmd, target, size, backing=None, options=''):
    if backing:
        return create_with_backing(cmd, backing, target, size, options)
    return _with_secret(cmd, None, target,
                        lambda secret_file: qemu_volume.create_encrypted_qcow2_block(
                            target, size, secret_file, options=_qcow2_options(options)))


def plain_backing_info(cmd, backing):
    if get_backing_encryption(cmd, backing) is None:
        encrypted_dek = get_volume_encryption(cmd, cmd.volumeUuid)['encryptedDek']
        return qemu_volume.plain_backing_info(backing, lambda: secret.luks_secret_channel(encrypted_dek))


def create_with_backing(cmd, backing, target, size, options='', plain_info=BACKING_NOT_CHECKED):
    if plain_info is BACKING_NOT_CHECKED:
        plain_info = plain_backing_info(cmd, backing)
    if plain_info is None:
        source_to_verify = backing if get_backing_encryption(cmd, backing) is not None else None
        return _with_secret(cmd, source_to_verify, target,
                            lambda secret_file: qemu_volume.create_encrypted_qcow2_block(
                                target, size, secret_file, backing, _qcow2_options(options)))

    encrypted_dek = get_volume_encryption(cmd, cmd.volumeUuid)['encryptedDek']
    size = max(int(size or 0), plain_info['virtual-size'])
    with secret.luks_secret_channel(encrypted_dek) as secret_file:
        qemu_volume.create_encrypted_qcow2_block(target, size, secret_file, options=_qcow2_options(options))
    with secret.luks_secret_channel(encrypted_dek) as secret_file:
        qemu_volume.convert_plain_to_encrypted_qcow2(backing, plain_info['format'], target, secret_file)
    if not _verify(encrypted_dek, target):
        raise RuntimeError('encrypted target format verification failed')
    return True


def resize(cmd, target, size):
    mode = qemu_volume.ResizeMode.ALLOW_SHRINK if cmd.force else qemu_volume.ResizeMode.GROW_ONLY
    verified = _with_secret(cmd, None, target,
                            lambda secret_file: qemu_volume.resize_with_secret(target, size, secret_file, mode=mode))
    if not verified:
        raise RuntimeError('encrypted target format verification failed')
    return verified


def image_end_offset(cmd, target):
    encrypted_dek = get_volume_encryption(cmd, cmd.volumeUuid)['encryptedDek']
    with secret.luks_secret_channel(encrypted_dek) as secret_file:
        return qemu_volume.image_end_offset_with_secret(target, secret_file)
