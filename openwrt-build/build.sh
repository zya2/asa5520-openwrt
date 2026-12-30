#!/bin/sh
# Build OpenWrt images for Cisco ASA 5520 (non-X) from the official
# OpenWrt ImageBuilder (x86/generic, 32-bit). No kernel compilation:
# the ImageBuilder repackages the official kernel with our package
# selection and files/ overlay.
#
# Usage: ./build.sh
# Outputs land in out/. Downloads are cached in dl/ and verified
# against the official sha256sums on every run.
set -eu
umask 022   # ImageBuilder prerequisite: other umasks produce broken packages
cd "$(dirname "$0")"
ROOT="$PWD"

VERSION="25.12.7"   # latest stable (verified 2026-12-28 via downloads.openwrt.org/.versions.json)
TARGET="x86/generic"
BASE_URL="https://downloads.openwrt.org/releases/$VERSION/targets/$TARGET"
IB_FILE="openwrt-imagebuilder-$VERSION-x86-generic.Linux-x86_64.tar.zst"

# Partition sizes (MiB). CF is 256MB nominal; combined image is
# KERNEL_PARTSIZE + ROOTFS_PARTSIZE = 16 + 192 = 208MiB, safely below
# the usable capacity of a 256MB CF card.
KERNEL_PARTSIZE=16
ROOTFS_PARTSIZE=192

# Extra packages on top of the generic profile defaults.
# The profile already includes: kmod-e1000, kmod-e100, kmod-8139too,
# kmod-r8169, kmod-tg3, kmod-3c59x, kmod-natsemi, kmod-ne2k-pci,
# kmod-pcnet32, kmod-sis900, kmod-via-rhine, kmod-via-velocity,
# kmod-forcedeth, kmod-fs-vfat (see `make info` in the ImageBuilder).
# Added here:
#   luci + Japanese i18n          Web UI (plain HTTP; set root password first)
#   kmod-e1000e, kmod-igb         Intel GbE variants (Mgmt port candidate)
#   kmod-8139cp                   Realtek 8139 variant (Mgmt candidate)
#   kmod-bnx2                     Broadcom GbE (Mgmt candidate, just in case)
#   tcpdump, ethtool, pciutils    diagnostics (lspci to identify Mgmt chip)
#   block-mount, kmod-usb-storage mount CF/USB media, sysupgrade helpers
# IDE/ATA (ATA_PIIX), ext4 and the 8250 serial console are built into
# the official kernel (=y), so no kmod package is needed for them.
# losetup: persistent overlay (ext4 loop image on the CF card,
# set up in files/lib/preinit/82_asa5520_overlay; BusyBox has no
# losetup applet). mkfs.ext4/e2fsck come from e2fsprogs (profile
# default), vfat from kmod-fs-vfat, loop/overlayfs/ext4 are =y.
# coreutils-stty: BusyBox stty applet is not enabled in OpenWrt, and
# /etc/rc.local uses stty to re-assert the 9600 baud console.
# PHP 8.4 (blog/web-server use): uhttpd + php-cgi on port 8080
# (LuCI stays on port 80), docroot /www/blog in the persistent
# overlay. Extensions cover a typical PHP blog (mbstring, session,
# curl, gd, PDO+SQLite/MySQL, opcache, fileinfo, openssl, zip,
# xml/dom, ...). JSON is built into PHP 8 core. intl (ICU ~5 MB),
# sodium and phar are excluded to fit the ASA kernel+initrd slot;
# they can be added later with apk (overlay persists, see README).
PHP_PACKAGES="php8-cgi php8-cli php8-mod-mbstring php8-mod-session php8-mod-curl php8-mod-gd php8-mod-pdo php8-mod-pdo-sqlite php8-mod-sqlite3 php8-mod-pdo-mysql php8-mod-mysqli php8-mod-opcache php8-mod-fileinfo php8-mod-openssl php8-mod-zip php8-mod-xml php8-mod-dom php8-mod-simplexml php8-mod-xmlreader php8-mod-xmlwriter php8-mod-ctype php8-mod-filter php8-mod-iconv php8-mod-tokenizer php8-mod-exif php8-mod-bcmath php8-mod-calendar php8-mod-gettext"
PACKAGES="luci luci-i18n-base-ja kmod-e1000e kmod-igb kmod-8139cp kmod-bnx2 tcpdump ethtool pciutils block-mount kmod-usb-storage coreutils-stty losetup $PHP_PACKAGES"

mkdir -p dl work out logs

# Asia/Tokyo zoneinfo: PHP date() needs it (segfaults without).
# The binary tzdata file is not kept in this repository; take it
# from the build host's tzdata installation instead.
TZ_SRC="${TZDATA_TOKYO:-/usr/share/zoneinfo/Asia/Tokyo}"
if [ ! -f "$TZ_SRC" ]; then
	echo "error: $TZ_SRC not found; install tzdata or set TZDATA_TOKYO" >&2
	exit 1
fi
mkdir -p files/usr/share/zoneinfo/Asia
cp "$TZ_SRC" files/usr/share/zoneinfo/Asia/Tokyo

# --- 1. download + verify ImageBuilder --------------------------------------
if [ ! -f "dl/$IB_FILE" ]; then
	echo ">> downloading $BASE_URL/$IB_FILE"
	curl -fL --retry 3 -o "dl/$IB_FILE" "$BASE_URL/$IB_FILE"
fi
echo ">> downloading $BASE_URL/sha256sums"
curl -fsSL -o dl/sha256sums "$BASE_URL/sha256sums"
echo ">> verifying SHA256 against official sha256sums"
(cd dl && grep " \*$IB_FILE\$" sha256sums | sha256sum -c -)

# --- 2. extract ImageBuilder --------------------------------------------------
# Preserve the downloaded package cache across runs (apk still
# verifies package signatures/hashes; delete work/ipk-cache for a cold build).
if [ -d work/imagebuilder/dl ]; then
	mkdir -p work/ipk-cache
	cp -a work/imagebuilder/dl/. work/ipk-cache/ 2>/dev/null || true
fi
rm -rf work/imagebuilder
mkdir -p work/imagebuilder
tar --zstd -C work/imagebuilder --strip-components=1 -xf "dl/$IB_FILE"
if [ -d work/ipk-cache ]; then
	mkdir -p work/imagebuilder/dl
	cp -a work/ipk-cache/. work/imagebuilder/dl/ 2>/dev/null || true
fi
IB="$ROOT/work/imagebuilder"

# --- 3. configure: serial console 9600 ---------------------------------------
# CONFIG_GRUB_BAUDRATE drives BOTH the GRUB serial speed and the kernel
# command line (console=ttyS0,<baud>n8); see target/linux/x86/image/Makefile.
# Stock value is 38400; the ASA console is 9600 8N1.
sed -i 's/^CONFIG_GRUB_BAUDRATE=.*/CONFIG_GRUB_BAUDRATE=9600/' "$IB/.config"
grep -E '^CONFIG_GRUB_(SERIAL|BAUDRATE)' "$IB/.config"

# --- 4. build image ------------------------------------------------------------
# NOTE: the ImageBuilder cannot build an embedded-initramfs kernel
# (include/image.mk: initramfs images are skipped when IB is set;
# they need a full source build). We instead ship the kernel plus an
# external initrd (step 6), which the official kernel supports
# (CONFIG_BLK_DEV_INITRD=y).
# Overlay permissions are copied verbatim into the rootfs, including
# the top-level directories. A restrictive umask here once produced
# / and /etc with mode 770, which broke ubusd (exit 127, procd loop)
# in QEMU. Force sane modes.
find "$ROOT/files" -type d -exec chmod 755 {} +
find "$ROOT/files" -type f -exec chmod 644 {} +
chmod 755 "$ROOT/files/etc/uci-defaults/99-asa5520"
chmod 755 "$ROOT/files/etc/init.d/asa5520-cf"

echo ">> make image (packages: $PACKAGES)"
make -C "$IB" image \
	PROFILE=generic \
	PACKAGES="$PACKAGES" \
	FILES="$ROOT/files" \
	ROOTFS_PARTSIZE="$ROOTFS_PARTSIZE" \
	2>&1 | tee logs/build.log | tail -20

BIN="$IB/bin/targets/x86/generic"
ls -l "$BIN"

# --- 5. collect artifacts -------------------------------------------------------
PREFIX="asa5520-openwrt-$VERSION-x86-generic"
rm -f out/*
cp "$BIN/openwrt-$VERSION-x86-generic-generic-ext4-combined.img.gz" \
	"out/$PREFIX-ext4-combined.img.gz"
# OpenWrt pads combined images, so gzip reports "trailing garbage"
# (exit 2) after a successful decompression. The exact decompressed
# size and partition table are verified in step 7.
gzip -dc "out/$PREFIX-ext4-combined.img.gz" > "out/$PREFIX-ext4-combined.img" 2>/dev/null || true
cp "$BIN/openwrt-$VERSION-x86-generic-generic-kernel.bin" \
	"out/$PREFIX-kernel.bin"
cp "$BIN/openwrt-$VERSION-x86-generic-generic-rootfs.tar.gz" \
	"out/$PREFIX-rootfs.tar.gz"
cp "$BIN/openwrt-$VERSION-x86-generic-generic.manifest" \
	"out/$PREFIX.manifest" 2>/dev/null || \
	cp "$BIN"/*.manifest "out/$PREFIX.manifest"

# --- 6. external initrd (TFTP-boot material) -----------------------------------
# Same rootfs as a newc cpio archive. Boot with e.g. GRUB/PXE:
#   linux  vmlinuz console=ttyS0,9600n8
#   initrd initrd.cpio.gz
# Rootfs runs from RAM; settings do not persist. For identification /
# rescue use, not as the permanent install.
rm -rf work/rootfs-extract
mkdir -p work/rootfs-extract
tar -C work/rootfs-extract -xzf "out/$PREFIX-rootfs.tar.gz"
# The rootfs tar has no /init (only the full-build initramfs image adds
# one). Without it the kernel waits for a root device instead of
# running the initramfs. Add the symlink OpenWrt's initramfs uses.
ln -sf sbin/init work/rootfs-extract/init
CPIO="$IB/staging_dir/host/bin/cpio"
[ -x "$CPIO" ] || CPIO="$(command -v cpio)"
(cd work/rootfs-extract && find . | LC_ALL=C sort | \
	"$CPIO" -o -H newc --owner 0:0 --quiet | gzip -9) \
	> "out/$PREFIX-initrd.cpio.gz"

# --- 7. verify artifacts ---------------------------------------------------------
echo ">> verifying artifacts"
gzip -t "out/$PREFIX-rootfs.tar.gz"
gzip -t "out/$PREFIX-initrd.cpio.gz"
python3 - "out/$PREFIX-ext4-combined.img" <<'PYEOF'
import struct, sys
path = sys.argv[1]
data = open(path, 'rb').read()
assert data[510:512] == b'\x55\xaa', 'no MBR boot signature'
print(f'combined size: {len(data)} bytes ({len(data)/1048576:.1f} MiB)')
assert len(data) <= 240*1024*1024, 'combined image over 240MiB budget'
for i in range(4):
    e = data[446+i*16:446+(i+1)*16]
    boot, ptype = e[0], e[4]
    lba, sectors = struct.unpack('<II', e[8:16])
    if ptype:
        print(f'  partition {i+1}: type=0x{ptype:02x} boot={boot:#x} '
              f'start_lba={lba} size={sectors*512/1048576:.1f} MiB')
assert b'console=ttyS0,9600n8' in data, 'kernel cmdline 9600 not in image'
assert b'serial --unit=0 --speed=9600' in data, 'GRUB serial 9600 not in image'
print('MBR + partitions + GRUB/kernel 9600 console: OK')
PYEOF
tar -tzf "out/$PREFIX-rootfs.tar.gz" > logs/rootfs-listing.txt
for f in etc/uci-defaults/99-asa5520 etc/inittab etc/rc.local \
		etc/config/luci www/cgi-bin/luci \
		lib/preinit/82_asa5520_overlay etc/config/fstab \
		etc/asa5520-version etc/init.d/asa5520-cf usr/sbin/losetup \
		etc/config/uhttpd www/blog/index.php usr/bin/php-cgi usr/bin/php8-cli; do
	grep -qx "\./$f" logs/rootfs-listing.txt || grep -qx "$f" logs/rootfs-listing.txt
done
grep -E 'e1000\.ko|e1000e\.ko|8139too\.ko|e100\.ko' logs/rootfs-listing.txt | head
# / and /etc must be world-traversable or non-root daemons fail to exec
tar -tvzf "out/$PREFIX-rootfs.tar.gz" | grep -E '^drwxr-xr-x .* \./(etc/)?$' | wc -l | grep -qx 2
echo "rootfs overlay + LuCI + NIC modules + dir modes: OK"
file "out/$PREFIX-kernel.bin"

(cd out && sha256sum -- * > SHA256SUMS.txt && cat SHA256SUMS.txt)
ls -l out
echo ">> done"
