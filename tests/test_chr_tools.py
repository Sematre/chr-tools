import json
import os
import shutil
import struct
import subprocess
import uuid
import zlib
from pathlib import Path

import pytest

from chr_tools.bootstrap import bootstrap
from chr_tools.info import (
    Image,
    decode_device_mode,
    describe,
    encode_device_mode,
    main,
    printable,
    tool,
)
from chr_tools.npk import parse_package
from chr_tools.uefi import convert

KERNEL = b"MZ" + bytes(0x3A) + struct.pack("<I", 0x40) + b"PE\0\0" + bytes(range(256)) * 400


def npk(
    name: str, version=(7, 24, 5), stage=b"f", architecture=b"arm64", channel=b"stable"
) -> bytes:
    major, minor, patch = version
    header = name.encode().ljust(16, b"\0") + bytes([patch]) + stage + bytes([minor, major])
    parts = [(1, header + struct.pack("<I", 1790691687)), (16, architecture)]
    parts += [(24, channel)] if channel else []
    body = b"".join(struct.pack("<HI", kind, len(data)) + data for kind, data in parts)
    return b"\x1e\xf1\xd0\xba" + struct.pack("<I", len(body)) + body


@pytest.fixture
def image(tmp_path: Path) -> Path:
    """A minimal CHR-like image: ext4 on MBR partition 2, holding a system package."""
    try:
        mke2fs = tool("mke2fs")
    except RuntimeError:
        pytest.skip("needs e2fsprogs")
    root = tmp_path / "root"
    (root / "rw").mkdir(parents=True)
    (root / "var/pdb/system").mkdir(parents=True)
    (root / "var/pdb/system/image").write_bytes(npk("system"))
    partition = bytes([0, 0, 0, 0, 0x83, 0, 0, 0]) + struct.pack("<II", 2048, 16384)
    mbr = bytes(462) + partition + bytes(32) + b"\x55\xaa"
    path = tmp_path / "chr.img"
    path.write_bytes(mbr.ljust(9 << 20, b"\0"))
    subprocess.run(
        [mke2fs, "-qF", "-t", "ext4", "-d", root, "-E", "offset=1048576", path, "8M"], check=True
    )
    return path


@pytest.fixture
def x86_image(tmp_path: Path) -> Path:
    """An x86 CHR-like image of 128 MiB in the BIOS layout: ext2 with the kernel at sector 34,
    RouterOS at sector 65570, and a GPT with both."""
    try:
        mke2fs = tool("mke2fs")
    except RuntimeError:
        pytest.skip("needs e2fsprogs")
    boot, routeros = tmp_path / "boot", tmp_path / "routeros"
    (boot / "EFI/BOOT").mkdir(parents=True)
    (boot / "EFI/BOOT/BOOTX64.EFI").write_bytes(KERNEL)
    (routeros / "rw").mkdir(parents=True)
    (routeros / "var/pdb/system").mkdir(parents=True)
    (routeros / "var/pdb/system/image").write_bytes(npk("system", architecture=b"i386"))
    path = tmp_path / "x86.img"
    with open(path, "wb") as file:
        file.truncate(128 << 20)
    partitions = [
        ("ext2", boot, 34, 65536, "c12a7328-f81f-11d2-ba4b-00a0c93ec93b", "RouterOS Boot"),
        ("ext4", routeros, 65570, 192478, "0fc63daf-8483-4772-8e79-3d69d8477de4", "RouterOS"),
    ]
    mbr, entries = bytes(336) + b"\x01" + bytes(109), b""  # byte 336 marks CHR images
    for index, (kind, root, start, sectors, guid, name) in enumerate(partitions):
        command: list[str | Path] = [mke2fs, "-qF", "-t", kind, "-b", "4096", "-d", root]
        command += ["-E", f"offset={start * 512}", path, str(sectors // 8)]
        subprocess.run(command, check=True)
        active, attributes = (0x80, 4) if index == 0 else (0, 0)
        mbr += struct.pack("<B3xB3xII", active, 0x83, start, sectors)
        entries += struct.pack(
            "<16s16sQQQ72s", uuid.UUID(guid).bytes_le, bytes([index + 1]) * 16, start,
            start + sectors - 1, attributes, name.encode("utf-16-le"),
        )  # fmt: skip
    header = struct.pack("<8s48x16sQII", b"EFI PART", bytes([9]) * 16, 2, 128, 128)
    with open(path, "r+b") as file:
        file.write(mbr.ljust(510, b"\0") + b"\x55\xaa" + header.ljust(512, b"\0") + entries)
    return path


def read_fat32(volume: bytes, path: str) -> bytes:
    """Reads a file from a FAT32 volume, independently of the code that writes it."""
    size, per_cluster, reserved, fats = struct.unpack_from("<HBHB", volume, 11)
    fat_sectors, root = struct.unpack_from("<I4xI", volume, 36)
    cluster_size, data = size * per_cluster, (reserved + fats * fat_sectors) * size

    def chain(cluster: int) -> bytes:
        content = b""
        while cluster < 0x0FFFFFF8:
            start = data + (cluster - 2) * cluster_size
            content += volume[start : start + cluster_size]
            (cluster,) = struct.unpack_from("<I", volume, reserved * size + 4 * cluster)
        return content

    content, length = chain(root), 0
    for name in path.strip("/").split("/"):
        stem, _, extension = name.partition(".")
        records = [content[offset : offset + 32] for offset in range(0, len(content), 32)]
        record = next(r for r in records if r[:11] == f"{stem:<8}{extension:<3}".encode())
        high, low, length = struct.unpack_from("<H4xHI", record, 20)
        content = chain(high << 16 | low)
    return content[:length]


@pytest.mark.parametrize(
    ("patch", "stage", "version"),
    [(5, b"f", "7.24.5"), (0, b"f", "7.24"), (3, b"c", "7.24rc3"), (3, b"b", "7.24beta3")],
)
def test_package_version(patch: int, stage: bytes, version: str) -> None:
    assert parse_package(npk("container", (7, 24, patch), stage)).version == version


def test_package_fields() -> None:
    package = parse_package(npk("container", architecture=b"i386", channel=None))
    assert (package.name, package.architecture, package.channel) == ("container", "x86", None)
    with pytest.raises(ValueError, match="not an NPK package"):
        parse_package(b"/system/identity/set name=router")


def test_device_mode_encoding() -> None:
    settings = {"container": "yes", "mode": "advanced", "zerotier": "no"}
    message = encode_device_mode(settings)
    assert message == bytes.fromhex("4d32010000290f4d321c0000010a000009001b000000")
    assert decode_device_mode(message) == settings


def test_bootstrap(image: Path, tmp_path: Path) -> None:
    script = tmp_path / "first-boot.rsc"
    script.write_text("/system/identity/set name=router\n")
    package = tmp_path / "container.npk"
    package.write_bytes(npk("container"))
    output = tmp_path / "out.img"
    original = image.read_bytes()

    def run() -> None:
        settings = {"mode": "rose", "container": "yes"}
        bootstrap(image, output, script=script, settings=settings, packages=[package])

    run()
    info = describe(Image(output))
    assert (info.booted, info.packages) == (False, ["container", "system"])
    assert info.device_mode == {"container": "yes", "mode": "rose"}
    assert info.first_boot_script == script.read_bytes()
    assert image.read_bytes() == original

    first = output.read_bytes()
    run()
    assert output.read_bytes() == first


def test_script_output(image: Path, tmp_path: Path, capsysbinary: pytest.CaptureFixture) -> None:
    script = tmp_path / "first-boot.rsc"
    script.write_bytes(b"/system/identity/set name=router\r\n:log info caf\xc3\xa9\n")
    output = tmp_path / "out.img"
    bootstrap(image, output, script=script)

    main([str(output), "--script"])
    assert capsysbinary.readouterr().out == script.read_bytes()
    main([str(output), "--json"])
    text = json.loads(capsysbinary.readouterr().out)["first_boot_script"]
    assert text == script.read_bytes().decode()
    with pytest.raises(SystemExit, match="has no first-boot script"):
        main([str(image), "--script"])


def test_printable() -> None:
    assert printable(b"ok\t\x1b[2J\r\n\xc2\x9b\xff") == "ok\t\\x1b[2J\\x0d\n\\x9b\ufffd"


def test_dry_run(image: Path, tmp_path: Path) -> None:
    commands = bootstrap(image, tmp_path / "out.img", settings={"container": "yes"}, dry_run=True)
    assert "write rw/rosmode.msg /rw/rosmode.msg\n" in commands
    assert not (tmp_path / "out.img").exists()


def test_rejects_package_of_other_version(image: Path, tmp_path: Path) -> None:
    package = tmp_path / "container.npk"
    package.write_bytes(npk("container", (7, 25, 3), b"c"))
    with pytest.raises(ValueError, match=r"7\.25rc3 arm64, the image is 7\.24\.5 arm64"):
        bootstrap(image, tmp_path / "out.img", packages=[package])
    assert not list(tmp_path.glob("*out.img*"))


def test_rejects_booted_image(image: Path, tmp_path: Path) -> None:
    Image(image).debugfs("-w", "-R", "mkdir /rw/store")
    with pytest.raises(ValueError, match="already booted"):
        bootstrap(image, tmp_path / "out.img", settings={"container": "yes"})


def test_uefi(x86_image: Path, tmp_path: Path) -> None:
    output = tmp_path / "uefi.img"
    original = x86_image.read_bytes()
    convert(x86_image, output)
    disk = output.read_bytes()
    assert x86_image.read_bytes() == original
    assert len(disk) == len(original)
    assert disk[:446] == original[:446]  # the boot code and the gap for the system ID
    arm64_entries = "80000100 83f1fefe 00080000 00080100 00f1fefe 83f1fefe 00100100 00e00200"
    assert disk[446:512] == bytes.fromhex(arm64_entries) + bytes(32) + b"\x55\xaa"
    assert disk[34 * 512 : 2048 * 512] == bytes((2048 - 34) * 512)

    for lba, table in [(1, 2), (262143, 258048)]:
        header = disk[lba * 512 : lba * 512 + 92]
        entries = disk[table * 512 : (table + 32) * 512]
        assert struct.unpack_from("<QQQQ16sQ", header, 24) == (
            lba, 262144 - lba, 2048, 258047, bytes([9]) * 16, table
        )  # fmt: skip
        assert struct.unpack_from("<I", header, 16)[0] == zlib.crc32(
            header[:16] + bytes(4) + header[20:]
        )
        assert struct.unpack_from("<I", header, 88)[0] == zlib.crc32(entries)
        assert struct.unpack_from("<QQQ", entries, 32) == (2048, 69631, 4)
        assert struct.unpack_from("<QQQ", entries, 128 + 32) == (69632, 258047, 0)
        assert entries[56:82] == "RouterOS Boot".encode("utf-16-le")

    volume = disk[2048 * 512 : 69632 * 512]
    assert volume[82:90] == b"FAT32   "
    assert read_fat32(volume, "EFI/BOOT/BOOTX64.EFI") == KERNEL
    fsck = shutil.which("fsck.fat", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin")
    if fsck:
        (tmp_path / "boot.img").write_bytes(volume)
        subprocess.run([fsck, "-n", tmp_path / "boot.img"], check=True, capture_output=True)
    info = describe(Image(output))
    assert (info.architecture, info.booted, info.packages) == ("x86", False, ["system"])

    convert(x86_image, tmp_path / "again.img")
    assert (tmp_path / "again.img").read_bytes() == disk


def test_uefi_and_bootstrap_commute(x86_image: Path, tmp_path: Path) -> None:
    script = tmp_path / "first-boot.rsc"
    script.write_text("/system/identity/set name=router\n")
    bootstrap(x86_image, tmp_path / "b.img", script=script)
    convert(tmp_path / "b.img", tmp_path / "bu.img")
    convert(x86_image, tmp_path / "u.img")
    bootstrap(tmp_path / "u.img", tmp_path / "ub.img", script=script)
    assert (tmp_path / "bu.img").read_bytes() == (tmp_path / "ub.img").read_bytes()


def test_uefi_rejects_other_images(x86_image: Path, tmp_path: Path) -> None:
    output = tmp_path / "uefi.img"
    convert(x86_image, output)
    with pytest.raises(ValueError, match="may boot with UEFI already"):
        convert(output, tmp_path / "again.img")
    Image(x86_image).debugfs("-w", "-R", "mkdir /rw/store")
    with pytest.raises(ValueError, match="already booted"):
        convert(x86_image, tmp_path / "again.img")
    assert not list(tmp_path.glob("*again.img*"))
