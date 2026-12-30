#!/usr/bin/env python3
"""Parse a Cisco ASA 5500 (non-X) asa*.bin image layout and verify cfg hashes.

Layout (asa917-32-k8.bin, verified 2026-12-28):
  0x00000 boot sector (512B, floppy bootstrap, 0x55AA)
  0x00200 firstldr a.out ZMAGIC (entry 0xa000), padded to one floppy cylinder
  0x04800 admin/secondldr a.out ZMAGIC (entry 0x14000), padded to cylinder multiple
  0x16800 pix a.out OMAGIC (entry 0x100020); text 0xa000 incl. cfg at +0x40,
          data = bzImage + rootfs.img.gz + stubldr a.out + zero padding,
          then 3-entry symtab (__cfg/_comppix_array/__edata) + strtab,
          zero padding to a 0x4800 (floppy cylinder) multiple.
Offsets of admin/pix are derived from exec_size()+cylinder rounding exactly
as admin loader _ldarea_adm_offsets() does, not hard-coded.
"""
import argparse, hashlib, struct, sys, zlib

CYL = 0x4800  # floppy cylinder: 18 sectors * 2 heads * 512 = _cdisk_cylinder_bytes()

def aout(d, off):
    magic, text, data, bss, syms, entry, tr, dr = struct.unpack_from('<8I', d, off)
    return dict(off=off, magic=magic, text=text, data=data, bss=bss,
                syms=syms, entry=entry, trsize=tr, drsize=dr)

def exec_size(h):
    """admin/pix _exec_size(): align4096(text+0x1000) + data + syms + 0x20"""
    return ((h['text'] + 0x1000) & ~0xfff) + h['data'] + h['syms'] + 0x20

def roundup(v, a):
    return ((v - 1) // a + 1) * a

def chksum16(b):
    """_chksum(): ones-complement sum of LE u16s, returned complemented.
    A valid cfg gives 0."""
    if len(b) % 2:
        b += b'\0'
    s = sum(struct.unpack('<%dH' % (len(b) // 2), b))
    while s >> 16:
        s = (s & 0xffff) + (s >> 16)
    return (~s) & 0xffff

def parse(d):
    L = {}
    L['file_size'] = len(d)
    assert d[510:512] == b'\x55\xaa', 'boot sector signature'
    L['firstldr'] = aout(d, 0x200)
    adm_off = CYL  # boot+firstldr occupy exactly one cylinder
    L['admin'] = aout(d, adm_off)
    adm_size = roundup(exec_size(L['admin']), CYL)
    L['adm_size'] = adm_size
    pix_off = adm_off + adm_size
    L['pix'] = aout(d, pix_off)
    L['pix_off'] = pix_off
    data_off = pix_off + L['pix']['text']          # OMAGIC: text incl. header
    L['data_off'] = data_off
    L['data_end'] = data_off + L['pix']['data']
    # bzImage at data start; size from setup header
    k = data_off
    assert d[k+0x202:k+0x206] == b'HdrS', 'bzImage HdrS'
    setup_sects = d[k+0x1f1] or 4
    syssize = struct.unpack_from('<I', d, k+0x1f4)[0] * 16
    bz_size = (setup_sects + 1) * 512 + syssize
    L['bzimage'] = dict(off=k, size=bz_size, setup_sects=setup_sects,
                        protocol=struct.unpack_from('<H', d, k+0x206)[0],
                        payload_off=struct.unpack_from('<I', d, k+0x248)[0],
                        payload_len=struct.unpack_from('<I', d, k+0x24c)[0],
                        initrd_addr_max=struct.unpack_from('<I', d, k+0x22c)[0],
                        cmdline_size=struct.unpack_from('<I', d, k+0x238)[0])
    ver = struct.unpack_from('<H', d, k+0x20e)[0]
    L['bzimage']['version'] = d[k+0x200+ver:d.find(b'\0', k+0x200+ver)].decode()
    # rootfs gzip right after bzImage; measure consumed length
    r_off = k + bz_size
    de = zlib.decompressobj(31)
    cpio = de.decompress(d[r_off:L['data_end']]) + de.flush()
    r_size = (L['data_end'] - r_off) - len(de.unused_data)
    # gzip FNAME field only present when FLG.FNAME (0x08) set; skip FEXTRA
    gz_name = ''
    if d[r_off+3] & 0x08:
        p = r_off + 10
        if d[r_off+3] & 0x04:
            p += 2 + struct.unpack_from('<H', d, p)[0]
        gz_name = d[p:d.find(b'\0', p)].decode(errors='replace')
    L['rootfs'] = dict(off=r_off, gz_size=r_size, cpio_size=len(cpio),
                       gzip_name=gz_name)
    # stubldr a.out right after rootfs gzip
    # stubldr a.out after rootfs; in a rebuilt image there may be zero
    # padding between initrd and stubldr (fixed-layout slot), so scan.
    s_off = (r_off + r_size + 15) & ~15
    while struct.unpack_from('<I', d, s_off)[0] != 0x0064010b or \
            struct.unpack_from('<I', d, s_off + 0x14)[0] != 0x14000:
        s_off += 16
        assert s_off < L['data_end'], 'stubldr a.out not found after rootfs'
    L['stub'] = aout(d, s_off)
    stub_symoff = s_off + 0x20 + L['stub']['text'] + L['stub']['data']
    strtab_size = struct.unpack_from('<I', d, stub_symoff + L['stub']['syms'])[0]
    L['stub']['total'] = 0x20 + L['stub']['text'] + L['stub']['data'] + L['stub']['syms'] + strtab_size
    L['stub']['relhdr_bzsize'] = struct.unpack_from('<I', d, s_off + 0x54)[0]
    L['stub']['relhdr_initrdsize'] = struct.unpack_from('<I', d, s_off + 0x58)[0]
    cmd = d[s_off+0x5c:d.find(b'\0', s_off+0x5c)]
    L['stub']['cmdline'] = cmd.decode()
    # cfg at pix+0x40
    cfg_off = pix_off + 0x40
    cfg_size = struct.unpack_from('<H', d, cfg_off + 0x28)[0]
    cfg = d[cfg_off:cfg_off+cfg_size]
    tail_len = struct.unpack_from('<I', cfg, 0x2c)[0]
    hashed = d[pix_off:cfg_off] + d[cfg_off+cfg_size:cfg_off+cfg_size+tail_len]
    L['cfg'] = dict(off=cfg_off, size=cfg_size, tail_len=tail_len,
                    edata_off=cfg_off+cfg_size+tail_len,
                    version_bytes=cfg[:8].hex(), hash_type=cfg[7]+1,
                    chksum_field=struct.unpack_from('<H', cfg, 0x2a)[0],
                    chksum_ok=(chksum16(cfg) == 0),
                    md5_stored=cfg[0x18:0x28].hex(),
                    md5_computed=hashlib.md5(hashed).hexdigest(),
                    sha512_stored=cfg[0x34:0x74].hex() if cfg_size >= 0x74 else '',
                    sha512_computed=hashlib.sha512(hashed).hexdigest())
    L['cfg']['md5_ok'] = L['cfg']['md5_stored'] == L['cfg']['md5_computed']
    L['cfg']['sha512_ok'] = L['cfg']['sha512_stored'] == L['cfg']['sha512_computed']
    return L

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('image')
    a = ap.parse_args()
    d = open(a.image, 'rb').read()
    print(f"file {len(d)} B ({hex(len(d))}) md5={hashlib.md5(d).hexdigest()} sha256={hashlib.sha256(d).hexdigest()}")
    L = parse(d)
    def row(name, off, size, note=''):
        print(f"{name:28s} off={off:#010x} size={size:#010x} ({size:>10d}) end={off+size:#010x} {note}")
    row('boot sector', 0, 512)
    f = L['firstldr']; row('firstldr a.out', f['off'], CYL-0x200, f"text={f['text']:#x} data={f['data']:#x} syms={f['syms']:#x} entry={f['entry']:#x}")
    ad = L['admin']; row('admin/secondldr a.out', ad['off'], L['adm_size'], f"text={ad['text']:#x} data={ad['data']:#x} bss={ad['bss']:#x} entry={ad['entry']:#x} exec_size={exec_size(ad):#x}")
    p = L['pix']; row('pix a.out (text)', p['off'], p['text'], f"magic={p['magic']:#x} data={p['data']:#x} syms={p['syms']:#x} entry={p['entry']:#x}")
    row('  cfg', L['cfg']['off'], L['cfg']['size'])
    b = L['bzimage']; row('  bzImage', b['off'], b['size'], f"{b['version']} protocol={b['protocol']:#x}")
    r = L['rootfs']; row('  rootfs.img.gz', r['off'], r['gz_size'], f"cpio={r['cpio_size']} name={r['gzip_name']}")
    s = L['stub']; row('  stubldr a.out', s['off'], s['total'], f"text={s['text']:#x} data={s['data']:#x} syms={s['syms']:#x} entry={s['entry']:#x}")
    print(f"  stub relhdr bzsize={s['relhdr_bzsize']:#x} initrdsize={s['relhdr_initrdsize']:#x}")
    print(f"  stub cmdline: {s['cmdline']}")
    row('pix data end / symtab', L['data_end'], L['pix']['syms'])
    print(f"cfg version_bytes={L['cfg']['version_bytes']} hash_type={L['cfg']['hash_type']} tail_len={L['cfg']['tail_len']:#x} edata_off={L['cfg']['edata_off']:#x}")
    print(f"cfg chksum_ok={L['cfg']['chksum_ok']} md5_ok={L['cfg']['md5_ok']} sha512_ok={L['cfg']['sha512_ok']}")
    ok = L['cfg']['chksum_ok'] and L['cfg']['md5_ok'] and L['cfg']['sha512_ok'] \
        and s['relhdr_bzsize'] == b['size'] and s['relhdr_initrdsize'] == r['gz_size']
    print('VERIFY', 'PASS' if ok else 'FAIL')
    return 0 if ok else 1

if __name__ == '__main__':
    sys.exit(main())
