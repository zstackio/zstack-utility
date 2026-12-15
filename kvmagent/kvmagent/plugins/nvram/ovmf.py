"""Read and migrate authenticated OVMF variable stores."""

import os
import struct
import tempfile
import uuid
from dataclasses import dataclass
from enum import IntEnum
from typing import NamedTuple


KiB = 1024
FV_GUID = uuid.UUID('fff12b8d-7696-4c8b-a985-2747075b4f50').bytes_le
FV_SIGNATURE = b'_FVH'
FV_SIGNATURE_OFFSET = 40
FV_PREFIX = struct.Struct('<16x16sQ4sI')
FV_BLOCK_MAP_OFFSET = 56
EFI_AUTHENTICATED_VARIABLE_GUID = uuid.UUID(
    'aaf32c78-947b-439a-a180-2e144ec37792'
)
VARIABLE_STORE_HEADER = struct.Struct('<16sIBBHI')
VARIABLE_HEADER = struct.Struct('<HBBIQ16sIII16s')
VARIABLE_START_ID = 0x55AA
ERASED_UINT32 = 0xFFFFFFFF

FTW_SIGNATURE = uuid.UUID('9e58292b-7c68-497d-a0ce-6500fd9f1b95').bytes_le
FTW_HEADER = struct.Struct('<16sIIQ')
FTW_WRITE_HEADER = struct.Struct('<B23xQQ')
FTW_WRITE_RECORD = struct.Struct('<B7xQQQq')


class VariableStoreFullError(Exception):
    pass


class InvalidFirmwareVolumeError(Exception):
    pass


@dataclass(frozen=True)
class OvmfLayout:
    volume_size: int
    variable_end: int
    block_size: int = 4 * KiB
    header_size: int = 72

    @property
    def variable_start(self):
        return self.header_size + VARIABLE_STORE_HEADER.size

    def matches(self, data):
        if len(data) != self.volume_size:
            return False
        if FV_PREFIX.unpack_from(data) != (
            FV_GUID, self.volume_size, FV_SIGNATURE, 0x4feff
        ):
            return False
        if (
            struct.unpack_from('<H', data, FV_PREFIX.size)[0]
            != self.header_size
        ):
            return False
        block_map = struct.unpack_from('<4I', data, FV_BLOCK_MAP_OFFSET)
        if block_map != (
            self.volume_size // self.block_size, self.block_size, 0, 0
        ):
            return False
        guid, size, fmt, state, _, _ = VARIABLE_STORE_HEADER.unpack_from(
            data, self.header_size
        )
        return (
            guid == EFI_AUTHENTICATED_VARIABLE_GUID.bytes_le
            and size == self.variable_end - self.header_size
            and fmt == 0x5a
            and state == 0xfe
        )


OVMF_128K = OvmfLayout(volume_size=128 * KiB, variable_end=56 * KiB)
OVMF_528K = OvmfLayout(volume_size=528 * KiB, variable_end=256 * KiB)
SUPPORTED_LAYOUTS = (OVMF_128K, OVMF_528K)


def detect_layout(data):
    for layout in SUPPORTED_LAYOUTS:
        if layout.matches(data):
            return layout
    raise InvalidFirmwareVolumeError(
        'unsupported OVMF variable store layout (%d bytes)' % len(data)
    )


class FtwHeader(NamedTuple):
    signature: bytes
    crc: int
    state: int
    queue_size: int


def _check_ftw(data, layout):
    # Both layouts use the same 4 KiB FTW working block and header CRC.
    start = layout.variable_end + layout.block_size
    header = FtwHeader(*FTW_HEADER.unpack_from(data, start))
    if header.signature != FTW_SIGNATURE:
        raise InvalidFirmwareVolumeError('invalid OVMF FTW signature')
    if header.crc != 0x642caf2c or header.state != 0xfffffffe:
        raise InvalidFirmwareVolumeError('invalid OVMF FTW working block')
    if header.queue_size != layout.block_size - FTW_HEADER.size:
        raise InvalidFirmwareVolumeError('invalid OVMF FTW queue size')

    pos = start + FTW_HEADER.size
    limit = pos + header.queue_size
    while pos + FTW_WRITE_HEADER.size <= limit and data[pos] != 0xff:
        # HeaderAllocated, WritesAllocated and Complete are active low.
        state, count, private_size = FTW_WRITE_HEADER.unpack_from(data, pos)
        if state != 0xf8 or not count:
            raise InvalidFirmwareVolumeError('incomplete OVMF FTW write')
        pos += FTW_WRITE_HEADER.size + count * (
            FTW_WRITE_RECORD.size + private_size
        )
    if pos > limit or data[pos:limit].count(b'\xff') != limit - pos:
        raise InvalidFirmwareVolumeError('invalid OVMF FTW queue')


class VariableState(IntEnum):
    ERASED = 0xFF
    HEADER_VALID_ONLY = 0x7F
    ADDED = 0x3F
    IN_DELETED_TRANSITION = 0x3E
    DELETED = 0x3C
    DELETED_DIRECTLY = 0x3D


class VariableLocation(NamedTuple):
    data_offset: int
    data_size: int
    attributes: int


def _align4(offset):
    return (offset + 3) & ~3


class OvmfVariableStore:
    def __init__(self, data, strict=False):
        self.data = data
        self.variables: dict[tuple[str, str], VariableLocation] = {}
        self._added_keys = set()
        self.layout = detect_layout(data) if strict else None
        if self.layout is not None:
            layout = self.layout
            if (
                sum(struct.unpack_from(f'<{layout.header_size // 2}H', data))
                & 0xffff
            ):
                raise InvalidFirmwareVolumeError(
                    'invalid OVMF volume header checksum'
                )
            _check_ftw(data, layout)
            start, self.end_offset = layout.variable_start, layout.variable_end
        else:
            start, self.end_offset = _variable_bounds(data)
        self.free_offset = self._parse_records(start, strict)

    @classmethod
    def load(cls, path, strict=False):
        with open(path, 'rb') as fd:
            if strict:
                size = os.fstat(fd.fileno()).st_size
                if not any(
                    layout.volume_size == size for layout in SUPPORTED_LAYOUTS
                ):
                    raise InvalidFirmwareVolumeError(
                        'unsupported OVMF variable store size: %s' % path
                    )
            return cls(bytearray(fd.read()), strict)

    @classmethod
    def load_template(cls, path):
        template = cls.load(path, strict=True)
        if (
            template.layout != OVMF_528K
            or template.free_offset != template.layout.variable_start
        ):
            raise InvalidFirmwareVolumeError(
                'expected a blank 528 KiB OVMF template'
            )
        return template

    @classmethod
    def load_managed(cls, path):
        store = cls.load(path, strict=True)
        if store.layout != OVMF_528K:
            raise InvalidFirmwareVolumeError(
                'unexpected managed OVMF variable store size'
            )
        return store

    def migrate_to(self, template):
        if self.layout == template.layout == OVMF_528K:
            return self
        if (self.layout, template.layout) == (OVMF_128K, OVMF_528K):
            return template._copy_records_from(self)
        raise InvalidFirmwareVolumeError('incompatible OVMF layouts')

    def _copy_records_from(self, source):
        start, end = source.layout.variable_start, source.layout.variable_end
        data = self.data[:]
        data[start:end] = source.data[start:end]
        migrated = OvmfVariableStore(data, strict=True)
        if (
            data[:start] != self.data[:start]
            or data[end:] != self.data[end:]
            or data[start:end] != source.data[start:end]
            or migrated.variables != source.variables
        ):
            raise InvalidFirmwareVolumeError(
                'OVMF variable migration verification failed'
            )
        return migrated

    def _parse_records(self, offset, strict):
        data = self.data
        while offset + VARIABLE_HEADER.size <= self.end_offset:
            (
                start_id, state, _, attributes, _, _, _,
                name_size, data_size, vendor_guid,
            ) = VARIABLE_HEADER.unpack_from(data, offset)
            if start_id != VARIABLE_START_ID:
                break

            # edk2 treats erased fields as a zero-length write.
            if state == VariableState.ERASED or ERASED_UINT32 in (
                attributes,
                name_size,
                data_size,
            ):
                name_size = data_size = 0
            data_offset = offset + VARIABLE_HEADER.size + name_size
            if data_offset + data_size > self.end_offset:
                raise InvalidFirmwareVolumeError(
                    'corrupted variable at offset %d' % offset
                )
            if strict and state != VariableState.ERASED:
                # The header can be valid before the name is written.
                if (
                    name_size < 4
                    or name_size % 2
                    or (
                        state != VariableState.HEADER_VALID_ONLY
                        and data[data_offset - 2:data_offset] != b'\0\0'
                    )
                ):
                    raise InvalidFirmwareVolumeError(
                        'invalid variable record at offset %d' % offset
                    )

            location = VariableLocation(data_offset, data_size, attributes)
            self._index_record(offset, state, vendor_guid, location, strict)
            offset = _align4(data_offset + data_size)

        if (
            strict
            and data[offset:self.end_offset].count(b'\xff')
            != self.end_offset - offset
        ):
            raise InvalidFirmwareVolumeError(
                'invalid trailing variable data at offset %d' % offset
            )
        return offset

    def _index_record(self, offset, state, vendor_guid, location, strict):
        match state:
            case VariableState.ERASED | VariableState.HEADER_VALID_ONLY:
                return
            case VariableState.DELETED | VariableState.DELETED_DIRECTLY:
                return
            case VariableState.ADDED | VariableState.IN_DELETED_TRANSITION:
                raw_name = self.data[
                    offset + VARIABLE_HEADER.size:location.data_offset
                ]
                if not raw_name:
                    return
                name = raw_name.decode(
                    'utf-16-le', 'strict' if strict else 'replace'
                ).rstrip('\0')
                key = (name, str(uuid.UUID(bytes_le=vendor_guid)))
                self._index_variable(key, state, location)
            case _ if strict:
                raise InvalidFirmwareVolumeError(
                    'invalid variable record at offset %d' % offset
                )

    def _index_variable(self, key, state, location):
        # edk2 uses the first ADDED record or the last transition.
        if key in self._added_keys:
            return
        self.variables[key] = location
        if state == VariableState.ADDED:
            self._added_keys.add(key)

    def has(self, name, guid):
        # type: (str, str) -> bool
        return (name, guid) in self.variables

    def append_all(self, variables):
        # type: (list[tuple[str, str, int, bytes, bytes]]) -> None
        records = []
        for name, guid, attributes, payload, timestamp in variables:
            encoded_name = (name + u'\0').encode('utf-16-le')
            header = VARIABLE_HEADER.pack(
                VARIABLE_START_ID, VariableState.ADDED, 0, attributes,
                0, timestamp, 0, len(encoded_name), len(payload),
                uuid.UUID(guid).bytes_le,
            )
            records.append((
                name, guid, attributes,
                header + encoded_name + payload, len(payload),
            ))

        required = sum(_align4(len(record)) for _, _, _, record, _ in records)
        available = self.end_offset - self.free_offset
        if required > available:
            raise VariableStoreFullError(
                '%d bytes required, %d bytes available' % (required, available)
            )
        if (
            self.data[self.free_offset:self.free_offset + required].count(
                b'\xff'
            )
            != required
        ):
            raise VariableStoreFullError('free space is not erased')

        for name, guid, attributes, record, payload_size in records:
            record_end = self.free_offset + len(record)
            self.data[self.free_offset:record_end] = record
            location = VariableLocation(
                record_end - payload_size, payload_size, attributes
            )
            self._index_variable((name, guid), VariableState.ADDED, location)
            self.free_offset = _align4(record_end)

    def save(self, path):
        # type: (str) -> None
        parent = os.path.dirname(path) or '.'
        fd, tmp_path = tempfile.mkstemp(
            dir=parent, prefix='.%s.' % os.path.basename(path)
        )
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(self.data)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(path):
                st = os.stat(path)
                os.chmod(tmp_path, st.st_mode & 0o7777)
                os.chown(tmp_path, st.st_uid, st.st_gid)
            os.rename(tmp_path, path)
            directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise


def _variable_bounds(data):
    # Normal boots also support layouts that cannot be migrated.
    if (
        data[FV_SIGNATURE_OFFSET:FV_SIGNATURE_OFFSET + len(FV_SIGNATURE)]
        != FV_SIGNATURE
    ):
        raise Exception('not an OVMF firmware volume')
    header_size = struct.unpack_from('<H', data, FV_PREFIX.size)[0]
    size_offset = header_size + 16
    if (
        uuid.UUID(bytes_le=bytes(data[header_size:size_offset]))
        != EFI_AUTHENTICATED_VARIABLE_GUID
    ):
        raise Exception('not an authenticated variable store')
    size = struct.unpack_from('<I', data, size_offset)[0]
    return header_size + VARIABLE_STORE_HEADER.size, header_size + size


def check_firmware_volume(path):
    # Cold copies only require a complete volume, even for CSM.
    size = os.path.getsize(path)
    with open(path, 'rb') as fd:
        header = fd.read(FV_PREFIX.size)
    if len(header) < FV_PREFIX.size:
        raise InvalidFirmwareVolumeError('not an OVMF firmware volume')
    _, fv_length, signature, _ = FV_PREFIX.unpack(header)
    if signature != FV_SIGNATURE:
        raise InvalidFirmwareVolumeError('not an OVMF firmware volume')
    if fv_length > size:
        raise InvalidFirmwareVolumeError(
            'truncated firmware volume: %d bytes expected, %d bytes found'
            % (fv_length, size)
        )
