"""A bounded, byte-exact delta for WJDR's Windows portable EXE."""

from __future__ import annotations

import gzip
import hashlib
import io
from pathlib import Path
import struct
from typing import TYPE_CHECKING
import zipfile

if TYPE_CHECKING:
    import mmap

MAGIC = b"WJDRDELTA1\0"
RECORD = struct.Struct("<III")
CHUNK = 1024 * 1024


def file_sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def apply_delta(base: Path, delta: Path, output: Path, expected_size: int, expected_hash: str) -> None:
    digest = hashlib.sha256()
    written = 0
    with base.open("rb") as original, gzip.open(delta, "rb") as patch:
        base_size = base.stat().st_size
        if patch.read(len(MAGIC)) != MAGIC or patch.read(32) != hashlib.file_digest(original, "sha256").digest():
            raise ValueError("Delta does not match the installed portable")

        with output.open("xb") as target:
            while written < expected_size:
                header = patch.read(RECORD.size)
                if len(header) != RECORD.size:
                    raise ValueError("Truncated delta record")
                literal, offset, count = RECORD.unpack(header)
                if not 0 < literal + count <= expected_size - written or offset + count > base_size:
                    raise ValueError("Delta record outside portable bounds")
                original.seek(offset)
                for stream, remaining in ((patch, literal), (original, count)):
                    while remaining:
                        chunk = stream.read(min(remaining, CHUNK))
                        if not chunk:
                            raise ValueError("Truncated delta body")
                        target.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                written += literal + count

            if patch.read(1) or digest.hexdigest() != expected_hash:
                raise ValueError("Reconstructed portable hash mismatch")


def _payload(image: mmap.mmap) -> tuple[int, bytes]:
    # The launcher's embedded ZIP is complete, with the integrity manifest after it.
    end = image.rfind(b"PK\x05\x06")
    if end < 0 or end + 22 > len(image):
        raise ValueError("Missing portable payload ZIP")
    directory_size, directory_offset, comment_size = struct.unpack_from("<IIH", image, end + 12)
    start = end - directory_size - directory_offset
    if start < 0 or image[start:start + 4] != b"PK\x03\x04":
        raise ValueError("Invalid embedded payload ZIP")
    return start, image[start:end + 22 + comment_size]


def _member_start(image: mmap.mmap, base: int, entry: zipfile.ZipInfo) -> int:
    header = base + entry.header_offset
    if image[header:header + 4] != b"PK\x03\x04":
        raise ValueError("Invalid portable ZIP member")
    name_size, extra_size = struct.unpack_from("<HH", image, header + 26)
    return header + 30 + name_size + extra_size


def create_delta(base: Path, portable: Path, output: Path) -> None:
    """Create a delta from already accepted WJDR portable files."""
    import mmap

    with base.open("rb") as a, portable.open("rb") as b, \
            mmap.mmap(a.fileno(), 0, access=mmap.ACCESS_READ) as old, \
            mmap.mmap(b.fileno(), 0, access=mmap.ACCESS_READ) as new:
        old_start, old_payload = _payload(old)
        new_start, new_payload = _payload(new)
        with zipfile.ZipFile(io.BytesIO(old_payload)) as previous, \
                zipfile.ZipFile(io.BytesIO(new_payload)) as target, \
                output.open("xb") as file, gzip.GzipFile(fileobj=file, mode="wb", compresslevel=3, mtime=0) as patch:
            patch.write(MAGIC)
            patch.write(hashlib.sha256(old).digest())
            previous_entries = {entry.filename: entry for entry in previous.infolist()}
            cursor = 0
            for member in sorted(target.infolist(), key=lambda entry: entry.header_offset):
                origin = previous_entries.get(member.filename)
                size = member.compress_size
                if origin is None or not size or (origin.CRC, origin.compress_size) != (member.CRC, size):
                    continue
                original = _member_start(old, old_start, origin)
                location = _member_start(new, new_start, member)
                if old[original:original + size] != new[location:location + size]:
                    continue
                patch.write(RECORD.pack(location - cursor, original, size))
                patch.write(new[cursor:location])
                cursor = location + size
            if cursor < len(new):
                patch.write(RECORD.pack(len(new) - cursor, 0, 0))
                patch.write(new[cursor:])
