"""Make an x86 RouterOS CHR image boot with UEFI instead of a BIOS.

Rewrites a never-booted image in the layout that MikroTik's installer uses on UEFI machines and the
arm64 image ships with: a FAT32 boot partition with the kernel at 1 MiB, and RouterOS from 34 MiB
to 2 MiB before the end of the disk. The input is never changed, and the same inputs always produce
a byte-identical output. Honors SOURCE_DATE_EPOCH.
"""

import argparse
import math
import os
import struct
import subprocess
import sys
import tempfile
import zlib
from datetime import UTC, datetime
from pathlib import Path

from chr_tools.info import STORE, SYSTEM, Image, copy_raw, tool

SECTOR = 512
KERNEL = "/EFI/BOOT/BOOTX64.EFI"
# The boot partition takes 33 MiB from 1 MiB, the smallest whole MiB that holds a FAT32, and
# RouterOS follows. When it boots, RouterOS grows its partition to end 2 MiB before the end of
# the disk and puts the backup GPT entries right behind it.
BOOT_START, BOOT_SECTORS, ROUTEROS_START, TAIL = 2048, 67584, 69632, 4096
# Status, CHS start, type and CHS end of both MBR entries, as MikroTik writes them.
MBR_ENTRIES = b"\x80\x00\x01\x00\x83\xf1\xfe\xfe", b"\x00\xf1\xfe\xfe\x83\xf1\xfe\xfe"
# FAT32 as the installer formats the boot partition: 32 reserved sectors with the FSInfo sector at
# 1 and copies of both at 6, two FATs of 520 sectors and 66512 clusters of one sector, just over the
# 65525 that FAT32 needs. The root directory is the first cluster.
RESERVED, FATS, FAT_SECTORS, ROOT = 32, 2, 520, 2
LABEL, DIRECTORY, ARCHIVE, END = 0x08, 0x10, 0x20, 0x0FFFFFFF


def fat32(files: dict[str, bytes], hidden: int, serial: int, time: int) -> bytes:
    """Returns the boot partition as a FAT32 volume that holds FILES, all stamped with TIME.
    HIDDEN is the number of sectors in front of it."""
    first_data = RESERVED + FATS * FAT_SECTORS
    clusters = BOOT_SECTORS - first_data
    volume = bytearray(BOOT_SECTORS * SECTOR)
    fat = [0x0FFFFFF8, END]  # the media type, then a volume that is clean and without errors
    moment = datetime.fromtimestamp(max(time, 315532800), UTC)  # FAT dates start in 1980
    date = (moment.year - 1980) << 9 | moment.month << 5 | moment.day
    clock = moment.hour << 11 | moment.minute << 5 | moment.second // 2

    def store(cluster: int, data: bytes) -> None:
        offset = (first_data + cluster - 2) * SECTOR
        volume[offset : offset + len(data)] = data

    def allocate(data: bytes) -> int:
        """Stores DATA in new clusters and returns the first one."""
        first, count = len(fat), max(1, math.ceil(len(data) / SECTOR))
        if first + count > clusters + 2:
            raise ValueError(f"the files do not fit into {clusters} clusters")
        fat.extend([*range(first + 1, first + count), END])
        store(first, data)
        return first

    def entry(name: str, attributes: int, cluster: int, size: int) -> bytes:
        stem, _, extension = name.partition(".") if name not in (".", "..") else (name, "", "")
        short = f"{stem:<8}{extension:<3}".encode("ascii")
        # Name, attributes, reserved, creation time (tenths, time, date), access date, high half of
        # the cluster, write time and date, low half of the cluster, size.
        return struct.pack(
            "<11sBBBHHHHHHHI", short, attributes, 0, 0, clock, date, date, cluster >> 16, clock,
            date, cluster & 0xFFFF, size,
        )  # fmt: skip

    def directory(tree: dict, cluster: int, parent: int) -> None:
        """Stores the subdirectories and files of TREE, then its entries in CLUSTER."""
        if cluster == ROOT:
            records = [entry("EFI BOOT", LABEL, 0, 0)]  # the label of the boot sector
        else:
            records = [entry(".", DIRECTORY, cluster, 0), entry("..", DIRECTORY, parent, 0)]
        for name, child in sorted(tree.items()):
            if isinstance(child, dict):
                subdirectory = allocate(b"")
                directory(child, subdirectory, 0 if cluster == ROOT else cluster)
                records.append(entry(name, DIRECTORY, subdirectory, 0))
            else:
                records.append(entry(name, ARCHIVE, allocate(child), len(child)))
        if len(records) * 32 > SECTOR:
            raise ValueError("a directory has more entries than one cluster holds")
        store(cluster, b"".join(records))

    tree: dict = {}
    for path, data in files.items():
        *parents, name = path.strip("/").upper().split("/")
        node = tree
        for parent in parents:
            node = node.setdefault(parent, {})
        node[name] = data
    directory(tree, allocate(b""), 0)

    table = struct.pack(f"<{len(fat)}I", *fat)
    for copy in range(FATS):
        offset = (RESERVED + copy * FAT_SECTORS) * SECTOR
        volume[offset : offset + len(table)] = table
    free = clusters + 2 - len(fat)
    fsinfo = struct.pack("<I480xIII12xI", 0x41615252, 0x61417272, free, len(fat), 0xAA550000)
    for copy in (0, 6):
        volume[copy * SECTOR : (copy + 2) * SECTOR] = boot_sector(hidden, serial) + fsinfo
    return bytes(volume)


def boot_sector(hidden: int, serial: int) -> bytes:
    """Returns the first sector of the boot partition, which describes the FAT32 volume. Its
    geometry of 62 sectors and 242 heads is that of the CHS values in the MBR entries."""
    boot = struct.pack(
        "<3s8sHBHBHHBHHHIIIHHIHH12xBBBI11s8s", b"\xeb\x58\x90", b"MSWIN4.1", SECTOR, 1, RESERVED,
        FATS, 0, 0, 0xF8, 0, 62, 242, hidden, BOOT_SECTORS, FAT_SECTORS, 0, 0, ROOT, 1, 6, 0x80, 0,
        0x29, serial, b"EFI BOOT   ", b"FAT32   ",
    )  # fmt: skip
    # A BIOS that starts this volume gets control back through interrupt 0x18, then halts.
    code = b"\xcd\x18\xf4\xeb\xfd"
    return (boot + code).ljust(SECTOR - 2, b"\0") + b"\x55\xaa"


def gpt_header(
    guid: bytes, entries: bytes, size: int, *, lba: int, backup: int, last: int, table: int
) -> bytes:
    """Returns the GPT header at LBA for the ENTRIES of SIZE bytes at TABLE, with the partitions
    from BOOT_START to LAST."""
    header = struct.pack(
        "<8sIIIIQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, 0, lba, backup, BOOT_START, last, guid,
        table, len(entries) // size, size, zlib.crc32(entries),
    )  # fmt: skip
    crc = struct.pack("<I", zlib.crc32(header))
    return (header[:16] + crc + header[20:]).ljust(SECTOR, b"\0")


def resize(path: Path, sectors: int, time: int) -> None:
    """Shrinks or grows the filesystem in PATH to SECTORS, with TIME as its write time."""
    environment = {**os.environ, "E2FSPROGS_FAKE_TIME": str(time)}
    result = subprocess.run(
        [tool("resize2fs"), path, f"{sectors}s"],
        check=False, capture_output=True, text=True, env=environment,
    )  # fmt: skip
    if result.returncode:
        raise RuntimeError(f"resize2fs failed:\n{result.stderr}")
    with open(path, "r+b") as file:
        file.seek(1024 + 48)  # the write time in the superblock
        if struct.unpack("<I", file.read(4))[0] != time:
            raise RuntimeError(
                "this e2fsprogs ignores E2FSPROGS_FAKE_TIME, the image is not reproducible"
            )
        file.truncate(sectors * SECTOR)


def convert(source: Path, output: Path) -> None:
    """Writes SOURCE, a never-booted x86 CHR image or its .img.zip, to OUTPUT in the UEFI layout."""
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "")
    if epoch and not epoch.isdigit():
        raise ValueError(f"SOURCE_DATE_EPOCH must be a number of seconds, not {epoch!r}")
    work = output.with_name(f".{output.name}.part")
    try:
        copy_raw(source, work)
        image = Image(work, name=source)
        if image.exists(STORE):
            raise ValueError(f"{source} was already booted")
        with open(work, "rb") as disk:
            mbr, header = disk.read(SECTOR), disk.read(SECTOR)
        # The BIOS layout: the ext2 boot partition with the kernel, then RouterOS.
        boot, _, start, sectors = struct.unpack_from("<8xII8xII", mbr, 446)
        device = f"{work.resolve()}?offset={boot * SECTOR}"
        debugfs = [tool("debugfs"), "-R", f"cat {KERNEL}", device]
        kernel = subprocess.run(debugfs, check=False, capture_output=True).stdout
        if not kernel.startswith(b"MZ"):
            raise ValueError(f"{source} has no ext2 boot partition, it may boot with UEFI already")
        if header[:8] != b"EFI PART":
            raise ValueError(f"{source} has no GPT")

        # Without SOURCE_DATE_EPOCH, the time the system package was written into the image.
        time = int(epoch) if epoch else image.mtime(SYSTEM)
        total = work.stat().st_size // SECTOR
        end = total - TAIL  # the first sector behind RouterOS
        guid, (lba, count, size) = header[56:72], struct.unpack_from("<QII", header, 72)
        with tempfile.TemporaryDirectory() as temp:
            routeros = Path(temp, "routeros.img")
            with open(work, "rb") as disk:
                disk.seek(lba * SECTOR)
                table = bytearray(disk.read(count * size))
                disk.seek(start * SECTOR)
                routeros.write_bytes(disk.read(sectors * SECTOR))
            resize(routeros, end - ROUTEROS_START, time)
            # The GPT keeps the GUIDs, names and attributes of both partitions.
            struct.pack_into("<QQ", table, 32, BOOT_START, ROUTEROS_START - 1)
            struct.pack_into("<QQ", table, size + 32, ROUTEROS_START, end - 1)
            entries = bytes(table)
            partitions = struct.pack(
                "<8sII8sII", MBR_ENTRIES[0], BOOT_START, BOOT_SECTORS,
                MBR_ENTRIES[1], ROUTEROS_START, end - ROUTEROS_START,
            )  # fmt: skip
            layout = {
                446: partitions.ljust(64, b"\0"),
                SECTOR: gpt_header(
                    guid, entries, size, lba=1, backup=total - 1, last=end - 1, table=2
                ),
                2 * SECTOR: entries,
                BOOT_START * SECTOR: fat32({KERNEL: kernel}, BOOT_START, time & 0xFFFFFFFF, time),
                ROUTEROS_START * SECTOR: routeros.read_bytes(),
                end * SECTOR: entries,
                (total - 1) * SECTOR: gpt_header(
                    guid, entries, size, lba=total - 1, backup=1, last=end - 1, table=end
                ),
            }
            with open(work, "r+b") as disk:
                # Only the MBR stays, with its boot code and the zeros where RouterOS writes its
                # system ID on the first boot. Every sector that the layout leaves out is zero.
                disk.truncate(SECTOR)
                disk.truncate(total * SECTOR)
                for offset, data in layout.items():
                    disk.seek(offset)
                    disk.write(data)
        Image(work, name=source).check()
        work.replace(output)
    finally:
        work.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "image", type=Path, help="never-booted x86 raw CHR image, or MikroTik's .img.zip"
    )
    parser.add_argument("output", type=Path, help="where to write the raw image for UEFI")
    args = parser.parse_args(argv)
    try:
        convert(args.image, args.output)
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(f"{parser.prog}: {error}")
    print(f"wrote {args.output}")


if __name__ == "__main__":
    main()
