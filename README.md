# OpenWrt on the Cisco ASA 5520 (non-X)

Run current OpenWrt on a Cisco ASA 5520, booted through the stock
ROMMON/admin-loader chain — no hardware modification, and the stock
firmware can be restored at any time.

> **No firmware images are distributed here.** The bootable image
> contains proprietary Cisco loader code, so this repository only
> contains build scripts. You supply your own stock
> `asa917-32-k8.bin` and the script assembles the image locally.
> Do not redistribute the image you build.

日本語版: [README.ja.md](README.ja.md)

## Status

- Verified on a real ASA 5520 (1 GB RAM, 256 MB CF): boot from CF,
  LuCI, and config persistence across reboots (with OpenWrt 23.05.6).
- Current build: **OpenWrt 25.12.7** (Linux 6.12.122, x86/generic
  32-bit) with PHP 8.4. Verified in QEMU (70/70 checks, see
  `tests/qemu-test.py`); real-hardware boot of this exact build is
  still pending at the time of writing.
- Only the ASA 5520 (non-X) is tested. Other ASA 5500 models
  (5510/5540/5550, SSM modules such as the 4GE SSM) are **untested**.
- Unofficial project, use at your own risk. Not affiliated with
  Cisco or the OpenWrt project.

## What you get

- WAN on GigabitEthernet0/0 (DHCP), LAN bridge on
  GigabitEthernet0/1–0/3 + Management0/0 at `192.168.1.1/24`
  (port mapping inferred from MAC order and confirmed for the
  WAN/LAN split on hardware; per-port labelling is not fully
  verified). The two internal interfaces are left unused.
- LuCI web UI on port 80, serial console 9600 8N1, hostname
  `asa5520`, NTP enabled.
- **Persistent config**: an ext4 loop image
  (`openwrt-overlay-v3.img`) is auto-created on the CF card
  (`/dev/sda1`, FAT) and bind-mounted over the initramfs root, so
  settings, passwords and installed packages survive reboots. If
  the CF is missing or the image is corrupt, it boots volatile and
  says so on the console. Existing files on the CF are untouched.
  Settings from the earlier v2 overlay are migrated automatically
  (config only; the old file is kept as a backup).
- **PHP 8.4 web server** for a small blog/site: uhttpd + php-cgi on
  port 8080, document root `/www/blog` (persistent). Extensions
  include mbstring, gd, curl, PDO with SQLite and MySQL, opcache,
  zip, xml/dom and more. `intl` is excluded for size and can be
  added later with `apk`. Replace the sample `index.php` before
  exposing it anywhere.

## Building

Requirements: a Linux x86-64 host with `curl`, `tar` with zstd
support, `make`, `python3`, `gzip`, and tzdata. You also need your
own stock **`asa917-32-k8.bin`** (ASA 9.1(7)32) — for example copied
from your unit's CF card. Keep a backup of it; you need it to go
back to stock.

```sh
./build.sh /path/to/asa917-32-k8.bin
# -> dist/owrt917-k8.bin
```

The script verifies the donor's size/MD5/SHA256 against the known
image and refuses to continue on mismatch (override with
`ALLOW_UNKNOWN_DONOR=1`, at your own risk), downloads the official
OpenWrt 25.12.7 ImageBuilder from downloads.openwrt.org and checks
it against the official `sha256sums`, builds the kernel + initrd,
repacks them into the ASA image layout, recomputes the cfg
MD5/SHA-512/checksum the stock loaders verify, and re-verifies the
finished image (`VERIFY PASS`). Note that the LuCI package feed is
rolling, so rebuilding later may pull a newer LuCI build and the
resulting image hash will differ from earlier builds; that is
expected.

## Installing / booting

Safest first test is a one-off ROMMON TFTP boot, which changes
nothing on the CF card:

1. Serial console 9600 8N1, no flow control. Put `owrt917-k8.bin`
   on a TFTP server reachable from the ASA (e.g. PC at
   `192.168.1.2/24` connected to Management0/0).
2. Power on, press Esc to enter ROMMON, then (exact variable names
   vary; press `?` for help):

   ```
   ADDRESS=192.168.1.1
   SERVER=192.168.1.2
   GATEWAY=192.168.1.2
   IMAGE=owrt917-k8.bin
   PORT=Management0/0
   set
   tftp
   ```

For permanent installation, copy the image to the CF card
(`disk0:`) and point the boot setting at it from stock ASA:

```
copy tftp://192.168.1.2/owrt917-k8.bin disk0:/owrt917-k8.bin
configure terminal
boot system disk0:/owrt917-k8.bin
exit
write memory
reload
```

Or simply overwrite the file on the CF card with a card reader,
keeping the same filename your unit already boots.

First boot creates the overlay image on the CF (takes a little
while). Then open `http://192.168.1.1/` (LuCI) from a LAN port and
**set a root password** — none is set by default. The PHP sample
page is at `http://192.168.1.1:8080/`. Upload site files with e.g.
`scp -O -r ./site/* root@192.168.1.1:/www/blog/`.

To go back to stock, restore `boot system disk0:/asa917-32-k8.bin`
(or put the stock file back on the CF) and reboot. To factory-reset
OpenWrt, delete `openwrt-overlay-v3.img` from the CF.

Do not connect the WAN port to an untrusted network until you have
set a password and checked the port mapping on your unit — if the
mapping differs, your LAN could face outward.

## Limitations

- Kernel + initrd must fit the stock image slot
  (27,219,088 bytes); the build checks this.
- No `sysupgrade`; updating means building a new image and
  replacing the file on the CF.
- The Cavium Nitrox crypto accelerator is not supported (no
  open-source driver or register documentation exists).
- Fan/LED/temperature control is not implemented.
- `/` itself, `/mnt` and `/var` are not persistent; config under
  `/etc` is. This is by design of the bind-mount overlay.

## How it works

See [docs/boot-process.md](docs/boot-process.md) for the boot chain
(ROMMON → admin loader → pix → stubldr → bzImage), the image
layout, and the cfg checksum scheme that makes repacking possible.

## Repository layout

- `build.sh` — top-level build (donor check → OpenWrt → repack → verify)
- `openwrt-build/build.sh` — ImageBuilder invocation and package selection
- `openwrt-build/files/` — rootfs overlay (port config, persistence
  preinit script, PHP/uhttpd config, sample page)
- `tools/analyze.py` — parse an ASA image and verify cfg hashes
- `tools/repack.py` — split/join/rebuild ASA images
- `tests/qemu-test.py` — QEMU verification of a built image
  (`ASA_FINAL_BIN=dist/owrt917-k8.bin python3 tests/qemu-test.py`;
  needs `qemu-system-i386`, `mtools`, `debugfs`)

## License

The scripts and configuration in this repository are MIT-licensed
(see [LICENSE](LICENSE)). That license covers only the original
code here — not Cisco firmware or loaders (which are not included),
and not OpenWrt itself (GPL-2.0 and other licenses; the ImageBuilder
is downloaded from the OpenWrt project at build time).

Cisco and ASA are trademarks of Cisco Systems, Inc. OpenWrt is a
trademark of the OpenWrt project. This is an unofficial,
interoperability-focused project.
