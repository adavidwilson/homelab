"""Build a tiny FAT12 VFAT image for cloud-init NoCloud (label CIDATA).

Pure standard library: no mtools/xorriso/genisoimage dependency on the client
or builder host. Long file names (user-data, meta-data) are written as VFAT
LFN directory entries.
"""

from __future__ import annotations

import struct

SECTOR = 512
SECTORS = 2880
RESERVED = 1
NUM_FATS = 2
FAT_SECTORS = 9
ROOT_ENTRIES = 224
ROOT_SECTORS = ROOT_ENTRIES * 32 // SECTOR
DATA_START_SECTOR = RESERVED + NUM_FATS * FAT_SECTORS + ROOT_SECTORS
CLUSTERS = SECTORS - DATA_START_SECTOR


class FatError(RuntimeError):
    pass


def _short_alias(name: str, index: int) -> str:
    upper = name.upper()
    if "." in upper:
        base, ext = upper.rsplit(".", 1)
    else:
        base, ext = upper, ""
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$%'-@~!#(){}^&`")
    base = "".join(c if c in allowed else "_" for c in base) or "FILE"
    ext = "".join(c if c in allowed else "_" for c in ext)[:3]
    suffix = f"~{index}"
    base = base[: 8 - len(suffix)] + suffix
    return base.ljust(8) + ext.ljust(3)


def _lfn_checksum(short11: bytes) -> int:
    total = 0
    for byte in short11:
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


def _lfn_entries(name: str, short11: bytes) -> list[bytes]:
    checksum = _lfn_checksum(short11)
    units = [ord(ch) for ch in name]
    # UTF-16 surrogate pairs for non-BMP (not expected for seed file names).
    utf16 = name.encode("utf-16-le")
    units = [utf16[i] | (utf16[i + 1] << 8) for i in range(0, len(utf16), 2)]
    if len(units) % 13:
        units.append(0x0000)
        while len(units) % 13:
            units.append(0xFFFF)
    chunks = [units[i : i + 13] for i in range(0, len(units), 13)]
    entries: list[bytes] = []
    count = len(chunks)
    for seq, chunk in enumerate(reversed(chunks), start=1):
        # Sequence numbers count down toward the 8.3 entry: last chunk gets
        # count|0x40, then count-1 ... 1.
        number = count - seq + 1
        if seq == 1:
            number |= 0x40
        entry = bytearray(32)
        entry[0] = number
        first = chunk[0:5]
        middle = chunk[5:11]
        last = chunk[11:13]
        for i, unit in enumerate(first):
            struct.pack_into("<H", entry, 1 + 2 * i, unit)
        entry[11] = 0x0F
        entry[12] = 0x00
        entry[13] = checksum
        for i, unit in enumerate(middle):
            struct.pack_into("<H", entry, 14 + 2 * i, unit)
        struct.pack_into("<H", entry, 26, 0)
        for i, unit in enumerate(last):
            struct.pack_into("<H", entry, 28 + 2 * i, unit)
        entries.append(bytes(entry))
    return entries


def _short_entry(short11: bytes, cluster: int, size: int) -> bytes:
    entry = bytearray(32)
    entry[0:11] = short11
    entry[11] = 0x20
    entry[12] = 0x00
    entry[26] = cluster & 0xFF
    entry[27] = (cluster >> 8) & 0xFF
    struct.pack_into("<I", entry, 28, size)
    return bytes(entry)


def _set_fat12(fat: bytearray, cluster: int, value: int) -> None:
    offset = cluster * 3 // 2
    if cluster % 2 == 0:
        fat[offset] = value & 0xFF
        fat[offset + 1] = (fat[offset + 1] & 0xF0) | ((value >> 8) & 0x0F)
    else:
        fat[offset] = (fat[offset] & 0x0F) | ((value << 4) & 0xF0)
        fat[offset + 1] = (value >> 4) & 0xFF


def build_seed_image(files: dict[str, str | bytes], *, label: str = "CIDATA") -> bytes:
    """Return a 1.44 MiB FAT12 image containing ``files`` (LFN supported)."""
    if len(label) > 11:
        raise FatError("volume label must be <= 11 characters")
    image = bytearray(SECTORS * SECTOR)

    # Boot sector / BPB.
    boot = bytearray(SECTOR)
    boot[0:3] = b"\xeb\x3c\x90"
    boot[3:11] = b"MSDOS5.0"
    struct.pack_into("<H", boot, 11, SECTOR)
    boot[13] = 1  # sectors per cluster
    struct.pack_into("<H", boot, 14, RESERVED)
    boot[16] = NUM_FATS
    struct.pack_into("<H", boot, 17, ROOT_ENTRIES)
    struct.pack_into("<H", boot, 19, SECTORS)
    boot[21] = 0xF0
    struct.pack_into("<H", boot, 22, FAT_SECTORS)
    struct.pack_into("<H", boot, 24, 18)
    struct.pack_into("<H", boot, 26, 2)
    struct.pack_into("<I", boot, 28, 0)
    struct.pack_into("<I", boot, 32, 0)
    boot[36] = 0x00
    boot[38] = 0x29
    struct.pack_into("<I", boot, 39, 0x484F4D45)
    boot[43:54] = label.upper().ljust(11).encode("ascii")
    boot[54:62] = b"FAT12   "
    boot[510:512] = b"\x55\xaa"
    image[0:SECTOR] = boot

    fat = bytearray(FAT_SECTORS * SECTOR)
    fat[0] = 0xF0
    fat[1] = 0xFF
    fat[2] = 0xFF  # cluster 0: 0xFF0, cluster 1: 0xFFF
    next_cluster = 2

    root = bytearray(ROOT_SECTORS * SECTOR)
    root_entries: list[bytes] = []
    label_entry = bytearray(32)
    label_entry[0:11] = label.upper().ljust(11).encode("ascii")
    label_entry[11] = 0x08
    root_entries.append(bytes(label_entry))

    for index, (raw_name, content) in enumerate(sorted(files.items()), start=1):
        name = raw_name.strip("/")
        if "/" in name or not name or len(name) > 255:
            raise FatError(f"unsupported seed file name: {raw_name!r}")
        data = content.encode() if isinstance(content, str) else bytes(content)
        short11 = _short_alias(name, index).encode("ascii")
        if len(short11) != 11:
            raise FatError(f"bad short alias for {name!r}")
        cluster_count = (len(data) + SECTOR - 1) // SECTOR
        first_cluster = 0
        if cluster_count:
            first_cluster = next_cluster
            if next_cluster + cluster_count > CLUSTERS + 2:
                raise FatError("seed files do not fit in the FAT12 image")
            for i in range(cluster_count):
                cluster = next_cluster + i
                nxt = cluster + 1 if i + 1 < cluster_count else 0xFFF
                _set_fat12(fat, cluster, nxt)
                start_sector = DATA_START_SECTOR + (cluster - 2)
                chunk = data[i * SECTOR : (i + 1) * SECTOR]
                offset = start_sector * SECTOR
                image[offset : offset + len(chunk)] = chunk
            next_cluster += cluster_count
        root_entries.extend(_lfn_entries(name, short11))
        root_entries.append(_short_entry(short11, first_cluster, len(data)))
        if len(root_entries) > ROOT_ENTRIES:
            raise FatError("too many root directory entries")

    for i, entry in enumerate(root_entries):
        root[i * 32 : (i + 1) * 32] = entry

    for fat_index in range(NUM_FATS):
        start = (RESERVED + fat_index * FAT_SECTORS) * SECTOR
        image[start : start + len(fat)] = fat
    root_start = (RESERVED + NUM_FATS * FAT_SECTORS) * SECTOR
    image[root_start : root_start + len(root)] = root
    return bytes(image)


def build_cloud_init_seed(
    user_data: str, meta_data: str, *, network_config: str | None = None
) -> bytes:
    files: dict[str, str | bytes] = {
        "user-data": user_data,
        "meta-data": meta_data,
    }
    if network_config:
        files["network-config"] = network_config
    return build_seed_image(files, label="CIDATA")
