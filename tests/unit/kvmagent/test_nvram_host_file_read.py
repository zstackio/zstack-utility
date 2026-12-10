# -*- coding: utf-8 -*-
import base64
import os
import struct
import subprocess

import pytest

from kvmagent.plugins.nvram import nvram, nvram_common
from kvmagent.plugins.vms import vm_host_file


def _var_store(total_size=0x84000):
    header = b'\0' * 32 + struct.pack('<Q', total_size) + b'_FVH' + b'\0' * 16
    return header + b'\xff' * (total_size - len(header))


@pytest.fixture
def nvram_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        vm_host_file, 'ALLOWED_PATH_PREFIXS', [str(tmp_path) + '/']
    )
    monkeypatch.setattr(
        nvram_common, 'check_nvram_vm_host_file_path_format', lambda path: True
    )
    return str(tmp_path / 'vm.fd')


def _read(path=None, vm_uuid=None):
    to = vm_host_file.VmHostFileTO()
    to.path = path
    to.vmUuid = vm_uuid
    to.type = 'NvRam'
    return nvram.NvRamHostFile().read_file(to)


def _write(path, data):
    with open(path, 'wb') as fd:
        fd.write(data)


def test_valid_nvram_is_read(nvram_file):
    _write(nvram_file, _var_store(0x2000))

    result = _read(nvram_file)

    assert result.error is None
    assert base64.b64decode(result.contentBase64) == _var_store(0x2000)


@pytest.mark.parametrize(
    'content', [b'x' * 53, _var_store()[:0x1000]], ids=['text', 'truncated']
)
def test_corrupted_nvram_is_reported_instead_of_read(nvram_file, content):
    _write(nvram_file, content)

    result = _read(nvram_file)

    assert result.error is not None
    assert 'invalid nvram file' in result.error
    assert not result.contentBase64


def test_missing_nvram_is_reported(nvram_file):
    result = _read(nvram_file)

    assert result.error is not None
    assert not os.path.exists(nvram_file)


@pytest.fixture
def flat_nvram(tmp_path, monkeypatch):
    monkeypatch.setattr(nvram_common, 'NVRAM_DIR', str(tmp_path))
    monkeypatch.setattr(
        vm_host_file, 'ALLOWED_PATH_PREFIXS', [str(tmp_path) + '/']
    )
    return tmp_path / os.path.basename(nvram.build_nvram_fd_path('a' * 32))


@pytest.mark.parametrize('size', [0x2000, 0x84000])
def test_cold_migration_copies_flat_nvram_bytes(flat_nvram, monkeypatch, size):
    # The agent wraps tar in bash_roe; the suite mocks that wrapper.
    def run_tar(cmd):
        proc = subprocess.run(cmd, shell=True, capture_output=True)
        return proc.returncode, proc.stdout, proc.stderr

    monkeypatch.setattr(vm_host_file.bash, 'bash_roe', run_tar)
    data = _var_store(size)
    flat_nvram.write_bytes(data)
    file = _read(vm_uuid=flat_nvram.stem)
    assert file.error is None
    assert file.vmUuid == flat_nvram.stem and not file.path
    target = flat_nvram.parent / 'target'
    monkeypatch.setattr(nvram_common, 'NVRAM_DIR', str(target))
    file.operation = 'Write'
    new_paths = []
    nvram.NvRamHostFile().write_file(file, new_paths)
    assert flat_nvram.read_bytes() == data
    assert (target / flat_nvram.name).read_bytes() == data
    assert new_paths == [str(target / flat_nvram.name)]


def test_failed_flat_nvram_write_preserves_destination(flat_nvram):
    original = _var_store(0x2000)
    flat_nvram.write_bytes(original)
    file = vm_host_file.VmHostFileTO()
    file.vmUuid = flat_nvram.stem
    file.operation = 'Write'
    file.fileFormat = 'Raw'
    file.contentBase64 = base64.b64encode(b'truncated')
    with pytest.raises(nvram.nvram_secure_boot.InvalidFirmwareVolumeError):
        nvram.NvRamHostFile().write_file(file, [])
    assert flat_nvram.read_bytes() == original
    assert list(flat_nvram.parent.iterdir()) == [flat_nvram]

    replacement = _var_store(0x3000)
    file.contentBase64 = base64.b64encode(replacement)
    new_paths = []
    nvram.NvRamHostFile().write_file(file, new_paths)
    assert flat_nvram.read_bytes() == replacement
    assert not new_paths


def test_migration_passes_management_vm_identifier_to_startup_path(flat_nvram):
    vm_uuid = 'vm-from-management'
    path = flat_nvram.parent / os.path.basename(
        nvram.build_nvram_fd_path(vm_uuid)
    )
    data = _var_store(0x2000)
    file = vm_host_file.VmHostFileTO()
    file.vmUuid = vm_uuid
    file.operation = 'Write'
    file.fileFormat = 'Raw'
    file.contentBase64 = base64.b64encode(data)
    nvram.NvRamHostFile().write_file(file)
    assert path.read_bytes() == data

    result = _read(vm_uuid=vm_uuid)
    assert result.error is None
    assert result.vmUuid == vm_uuid
    assert base64.b64decode(result.contentBase64) == data


def test_path_based_read_still_requires_a_managed_file(flat_nvram):
    flat_nvram.write_bytes(_var_store(0x2000))
    assert _read(str(flat_nvram)).error


def test_vm_uuid_rejects_a_symlink(flat_nvram):
    other = flat_nvram.parent / 'other.fd'
    other.write_bytes(_var_store(0x2000))
    flat_nvram.symlink_to(other)
    assert _read(vm_uuid=flat_nvram.stem).error
    file = vm_host_file.VmHostFileTO()
    file.vmUuid = flat_nvram.stem
    file.operation = 'Write'
    with pytest.raises(ValueError):
        nvram.NvRamHostFile().write_file(file, [])
    assert flat_nvram.is_symlink()


def test_partial_write_keeps_previous_host_file(flat_nvram, monkeypatch):
    def fail_write(path, data):
        _write(path, data[:8])
        raise IOError('out of space')

    monkeypatch.setattr(
        vm_host_file, '_write_vm_host_file_with_raw_format', fail_write
    )
    original = _var_store(0x2000)
    flat_nvram.write_bytes(original)
    file = vm_host_file.VmHostFileTO()
    file.vmUuid = flat_nvram.stem
    file.operation = 'Write'
    file.fileFormat = 'Raw'
    file.contentBase64 = base64.b64encode(_var_store(0x3000))
    new_paths = []
    with pytest.raises(IOError, match='out of space'):
        nvram.NvRamHostFile().write_file(file, new_paths)
    assert flat_nvram.read_bytes() == original
    assert list(flat_nvram.parent.iterdir()) == [flat_nvram]
    assert not new_paths
