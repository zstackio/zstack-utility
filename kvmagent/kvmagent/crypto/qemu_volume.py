import json
import os
import subprocess
import sys
import tempfile
import stat
import uuid
from contextlib import contextmanager, nullcontext
from enum import Enum

from kvmagent.crypto import secret
from kvmagent.crypto.http_error import CryptoCommandError, check_output, log_failure, run_checked
from zstacklib.utils import log


QEMU_IMG = '/usr/bin/qemu-img'
QEMU_IO = '/usr/bin/qemu-io'
LUKS_PAYLOAD_OFFSET = 8 * 1024 * 1024
logger = log.get_logger(__name__)


class ResizeMode(Enum):
    GROW_ONLY = 'grow-only'
    ALLOW_SHRINK = 'allow-shrink'


def cleanup_temporary_file(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as error:
        logger.error('Crypto temporary file cleanup requires recovery: path=%r', path)
        log_failure('qemu_volume.cleanup_temporary_file', 'unlink', error)


@contextmanager
def staged_file(target):
    if os.path.lexists(target):
        raise FileExistsError(target)
    temporary = '%s.creating.%s' % (target, uuid.uuid4().hex)
    try:
        yield temporary
        os.link(temporary, target)
    finally:
        cleanup_temporary_file(temporary)


def _file_option(path):
    return 'file.filename=' + path.replace(',', ',,')


def is_luks_encrypted_image(path):
    info = json.loads(check_output([QEMU_IMG, 'info', '--output=json', path]))
    return is_luks_image_info(info)


def is_luks_image_info(info):
    if info.get('encrypted') is True:
        return True
    encryption_info = info.get('format-specific', {}).get('data', {}).get('encrypt')
    return bool(isinstance(encryption_info, dict) and encryption_info.get('format') == 'luks')


def verify_luks_open(path, secret_file_or_provider):
    options = _source_image_options(path)
    if not options:
        return False
    # map can abort on unaligned backing chains; probe only key usability.
    with _secret_context(secret_file_or_provider) as channel:
        run_checked([QEMU_IO, '-r', '--object',
                     'secret,id=luks_sec,format=raw,file=%s' % channel,
                     '--image-opts', '-c', 'read -q 0 512', options], stdout=subprocess.DEVNULL)
    return True


def create_encrypted_qcow2(path, size, secret_file, options=''):
    _create_encrypted_qcow2(path, size, secret_file, options)


def clone_encrypted_qcow2(backing, path, secret_file, options='', size=None):
    if not secret_file:
        raise ValueError('LUKS secret file is required')
    info = json.loads(check_output([QEMU_IMG, 'info', '--output=json', backing]))
    _create_encrypted_qcow2(path, size or info['virtual-size'], secret_file, options, backing, info['format'])


def _create_encrypted_qcow2(path, size, secret_file, options, backing=None, backing_format=None):
    if not secret_file:
        raise ValueError('LUKS secret file is required')
    with staged_file(path) as target:
        command = [QEMU_IMG, 'create', '--object',
                   'secret,id=luks_sec,format=raw,file=%s' % secret_file]
        if backing:
            command.extend(['-u', '-F', backing_format, '-b', backing])
        command.extend(['-f', 'qcow2', '-o',
                   'encrypt.format=luks,encrypt.key-secret=luks_sec' + (',' + options if options else ''),
                   target, str(size)])
        run_checked(command)
        if not is_luks_encrypted_image(target):
            raise RuntimeError('created volume is not LUKS encrypted')
        os.chmod(target, 0o660)


def iter_image_chain(path):
    if not path:
        return
    layers = iter(json.loads(check_output(
        [QEMU_IMG, 'info', '-U', '--output=json', '--backing-chain', path])))
    seen = set()
    while path:
        if path in seen:
            raise ValueError('volume backing chain contains a cycle')
        seen.add(path)
        info = next(layers, None)
        if info is None:
            raise RuntimeError('QEMU returned incomplete backing chain metadata')
        yield path, info
        path = info.get('full-backing-filename') or info.get('backing-filename')


def plain_backing_info(path, target_secret_provider):
    source_info = None
    for _, info in iter_image_chain(path):
        if info['format'] == 'luks' or is_luks_image_info(info):
            if source_info is not None:
                raise ValueError('encrypted backing requires a volumeEncryption entry')
            mismatch = 'backing is encrypted but does not use the same key as the target'
            try:
                if verify_luks_open(path, target_secret_provider):
                    return None
            except CryptoCommandError as error:
                if error.cmd != ['qemu-io']:
                    raise
                raise ValueError(mismatch) from error
            raise ValueError(mismatch)
        if source_info is None:
            source_info = info
    return source_info


def convert_plain_to_encrypted_qcow2(source, source_format, target, secret_file):
    target_info = json.loads(check_output([QEMU_IMG, 'info', '--output=json', target]))
    if target_info.get('backing-filename') or target_info.get('full-backing-filename'):
        raise ValueError('encrypted conversion target must be standalone')
    target_options = 'driver=qcow2,encrypt.key-secret=luks_sec,' + _file_option(target)
    run_checked([QEMU_IMG, 'convert', '-n', '--target-image-opts', '--object',
                 'secret,id=luks_sec,format=raw,file=%s' % secret_file,
                 '-f', source_format, source, target_options])


def _source_image_options(path):
    options = []
    prefix = ''
    encrypted = False
    for path, info in iter_image_chain(path):
        options.extend(['%sdriver=%s' % (prefix, info['format']), prefix + _file_option(path)])
        if is_luks_image_info(info):
            key_field = 'key-secret' if info['format'] == 'luks' else 'encrypt.key-secret'
            options.append('%s%s=luks_sec' % (prefix, key_field))
            encrypted = True
        prefix += 'backing.'
    return ','.join(options) if encrypted else None


def create_encrypted_qcow2_block(path, size, secret_file, backing=None, options=''):
    if not stat.S_ISBLK(os.stat(path).st_mode):
        raise ValueError('target must be a precreated block device')
    if not secret_file:
        raise ValueError('LUKS secret file is required')
    command = [QEMU_IMG, 'create', '--object',
               'secret,id=luks_sec,format=raw,file=%s' % secret_file]
    if backing:
        backing_info = json.loads(check_output([QEMU_IMG, 'info', '--output=json', backing]))
        command.extend(['-u', '-F', backing_info['format'], '-b', backing])
    command.extend(['-f', 'qcow2', '-o',
                    'encrypt.format=luks,encrypt.key-secret=luks_sec' + (',' + options if options else ''),
                    path, str(size)])
    run_checked(command)
    if not is_luks_encrypted_image(path):
        raise RuntimeError('created block volume is not LUKS encrypted')


def rebase_no_check_with_secret(backing, target, secret_file, *, backing_format=None):
    if not secret_file:
        raise ValueError('LUKS secret file is required')
    if backing_format is None:
        info = json.loads(check_output([QEMU_IMG, 'info', '--output=json', backing]))
        backing_format = info['format']
    command = [QEMU_IMG, 'rebase', '-u', '--object',
               'secret,id=luks_sec,format=raw,file=%s' % secret_file,
               '-F', backing_format, '-b', backing]
    if is_luks_encrypted_image(target):
        command.extend(['--image-opts', 'driver=qcow2,encrypt.key-secret=luks_sec,' + _file_option(target)])
    else:
        command.append(target)
    run_checked(command)


def _secret_context(secret_file_or_provider):
    return secret_file_or_provider() if callable(secret_file_or_provider) else nullcontext(secret_file_or_provider)


def _qcow2_args_with_secret(target, secret_file):
    if not secret_file:
        raise ValueError('LUKS secret file is required')
    args = ['--object', 'secret,id=luks_sec,format=raw,file=%s' % secret_file]
    image_options = _source_image_options(target)
    if image_options:
        args.extend(['--image-opts', image_options])
    else:
        args.extend(['-f', 'qcow2', target])
    return args


def resize_with_secret(target, size, secret_file, *, mode=ResizeMode.GROW_ONLY):
    command = [QEMU_IMG, 'resize']
    if mode is ResizeMode.ALLOW_SHRINK:
        command.append('--shrink')
    command.extend(_qcow2_args_with_secret(target, secret_file))
    command.append(str(size))
    run_checked(command)


def image_end_offset_with_secret(target, secret_file):
    command = [QEMU_IMG, 'check', '--output=json'] + _qcow2_args_with_secret(target, secret_file)
    return int(json.loads(check_output(command))['image-end-offset'])


def validate_plain_raw_source(path):
    info = json.loads(check_output([QEMU_IMG, 'info', '--output=json', path]))
    if info['format'] == 'luks':
        raise ValueError('encrypted source requires a volumeEncryption entry')


@contextmanager
def _temporary_luks_image():
    temporary = tempfile.NamedTemporaryFile(prefix='zbs-luks-', suffix='.img', delete=False)
    try:
        temporary.close()
        yield temporary.name
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            os.unlink(temporary.name)
        except OSError as error:
            log_failure('qemu_volume.initialize_existing_luks', 'temporary_file_cleanup', error)
            if not failed:
                raise


def initialize_existing_luks(install_path, size, encrypted_dek):
    if int(size) <= 0 or not encrypted_dek:
        raise ValueError('positive size and encryptedDek are required')
    with _temporary_luks_image() as temporary:
        os.truncate(temporary, int(size) + LUKS_PAYLOAD_OFFSET)
        with secret.luks_secret_channel(encrypted_dek) as secret_file:
            # The one-shot FIFO may be unlinked as soon as a reader opens it.
            try:
                key_input = open(secret_file, 'rb', buffering=0)
            except OSError:
                raise RuntimeError('failed to open volume secret channel') from None
            with key_input:
                run_checked(['/usr/sbin/cryptsetup', '-q', 'luksFormat', '--type', 'luks1',
                             '--batch-mode', '--align-payload=%d' % (LUKS_PAYLOAD_OFFSET // 512),
                             '--key-file', '-', temporary], stdin=key_input)
        run_checked([QEMU_IMG, 'convert', '-n', '--target-is-zero', '-S', '4k',
                     '-m', '16', '-W', '-f', 'raw', temporary,
                     '-O', 'raw', install_path])


def create_raw_luks(path, size, encrypted_dek):
    with secret.luks_secret_channel(encrypted_dek) as channel:
        run_checked([QEMU_IMG, 'create', '--object',
                     'secret,id=luks_sec,format=raw,file=%s' % channel,
                     '-f', 'luks', '-o', 'key-secret=luks_sec', path, str(size)])


def luks_source_options(path):
    if path.startswith('cbd:'):
        return 'driver=luks,key-secret=luks_sec,file.driver=cbd,' + _file_option(path)
    return _source_image_options(path)


def convert_to_raw_luks(source_path, source_format, source_options, source_encryption,
                        target_path, encrypted_dek, target_options=None):
    if source_encryption and not source_options:
        raise ValueError('source encryption does not match volumeEncryption')
    source_context = (secret.luks_secret_channel(source_encryption['encryptedDek'])
                      if source_encryption else nullcontext())
    with source_context as source_channel, secret.luks_secret_channel(encrypted_dek) as target_channel:
        command = [QEMU_IMG, 'convert', '-m', '16', '-W',
                   '--object', 'secret,id=luks_sec,format=raw,file=%s' % target_channel]
        if source_options:
            command.extend(['--object', 'secret,id=source_luks_sec,format=raw,file=%s' % source_channel,
                            '--image-opts', source_options.replace('key-secret=luks_sec', 'key-secret=source_luks_sec')])
        else:
            command.extend(['-f', source_format or 'raw', source_path])
        if target_options:
            command.extend(['-n', '--target-image-opts', target_options])
        else:
            command.extend(['-O', 'luks', '-o', 'key-secret=luks_sec', target_path])
        run_checked(command)


def image_size(path, image_options, encryption):
    command = [QEMU_IMG, 'info', '--output=json']
    if not image_options:
        return int(json.loads(check_output(command + [path]))['virtual-size'])
    with secret.luks_secret_channel(encryption['encryptedDek']) as channel:
        command.extend(['--object', 'secret,id=luks_sec,format=raw,file=%s' % channel,
                        '--image-opts', image_options])
        return int(json.loads(check_output(command))['virtual-size'])
