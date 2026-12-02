from kvmagent.crypto import secret
from kvmagent.crypto import qemu_volume
from kvmagent.crypto.volume_request import get_backing_encryption, get_volume_encryption


def _create(cmd, backing, target, size):
    encrypted_dek = get_volume_encryption(cmd, cmd.volumeUuid)['encryptedDek']
    addons = getattr(cmd, 'kvmHostAddons', None)
    options = getattr(addons, 'qcow2Options', '') if addons else ''
    options = (options or '').strip()
    if options.startswith('-o '):
        options = options[3:]
    with qemu_volume.staged_file(target) as temporary:
        plain_info = None
        if backing:
            options = ','.join(part for part in options.split(',') if not part.startswith('preallocation='))
            if get_backing_encryption(cmd, backing) is None:
                plain_info = qemu_volume.plain_backing_info(
                    backing, lambda: secret.luks_secret_channel(encrypted_dek))
                if plain_info is not None:
                    size = max(int(size or getattr(cmd, 'size', None) or 0), plain_info['virtual-size'])
            elif not qemu_volume.verify_luks_open(backing, lambda: secret.luks_secret_channel(encrypted_dek)):
                raise ValueError('backing encryption does not match volumeEncryption')
        with secret.luks_secret_channel(encrypted_dek) as secret_file:
            if backing and plain_info is None:
                qemu_volume.clone_encrypted_qcow2(backing, temporary, secret_file, options, size)
            else:
                qemu_volume.create_encrypted_qcow2(temporary, size, secret_file, options)
        if plain_info is not None:
            with secret.luks_secret_channel(encrypted_dek) as secret_file:
                qemu_volume.convert_plain_to_encrypted_qcow2(backing, plain_info['format'], temporary, secret_file)
        if not qemu_volume.is_luks_encrypted_image(temporary) or not qemu_volume.verify_luks_open(
                temporary, lambda: secret.luks_secret_channel(encrypted_dek)):
            raise RuntimeError('encrypted target format verification failed')
    return True


def create_empty(cmd):
    if cmd.volumeFormat != 'qcow2':
        raise ValueError('encrypted file volume requires qcow2 format')
    if int(cmd.size) <= 0:
        raise ValueError('encrypted file volume size must be positive')
    return _create(cmd, getattr(cmd, 'backingFile', None), cmd.installUrl, cmd.size)


def create_with_backing(cmd, backing, target):
    return _create(cmd, backing, target, getattr(cmd, 'virtualSize', None))


def verify_download(path, encryption):
    if encryption is None:
        return False
    if not qemu_volume.verify_luks_open(path, lambda: secret.luks_secret_channel(encryption['encryptedDek'])):
        raise RuntimeError('downloaded volume is not LUKS encrypted')
    return True
