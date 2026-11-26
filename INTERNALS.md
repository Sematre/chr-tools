## How bootstrapping works

### First-boot script

It is installed as `/rw/autorun.scr`. RouterOS runs it once on its first
boot, in my tests before SSH accepted any connection. RouterOS then keeps it as the custom default configuration:
admins can read it, and it runs again after `/system/reset-configuration`, at that point before
`ether1` exists and without the DHCP client of a new CHR. So it must not contain secrets, which
belong into user-data instead.

### Device-mode

It is stored in `/rw/rosmode.msg`, a MikroTik "M2" message without a signature or
a binding to the installation. The tool writes the active settings directly, so neither a power
cycle nor a button press is needed. `mode` is advanced, home, basic or rose. The yes/no properties
are those of `/system/device-mode/print`: flagged, flagging-enabled, scheduler, socks, fetch,
pptp, l2tp, bandwidth-test, traffic-gen, sniffer, ipsec, romon, proxy, hotspot, smb, email,
zerotier, container, install-any-version, partitions and routerboard.

### Packages

An installed package is the unchanged `.npk` file at `/var/pdb/<name>/image`, which
is what RouterOS writes when it installs one, so the package is active on the first boot. It has
to match the image's version and architecture, and RouterOS still checks its signature. Package
sets differ per architecture. The RouterOS partition has about 69 MiB free, and about 59 MiB
(x86) or 20 MiB (arm64) with every package installed.

### Reproducibility

The same inputs always produce a byte-identical image, whatever the time,
user, umask, paths or argument order. All new files get one timestamp (`SOURCE_DATE_EPOCH`, or
the time the system package was written into the image), fixed modes and root ownership, and they
are written in sorted order. Before the result replaces the output, the tool checks the written
contents and timestamps and runs `e2fsck`.

## Disk layout

Both images are 128 MiB (262144 sectors): a hybrid MBR with two type 0x83 entries, the first one
active, and no 0xEE entry, plus a GPT with the same two partitions in 128 entries of 128 bytes.
MikroTik's x86 installer (7.25.1 ISO) writes the x86 image's layout when it runs on a BIOS and the
arm64 image's layout, MBR entries byte for byte, when it runs on UEFI.

|                         | BIOS: x86 image                     | UEFI: arm64 image, `chr-uefi`              |
| ----------------------- | ----------------------------------- | ------------------------------------------ |
| Boot partition          | 34 to 65569, ext2                   | 2048 to 69631, FAT32                       |
| RouterOS partition      | 65570 to 258047                     | 69632 to 258047                            |
| Boot partition files    | `/EFI/BOOT/BOOTX64.EFI`, `/map`     | `/EFI/BOOT/BOOTX64.EFI` or `BOOTAA64.EFI`  |
| MBR boot code           | loads the boot sector of entry 1    | x86 as on the left, none on arm64          |
| CHS start of entry 1    | `00 23 00`, sector 34               | `00 01 00`, sector 0                       |
| GPT first usable sector | 34                                  | 2048 (installer, `chr-uefi`), 34 (arm64)   |

- MBR: bytes 256 to 267 are zero until the first boot writes the system ID there. Byte 336 is 0x01
  in CHR images and 0 after an install. MikroTik writes the CHS start of entry 1 as the bytes `00`,
  `(start + 1) & 63`, `00` and `f1 fe fe` in every other CHS field. The boot code reads the boot
  sector by CHS, which only reaches starts below sector 63, so the UEFI layout can't boot with a
  BIOS.
- GPT: `RouterOS Boot` has the EFI system partition type and attribute bit 2, `RouterOS` the Linux
  filesystem type (arm64: `RouterOS-Boot` without bit 2). The arm64 image ships the backup at the
  end of the disk.
- RouterOS's `init` finds its disk by the MBR entries and mounts by the GPT. When it boots, it grows
  entry 2 and its filesystem to end 2 MiB before the end of the disk, sets the last usable sector
  to that end and moves the backup entries right behind it, with the backup header still in the
  last sector. edk2 treats a disk without 0xEE as MBR and boots from the FAT in entry 1.
- Booting rearranged x86 images under OVMF: unaligned starts and gaps work, a larger disk gets used
  on the first boot. Swapped entries stretch the boot partition over RouterOS ("could not mount
  disk"), a protective MBR fails with "could not find disk", and a GPT that disagrees with the MBR
  with "could not mount disk".
- x86 mounts the boot partition at `/flash/boot` and writes `/VERSION`. Upgrades write the kernel,
  `/map` and BIOS boot code from offset 90 of the boot sector, which keeps a FAT32 BPB intact, but
  not of its backup, which `fsck.fat` reports as harmless. The kernels carry no Authenticode
  signature, so UEFI images need Secure Boot off.
- FAT32 needs 65525 clusters. 33 MiB is the smallest whole MiB for it: 32 reserved sectors, two
  FATs of 520 sectors and 66512 clusters of one sector, as the installer formats it.

`chr-uefi` keeps MBR bytes 0 to 445 and the GUIDs, names and attributes of the GPT, writes the MBR
entries of the arm64 image, the GPT as the installer does, a FAT32 with only the kernel, and the
RouterOS filesystem resized with `resize2fs` to end 2 MiB before the end of the disk. On a 128 MiB
image that drops 507 free blocks of 4 KiB from the end, so no data moves. Every other sector is
zero. Where the installer's FAT32 strays from the FAT specification, `chr-uefi` follows it: the
hidden sectors are 2048, not 34, and the label also has its root directory entry, without which
`fsck.fat` complains. FAT timestamps, volume ID and the filesystem's write time come from
`SOURCE_DATE_EPOCH` or the system package, so the output is reproducible, and in my tests
`chr-bootstrap` before or after gave the same bytes. Tested with RouterOS 7.25.1 under OVMF: the
first boot with a first-boot script and an upgrade to 7.26beta5 change nothing outside the
partitions but the system ID.

## First-boot / cloud-init scripts

RouterOS mounts ISO 9660 drives by itself, which includes the cloud-init drive of Proxmox VE.
`nocloud.rsc` takes the keys from `ssh_authorized_keys` of a `#cloud-config` user-data and runs any
other user-data as RouterOS script.

Judging by its binaries, RouterOS also contains its own setup for Amazon EC2, Google Compute
Engine and Azure. It did not start under QEMU, so it is untested here. Its EC2
part has no IMDSv2 support, which is why `aws.rsc` asks to require IMDSv2, and on Compute Engine it
runs the `startup-script` metadata. For Azure, it reads the provisioning disk itself, so there is no
example. Without its key lines, `first-boot.rsc` still sets the random password for `admin` there.

All scripts were tested on RouterOS 7.24.5 under QEMU, against metadata services that follow
cloud-init's implementation for each platform.

## Deploying an image

The image must not boot before it reaches its target. Booting binds the default DHCP client to the
MAC address of `ether1`, and on a new VM that network card becomes `ether2` without network access.

MikroTik's guides for cloud providers write the raw image to the disk from a rescue system with
`dd`, which works the same with a prepared image. Proxmox VE imports raw images directly,
`hcloud-upload-image` turns them into Hetzner Cloud snapshots, and `qemu-img convert` produces
qcow2, VMDK or VHDX files for other platforms.

## Development

```sh
uv run pytest && uv run ruff check && uv run ruff format --check && uv run mypy src tests
```

`uv run` installs the dev tools on first use. The tests build a small CHR-like image with `mke2fs`
and need no downloads.
