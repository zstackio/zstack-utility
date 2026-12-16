# -*- coding: utf-8 -*-
import base64
import errno
import hashlib
import io
import os
import struct
import subprocess
import tarfile
import time
from unittest.mock import Mock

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


def _read(path=None, vm_uuid=None, operation=None):
    to = vm_host_file.VmHostFileTO()
    to.path = path
    to.vmUuid = vm_uuid
    to.type = 'NvRam'
    to.operation = operation
    return nvram.NvRamHostFile().read_file(to)


def _write(path, data):
    with open(path, 'wb') as fd:
        fd.write(data)


def test_valid_nvram_is_read(nvram_file):
    _write(nvram_file, _var_store(0x2000))

    result = _read(nvram_file)

    assert result.error is None
    assert base64.b64decode(result.contentBase64) == _var_store(0x2000)


@pytest.mark.parametrize('failures', [0, 1, 5])
def test_nvram_tar_retries_until_success(nvram_file, monkeypatch, failures):
    data = _var_store()
    _write(nvram_file, data)
    calls = []

    def run_tar(cmd):
        calls.append('tar')
        if calls.count('tar') <= failures:
            return 2, '', 'cannot create archive'
        proc = subprocess.run(cmd, shell=True, capture_output=True)
        return proc.returncode, proc.stdout, proc.stderr

    monkeypatch.setattr(vm_host_file.bash, 'bash_roe', run_tar)
    monkeypatch.setattr(time, 'sleep', calls.append)

    result = _read(nvram_file)

    assert calls == ['tar', 3] * failures + ['tar']
    assert result.error is None
    assert result.fileFormat == 'TarballGzip'
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(result.contentBase64))) as archive:
        assert archive.extractfile(os.path.basename(nvram_file)).read() == data


@pytest.mark.parametrize(('file_type', 'attempts'), [('NvRam', 6), ('TpmState', 1)])
def test_tar_failure_returns_last_error(nvram_file, monkeypatch, file_type, attempts):
    _write(nvram_file, _var_store())
    calls = []

    def fail_tar(cmd):
        calls.append('tar')
        attempt = calls.count('tar')
        return attempt, '', 'archive failure %d' % attempt

    monkeypatch.setattr(vm_host_file.bash, 'bash_roe', fail_tar)
    monkeypatch.setattr(time, 'sleep', calls.append)
    result = vm_host_file.VmHostFileTO()
    result.type = file_type
    result.path = nvram_file
    vm_host_file.read_vm_host_file_targz(result)

    assert calls == ['tar', 3] * (attempts - 1) + ['tar']
    assert result.error.endswith('archive failure %d' % attempts)
    assert not result.contentBase64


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
def test_check_validates_without_packing_or_hashing(flat_nvram, monkeypatch, size):
    flat_nvram.write_bytes(_var_store(size))

    def unexpected(*args):
        pytest.fail('Check must not hash or transfer the file')

    monkeypatch.setattr(vm_host_file, 'read_vm_host_file_base64', unexpected)
    monkeypatch.setattr(vm_host_file, 'read_vm_host_file_targz', unexpected)
    monkeypatch.setattr(nvram.hashlib, 'sha256', unexpected)
    result = _read(vm_uuid=flat_nvram.stem, operation='Check')
    assert (result.vmUuid, result.type, result.operation) == (flat_nvram.stem, 'NvRam', 'Check')
    assert not result.path and not result.error
    assert not result.contentBase64 and not result.fileFormat and not result.sha256


@pytest.mark.parametrize('operation', [None, 'Check'])
@pytest.mark.parametrize('code', [errno.ENOENT, errno.EACCES, errno.EIO])
def test_plain_source_unavailable_is_explicit(flat_nvram, monkeypatch, operation, code):
    flat_nvram.write_bytes(_var_store())

    def unavailable(path):
        raise OSError(code, 'unavailable')

    monkeypatch.setattr(nvram.nvram_secure_boot, 'check_firmware_volume', unavailable)
    result = _read(vm_uuid=flat_nvram.stem, operation=operation)
    assert result.operation == 'Check' and result.error
    assert not result.contentBase64 and not result.sha256


@pytest.mark.parametrize('operation', [None, 'Check'])
def test_corrupt_file_is_not_an_unavailable_source(flat_nvram, operation):
    flat_nvram.write_bytes(_var_store()[:100])
    result = _read(vm_uuid=flat_nvram.stem, operation=operation)
    assert result.error and not result.operation and not result.contentBase64


def test_plain_raw_read_uses_same_bytes_for_digest_and_content(flat_nvram, monkeypatch):
    data = _var_store(0x2000)
    flat_nvram.write_bytes(data)
    read_once = Mock(side_effect=[io.BytesIO(data), OSError(errno.EIO, 'read failed')])
    monkeypatch.setattr(nvram, 'open', read_once, raising=False)
    monkeypatch.setattr(vm_host_file, 'open', read_once, raising=False)
    result = _read(vm_uuid=flat_nvram.stem)
    assert not result.error and result.fileFormat == 'Raw'
    assert base64.b64decode(result.contentBase64) == data
    assert result.sha256 == hashlib.sha256(data).hexdigest()

    failed = _read(vm_uuid=flat_nvram.stem)
    assert failed.operation == 'Check' and failed.error
    assert not failed.contentBase64 and not failed.sha256


def test_archive_failure_cannot_authorize_initialization(flat_nvram, monkeypatch):
    flat_nvram.write_bytes(_var_store())

    def fail_archive(*args, **kwargs):
        raise OSError(errno.EIO, 'cannot create archive')

    monkeypatch.setattr(vm_host_file.tempfile, 'mkdtemp', fail_archive)
    result = _read(vm_uuid=flat_nvram.stem)
    assert result.error and not result.operation and not result.contentBase64


def test_check_rejects_managed_or_ambiguous_path(nvram_file):
    _write(nvram_file, _var_store())
    for vm_uuid in (None, 'a' * 32):
        result = _read(nvram_file, vm_uuid, 'Check')
        assert result.error and not result.operation and not result.contentBase64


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
    assert file.sha256 == hashlib.sha256(data).hexdigest()
    target = flat_nvram.parent / 'target'
    monkeypatch.setattr(nvram_common, 'NVRAM_DIR', str(target))
    file.operation = 'Write'
    new_paths = []
    nvram.NvRamHostFile().write_file(file, new_paths)
    assert flat_nvram.read_bytes() == data
    assert (target / flat_nvram.name).read_bytes() == data
    assert new_paths == [str(target / flat_nvram.name)]
    file.sha256 = '0' * 64
    with pytest.raises(ValueError, match='SHA-256'):
        nvram.NvRamHostFile().write_file(file)
    assert (target / flat_nvram.name).read_bytes() == data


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
