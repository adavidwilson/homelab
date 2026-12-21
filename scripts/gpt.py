#!/usr/bin/env python3
"""Minimal GPT reader/writer used for rootless raw->ISO conversion and seed injection.

Only what IncusOS images need: 128-byte entries, protective MBR, primary + backup GPT.
GUIDs, names, attributes and type GUIDs are copied verbatim from the source image.
"""

import itertools
import struct
import sys
import zlib
from pathlib import Path

GPT_SIGNATURE = b"EFI PART"
GPT_HEADER_FMT = "<8sIIIIQQQQ16sQIII"
GPT_HEADER_SIZE = 92


def _guid_str(raw: bytes) -> str:
    d1, d2, d3 = struct.unpack("<IHH", raw[:8])
    d4 = raw[8:10].hex()
    d5 = raw[10:16].hex()
    return f"{d1:08x}-{d2:04x}-{d3:04x}-{d4}-{d5}"


class Partition:
    def __init__(self, raw: bytes, entry_size: int):
        self.type_guid = raw[0:16]
        self.unique_guid = raw[16:32]
        self.first_lba, self.last_lba, self.attributes = struct.unpack(
            "<QQQ", raw[32:56]
        )
        name = raw[56:128].decode("utf-16-le").rstrip("\x00")
        self.name = name
        self.raw = bytearray(raw[:entry_size])

    def with_lbas(self, first: int, last: int):
        raw = bytearray(self.raw)
        struct.pack_into("<QQ", raw, 32, first, last)
        return Partition(bytes(raw), len(raw))

    @property
    def sectors(self) -> int:
        return self.last_lba - self.first_lba + 1

    def __repr__(self):
        return (
            f"Partition(name={self.name!r}, type={_guid_str(self.type_guid)}, "
            f"guid={_guid_str(self.unique_guid)}, first={self.first_lba}, last={self.last_lba})"
        )


class GPT:
    def __init__(self, path: Path, sector_size: int = 512):
        self.path = Path(path)
        self.sector_size = sector_size
        with open(self.path, "rb") as f:
            f.seek(self.sector_size)
            header = f.read(92)
            if len(header) < 92 or header[:8] != GPT_SIGNATURE:
                raise ValueError(f"{path} does not contain a GPT header at LBA 1")
            fields = struct.unpack(GPT_HEADER_FMT, header)
            (
                _sig,
                self.revision,
                self.header_size,
                self.header_crc,
                _reserved,
                self.current_lba,
                self.backup_lba,
                self.first_usable_lba,
                self.last_usable_lba,
                self.disk_guid,
                self.entries_lba,
                self.num_entries,
                self.entry_size,
                self.entries_crc,
            ) = fields

            f.seek(self.entries_lba * sector_size)
            entries_raw = f.read(self.num_entries * self.entry_size)

        self.entries_raw = entries_raw
        self.partitions = []
        for i in range(self.num_entries):
            raw = entries_raw[i * self.entry_size : (i + 1) * self.entry_size]
            if raw[:16] == b"\x00" * 16:
                continue
            self.partitions.append(Partition(raw, self.entry_size))

    def verify(self) -> None:
        """Verify primary header/entries CRCs and the backup GPT at backup_lba."""
        with open(self.path, "rb") as f:
            f.seek(self.sector_size)
            hdr = bytearray(f.read(self.sector_size)[:GPT_HEADER_SIZE])
            crc_stored = struct.unpack_from("<I", hdr, 16)[0]
            hdr[16:20] = b"\x00\x00\x00\x00"
            if zlib.crc32(hdr) & 0xFFFFFFFF != crc_stored:
                raise ValueError("GPT primary header CRC mismatch")
            if zlib.crc32(self.entries_raw) & 0xFFFFFFFF != self.entries_crc:
                raise ValueError("GPT partition entries CRC mismatch")

            f.seek(self.backup_lba * self.sector_size)
            bhdr = f.read(GPT_HEADER_SIZE)
            if len(bhdr) < GPT_HEADER_SIZE or bhdr[:8] != GPT_SIGNATURE:
                raise ValueError("GPT backup header missing")
            fields = struct.unpack(GPT_HEADER_FMT, bhdr)
            bcrc = fields[3]
            bhdr_mut = bytearray(bhdr)
            bhdr_mut[16:20] = b"\x00\x00\x00\x00"
            if zlib.crc32(bhdr_mut) & 0xFFFFFFFF != bcrc:
                raise ValueError("GPT backup header CRC mismatch")
            if fields[5] != self.backup_lba or fields[6] != 1:
                raise ValueError("GPT backup header LBAs inconsistent")
            # The backup header points at the backup entries array; its CRC must match.
            backup_entries_lba = fields[10]
            f.seek(backup_entries_lba * self.sector_size)
            backup_entries = f.read(self.num_entries * self.entry_size)
            if zlib.crc32(backup_entries) & 0xFFFFFFFF != fields[13]:
                raise ValueError("GPT backup entries CRC mismatch")

            # Check partitions are within usable bounds and non-overlapping.
            ranges = []
            for p in self.partitions:
                if (
                    p.first_lba < self.first_usable_lba
                    or p.last_lba > self.last_usable_lba
                ):
                    raise ValueError(f"partition {p.name} outside usable LBA range")
                ranges.append((p.first_lba, p.last_lba, p.name))
            ranges.sort()
            for (a1, a2, an), (b1, b2, bn) in itertools.pairwise(ranges):
                if b1 <= a2:
                    raise ValueError(f"partitions {an} and {bn} overlap")

    def find(self, label: str) -> Partition:
        for p in self.partitions:
            if p.name == label:
                return p
        raise KeyError(f"no partition labelled {label!r}")

    def partition_bytes(self, p: Partition) -> tuple[int, int]:
        """Return (offset, size) in bytes for a partition in this GPT's sector size."""
        offset = p.first_lba * self.sector_size
        size = p.sectors * self.sector_size
        return offset, size


def _build_entries(partitions, num_entries, entry_size):
    raw = bytearray(num_entries * entry_size)
    for i, p in enumerate(partitions):
        entry = bytearray(entry_size)
        entry[:128] = p.raw[:128]
        raw[i * entry_size : (i + 1) * entry_size] = entry
    return bytes(raw)


def _write_gpt_at(
    f,
    sector_size,
    entries_lba,
    entries_raw,
    header_lba,
    backup_lba,
    first_usable,
    last_usable,
    disk_guid,
    num_entries,
    entry_size,
):
    entries_crc = zlib.crc32(entries_raw) & 0xFFFFFFFF
    header = bytearray(
        struct.pack(
            GPT_HEADER_FMT,
            GPT_SIGNATURE,
            0x00010000,
            GPT_HEADER_SIZE,
            0,
            0,
            header_lba,
            backup_lba,
            first_usable,
            last_usable,
            disk_guid,
            entries_lba,
            num_entries,
            entry_size,
            entries_crc,
        )
    )
    header.extend(b"\x00" * (sector_size - len(header)))
    header_crc = zlib.crc32(header[:GPT_HEADER_SIZE]) & 0xFFFFFFFF
    struct.pack_into("<I", header, 16, header_crc)

    f.seek(header_lba * sector_size)
    f.write(header)
    f.seek(entries_lba * sector_size)
    f.write(entries_raw)


def _protective_mbr(total_sectors: int, sector_size: int) -> bytes:
    mbr = bytearray(512)
    size = min(total_sectors - 1, 0xFFFFFFFF)
    struct.pack_into(
        "<BBBBBBBBII", mbr, 446, 0x00, 0x00, 0x02, 0x00, 0xEE, 0xFF, 0xFF, 0xFF, 1, size
    )
    mbr[510:512] = b"\x55\xaa"
    return bytes(mbr)


def write_iso_from_raw(src: Path, dst: Path, sector_size: int = 2048, progress=None):
    """Create a GPT disk image with larger logical sectors preserving byte offsets.

    Partitions keep their exact byte offsets and sizes (all IncusOS partitions are
    MiB-aligned), so seed injection works with the same byte offsets on raw and ISO.
    """
    src = Path(src)
    gpt = GPT(src, 512)
    if sector_size not in (512, 2048, 4096):
        raise ValueError("unsupported sector size")

    parts = []
    max_end = 0
    for p in gpt.partitions:
        offset, size = gpt.partition_bytes(p)
        if offset % sector_size != 0:
            raise ValueError(
                f"partition {p.name} offset {offset} not aligned to {sector_size}"
            )
        if size % sector_size != 0:
            raise ValueError(
                f"partition {p.name} size {size} not aligned to {sector_size}"
            )
        first = offset // sector_size
        last = first + size // sector_size - 1
        parts.append(p.with_lbas(first, last))
        max_end = max(max_end, offset + size)

    entries_bytes = gpt.num_entries * gpt.entry_size
    entries_sectors = (entries_bytes + sector_size - 1) // sector_size
    backup_entries_lba = max_end // sector_size + 1 + 1  # align with 1 sector gap
    backup_entries_lba = (max_end + sector_size - 1) // sector_size + 1
    backup_lba = backup_entries_lba + entries_sectors
    total_sectors = backup_lba + 1
    total_size = total_sectors * sector_size

    dst = Path(dst)
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        fout.truncate(total_size)

        # Copy partition contents at the same byte offsets.
        for p, sp in zip(parts, gpt.partitions):
            offset, size = gpt.partition_bytes(sp)
            fin.seek(offset)
            fout.seek(offset)
            remaining = size
            while remaining:
                chunk = fin.read(min(8 * 1024 * 1024, remaining))
                if not chunk:
                    raise OSError(f"short read while copying {sp.name}")
                fout.write(chunk)
                remaining -= len(chunk)
            if progress:
                progress(sp.name, size)

        entries_raw = _build_entries(parts, gpt.num_entries, gpt.entry_size)

        # Protective MBR + primary GPT.
        fout.seek(0)
        fout.write(_protective_mbr(total_sectors, sector_size))
        # Pad MBR to one logical sector.
        fout.seek(sector_size - 512)
        fout.write(b"\x00" * (sector_size - 512))

        first_usable = 2 + entries_sectors
        last_usable = backup_entries_lba - 1

        _write_gpt_at(
            fout,
            sector_size,
            2,
            entries_raw,
            1,
            backup_lba,
            first_usable,
            last_usable,
            gpt.disk_guid,
            gpt.num_entries,
            gpt.entry_size,
        )
        # Backup GPT (entries then header).
        _write_gpt_at(
            fout,
            sector_size,
            backup_entries_lba,
            entries_raw,
            backup_lba,
            1,
            first_usable,
            last_usable,
            gpt.disk_guid,
            gpt.num_entries,
            gpt.entry_size,
        )

    return total_size


def main():
    if len(sys.argv) >= 2 and sys.argv[1] in ("show", "check"):
        path = Path(sys.argv[2])
        sector = int(sys.argv[3]) if len(sys.argv) > 3 else 512
        g = GPT(path, sector)
        g.verify()
        print(
            f"disk_guid={_guid_str(g.disk_guid)} sector_size={sector} partitions={len(g.partitions)}"
        )
        for p in g.partitions:
            off, size = g.partition_bytes(p)
            print(
                f"  {p.name:24s} type={_guid_str(p.type_guid)} guid={_guid_str(p.unique_guid)} "
                f"offset={off} size={size}"
            )
        return

    if len(sys.argv) == 4 and sys.argv[1] == "raw2iso":
        src, dst = Path(sys.argv[2]), Path(sys.argv[3])

        def progress(name, size):
            print(f"copied {name} ({size / 1048576:.1f} MiB)", flush=True)

        size = write_iso_from_raw(src, dst, 2048, progress)
        print(f"wrote {dst} ({size / 1048576:.1f} MiB)")
        return

    print(
        "usage: gpt.py show <image> [sector_size] | gpt.py raw2iso <raw> <iso>",
        file=sys.stderr,
    )
    sys.exit(2)


if __name__ == "__main__":
    main()
