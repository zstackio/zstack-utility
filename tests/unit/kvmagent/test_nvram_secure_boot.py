# -*- coding: utf-8 -*-

import hashlib
import os
import shutil
import struct
import uuid

import pytest

from kvmagent.plugins.nvram import nvram, nvram_common, ovmf
from kvmagent.plugins.nvram import nvram_secure_boot as sb
from kvmagent.plugins.nvram import secure_boot_certs
from kvmagent.plugins.vms import vm_host_file

GLOBAL = sb.EFI_GLOBAL_VARIABLE_GUID
IMAGE_DB = sb.EFI_IMAGE_SECURITY_DATABASE_GUID
SB_ENABLE = sb.EFI_SECURE_BOOT_ENABLE_DISABLE_GUID
VAR_DELETED = 0x3c
HOST_SECBOOT_VARS_TEMPLATE = '/usr/share/edk2/ovmf/OVMF_VARS.fd'
NOT_ENOUGH_SPACE = 'has not enough space to enroll secure boot keys, disable secure boot for the vm and restart'


def build_blank_var_store(store_size=0x3E000, total_size=0x84000):
    fv_header = b'\0' * 16 + b'\0' * 16 + struct.pack('<Q', total_size) + b'_FVH' \
        + struct.pack('<IHHHBB', 0x4feff, 72, 0, 0, 0, 2) + struct.pack('<IIII', 132, 0x1000, 0, 0)
    store_header = ovmf.EFI_AUTHENTICATED_VARIABLE_GUID.bytes_le \
        + struct.pack('<IBBHI', store_size, 0x5A, 0xFE, 0, 0)
    data = fv_header + store_header
    return bytearray(data + b'\xff' * (total_size - len(data)))


def append(store, name, guid, attributes, payload):
    store.append_all([(name, guid, attributes, payload, sb.EMPTY_EFI_TIME)])


def ovmf_vars(size):
    end = 57344 if size == 131072 else 262144
    data = build_blank_var_store(end - 72, size)
    data[16:32] = uuid.UUID('fff12b8d-7696-4c8b-a985-2747075b4f50').bytes_le
    struct.pack_into('<I', data, 56, size // 4096)
    struct.pack_into(
        '<H', data, 50, -sum(struct.unpack_from('<36H', data)) & 0xffff
    )
    data[end + 4096:end + 4128] = bytes.fromhex(
        '2b29589e687c7d49a0ce6500fd9f1b952caf2c64feffffffe00f000000000000'
    )
    return data


@pytest.fixture
def ovmf_paths(tmp_path, monkeypatch):
    vm_uuid = 'a' * 32
    src, template = tmp_path / (vm_uuid + '.fd'), tmp_path / 'template'
    dst = tmp_path / (vm_uuid + '-host-files') / src.name
    monkeypatch.setattr(nvram_common, 'NVRAM_DIR', str(tmp_path))
    monkeypatch.setattr(
        nvram_common,
        'extract_vm_uuid_from_nvram_vm_host_file_path',
        lambda path: vm_uuid,
    )
    monkeypatch.setattr(
        nvram_common, 'build_nvram_vm_host_file_path', lambda vm: str(dst)
    )
    monkeypatch.setattr(
        nvram_common,
        'build_nvram_delete_token_file_path',
        lambda vm: str(dst.parent / 'delete'),
    )
    monkeypatch.setattr(sb, 'MODERN_VARS_TEMPLATE', str(template))
    template.write_bytes(ovmf_vars(540672))
    return src, dst, template


@pytest.mark.parametrize('size', [131072, 540672])
@pytest.mark.parametrize('secure_boot', [False, True])
def test_switching_nvram_paths_always_uses_latest_variables(
    ovmf_paths, size, secure_boot
):
    plain, managed, _ = ovmf_paths
    store = sb.OvmfVariableStore(ovmf_vars(size))
    append(store, 'Before', GLOBAL, 7, b'A')
    plain.write_bytes(store.data)
    request = vm_host_file.VmHostFileTO()
    request.path = str(managed)
    request.operation = 'UpgradeNvRam'
    request.secureBoot = secure_boot
    handler = nvram.NvRamHostFile()
    handler.write_file(request)
    assert read_variables(managed)[('Before', GLOBAL)] == b'A'

    store = sb.OvmfVariableStore.load_managed(str(managed))
    append(store, 'During', GLOBAL, 7, b'B')
    managed.write_bytes(store.data)
    request.operation = 'RestorePlainNvRam'
    request.secureBoot = False
    handler.write_file(request)
    assert plain.stat().st_size == 540672
    variables = read_variables(plain)
    assert variables[('During', GLOBAL)] == b'B'
    if secure_boot:
        assert_secure_boot_keys_enrolled(variables, secure_boot_enable=0)

    store = sb.OvmfVariableStore.load_managed(str(plain))
    append(store, 'After', GLOBAL, 7, b'C')
    plain.write_bytes(store.data)
    request.operation = 'UpgradeNvRam'
    handler.write_file(request)
    assert managed.read_bytes() == plain.read_bytes()


def test_restore_plain_nvram_does_not_overwrite_on_invalid_source(ovmf_paths):
    plain, managed, _ = ovmf_paths
    plain.write_bytes(b'previous')
    managed.parent.mkdir()
    managed.write_bytes(b'broken')
    request = vm_host_file.VmHostFileTO()
    request.path = str(managed)
    request.operation = 'RestorePlainNvRam'
    with pytest.raises(ovmf.InvalidFirmwareVolumeError):
        nvram.NvRamHostFile().write_file(request)
    assert plain.read_bytes() == b'previous'


@pytest.mark.parametrize('size', [131072, 540672])
def test_upgrade_preserves_variable_records_with_secure_boot_off(
    ovmf_paths, size
):
    src, dst, template = ovmf_paths
    store = sb.OvmfVariableStore(ovmf_vars(size))
    append(store, 'Custom', GLOBAL, 7, b'\x00first\xff')
    append(store, 'Custom', IMAGE_DB, 3, b'second')
    # Reclaim can leave a completed FTW entry and a non-empty spare.
    struct.pack_into(
        '<B23xQQ', store.data, store.end_offset + 4128, 0xf8, 1, 0
    )
    store.data[-1] = 0
    src.write_bytes(store.data)
    request = vm_host_file.VmHostFileTO()
    request.operation = 'UpgradeNvRam'
    request.path = str(dst)
    request.secureBoot = False
    nvram.NvRamHostFile().write_file(request)

    expected = bytearray(template.read_bytes())
    expected[100:57344] = store.data[100:57344]
    assert dst.read_bytes() == (expected if size == 131072 else store.data)
    assert src.read_bytes() == store.data
    assert read_variables(dst) == {
        ('Custom', GLOBAL): b'\x00first\xff',
        ('Custom', IMAGE_DB): b'second',
    }


@pytest.mark.parametrize('state', [0xff, 0x7f])
def test_upgrade_preserves_interrupted_header_between_live_variables(
    tmp_path, state
):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    template.write_bytes(ovmf_vars(540672))
    store = sb.OvmfVariableStore(ovmf_vars(131072))
    append(store, 'Before', GLOBAL, 7, b'first')
    offset = store.free_offset
    append(store, 'Partial', GLOBAL, 7, b'not committed')
    store.data[offset + 2] = state
    start = offset + ovmf.VARIABLE_HEADER.size
    store.data[start:store.free_offset] = b'\xff' * (store.free_offset - start)
    if state == 0xff:
        store.free_offset = start
    append(store, 'After', GLOBAL, 7, b'last')
    src.write_bytes(store.data)

    sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    assert dst.read_bytes()[100:57344] == store.data[100:57344]
    assert read_variables(dst) == {
        ('Before', GLOBAL): b'first',
        ('After', GLOBAL): b'last',
    }
    assert src.read_bytes() == store.data


@pytest.mark.parametrize(
    'states, expected',
    [
        ((0x3e, 0x3e), b'last'),
        ((0x3e, 0x3f), b'last'),
        ((0x3f, 0x3e), b'first'),
        ((0x3f, 0x3f), b'first'),
        ((0x3c, 0x3d), None),
    ],
)
def test_upgrade_preserves_deleted_records_but_indexes_only_live_values(
    tmp_path, states, expected
):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    template.write_bytes(ovmf_vars(540672))
    store = sb.OvmfVariableStore(ovmf_vars(131072))
    for state, payload in zip(states, (b'first', b'last')):
        offset = store.free_offset
        append(store, 'Custom', GLOBAL, 7, payload)
        store.data[offset + 2] = state
    src.write_bytes(store.data)

    sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    assert dst.read_bytes()[100:57344] == store.data[100:57344]
    assert read_variables(dst).get(('Custom', GLOBAL)) == expected


@pytest.mark.parametrize(
    'state, expected', [(0x3f, b'first'), (0x3e, b'last')]
)
def test_append_selects_the_same_record_as_reload(state, expected):
    store = ovmf.OvmfVariableStore(ovmf_vars(540672))
    start = store.free_offset
    append(store, 'Custom', GLOBAL, 7, b'first')
    store.data[start + 2] = state
    store = ovmf.OvmfVariableStore(store.data)
    append(store, 'Custom', GLOBAL, 7, b'last')

    assert variable_data(store, 'Custom', GLOBAL) == expected
    assert store.variables == ovmf.OvmfVariableStore(store.data).variables


@pytest.mark.parametrize('state, selected', [(0x3f, 0), (0x3e, 1)])
def test_upgrade_disables_the_toggle_selected_by_ovmf(
    tmp_path, state, selected
):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    template.write_bytes(ovmf_vars(540672))
    store = ovmf.OvmfVariableStore(ovmf_vars(131072))
    append(store, 'PK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'customer')
    offsets = []
    for _ in range(2):
        start = store.free_offset
        append(store, sb.SECURE_BOOT_ENABLE_NAME, SB_ENABLE, sb.NV_BS, b'\x01')
        store.data[start + 2] = state
        offsets.append(
            start
            + ovmf.VARIABLE_HEADER.size
            + len('SecureBootEnable\0'.encode('utf-16-le'))
        )
    src.write_bytes(store.data)

    sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    expected = bytearray(template.read_bytes())
    expected[100:57344] = store.data[100:57344]
    expected[offsets[selected]] = 0
    assert dst.read_bytes() == expected
    assert src.read_bytes() == store.data


@pytest.mark.parametrize(
    'state, count, private_size', [(0xfc, 1, 0), (0xf8, 0, 0), (0xf8, 1, 4096)]
)
def test_failed_ftw_check_preserves_both_files(
    tmp_path, state, count, private_size
):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    template.write_bytes(ovmf_vars(540672))
    data = ovmf_vars(131072)
    struct.pack_into(
        '<B23xQQ', data, 57344 + 4096 + 32, state, count, private_size
    )
    src.write_bytes(data)
    dst.write_bytes(b'previous attempt')

    with pytest.raises(sb.InvalidFirmwareVolumeError, match='FTW'):
        sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    assert src.read_bytes() == data
    assert dst.read_bytes() == b'previous attempt'


def test_migration_rejects_downgrade():
    source = ovmf.OvmfVariableStore(ovmf_vars(540672), strict=True)
    target = ovmf.OvmfVariableStore(ovmf_vars(131072), strict=True)
    with pytest.raises(ovmf.InvalidFirmwareVolumeError, match='incompatible'):
        source.migrate_to(target)


def test_upgrade_rejects_nonblank_template(tmp_path):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    src.write_bytes(ovmf_vars(131072))
    store = ovmf.OvmfVariableStore(ovmf_vars(540672))
    append(store, 'Custom', GLOBAL, 7, b'unexpected')
    template.write_bytes(store.data)

    with pytest.raises(sb.InvalidFirmwareVolumeError, match='blank'):
        sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    assert not dst.exists()


def test_unknown_state_is_skipped_only_on_normal_boot(tmp_path):
    path = tmp_path / 'managed'
    store = sb.OvmfVariableStore(ovmf_vars(540672))
    offset = store.free_offset
    append(store, 'Unknown', GLOBAL, 7, b'ignore')
    store.data[offset + 2] = 0x1f
    append(store, 'After', GLOBAL, 7, b'keep')
    path.write_bytes(store.data)

    assert read_variables(path) == {('After', GLOBAL): b'keep'}
    with pytest.raises(sb.InvalidFirmwareVolumeError, match='offset'):
        sb.OvmfVariableStore.load(path, strict=True)


@pytest.mark.parametrize(
    'state, name_size',
    [(0x7f, 57344), (0x3f, 0xffffffff), (0x1f, 4), (0xff, 4)],
)
def test_upgrade_rejects_invalid_record_boundaries_and_states(
    tmp_path, state, name_size
):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    template.write_bytes(ovmf_vars(540672))
    store = sb.OvmfVariableStore(ovmf_vars(131072))
    append(store, 'X', GLOBAL, 7, b'value')
    store.data[102] = state
    struct.pack_into('<I', store.data, 100 + 36, name_size)
    src.write_bytes(store.data)
    with pytest.raises(sb.InvalidFirmwareVolumeError):
        sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    assert src.read_bytes() == store.data and not dst.exists()


def test_modern_nvram_start_preserves_guest_changes(tmp_path):
    dst, template = tmp_path / 'managed', tmp_path / 'template'
    template.write_bytes(ovmf_vars(540672))
    store = sb.OvmfVariableStore.load(template)
    append(store, 'Custom', GLOBAL, 7, b'latest')
    dst.write_bytes(store.data)
    sb.prepare_secure_boot_nvram(
        str(dst), str(template), True, require_modern=True
    )
    assert read_variables(dst)[('Custom', GLOBAL)] == b'latest'
    assert ('PK', GLOBAL) in read_variables(dst)


@pytest.mark.parametrize(
    'offset', [16, 32, 50, 56, 72, 88, 92, 100, 61440, 61472]
)
def test_invalid_upgrade_never_resets_nvram(tmp_path, offset):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    template.write_bytes(ovmf_vars(540672))
    data = ovmf_vars(131072)
    data[offset] ^= 3
    src.write_bytes(data)
    with pytest.raises(sb.InvalidFirmwareVolumeError):
        sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    assert src.read_bytes() == data and not dst.exists()


@pytest.mark.parametrize('secure_boot', [False, True])
def test_missing_plain_nvram_uses_normal_startup(ovmf_paths, secure_boot):
    plain, managed, template = ovmf_paths
    request = vm_host_file.VmHostFileTO()
    request.path = str(managed)
    request.operation = 'UpgradeNvRam'
    request.secureBoot = secure_boot
    nvram.NvRamHostFile().write_file(request)
    assert not plain.exists() and not managed.exists()

    sb.prepare_secure_boot_nvram(
        str(managed), str(template), secure_boot, require_modern=True
    )
    if secure_boot:
        assert_secure_boot_keys_enrolled(read_variables(managed))
    else:
        # Libvirt creates the file from the XML template.
        assert not managed.exists()


def test_upgrade_propagates_source_read_errors(ovmf_paths):
    plain, managed, template = ovmf_paths
    plain.mkdir()
    with pytest.raises(IsADirectoryError):
        sb.prepare_modern_nvram(str(managed), str(template), False, str(plain))
    assert not managed.exists()


def test_wrong_size_never_boots_from_a_fresh_template(ovmf_paths):
    _, dst, template = ovmf_paths
    dst.parent.mkdir()
    dst.write_bytes(ovmf_vars(131072))
    with pytest.raises(sb.InvalidFirmwareVolumeError):
        sb.prepare_secure_boot_nvram(
            str(dst), str(template), False, require_modern=True
        )
    assert dst.read_bytes() == ovmf_vars(131072)


def test_upgrade_with_customer_key_disables_secure_boot_and_retains_pk(
    tmp_path,
):
    src, dst, template = (
        tmp_path / name for name in ('legacy', 'managed', 'template')
    )
    template.write_bytes(ovmf_vars(540672))
    store = sb.OvmfVariableStore(ovmf_vars(131072))
    append(store, 'PK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'customer')
    src.write_bytes(store.data)
    sb.prepare_modern_nvram(str(dst), str(template), False, str(src))
    values = read_variables(dst)
    assert values[('PK', GLOBAL)] == b'customer'
    assert values[('SecureBootEnable', SB_ENABLE)] == b'\0'
    assert src.read_bytes() == store.data


def fill_var_store(store):
    # leave less room than the smallest variable record (60-byte header) needs
    overhead = ovmf.VARIABLE_HEADER.size + len(u'Filler\0'.encode('utf-16-le'))
    append(store, 'Filler', GLOBAL, sb.NV_BS, b'\0' * (store.end_offset - store.free_offset - overhead - 32))
    assert store.end_offset - store.free_offset < ovmf.VARIABLE_HEADER.size


def read_variables(path):
    store = sb.OvmfVariableStore.load(path)
    return dict((key, variable_data(store, *key)) for key in store.variables)


def variable_data(store, name, guid):
    offset, size, _ = store.variables[(name, guid)]
    return bytes(store.data[offset:offset + size])


def x509_entries(signature_lists):
    entries, offset = [], 0
    while offset < len(signature_lists):
        signature_type = str(uuid.UUID(bytes_le=signature_lists[offset:offset + 16]))
        list_size, header_size, signature_size = struct.unpack_from('<III', signature_lists, offset + 16)
        cursor = offset + 28 + header_size
        while cursor < offset + list_size:
            owner = str(uuid.UUID(bytes_le=signature_lists[cursor:cursor + 16]))
            entries.append((signature_type, owner, signature_lists[cursor + 16:cursor + signature_size]))
            cursor += signature_size
        offset += list_size
    return entries


def read_file(path):
    with open(path, 'rb') as fd:
        return fd.read()


def assert_secure_boot_keys_enrolled(variables, secure_boot_enable=1):
    assert variables[('SecureBootEnable', SB_ENABLE)] == struct.pack('<B', secure_boot_enable)
    assert x509_entries(variables[('PK', GLOBAL)]) == \
        [(sb.EFI_CERT_X509_GUID, sb.ZSTACK_SIGNATURE_OWNER_GUID, secure_boot_certs.PK_CERT)]
    assert x509_entries(variables[('KEK', GLOBAL)]) == \
        [(sb.EFI_CERT_X509_GUID, sb.MICROSOFT_SIGNATURE_OWNER_GUID, c) for c in secure_boot_certs.KEK_CERTS]
    assert x509_entries(variables[('db', IMAGE_DB)]) == \
        [(sb.EFI_CERT_X509_GUID, sb.MICROSOFT_SIGNATURE_OWNER_GUID, c) for c in secure_boot_certs.DB_CERTS]
    assert x509_entries(variables[('dbx', IMAGE_DB)]) == \
        [(sb.EFI_CERT_SHA256_GUID, sb.ZSTACK_SIGNATURE_OWNER_GUID, hashlib.sha256(b'').digest())]


@pytest.fixture
def paths(tmp_path):
    template = str(tmp_path / 'OVMF_VARS.secboot.fd')
    with open(template, 'wb') as fd:
        fd.write(build_blank_var_store())
    return template, str(tmp_path / 'vm.fd')


@pytest.fixture
def full_enrolled_nvram(paths):
    template, nvram = paths
    sb.prepare_secure_boot_nvram(nvram, template, True)
    store = sb.OvmfVariableStore.load(nvram)
    fill_var_store(store)
    store.save(nvram)
    return template, nvram, store.free_offset


def test_first_boot_with_secure_boot_enrolls_keys_from_blank_template(paths):
    template, nvram = paths
    template_before = read_file(template)

    sb.prepare_secure_boot_nvram(nvram, template, True)

    assert_secure_boot_keys_enrolled(read_variables(nvram))
    assert read_file(template) == template_before


def test_existing_nvram_in_setup_mode_is_enrolled_and_keeps_boot_variables(paths):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'BootOrder', GLOBAL, 0x7, b'\x01\x00')
    store.save(nvram)

    sb.prepare_secure_boot_nvram(nvram, template, True)

    variables = read_variables(nvram)
    assert_secure_boot_keys_enrolled(variables)
    assert variables[('BootOrder', GLOBAL)] == b'\x01\x00'


def test_enrolled_nvram_is_not_rewritten(paths):
    template, nvram = paths
    sb.prepare_secure_boot_nvram(nvram, template, True)
    enrolled = read_file(nvram)
    os.utime(nvram, (0, 0))

    sb.prepare_secure_boot_nvram(nvram, template, True)

    assert read_file(nvram) == enrolled
    assert os.stat(nvram).st_mtime == 0


def test_toggle_secure_boot_rewrites_state_in_place_and_keeps_keys(paths):
    template, nvram = paths
    sb.prepare_secure_boot_nvram(nvram, template, True)
    used = sb.OvmfVariableStore.load(nvram).free_offset

    sb.prepare_secure_boot_nvram(nvram, template, False)
    assert_secure_boot_keys_enrolled(read_variables(nvram), secure_boot_enable=0)
    assert sb.OvmfVariableStore.load(nvram).free_offset == used

    sb.prepare_secure_boot_nvram(nvram, template, True)
    assert_secure_boot_keys_enrolled(read_variables(nvram), secure_boot_enable=1)
    assert sb.OvmfVariableStore.load(nvram).free_offset == used


def test_disable_again_on_disabled_nvram_does_not_write(paths):
    template, nvram = paths
    sb.prepare_secure_boot_nvram(nvram, template, True)
    sb.prepare_secure_boot_nvram(nvram, template, False)
    disabled = read_file(nvram)
    os.utime(nvram, (0, 0))

    sb.prepare_secure_boot_nvram(nvram, template, False)

    assert read_file(nvram) == disabled
    assert os.stat(nvram).st_mtime == 0


def test_secure_boot_off_does_not_touch_nvram_without_keys(paths):
    template, nvram = paths
    sb.prepare_secure_boot_nvram(nvram, template, False)
    assert not os.path.exists(nvram)


def test_deleted_platform_key_is_treated_as_absent(paths):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    pk_header = store.free_offset
    append(store, 'PK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'stale')
    store.data[pk_header + 2] = VAR_DELETED
    store.save(nvram)

    sb.prepare_secure_boot_nvram(nvram, template, True)

    assert_secure_boot_keys_enrolled(read_variables(nvram))


def test_half_written_trailing_header_is_treated_as_end_of_store(paths):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'BootOrder', GLOBAL, 0x7, b'\x01\x00')
    half_written = store.free_offset
    store.data[half_written:half_written + 2] = struct.pack(
        '<H', ovmf.VARIABLE_START_ID
    )
    store.save(nvram)

    reloaded = sb.OvmfVariableStore.load(nvram)
    assert reloaded.free_offset == half_written + ovmf.VARIABLE_HEADER.size
    assert set(reloaded.variables) == {('BootOrder', GLOBAL)}

    sb.prepare_secure_boot_nvram(nvram, template, True)

    variables = read_variables(nvram)
    assert_secure_boot_keys_enrolled(variables)
    assert variables[('BootOrder', GLOBAL)] == b'\x01\x00'


def test_invalid_var_store_fails_only_when_secure_boot_is_requested(paths):
    template, nvram = paths
    with open(template, 'wb') as fd:
        fd.write(b'\0' * 4096)

    with pytest.raises(Exception, match='invalid OVMF variable store'):
        sb.prepare_secure_boot_nvram(nvram, template, True)
    sb.prepare_secure_boot_nvram(nvram, template, False)
    assert not os.path.exists(nvram)


@pytest.mark.parametrize('secure_boot', [True, False])
def test_corrupted_existing_nvram_fails_the_start_and_keeps_file(paths, secure_boot):
    template, nvram = paths
    with open(nvram, 'wb') as fd:
        fd.write(b'not an ovmf variable store\n')

    with pytest.raises(Exception, match='invalid OVMF variable store %s' % nvram):
        sb.prepare_secure_boot_nvram(nvram, template, secure_boot)
    assert read_file(nvram) == b'not an ovmf variable store\n'


def test_firmware_volume_check(paths):
    template, nvram = paths
    sb.check_firmware_volume(template)

    with open(nvram, 'wb') as fd:
        fd.write(b'x' * 53)
    with pytest.raises(Exception, match='not an OVMF firmware volume'):
        sb.check_firmware_volume(nvram)

    with open(nvram, 'wb') as fd:
        fd.write(read_file(template)[:0x1000])
    with pytest.raises(Exception, match='truncated'):
        sb.check_firmware_volume(nvram)


def test_full_nvram_without_keys_refuses_secure_boot_and_keeps_file(paths):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'BootOrder', GLOBAL, 0x7, b'\x01\x00')
    fill_var_store(store)
    store.save(nvram)
    before = read_file(nvram)

    with pytest.raises(Exception, match=NOT_ENOUGH_SPACE):
        sb.prepare_secure_boot_nvram(nvram, template, True)

    assert read_file(nvram) == before


def test_malformed_toggle_record_never_fails_the_start(paths):
    template, nvram = paths
    for secure_boot in (True, False):
        store = sb.OvmfVariableStore(build_blank_var_store())
        append(store, 'PK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'foreign platform key')
        append(store, sb.SECURE_BOOT_ENABLE_NAME, SB_ENABLE, sb.NV_BS, b'\x01\x00')
        store.save(nvram)
        before = read_file(nvram)

        sb.prepare_secure_boot_nvram(nvram, template, secure_boot)

        assert read_file(nvram) == before


def test_existing_db_and_kek_are_kept_when_pk_is_enrolled(paths):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'db', IMAGE_DB, sb.NV_BS_RT_TIME_BASED_AUTH, b'custom db')
    append(store, 'KEK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'custom kek')
    store.save(nvram)

    sb.prepare_secure_boot_nvram(nvram, template, True)

    store = sb.OvmfVariableStore.load(nvram)
    assert variable_data(store, 'db', IMAGE_DB) == b'custom db'
    assert variable_data(store, 'KEK', GLOBAL) == b'custom kek'
    assert [key for key in store.variables if key[0] == 'db'] == [('db', IMAGE_DB)]
    assert [key for key in store.variables if key[0] == 'KEK'] == [('KEK', GLOBAL)]
    assert store.has('PK', GLOBAL)
    assert store.has('dbx', IMAGE_DB)
    assert store.has(sb.SECURE_BOOT_ENABLE_NAME, SB_ENABLE)


def test_disable_with_foreign_pk_and_no_toggle_appends_disabled_state(paths):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'PK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'foreign platform key')
    store.save(nvram)

    sb.prepare_secure_boot_nvram(nvram, template, False)

    variables = read_variables(nvram)
    assert variables[(sb.SECURE_BOOT_ENABLE_NAME, SB_ENABLE)] == b'\x00'
    assert variables[('PK', GLOBAL)] == b'foreign platform key'
    saved = read_file(nvram)
    os.utime(nvram, (0, 0))

    sb.prepare_secure_boot_nvram(nvram, template, False)

    assert read_file(nvram) == saved
    assert os.stat(nvram).st_mtime == 0


def test_save_failure_keeps_nvram_and_leaves_no_temp_file(paths, monkeypatch):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'BootOrder', GLOBAL, 0x7, b'\x01\x00')
    store.save(nvram)
    before = read_file(nvram)
    store = sb.OvmfVariableStore.load(nvram)

    def _fail(src, dst):
        raise OSError('rename failed')

    monkeypatch.setattr(ovmf.os, 'rename', _fail)
    with pytest.raises(OSError, match='rename failed'):
        store.save(nvram)

    assert read_file(nvram) == before
    assert sorted(os.listdir(os.path.dirname(nvram))) == ['OVMF_VARS.secboot.fd', 'vm.fd']


def test_full_enrolled_nvram_toggles_secure_boot_in_place(full_enrolled_nvram):
    template, nvram, used = full_enrolled_nvram
    enabled = read_file(nvram)

    sb.prepare_secure_boot_nvram(nvram, template, False)
    disabled = read_file(nvram)
    assert_secure_boot_keys_enrolled(read_variables(nvram), secure_boot_enable=0)
    assert sb.OvmfVariableStore.load(nvram).free_offset == used
    assert sum(a != b for a, b in zip(enabled, disabled)) == 1

    sb.prepare_secure_boot_nvram(nvram, template, True)
    assert read_file(nvram) == enabled


@pytest.mark.parametrize('secure_boot', [True, False])
def test_full_nvram_with_foreign_pk_and_no_toggle_is_left_untouched(paths, secure_boot):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'PK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'foreign platform key')
    fill_var_store(store)
    store.save(nvram)
    before = read_file(nvram)

    sb.prepare_secure_boot_nvram(nvram, template, secure_boot)

    assert read_file(nvram) == before
    assert ('SecureBootEnable', SB_ENABLE) not in read_variables(nvram)


def test_enable_with_foreign_pk_and_no_toggle_keeps_firmware_default(paths):
    template, nvram = paths
    store = sb.OvmfVariableStore(build_blank_var_store())
    append(store, 'PK', GLOBAL, sb.NV_BS_RT_TIME_BASED_AUTH, b'foreign platform key')
    store.save(nvram)
    before = read_file(nvram)

    sb.prepare_secure_boot_nvram(nvram, template, True)

    assert read_file(nvram) == before


@pytest.mark.skipif(not os.path.isfile(HOST_SECBOOT_VARS_TEMPLATE), reason='host edk2-ovmf secboot vars template not installed')
def test_host_secboot_vars_template(paths):
    template, nvram = paths
    shutil.copy(HOST_SECBOOT_VARS_TEMPLATE, template)

    sb.prepare_secure_boot_nvram(nvram, template, True)

    assert_secure_boot_keys_enrolled(read_variables(nvram))
