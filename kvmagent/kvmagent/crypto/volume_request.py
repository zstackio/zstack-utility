import os
from enum import Enum

from zstacklib.utils.jsonobject import JsonObject


class EncryptionMode(Enum):
    PLAIN = 'plain'
    LUKS = 'luks'


def _mapping(value, field):
    if isinstance(value, JsonObject):
        return value.to_dict()
    if isinstance(value, dict):
        return value
    raise ValueError('%s must be an object' % field)


def normalize_key_version(key_version):
    if type(key_version) is float and key_version.is_integer():
        key_version = int(key_version)
    if type(key_version) is not int or key_version < 0:
        raise ValueError('invalid keyVersion (must be non-negative int)')
    return key_version


def get_volume_encryption(cmd, resource_uuid, required_field='encryptedDek'):
    if isinstance(cmd, dict):
        addons = cmd.get('addons')
    else:
        addons = getattr(cmd, 'addons', None)
    if addons is None:
        return None
    entries = _mapping(addons, 'addons').get('volumeEncryption')
    if entries is None:
        return None
    entries = _mapping(entries, 'volumeEncryption')
    if not entries:
        return None
    if not resource_uuid:
        raise ValueError('resource UUID is required for volumeEncryption')
    if resource_uuid not in entries:
        return None
    entry = _mapping(entries[resource_uuid], 'volumeEncryption entry')
    if entry.get('cipher') != 'luks':
        raise ValueError('cipher must be luks')
    required_strings = (required_field, 'resourceType', 'format')
    if required_field == 'encryptedDek':
        required_strings += ('keyProviderUuid', 'sealedForHostUuid')
    for field in required_strings:
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError('%s is required' % field)
    return dict(entry, keyVersion=normalize_key_version(entry.get('keyVersion')))


def should_use_luks_driver(cmd):
    return get_volume_encryption(cmd, getattr(cmd, 'volumeUuid', None)) is not None


def get_backing_encryption(cmd, backing):
    resource_uuid = getattr(cmd, 'sourceResourceUuid', None)
    if not resource_uuid:
        resource_uuid = os.path.splitext(os.path.basename(backing))[0]
        if resource_uuid == cmd.volumeUuid:
            return None
    return get_volume_encryption(cmd, resource_uuid)
