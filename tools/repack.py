#!/usr/bin/env python3
"""Split / reassemble / rebuild an ASA 5500 asa*.bin image.

Modes:
  --split DIR     write components into DIR
  --join DIR -o OUT   reassemble from split components (byte-identical if
                  components are unmodified)
  --rebuild -o OUT [--kernel bzImage] [--initrd rootfs.gz] [--cmdline STR]
                  substitute kernel/initrd/cmdline into the donor layout and
                  recompute stub relhdr sizes + cfg MD5/SHA-512/checksum.

Fixed-layout constraint (evidence in REPORT.md): pix_text contains >100
absolute references to its initialized-data tail after stubldr, and pix main
hard-codes the stubldr source address/size.  Therefore kernel+initrd must
fit in the stock bzImage+rootfs slot; the gap is 0xFF-padded so stubldr and
the pix data tail stay at their stock offsets and total size is unchanged.
NOTE: output contains proprietary Cisco loader code from the donor;
do not redistribute.
"""
import argparse, hashlib, os, struct, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analyze import parse, chksum16, CYL

def split(d, outdir):
    L = parse(d)
    os.makedirs(outdir, exist_ok=True)
    parts = {
        'boot_firstldr.bin': d[:CYL],
        'admin.bin': d[L['admin']['off']:L['pix_off']],
        'pix_text.bin': d[L['pix_off']:L['data_off']],
        'bzImage': d[L['bzimage']['off']:L['bzimage']['off']+L['bzimage']['size']],
        'rootfs.img.gz': d[L['rootfs']['off']:L['rootfs']['off']+L['rootfs']['gz_size']],
        'stubldr.bin': d[L['stub']['off']:L['stub']['off']+L['stub']['total']],
        'pix_data_tail.bin': d[L['stub']['off']+L['stub']['total']:L['data_end']],
        'tail.bin': d[L['data_end']:],   # pix symtab+strtab+zero padding
    }
    for name, blob in parts.items():
        open(os.path.join(outdir, name), 'wb').write(blob)
        print(name, len(blob), hashlib.sha256(blob).hexdigest())
    return L


def shift_initrd(initrd, extra_len):
    """Insert a gzip FEXTRA field of extra_len bytes into the initrd
    header. Decompressors skip it; it shifts the compressed stream
    so a zero byte does not land exactly on a 1 MiB boundary (the
    admin loader scans those bytes to find the image extent)."""
    assert initrd[:3] == b'\x1f\x8b\x08', 'initrd is not gzip'
    flg = initrd[3]
    assert not flg & 0x04, 'initrd gzip already has FEXTRA'
    assert not flg & 0x08 and not flg & 0x10, 'initrd gzip has FNAME/FCOMMENT'
    hdr = bytearray(initrd[:10])
    hdr[3] = flg | 0x04
    return bytes(hdr) + struct.pack('<H', extra_len) + b'A' * extra_len + initrd[10:]

def fix_boundaries(data_off, kernel, initrd):
    """Return initrd (possibly FEXTRA-shifted) such that no byte on a
    1 MiB file boundary inside kernel+initrd is zero."""
    for extra in range(0, 65):
        cand = initrd if extra == 0 else shift_initrd(initrd, extra)
        body = kernel + cand
        bad = [i for i in range(0x100000, data_off + len(body), 0x100000)
               if i >= data_off and body[i - data_off] == 0]
        if not bad:
            if extra:
                print(f'note: initrd gzip FEXTRA +{extra} B to avoid '
                      f'zero byte on 1 MiB boundary')
            return cand
        if any(i < data_off + len(kernel) for i in bad):
            raise AssertionError(f'zero byte on 1 MiB boundary inside kernel at {[hex(i) for i in bad]}')
    raise AssertionError('could not avoid zero byte on 1 MiB boundary')

def build(donor, kernel, initrd, cmdline=None):
    L = parse(donor)
    slot = L['stub']['off'] - L['data_off'] - 16   # bzImage+rootfs slot size
    initrd = fix_boundaries(L['data_off'], kernel, initrd)
    assert len(kernel) + len(initrd) <= slot, \
        f"kernel+initrd {len(kernel)+len(initrd)} exceeds stock slot {slot}"
    img = bytearray(donor)
    # kernel + initrd + padding up to stubldr (16 zero bytes before stub).
    # Padding is 0xFF, not zero: admin loader scans ldarea extent by
    # 1 MiB boundaries, so long zero runs risk truncating the image extent.
    # With stock-sized body there is no padding and join stays byte-identical.
    body = kernel + initrd
    img[L['data_off']:L['data_off']+len(body)] = body
    pad_end = L['stub']['off'] - 16
    if L['data_off'] + len(body) < pad_end:
        img[L['data_off']+len(body):pad_end] = \
            b'\xff' * (pad_end - L['data_off'] - len(body))
    img[pad_end:L['stub']['off']] = b'\0' * 16
    # stub relhdr: +0x54 bzImage size, +0x58 initrd size, +0x5c cmdline
    struct.pack_into('<I', img, L['stub']['off'] + 0x54, len(kernel))
    struct.pack_into('<I', img, L['stub']['off'] + 0x58, len(initrd))
    if cmdline is not None:
        cb = cmdline.encode()
        assert len(cb) < 0x1a0, 'cmdline too long for stub buffer'
        img[L['stub']['off']+0x5c:L['stub']['off']+0x5c+0x1a0] = \
            cb + b'\0' * (0x1a0 - len(cb))
    # cfg: MD5 + SHA-512 over pix image excluding cfg block, then checksum
    cfg_off, cfg_size = L['cfg']['off'], L['cfg']['size']
    tail_len = L['cfg']['tail_len']
    hashed = bytes(img[L['pix_off']:cfg_off]) + \
        bytes(img[cfg_off+cfg_size:cfg_off+cfg_size+tail_len])
    img[cfg_off+0x18:cfg_off+0x28] = hashlib.md5(hashed).digest()
    img[cfg_off+0x34:cfg_off+0x74] = hashlib.sha512(hashed).digest()
    struct.pack_into('<H', img, cfg_off + 0x2a, 0)
    struct.pack_into('<H', img, cfg_off + 0x2a,
                     chksum16(bytes(img[cfg_off:cfg_off+cfg_size])))
    return bytes(img)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('image', help='donor asa*.bin')
    ap.add_argument('--split', metavar='DIR')
    ap.add_argument('--join', metavar='DIR')
    ap.add_argument('--rebuild', action='store_true')
    ap.add_argument('--kernel')
    ap.add_argument('--initrd')
    ap.add_argument('--cmdline')
    ap.add_argument('-o', '--out')
    a = ap.parse_args()
    d = open(a.image, 'rb').read()
    if a.split:
        split(d, a.split); return 0
    L = parse(d)
    if a.join:
        rd = lambda n: open(os.path.join(a.join, n), 'rb').read()
        img = build(d, rd('bzImage'), rd('rootfs.img.gz'))
    elif a.rebuild:
        kernel = open(a.kernel, 'rb').read() if a.kernel else \
            d[L['bzimage']['off']:L['bzimage']['off']+L['bzimage']['size']]
        initrd = open(a.initrd, 'rb').read() if a.initrd else \
            d[L['rootfs']['off']:L['rootfs']['off']+L['rootfs']['gz_size']]
        img = build(d, kernel, initrd, cmdline=a.cmdline)
    else:
        ap.error('one of --split/--join/--rebuild required')
    open(a.out, 'wb').write(img)
    print(f"wrote {a.out} {len(img)} B sha256={hashlib.sha256(img).hexdigest()}")
    print(f"donor sha256={hashlib.sha256(d).hexdigest()} identical={img == d}")
    return 0

if __name__ == '__main__':
    sys.exit(main())
