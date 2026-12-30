#!/bin/sh
# Build an ASA-format OpenWrt image for the Cisco ASA 5520 (non-X)
# from YOUR OWN stock firmware image.
#
# Usage: ./build.sh <path-to-asa917-32-k8.bin> [output.bin]
#
# The output contains proprietary Cisco loader code copied from your
# donor image. It is for your own use only: do not redistribute it.
# This repository intentionally contains no Cisco firmware or loader
# binaries.
set -eu
cd "$(dirname "$0")"

DONOR="${1:?usage: build.sh <donor asa917-32-k8.bin> [output.bin]}"
OUT="${2:-dist/owrt917-k8.bin}"
OPENWRT_VERSION="25.12.7"

# Known-good donor: asa917-32-k8.bin (ASA 9.1(7)32), verified on a
# real ASA 5520. Other donor versions have a different internal
# layout and are not supported by this script.
KNOWN_MD5="6a179b18475c91bef114f36a93b50357"
KNOWN_SHA256="4e802fb330b15250a5f324a466e398b369e76b9c218ba6f2ef981ee3b0462e05"
KNOWN_SIZE=27426816

[ -f "$DONOR" ] || { echo "error: donor not found: $DONOR" >&2; exit 1; }
SIZE="$(wc -c < "$DONOR" | tr -d ' ')"
MD5="$(md5sum "$DONOR" | awk '{print $1}')"
SHA256="$(sha256sum "$DONOR" | awk '{print $1}')"
echo "donor: $DONOR"
echo "  size=$SIZE md5=$MD5"
echo "  sha256=$SHA256"
if [ "$SIZE" != "$KNOWN_SIZE" ] || [ "$MD5" != "$KNOWN_MD5" ] || [ "$SHA256" != "$KNOWN_SHA256" ]; then
	echo "WARNING: donor does not match the known asa917-32-k8.bin." >&2
	echo "Only that exact image is verified. Other versions will" >&2
	echo "very likely produce an unbootable image." >&2
	if [ "${ALLOW_UNKNOWN_DONOR:-0}" != "1" ]; then
		echo "Refusing to continue. Set ALLOW_UNKNOWN_DONOR=1 to" >&2
		echo "override at your own risk." >&2
		exit 1
	fi
	echo "ALLOW_UNKNOWN_DONOR=1 set; continuing anyway." >&2
fi

# 1. Build the OpenWrt kernel + initrd with the official ImageBuilder
#    (downloaded from downloads.openwrt.org and SHA256-verified).
./openwrt-build/build.sh

KERNEL="openwrt-build/out/asa5520-openwrt-$OPENWRT_VERSION-x86-generic-kernel.bin"
INITRD="openwrt-build/out/asa5520-openwrt-$OPENWRT_VERSION-x86-generic-initrd.cpio.gz"

# 2. Repack into the ASA image layout, recomputing the cfg
#    MD5/SHA-512/checksum the stock loaders verify.
mkdir -p "$(dirname "$OUT")"
python3 tools/repack.py "$DONOR" --rebuild \
	--kernel "$KERNEL" \
	--initrd "$INITRD" \
	--cmdline "console=ttyS0,9600n8 earlyprintk=serial,ttyS0,9600 loglevel=7 reboot=force panic=10" \
	-o "$OUT"

# 3. Verify the finished image: cfg hashes, relhdr sizes, and the
#    admin loader's 1 MiB-boundary extent scan (a zero byte exactly
#    on a 1 MiB boundary can truncate the detected image extent).
python3 tools/analyze.py "$OUT" | tail -3
python3 - "$OUT" <<'PYEOF'
import sys
data = open(sys.argv[1], 'rb').read()
bad = [hex(i) for i in range(0x100000, len(data), 0x100000) if data[i] == 0]
assert not bad, f'zero byte on 1 MiB boundary at {bad}'
print(f'size={len(data)} 1MiB-boundary bytes all non-zero: OK')
PYEOF
sha256sum "$OUT"
echo "done: $OUT"
echo "NOTE: contains Cisco loader code from your donor - do not redistribute."
