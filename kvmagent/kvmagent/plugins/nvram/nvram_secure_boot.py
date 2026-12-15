import hashlib
import os
import struct
import time
import uuid

from kvmagent.plugins.nvram import secure_boot_certs
from kvmagent.plugins.nvram.ovmf import (
    OVMF_528K,
    InvalidFirmwareVolumeError,
    OvmfVariableStore,
    VariableStoreFullError,
    check_firmware_volume,  # Exposed to nvram.py for cold transfers.
)
from zstacklib.utils import log

logger = log.get_logger(__name__)

MODERN_VARS_TEMPLATE = '/usr/share/edk2/ovmf/OVMF_VARS.fd'

EFI_GLOBAL_VARIABLE_GUID = '8be4df61-93ca-11d2-aa0d-00e098032b8c'
EFI_IMAGE_SECURITY_DATABASE_GUID = 'd719b2cb-3d3a-4596-a3bc-dad00e67656f'
EFI_SECURE_BOOT_ENABLE_DISABLE_GUID = 'f0a30bc7-af08-4556-99c4-001009c93a44'
EFI_CERT_X509_GUID = 'a5c059a1-94e4-4aa7-87b5-ab155c2bf072'
EFI_CERT_SHA256_GUID = 'c1c41626-504c-4092-aca9-41f936934328'
MICROSOFT_SIGNATURE_OWNER_GUID = '77fa9abd-0359-4d32-bd60-28f4e78f784b'
ZSTACK_SIGNATURE_OWNER_GUID = 'c936afa6-f055-43ef-bd6e-73c3ae49fa94'

NV_BS = 0x03
NV_BS_RT_TIME_BASED_AUTH = 0x27
AUTHENTICATED_WRITE_ACCESS = 0x10
TIME_BASED_AUTHENTICATED_WRITE_ACCESS = 0x20
EMPTY_EFI_TIME = b'\0' * 16

SECURE_BOOT_ENABLE_NAME = 'SecureBootEnable'
SECURE_BOOT_ENABLE = 1
SECURE_BOOT_DISABLE = 0


def prepare_modern_nvram(path, template_path, secure_boot, legacy_path):
    try:
        source = OvmfVariableStore.load(legacy_path, strict=True)
    except FileNotFoundError:
        logger.warning(
            'NVRAM %s missing, leaving initialization to VM startup'
            % legacy_path
        )
        return

    store = source.migrate_to(OvmfVariableStore.load_template(template_path))
    apply_secure_boot(store, secure_boot)
    store.save(path)


def _nvram_size(path):
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return None


def check_plain_nvram_size(path, template_path):
    # Libvirt can reset the store if its size differs from the template.
    size = _nvram_size(path)
    if size is not None and size != os.path.getsize(template_path):
        raise InvalidFirmwareVolumeError(
            'incompatible OVMF variable store size: %s' % path
        )


def prepare_secure_boot_nvram(
    nvram_path, template_path, secure_boot, require_modern=False
):
    # type: (str, str, bool, bool) -> None
    size = _nvram_size(nvram_path)
    if require_modern and (
        size not in (None, OVMF_528K.volume_size)
        or os.path.getsize(template_path) != OVMF_528K.volume_size
    ):
        raise InvalidFirmwareVolumeError(
            'incompatible managed OVMF variable store %s'
            % nvram_path
        )
    source_path = nvram_path if size is not None else template_path
    try:
        if require_modern and size is None:
            store = OvmfVariableStore.load_template(template_path)
        else:
            store = OvmfVariableStore.load(source_path)
    except Exception as e:
        if require_modern:
            raise
        if size is not None:
            raise Exception('invalid OVMF variable store %s: %s' % (nvram_path, e))
        if secure_boot:
            raise Exception('cannot enable UEFI secure boot, invalid OVMF variable store %s: %s' % (source_path, e))
        logger.warn('skip preparing secure boot state of nvram %s: %s' % (source_path, e))
        return

    try:
        changed = apply_secure_boot(store, secure_boot)
    except VariableStoreFullError as e:
        logger.warn('cannot update secure boot state of nvram %s: %s' % (nvram_path, e))
        if secure_boot:
            raise Exception('variable store of nvram %s has not enough space to enroll secure boot keys, '
                            'disable secure boot for the vm and restart' % nvram_path)
        if require_modern:
            raise
        return

    if not changed:
        return

    store.save(nvram_path)
    logger.debug('%s UEFI secure boot in nvram %s (from %s)'
                 % ('enabled' if secure_boot else 'disabled', nvram_path, source_path))


def apply_secure_boot(store, enable):
    enrolled = store.has('PK', EFI_GLOBAL_VARIABLE_GUID)
    toggle = store.variables.get(
        (SECURE_BOOT_ENABLE_NAME, EFI_SECURE_BOOT_ENABLE_DISABLE_GUID)
    )
    if not enable and not enrolled:
        return False
    # With PK enrolled, edk2 defaults a missing SecureBootEnable to 1.
    if enable and enrolled and toggle is None:
        return False

    state = SECURE_BOOT_ENABLE if enable else SECURE_BOOT_DISABLE
    variables = [] if enrolled else _default_key_variables(store)
    if toggle is None:
        variables.append((
            SECURE_BOOT_ENABLE_NAME, EFI_SECURE_BOOT_ENABLE_DISABLE_GUID,
            NV_BS, struct.pack('<B', state), EMPTY_EFI_TIME,
        ))
    store.append_all(variables)

    if toggle is None:
        return True
    return _write_uint8_in_place(
        store, SECURE_BOOT_ENABLE_NAME, toggle, state
    ) or bool(variables)


def _write_uint8_in_place(store, name, variable, value):
    if variable.data_size != 1 or variable.attributes & (
        AUTHENTICATED_WRITE_ACCESS | TIME_BASED_AUTHENTICATED_WRITE_ACCESS
    ):
        logger.warn(
            'cannot set %s of nvram: unexpected record'
            '[size=%d, attributes=0x%x]'
            % (name, variable.data_size, variable.attributes)
        )
        return False
    if store.data[variable.data_offset] == value:
        return False
    store.data[variable.data_offset] = value
    return True


def _default_key_variables(store):
    timestamp = _efi_time_now()
    defaults = [
        ('dbx', EFI_IMAGE_SECURITY_DATABASE_GUID, _signature_list(
            EFI_CERT_SHA256_GUID, ZSTACK_SIGNATURE_OWNER_GUID,
            hashlib.sha256(b'').digest(),
        )),
        ('db', EFI_IMAGE_SECURITY_DATABASE_GUID, _x509_signature_lists(
            MICROSOFT_SIGNATURE_OWNER_GUID, secure_boot_certs.DB_CERTS,
        )),
        ('KEK', EFI_GLOBAL_VARIABLE_GUID, _x509_signature_lists(
            MICROSOFT_SIGNATURE_OWNER_GUID, secure_boot_certs.KEK_CERTS,
        )),
    ]
    variables = [
        (name, guid, NV_BS_RT_TIME_BASED_AUTH, payload, timestamp)
        for name, guid, payload in defaults if not store.has(name, guid)
    ]
    variables.append((
        'PK', EFI_GLOBAL_VARIABLE_GUID, NV_BS_RT_TIME_BASED_AUTH,
        _signature_list(
            EFI_CERT_X509_GUID, ZSTACK_SIGNATURE_OWNER_GUID,
            secure_boot_certs.PK_CERT,
        ),
        timestamp,
    ))
    return variables


def _guid_bytes(guid):
    # type: (str) -> bytes
    return uuid.UUID(guid).bytes_le


def _efi_time_now():
    # type: () -> bytes
    t = time.gmtime()
    return struct.pack(
        '<HBBBBBBIhBB', t.tm_year, t.tm_mon, t.tm_mday,
        t.tm_hour, t.tm_min, t.tm_sec, 0, 0, 0, 0, 0,
    )


def _signature_list(signature_type, owner, signature):
    # type: (str, str, bytes) -> bytes
    signature_size = 16 + len(signature)
    return (
        struct.pack(
            '<16sIII', _guid_bytes(signature_type),
            28 + signature_size, 0, signature_size,
        )
        + _guid_bytes(owner)
        + signature
    )


def _x509_signature_lists(owner, certs):
    # type: (str, list[bytes]) -> bytes
    return b''.join(
        _signature_list(EFI_CERT_X509_GUID, owner, cert) for cert in certs
    )
