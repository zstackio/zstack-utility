import shlex
from contextlib import contextmanager

from kvmagent.crypto import imagestore, secret
from kvmagent.crypto.volume_request import normalize_key_version


def _get(obj, field, default=None):
    if isinstance(obj, dict):
        return obj.get(field, default)
    return getattr(obj, field, default)


def _backup_spec(spec):
    if not _get(spec, 'encrypted', False):
        return None
    wrapped = _get(spec, 'encryptedDek')
    if not wrapped:
        raise ValueError('encryptedDek is required for encrypted backup')
    encryption = {field: _get(spec, field) for field in ('encrypted', 'encryptedDek', 'keyProviderUuid',
                                                        'keyVersion', 'cipher')}
    if encryption['keyVersion'] is not None:
        encryption['keyVersion'] = normalize_key_version(encryption['keyVersion'])
    return encryption


def _backup_specs(addons):
    backup = _get(addons, 'VolumeBackupEncryption', {})
    return _get(backup, 'specs', ()) or ()


class ImageStoreEncryptionExtension(object):
    @staticmethod
    def prepare_image_add_command(command_line, addons, device_id):
        specs = _backup_specs(addons)
        if device_id is None:
            image = _get(addons, 'ImageStoreEncryption', {})
        else:
            # Parent uploads use the backup's disk, including device ID zero.
            image = next((spec for spec in specs
                          if _get(spec, 'deviceId') == device_id and _get(spec, 'encrypted')), None)

        wrapped = _get(image, 'encryptedDek')
        if not wrapped and _get(image, 'encrypted'):
            raise ValueError('encryptedDek is required for encrypted ImageStore add')
        if device_id is None and not wrapped and any(_get(spec, 'encrypted', False) for spec in specs):
            raise ValueError('unsupported encrypted ImageStore operation')

        content = {'encrypted': True, 'encryptedDek': wrapped} if wrapped else None
        return imagestore.with_encryption_json(command_line, content)

    @staticmethod
    def prepare_image_pull_command(command_line, encryption):
        if encryption:
            secret.decode_encrypted_dek(encryption['encryptedDek'])
        return imagestore.with_encryption_json(command_line, imagestore.encryption_spec(encryption) if encryption else None)

    @staticmethod
    def prepare_volume_backup_command(command_line, addons, device_id):
        disk_spec = next((spec for spec in _backup_specs(addons) if _get(spec, 'deviceId') == device_id), None)
        return imagestore.with_encryption_json(command_line, _backup_spec(disk_spec))

    @staticmethod
    @contextmanager
    def prepare_batch_backup_command(command_line, addons, backup_args, device_ids):
        specs = _backup_specs(addons)
        if not any(_get(spec, 'encrypted', False) for spec in specs):
            yield command_line
            return

        by_device = {_get(spec, 'deviceId'): spec for spec in specs}
        backups = []
        for device_id, arg in zip(device_ids or (), backup_args):
            item = dict(zip(('bitmap', 'mode', 'drive', 'speed'), arg))
            encryption = _backup_spec(by_device.get(device_id))
            if encryption:
                item['encryption'] = encryption
            backups.append(item)
        if len(backups) != len(backup_args):
            raise ValueError('backup device IDs do not match backup arguments')
        prefix, separator, _ = command_line.rpartition(' -args ')
        if not separator:
            raise ValueError('zstcli batch backup args are missing')
        with imagestore.temporary_json({'backups': backups}) as path:
            yield '%s -args-json-file %s -secret-channel-provider %s' % (
                prefix, shlex.quote(path), imagestore.KEY_AGENT_PROVIDER)
