import os
from contextlib import nullcontext
from types import SimpleNamespace

from kvmagent.crypto import imagestore, qemu_volume, secret
from kvmagent.crypto.http_error import run_checked


def _target(target):
    path = target.activePath
    if os.path.lexists(path) != target.targetExists:
        raise FileNotFoundError(path) if target.targetExists else FileExistsError(path)
    return path


def _options(path):
    return 'driver=luks,key-secret=luks_sec,' + qemu_volume._file_option(path)


def _verify(path, encrypted_dek):
    if not qemu_volume.verify_luks_open(path, lambda: secret.luks_secret_channel(encrypted_dek)):
        raise RuntimeError('file target encryption format verification failed')


def create(target, encryption):
    path = _target(target)
    encrypted_dek = encryption['encryptedDek']
    with (nullcontext(path) if target.targetExists else qemu_volume.staged_file(path)) as destination:
        if target.targetExists:
            if not qemu_volume.is_luks_encrypted_image(destination):
                qemu_volume.initialize_existing_luks(destination, target.size, encrypted_dek)
            elif qemu_volume.image_size(destination, _options(destination), encryption) < target.size:
                raise RuntimeError('existing LUKS volume capacity is smaller than requested')
        else:
            qemu_volume.create_raw_luks(destination, target.size, encrypted_dek)
        _verify(destination, encrypted_dek)
    return os.stat(path).st_blocks * 512


def convert(target, encryption, source, source_encryption):
    path = _target(target)
    if (os.path.realpath(path) == os.path.realpath(source.activePath) or
            target.targetExists and os.path.isabs(source.activePath) and os.path.samefile(path, source.activePath)):
        raise ValueError('source and target file paths must differ')
    encrypted_dek = encryption['encryptedDek']
    source_options = qemu_volume.luks_source_options(source.activePath) if source_encryption else None
    if not source_encryption and source.format == 'raw':
        qemu_volume.validate_plain_raw_source(source.activePath)
    with (nullcontext(path) if target.targetExists else qemu_volume.staged_file(path)) as destination:
        if target.targetExists:
            if not qemu_volume.is_luks_encrypted_image(destination):
                size = target.size or qemu_volume.image_size(source.activePath, source_options, source_encryption)
                qemu_volume.initialize_existing_luks(destination, size, encrypted_dek)
            _verify(destination, encrypted_dek)
            if target.size and qemu_volume.image_size(destination, _options(destination), encryption) < target.size:
                _resize(destination, target.size, encrypted_dek)
        qemu_volume.convert_to_raw_luks(source.activePath, source.format, source_options, source_encryption,
                                      destination, encrypted_dek,
                                      target_options=_options(destination) if target.targetExists else None)
        if target.size and not target.targetExists:
            _resize(destination, target.size, encrypted_dek)
        _verify(destination, encrypted_dek)
    return os.stat(path).st_blocks * 512


def _resize(path, size, encrypted_dek):
    with secret.luks_secret_channel(encrypted_dek) as channel:
        run_checked([qemu_volume.QEMU_IMG, 'resize', '--object',
                     'secret,id=luks_sec,format=raw,file=%s' % channel,
                     '--image-opts', _options(path), str(size)])


def resize(target, encryption):
    path = _target(target)
    encrypted_dek = encryption['encryptedDek']
    _verify(path, encrypted_dek)
    _resize(path, target.size, encrypted_dek)
    _verify(path, encrypted_dek)
    return int(target.size)


def pull(target, encryption, source, source_encryption):
    path = _target(target)
    with imagestore.local_pull_source(source, source_encryption, directory=os.path.dirname(path)) as image:
        return convert(target, encryption, SimpleNamespace(activePath=image, format='qcow2'), source_encryption)
