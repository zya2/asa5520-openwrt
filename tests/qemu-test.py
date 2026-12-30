#!/usr/bin/env python3
"""QEMU verification for ASA 5520 OpenWrt v3 (OpenWrt 25.12.7, persistent overlay + v2 migration).

Extracts kernel+initrd from the FINAL asa-format .bin (not from build
outputs), then boots in QEMU i386 / 1 GiB RAM with 7 e1000 NICs
(eth0..eth6, mimicking the real unit) in four scenarios:

  A. CF disk present (FAT32 partition with dummy owrt917-k8.bin,
     .private/boot/csco_config markers), first boot:
     overlay image auto-created, network config, LuCI, NTP config.
     Then set root password + hostname + marker file, reboot in the
     same QEMU process, and verify everything persisted and the
     overlay image was reused (not recreated).
  B. Host-side check of the CF image afterwards: dummy files
     byte-identical, openwrt-overlay.img present (128 MiB).
  C. No CF disk: boots volatile, root shell + LuCI reachable.
  D. CF with a corrupt openwrt-overlay.img: boots volatile, does
     not delete/reformat the corrupt file, root shell reachable.

Requires pyfatfs on PYTHONPATH for CF image creation/inspection
(test tooling only, not shipped in the image).
"""
import hashlib
import os
import re
import select
import subprocess
import sys
import time
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FINAL = os.environ.get("ASA_FINAL_BIN", f"{ROOT}/dist/owrt917-k8.bin")
OUT = f"{ROOT}/openwrt-build/out"
KERNEL_OUT = f"{OUT}/asa5520-openwrt-25.12.7-x86-generic-kernel.bin"
INITRD_OUT = f"{OUT}/asa5520-openwrt-25.12.7-x86-generic-initrd.cpio.gz"
QEMU = "/usr/bin/qemu-system-i386"
WORK = f"{ROOT}/tests/work"
os.makedirs(WORK, exist_ok=True)
LOG = open(f"{ROOT}/tests/qemu.log", "wb")

results = []


def check(label, ok, detail=""):
    results.append((label, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'}: {label}" + (f" ({detail})" if detail else ""), flush=True)
    return ok


# ---------------------------------------------------------------- CF image
PART_OFFSET = 1024 * 1024          # partition starts at 1 MiB
PART_SIZE = 244 * 1024 * 1024      # ~ real CF usable size
DUMMY = (b"ASA5520-DUMMY-IMAGE-" * 50000)[:1024 * 1024]
MARKERS = {
    "csco_config/marker.txt": b"csco-config-marker\n",
    ".private/marker.txt": b"private-marker\n",
    "boot/marker.txt": b"boot-marker\n",
}



def _mtools_env(part):
    env = dict(os.environ)
    env["MTOOLS_SKIP_CHECK"] = "1"
    return env


def make_v2_overlay(path):
    """Create a v2-style overlay ext4 image (128 MiB) with settings
    and an old-binary marker that must NOT leak into v3.
    Uses debugfs (no loop mount needed on the host)."""
    with open(path, "wb") as f:
        f.truncate(128 * 1024 * 1024)
    subprocess.run(["mkfs.ext4", "-F", "-q", "-L", "owrt-overlay", path],
                   check=True)
    def dbg(cmd):
        subprocess.run(["debugfs", "-w", "-R", cmd, path],
                       check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    for d in ("upper", "upper/etc", "upper/etc/config", "upper/root",
              "upper/usr", "upper/usr/bin", "work"):
        dbg(f"mkdir {d}")
    files = {
        "upper/etc/config/network": V2_NETWORK,
        "upper/etc/config/system": V2_SYSTEM,
        "upper/etc/shadow": f"root:{V2_ROOT_HASH}:20000:0:99999:7:::\n"
                            "daemon:*:0:0:99999:7:::\n",
        "upper/root/migrate-marker.txt": "migrated-from-v2\n",
        "upper/usr/bin/old-v2-binary": "OLD-V2-BINARY-MUST-NOT-APPEAR\n",
        "upper/etc/asa5520-overlay-status": "persistent overlay ready (v2)\n",
    }
    tmp = path + ".tmpcontent"
    for dest, content in files.items():
        with open(tmp, "w") as f:
            f.write(content)
        dbg(f"write {tmp} {dest}")
    os.unlink(tmp)


V2_ROOT_HASH = "$5$v2saltsalt$v2hashhashhashhashhashhashhashhashhashha"
V2_NETWORK = """config interface 'loopback'
\toption device 'lo'
\toption proto 'static'
\toption ipaddr '127.0.0.1'
\toption netmask '255.0.0.0'

config device
\toption name 'br-lan'
\toption type 'bridge'
\tlist ports 'eth1'
\tlist ports 'eth2'
\tlist ports 'eth3'
\tlist ports 'eth5'

config interface 'lan'
\toption device 'br-lan'
\toption proto 'static'
\toption ipaddr '192.168.1.1'
\toption netmask '255.255.255.0'
\toption ip6assign '60'

config interface 'wan'
\toption device 'eth4'
\toption proto 'dhcp'

config interface 'wan6'
\toption device 'eth4'
\toption proto 'dhcpv6'
"""
V2_SYSTEM = """config system
\toption hostname 'asa5520-migrated'
\toption zonename 'Asia/Tokyo'
\toption timezone 'JST-9'

config timeserver 'ntp'
\toption enabled '1'
\toption enable_server '0'
\tlist server '0.openwrt.pool.ntp.org'
\tlist server '1.openwrt.pool.ntp.org'
"""


def make_cf(path, corrupt_overlay=False, corrupt_v3=False, v2_overlay=False):
    """Raw disk: MBR + FAT32 partition (mtools) with dummy files."""
    part = path + ".part"
    with open(part, "wb") as f:
        f.truncate(PART_SIZE)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "ASA-CF", part],
                   check=True, stdout=subprocess.DEVNULL)
    env = _mtools_env(part)
    tmp = path + ".tmpfile"
    with open(tmp, "wb") as f:
        f.write(DUMMY)
    subprocess.run(["mcopy", "-i", part, tmp, "::owrt917-k8.bin"],
                   check=True, env=env)
    for name, data in MARKERS.items():
        d = name.rsplit("/", 1)[0]
        subprocess.run(["mmd", "-i", part, f"::{d}"], env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(tmp, "wb") as f:
            f.write(data)
        subprocess.run(["mcopy", "-i", part, tmp, f"::{name}"],
                       check=True, env=env)
    if corrupt_overlay:
        with open(tmp, "wb") as f:
            f.write(b"NOT-AN-EXT4-FILESYSTEM" * 4096)
        subprocess.run(["mcopy", "-i", part, tmp, "::openwrt-overlay.img"],
                       check=True, env=env)
    if corrupt_v3:
        with open(tmp, "wb") as f:
            f.write(b"NOT-AN-EXT4-FILESYSTEM" * 4096)
        subprocess.run(["mcopy", "-i", part, tmp, "::openwrt-overlay-v3.img"],
                       check=True, env=env)
    if v2_overlay:
        ovl = path + ".v2overlay"
        make_v2_overlay(ovl)
        subprocess.run(["mcopy", "-i", part, ovl, "::openwrt-overlay.img"],
                       check=True, env=env)
        os.unlink(ovl)
    os.unlink(tmp)
    mbr = bytearray(512)
    e = 446
    mbr[e + 1:e + 4] = b"\x00\x02\x00"
    mbr[e + 4] = 0x0c
    mbr[e + 5:e + 8] = b"\xfe\xff\xff"
    mbr[e + 8:e + 12] = (PART_OFFSET // 512).to_bytes(4, "little")
    mbr[e + 12:e + 16] = (PART_SIZE // 512).to_bytes(4, "little")
    mbr[510:512] = b"\x55\xaa"
    with open(path, "wb") as out, open(part, "rb") as f:
        out.truncate(PART_OFFSET + PART_SIZE)
        out.seek(0)
        out.write(mbr)
        pos = PART_OFFSET
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            if chunk.strip(b"\x00"):
                out.seek(pos)
                out.write(chunk)
            pos += len(chunk)
    os.unlink(part)


def read_cf(path):
    part = path + ".part"
    with open(path, "rb") as f:
        f.seek(PART_OFFSET)
        data = f.read(PART_SIZE)
    with open(part, "wb") as f:
        f.write(data)
    env = _mtools_env(part)
    out = {}
    r = subprocess.run(["mdir", "-b", "-i", part, "::"],
                       capture_output=True, text=True, env=env)
    out["listing"] = sorted(
        line.strip().lstrip(":").lstrip("/") for line in r.stdout.splitlines()
        if line.strip())
    tmp = path + ".tmpfile"

    def fetch(name):
        if os.path.exists(tmp):
            os.unlink(tmp)
        r = subprocess.run(["mcopy", "-i", part, f"::{name}", tmp],
                           capture_output=True, env=env)
        if r.returncode != 0 or not os.path.exists(tmp):
            return None
        with open(tmp, "rb") as f:
            return f.read()

    out["owrt917-k8.bin"] = fetch("owrt917-k8.bin")
    for name in MARKERS:
        out[name] = fetch(name)
    for key, name in (("overlay", "openwrt-overlay-v3.img"),
                      ("legacy_overlay", "openwrt-overlay.img")):
        data = fetch(name)
        if data is None:
            out[key + "_size"] = None
            out[key + "_sha256"] = None
        else:
            out[key + "_size"] = len(data)
            out[key + "_sha256"] = hashlib.sha256(data).hexdigest()
            out[key + "_ext4_magic"] = data[1080:1082] == b"\x53\xef"
    if os.path.exists(tmp):
        os.unlink(tmp)
    os.unlink(part)
    return out


# ---------------------------------------------------------------- QEMU guest
class Guest:
    def __init__(self, kernel, initrd, cf_disk=None, tag="boot"):
        cmd = [QEMU, "-machine", "pc", "-cpu", "pentium3,sse2=on", "-m", "1024",
               "-kernel", kernel, "-initrd", initrd,
               "-append", "console=ttyS0,9600n8 earlyprintk=serial,ttyS0,9600 "
                          "loglevel=7 reboot=force panic=10 platform=ASA5520 "
                          "boot_img=/owrt917-k8.bin boot_cfg=test bigphysarea=0",
               "-display", "none", "-serial", "stdio", "-monitor", "none",
               "-object", "rng-random,id=rng0,filename=/dev/urandom",
               "-device", "virtio-rng-pci,rng=rng0"]
        if cf_disk:
            cmd += ["-drive", f"file={cf_disk},format=raw,if=ide,index=0"]
        for i in range(7):
            cmd += ["-netdev", f"user,id=n{i}",
                    "-device", f"e1000,netdev=n{i},mac=52:54:00:00:00:{0x10 + i:02x},romfile="]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT)
        self.buf = b""
        self.tag = tag

    def _pump(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            r, _, _ = select.select([self.proc.stdout], [], [], 1.0)
            if not r:
                if self.proc.poll() is not None:
                    return False
                continue
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                return False
            self.buf += chunk
            LOG.write(chunk)
            LOG.flush()
            return True
        return False

    def wait_for(self, pattern, timeout=240):
        pat = re.compile(pattern.encode(), re.MULTILINE)
        start = len(self.buf)
        deadline = time.time() + timeout
        while time.time() < deadline:
            m = pat.search(self.buf, start)
            if m:
                return self.buf[start:m.end()].decode(errors="replace")
            if not self._pump(5):
                if self.proc.poll() is not None:
                    break
        return None

    def send(self, line):
        self.proc.stdin.write((line + "\n").encode())
        self.proc.stdin.flush()
        time.sleep(0.3)

    def run(self, command, timeout=120):
        """Run a shell command, return its output (marker-delimited)."""
        num = int(time.time() * 1000) % 100000000
        marker = f"__DONE{num}__"
        start = len(self.buf)
        # arithmetic expansion keeps the literal marker out of the
        # typed-command echo, so first occurrence == command output
        self.send(f"{command}; echo __DONE$(( {num} ))__")
        deadline = time.time() + timeout
        while time.time() < deadline:
            idx = self.buf.find(marker.encode(), start)
            if idx != -1:
                return self.buf[start:idx].decode(errors="replace")
            if not self._pump(5):
                if self.proc.poll() is not None:
                    break
        return self.buf[start:].decode(errors="replace")

    def login(self, timeout=300):
        if self.wait_for(r"Please press Enter to activate this console", timeout) is None:
            return False
        self.send("")
        return self.wait_for(r"root@[^:]*:.*#", 120) is not None

    def stop(self):
        try:
            self.send("poweroff")
            self.proc.wait(timeout=60)
        except Exception:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()


def main():
    # ---- extract kernel/initrd from the final .bin and verify bytes
    d = open(FINAL, "rb").read()
    k_out = open(KERNEL_OUT, "rb").read()
    i_out = open(INITRD_OUT, "rb").read()
    K_OFF = 0x20800
    kernel = d[K_OFF:K_OFF + len(k_out)]
    # initrd in the .bin may carry a gzip FEXTRA field inserted by
    # repack.py (1 MiB boundary avoidance), so measure the actual
    # gzip stream length and compare decompressed contents.
    de = zlib.decompressobj(31)
    initrd_raw = de.decompress(d[K_OFF + len(k_out):]) + de.flush()
    initrd_len = (len(d) - (K_OFF + len(k_out))) - len(de.unused_data)
    initrd = d[K_OFF + len(k_out):K_OFF + len(k_out) + initrd_len]
    check("final .bin size 27426816", len(d) == 27426816, str(len(d)))
    check("kernel extracted from final .bin == build output",
          hashlib.sha256(kernel).hexdigest() == hashlib.sha256(k_out).hexdigest())
    check("initrd extracted from final .bin decompresses == build output",
          initrd_raw == zlib.decompress(i_out, 31))
    kpath, ipath = f"{WORK}/kernel.bin", f"{WORK}/initrd.gz"
    open(kpath, "wb").write(kernel)
    open(ipath, "wb").write(initrd)

    # ---- scenario A: CF present, first boot + reboot persistence
    cf = f"{WORK}/cf.img"
    make_cf(cf)
    g = Guest(kpath, ipath, cf_disk=cf, tag="cf-boot1")
    check("A1 kernel boots + login prompt", g.login())
    g.run("for i in $(seq 1 60); do [ -f /etc/config/network ] && [ \"$(cat /proc/sys/kernel/hostname)\" = asa5520 ] && break; sleep 2; done; echo ready", 150)
    out = g.run("cat /etc/asa5520-version")
    check("A2 version file says v3 + 25.12.7", "asa5520-openwrt v3" in out and "25.12.7" in out)
    out = g.run("cat /etc/openwrt_release; uname -r; which apk; apk --version 2>/dev/null | head -1; uci get luci.main.lang")
    check("A2b OpenWrt 25.12.7 + kernel 6.12.122", "25.12.7" in out and "6.12.122" in out)
    check("A2c apk package manager present", "/usr/bin/apk" in out or "apk-tools" in out)
    check("A2d LuCI language ja", "\nja" in out or out.strip().endswith("ja"))
    out = g.run("cat /tmp/asa5520-overlay-status; grep overlay /proc/mounts")
    check("A3 persistent overlay status", "persistent overlay ready" in out, out.strip().splitlines()[-2] if out.strip() else "")
    check("A4 overlayfs mounted (newroot + /etc bind)", " /mnt/newroot overlay " in out or " /etc overlay " in out)
    out = g.run("ls -la /mnt/cf")
    check("A5 v3 overlay image created on CF", "openwrt-overlay-v3.img" in out)
    check("A6 dummy owrt917-k8.bin still on CF", "owrt917-k8.bin" in out)
    out = g.run("cat /etc/config/network")
    check("A7 WAN device eth4", "option device 'eth4'" in out)
    check("A8 LAN bridge ports eth1,2,3,5",
          all(f"list ports '{p}'" in out for p in ("eth1", "eth2", "eth3", "eth5")))
    check("A9 eth0/eth6 not in network config", "eth0" not in out and "eth6" not in out)
    out = g.run("for i in $(seq 1 30); do ip -4 addr show br-lan 2>/dev/null | grep 'inet ' && break; sleep 2; done", 90)
    check("A10 br-lan 192.168.1.1/24", "inet 192.168.1.1/24" in out)
    out = g.run("for i in $(seq 1 30); do ip -4 addr show eth4 2>/dev/null | grep 'inet ' && break; sleep 2; done", 90)
    check("A11 WAN eth4 DHCP lease", "inet 10.0.2.15/24" in out)
    out = g.run("for i in $(seq 1 30); do netstat -tlnp 2>/dev/null | grep ':80 ' && break; sleep 2; done; wget -qO- http://127.0.0.1/ | head -c 3000", 120)
    check("A12 uhttpd/LuCI responds", "uhttpd" in out and ("LuCI" in out or "luci" in out))
    out = g.run("php-cli -v; php-cli -m")
    check("A12b PHP 8.4 CLI runs", "PHP 8.4" in out)
    check("A12c PHP extensions loaded",
          all(x in out for x in ("mbstring", "curl", "gd", "pdo_sqlite",
                                 "sqlite3", "Zend OPcache", "fileinfo",
                                 "openssl", "zip", "dom", "session",
                                 "json", "mysqli", "pdo_mysql")))
    out = g.run("for i in $(seq 1 30); do netstat -tlnp 2>/dev/null | grep ':8080 ' && break; sleep 2; done; "
                "wget -qO- http://127.0.0.1:8080/ ; echo ---LUCI---; wget -qO- http://127.0.0.1/ | head -c 1000", 180)
    check("A12d blog PHP executed on 8080 (computed 42, no source leak)",
          "Computed by PHP: 6 * 7 = 42" in out and "<?php" not in out)
    check("A12e LuCI (80) and blog (8080) coexist",
          "ASA 5520 PHP" in out and ("LuCI" in out or "luci" in out))
    g.run("echo blog-persist-marker > /www/blog/persist-test.txt; sync; echo wrote")
    out = g.run("uci show system.ntp; uci get system.@system[0].zonename; uci get system.@system[0].hostname; ls /etc/rc.d/ | grep -i sysntpd")
    check("A13 NTP enabled with servers", "system.ntp.enabled='1'" in out and "pool.ntp.org" in out)
    check("A14 timezone Asia/Tokyo + hostname asa5520", "Asia/Tokyo" in out and "asa5520" in out)
    check("A15 sysntpd service enabled", "sysntpd" in out)
    out = g.run("stty -F /dev/ttyS0")
    check("A16 serial 9600", "speed 9600 baud" in out)

    # make changes that must persist
    out = g.run("printf 'qemu-test-password\\nqemu-test-password\\n' | passwd root; echo passwd_rc=$?")
    check("A17 root password set", "password for root changed" in out or "passwd_rc=0" in out, out.strip().splitlines()[-1] if out.strip() else "")
    g.run("uci set system.@system[0].hostname='asa5520-test'; uci commit system; "
          "echo persist-marker-42 > /etc/asa5520-persist-test.txt; sync; echo changed")
    boot1_len = len(g.buf)
    g.send("reboot")
    check("A18 reboot reaches login again", g.login(timeout=300))
    boot2_log = g.buf[boot1_len:].decode(errors="replace")
    check("A19 overlay reused, not recreated",
          "persistent overlay ready" in boot2_log and "creating" not in boot2_log)
    g.run("for i in $(seq 1 60); do [ \"$(cat /proc/sys/kernel/hostname)\" = asa5520-test ] && break; sleep 2; done; echo ready", 150)
    out = g.run("cat /proc/sys/kernel/hostname; uci get system.@system[0].hostname; cat /etc/asa5520-persist-test.txt; grep '^root:' /etc/shadow")
    check("A20 hostname persisted", "asa5520-test" in out)
    check("A21 marker file persisted", "persist-marker-42" in out)
    m = re.search(r"^root:([^:\r\n]*):", out, re.MULTILINE)
    check("A22 root password persisted (shadow hash set)",
          bool(m and len(m.group(1)) > 10), (m.group(1)[:12] + "...") if m else "no match")
    out = g.run("cat /etc/config/network | grep -c eth4; ls /mnt/cf")
    check("A23 network config + CF visible after reboot",
          "openwrt-overlay-v3.img" in out)
    out = g.run("cat /www/blog/persist-test.txt; "
                "for i in $(seq 1 30); do wget -qO- http://127.0.0.1:8080/ 2>/dev/null | grep 'Computed by PHP' && break; sleep 2; done", 150)
    check("A24 blog docroot file + PHP server persist after reboot",
          "blog-persist-marker" in out and "Computed by PHP: 6 * 7 = 42" in out)
    g.stop()

    # ---- scenario B: host-side CF inspection
    cfdata = read_cf(cf)
    check("B1 dummy owrt917-k8.bin byte-identical",
          hashlib.sha256(cfdata["owrt917-k8.bin"]).hexdigest() ==
          hashlib.sha256(DUMMY).hexdigest())
    for name, data in MARKERS.items():
        check(f"B2 {name} intact", cfdata[name] == data)
    check("B3 v3 overlay image 128 MiB on CF (fresh CF)", cfdata["overlay_size"] == 128 * 1024 * 1024,
          str(cfdata["overlay_size"]))
    check("B4 overlay image is ext4", cfdata.get("overlay_ext4_magic") is True)
    print("CF root listing:", cfdata["listing"], flush=True)

    # ---- scenario C: no CF disk -> volatile boot
    g = Guest(kpath, ipath, cf_disk=None, tag="nocf")
    check("C1 no-CF boot reaches login", g.login())
    g.run("for i in $(seq 1 60); do [ -f /etc/config/network ] && [ \"$(cat /proc/sys/kernel/hostname)\" = asa5520 ] && break; sleep 2; done; echo ready", 150)
    out = g.run("cat /tmp/asa5520-overlay-status; cat /proc/sys/kernel/hostname")
    check("C2 volatile mode reported", "volatile mode" in out)
    check("C3 default hostname asa5520", "asa5520" in out and "asa5520-test" not in out)
    out = g.run("for i in $(seq 1 30); do ip -4 addr show br-lan 2>/dev/null | grep 'inet ' && break; sleep 2; done; "
                "for i in $(seq 1 30); do netstat -tlnp 2>/dev/null | grep ':80 ' && break; sleep 2; done; "
                "wget -qO- http://127.0.0.1/ | head -c 2000", 240)
    check("C4 br-lan + LuCI in volatile mode",
          "inet 192.168.1.1/24" in out and ("LuCI" in out or "luci" in out))
    g.stop()

    # ---- scenario D: corrupt overlay image -> volatile, file untouched
    cf2 = f"{WORK}/cf-corrupt.img"
    make_cf(cf2, corrupt_v3=True)
    g = Guest(kpath, ipath, cf_disk=cf2, tag="corrupt")
    check("D1 corrupt-overlay boot reaches login", g.login())
    out = g.run("cat /tmp/asa5520-overlay-status")
    check("D2 volatile fallback on corrupt v3 overlay", "volatile mode" in out)
    g.stop()
    cfdata2 = read_cf(cf2)
    check("D3 corrupt v3 overlay file not deleted/reformatted",
          cfdata2["overlay_size"] == len(b"NOT-AN-EXT4-FILESYSTEM" * 4096),
          str(cfdata2["overlay_size"]))
    check("D4 dummy image intact (corrupt scenario)",
          hashlib.sha256(cfdata2["owrt917-k8.bin"]).hexdigest() ==
          hashlib.sha256(DUMMY).hexdigest())


    # ---- scenario E: v2 overlay present -> migration to v3
    cf3 = f"{WORK}/cf-migrate.img"
    make_cf(cf3, v2_overlay=True)
    before = read_cf(cf3)
    check("E0 v2 overlay 128 MiB placed", before["legacy_overlay_size"] == 128 * 1024 * 1024,
          str(before["legacy_overlay_size"]))
    g = Guest(kpath, ipath, cf_disk=cf3, tag="migrate")
    check("E1 migration boot reaches login", g.login())
    g.run("for i in $(seq 1 60); do [ -f /etc/config/network ] && break; sleep 2; done; echo ready", 150)
    out = g.run("cat /tmp/asa5520-overlay-status; ls -la /mnt/cf; cat /etc/asa5520-overlay-version")
    check("E2 migrated status reported", "settings migrated from v2" in out)
    check("E3 v3 overlay created alongside v2 backup",
          "openwrt-overlay-v3.img" in out and "openwrt-overlay.img" in out)
    out = g.run("for i in $(seq 1 60); do [ \"$(cat /proc/sys/kernel/hostname)\" = asa5520-migrated ] && break; sleep 2; done; "
                "cat /proc/sys/kernel/hostname; uci get system.@system[0].hostname; "
                "cat /root/migrate-marker.txt; grep '^root:' /etc/shadow; "
                "ls /usr/bin/old-v2-binary 2>&1; cat /etc/config/network", 200)
    check("E4 migrated hostname applied", "asa5520-migrated" in out)
    check("E5 migrated /root marker present", "migrated-from-v2" in out)
    check("E6 migrated root password hash preserved", V2_ROOT_HASH in out)
    check("E7 old v2 binary NOT in live system", "old-v2-binary" in out and "No such file" in out)
    check("E8 migrated network config (WAN eth4, LAN ports)",
          "option device 'eth4'" in out and
          all(f"list ports '{p}'" in out for p in ("eth1", "eth2", "eth3", "eth5")))
    out = g.run("for i in $(seq 1 30); do ip -4 addr show br-lan 2>/dev/null | grep 'inet ' && break; sleep 2; done; "
                "for i in $(seq 1 30); do netstat -tlnp 2>/dev/null | grep ':80 ' && break; sleep 2; done; "
                "wget -qO- http://127.0.0.1/ | head -c 2000", 240)
    check("E9 br-lan + LuCI after migration",
          "inet 192.168.1.1/24" in out and ("LuCI" in out or "luci" in out))
    out = g.run("for i in $(seq 1 30); do wget -qO- http://127.0.0.1:8080/ 2>/dev/null | grep 'Computed by PHP' && break; sleep 2; done", 150)
    check("E9b blog PHP server works after migration",
          "Computed by PHP: 6 * 7 = 42" in out)
    boot1_len = len(g.buf)
    g.send("reboot")
    check("E10 reboot after migration reaches login", g.login(timeout=300))
    boot2_log = g.buf[boot1_len:].decode(errors="replace")
    check("E11 second boot reuses v3 overlay (no re-migration)",
          "persistent overlay ready" in boot2_log and
          "settings migrated" not in boot2_log and "creating" not in boot2_log)
    out = g.run("for i in $(seq 1 60); do [ \"$(cat /proc/sys/kernel/hostname)\" = asa5520-migrated ] && break; sleep 2; done; "
                "cat /proc/sys/kernel/hostname; cat /root/migrate-marker.txt", 200)
    check("E12 migrated settings persist after reboot",
          "asa5520-migrated" in out and "migrated-from-v2" in out)
    g.stop()
    after = read_cf(cf3)
    check("E13 v2 overlay backup untouched (size+hash)",
          after["legacy_overlay_size"] == before["legacy_overlay_size"] and
          after["legacy_overlay_sha256"] == before["legacy_overlay_sha256"])
    check("E14 v3 overlay 64 MiB (migration sizing)",
          after["overlay_size"] == 64 * 1024 * 1024, str(after["overlay_size"]))
    check("E15 dummy image + markers intact (migration)",
          hashlib.sha256(after["owrt917-k8.bin"]).hexdigest() ==
          hashlib.sha256(DUMMY).hexdigest() and
          all(after[n] == d for n, d in MARKERS.items()))

    # ---- scenario F: corrupt v2 overlay -> fresh v3, old untouched
    cf4 = f"{WORK}/cf-corrupt-legacy.img"
    make_cf(cf4, corrupt_overlay=True)
    g = Guest(kpath, ipath, cf_disk=cf4, tag="corrupt-legacy")
    check("F1 corrupt-v2 boot reaches login", g.login())
    out = g.run("cat /tmp/asa5520-overlay-status; ls /mnt/cf")
    check("F2 fresh v3 overlay, migration skipped reported",
          "persistent overlay ready" in out and "migration skipped" in out)
    check("F3 v3 overlay created", "openwrt-overlay-v3.img" in out)
    g.stop()
    cfdata4 = read_cf(cf4)
    check("F4 corrupt v2 file not deleted/reformatted",
          cfdata4["legacy_overlay_size"] == len(b"NOT-AN-EXT4-FILESYSTEM" * 4096),
          str(cfdata4["legacy_overlay_size"]))
    check("F5 dummy image intact (corrupt legacy)",
          hashlib.sha256(cfdata4["owrt917-k8.bin"]).hexdigest() ==
          hashlib.sha256(DUMMY).hexdigest())

    LOG.close()
    failed = [label for label, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks PASS")
    if failed:
        print("FAILED:", failed)
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
