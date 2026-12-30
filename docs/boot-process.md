# ASA 5520 boot process and image format

Notes from analysing a stock `asa917-32-k8.bin` (ASA 9.1(7)32) and
verifying the result on a real ASA 5520. This document describes
facts about the format needed for interoperability; it contains no
Cisco code.

## Boot chain

```
Embedded BIOS -> ROMMON -> admin loader -> pix -> stubldr
              -> standard bzImage protocol -> Linux -> init
```

- The BIOS does not boot the CF card's MBR like a PC. It calls
  ROMMON as a BIOS extension.
- ROMMON loads an `asa*.bin`-format image from the CF card
  (`disk0:`, FAT filesystem) according to the `boot system`
  setting, or directly over TFTP. It places the whole image at
  physical `0x200000`, copies the admin loader (file offset
  `0x4800`) to `0x13fe0`, and jumps to its entry at `0x14000`,
  passing boot parameters in registers (including the image and
  config filenames).
- The admin loader initialises the platform, copies the pix image
  to `0x100000`, verifies the cfg MD5, SHA-512 and 16-bit checksum
  (see below), and calls the pix entry at `0x100020`. On checksum
  failure it prints an error and reboots.
- pix checks the platform, copies the stub loader (stubldr) to
  `0x13fe0`, fills in a relocation header (relhdr) with the kernel
  and initrd sizes and the kernel command line, and calls stubldr
  at `0x14000`.
- stubldr boots the kernel with the standard bzImage protocol:
  setup at `0x90000`, command line at `0x99000`, protected-mode
  kernel at `0x100000`, initrd moved to high memory, then a far
  jump to the setup code. It appends parameters such as
  `platform=`, `boot_img=` and `boot_cfg=` to the command line.
- The boot sector and first loader at the start of the file are a
  leftover floppy-boot path and are not executed when booting via
  ROMMON. Writing the image to a disk and booting it as a PC hard
  disk does not work.

## Image layout (asa917-32-k8.bin, 27,426,816 bytes)

| Offset | Contents |
|---|---|
| `0x000000` | boot sector (512 B, `0x55AA`) |
| `0x000200` | firstldr (floppy loader, unused via ROMMON) |
| `0x004800` | admin loader |
| `0x016800` | pix text (40,960 B), cfg at `+0x40` |
| `0x020800` | Linux bzImage (stock: 2.6.29.6) |
| after bzImage | gzip cpio rootfs (initrd) |
| after rootfs | stubldr, then pix initialised-data tail, symbol/string tables, zero padding |

Offsets are not hard-coded in the tools: they are derived from the
a.out headers and floppy-cylinder (`0x4800`) rounding the same way
the admin loader derives them, so `tools/analyze.py` also parses
the 8.4-series image layout (verified against `asa847-31-k8.bin`).

## cfg checksums

- cfg sits at pix `+0x40`, size `0x74` bytes: MD5 at `+0x18`,
  cfg size at `+0x28`, 16-bit checksum at `+0x2a`, tail length at
  `+0x2c`, SHA-512 at `+0x34`.
- The MD5 and SHA-512 cover the whole pix image **excluding the
  cfg block itself**, including the kernel, rootfs, stubldr and
  pix data tail. Symbol/string tables and trailing zero padding
  are not covered.
- The cfg block itself carries a ones-complement 16-bit checksum
  over its little-endian u16 words (a valid cfg sums to zero).
- All three values are plain hashes/checksums with no key or
  signature, so they can be recomputed after substituting the
  kernel and initrd. Splitting a stock image and reassembling it
  unmodified reproduces it byte-for-byte.

## Repacking constraints

- pix code contains many absolute references to its initialised-data
  tail after stubldr, and hard-codes the stubldr position and size.
  stubldr and the tail therefore cannot move: **kernel + initrd
  must fit the stock bzImage+rootfs slot (27,219,088 bytes for
  asa917-32-k8.bin)** and the gap is padded (`0xFF`, with 16 zero
  bytes before stubldr) so everything after stays at its stock
  offset and the total size is unchanged.
- The stub relhdr fields for bzImage size (`+0x54`), initrd size
  (`+0x58`) and command line (`+0x5c`, max `0x1a0` bytes) must be
  updated to match the substituted kernel/initrd.
- The admin loader determines the loaded image extent by scanning
  the first byte at each 1 MiB boundary from `0x200000`. A zero
  byte exactly on a boundary can truncate the detected extent, so
  the build checks that no 1 MiB boundary byte is zero (another
  reason the padding is `0xFF`, not zero). If a zero lands on a
  boundary inside the initrd, `tools/repack.py` inserts a small
  gzip FEXTRA field into the initrd header to shift the compressed
  stream; decompressors skip it and the decompressed rootfs is
  unchanged.

## Hardware notes (real ASA 5520)

- Intel Celeron 2.00 GHz (32-bit, Pentium 4 class), 1 GB RAM
  (DDR1 512 MB x2 in the test unit), 256 MB CF on ATA
  (`/dev/sda1`, FAT).
- Seven network interfaces appear in Linux: four e1000 gigabit
  ports, one e100 (Management), and two internal interfaces
  (`eth0`/`eth6`, likely the SSM interconnect) that are not
  physical ports. Assumed mapping, inferred from MAC order:
  `eth4`=GigabitEthernet0/0, `eth3`=0/1, `eth2`=0/2, `eth1`=0/3,
  `eth5`=Management0/0. The WAN/LAN split from this mapping was
  confirmed on hardware; full per-port verification is pending.
- The Cavium Nitrox Lite CN1010 crypto accelerator
  (PCI `177d:0003`) has no open-source driver and no public
  register documentation; the stock implementation is userland
  code with embedded proprietary microcode. It is not supported.
- USB 2.0 ports and the rear CF slot (`disk1:` in stock ASA, a
  second ATA device) exist but are only lightly tested so far.
- The RTC battery in the test unit is flat (clock resets to 2003);
  NTP corrects it once the WAN is up.

## Persistence design

OpenWrt runs from an initramfs, so the root filesystem is RAM.
The preinit script `82_asa5520_overlay` mounts the CF card, opens
(or creates) an ext4 loop image on it, and bind-mounts `etc`,
`root`, `usr`, `lib`, `bin`, `sbin` and `www` from the image over
the initramfs directories. Standard extroot/pivot approaches do
not work from an initramfs root on this setup; bind mounts do.
If anything is unavailable or corrupt, boot continues volatile and
the console says so; existing CF files are never modified.
