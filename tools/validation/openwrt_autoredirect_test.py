#!/usr/bin/env python3
"""OpenWrt armsr aarch64: auto-redirect fw4 include ownership, foreign/legacy/unreadable files."""
import os, sys, time, base64, json
from pathlib import Path
from validation_common import (
    WORK_ROOT, SHARE_DIR, RELEASE_DIST, HTTP_PORT, VERSION, PASS, FAIL, BLOCKED,
    tool, write_results_report, cli_report_path, ensure_dirs, publish_share,
    ensure_share_server,
)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qvm import VM, PrerequisiteError, validate_prerequisites

PKG_DIR = Path(os.environ.get("MEOW_PKG_DIR", str(RELEASE_DIST))).expanduser()
PKG_VERSION = os.environ.get("MEOW_PKG_VERSION", VERSION)
GUEST_HTTP = f"http://10.0.2.2:{HTTP_PORT}"
RES=[]
def rec(name, ok, detail=""):
    RES.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

def main():
    release = sys.argv[1] if len(sys.argv)>1 else "24.10.5"
    tag=f"ar-{release}"
    if not release.startswith("25."):
        pkg=f"meow-full_{PKG_VERSION}-1_aarch64_generic.ipk"; dst="/tmp/meow-full.ipk"; inst="opkg install /tmp/meow-full.ipk"
    else:
        pkg=f"meow-full-{PKG_VERSION}-r1_aarch64_generic.apk"; dst="/tmp/meow-full.apk"; inst="apk add --allow-untrusted /tmp/meow-full.apk"
    kmods = f"kmods-{release}-armsr-armv8.tar.gz"
    kmods_dir = Path(os.environ.get("MEOW_KMODS_DIR", str(PKG_DIR))).expanduser()
    ensure_dirs()
    ensure_share_server()
    missing = validate_prerequisites("aarch64", release)
    for src in (PKG_DIR / pkg, kmods_dir / kmods):
        if not src.is_file():
            missing.append(str(src))
        else:
            publish_share(src)
    # Small text/binary fixture files used by the auto-redirect checks.
    fixture_dir = Path(__file__).resolve().with_name("fixtures")
    for name in ("ar-legacy.nft", "ar-foreign.nft", "ar-unreadable.nft"):
        src = fixture_dir / name
        if not src.is_file():
            missing.append(str(src))
            continue
        publish_share(src, name)
    if missing:
        write_results_report(cli_report_path(f"openwrt-autoredirect-{tag}"), "openwrt-autoredirect",
                             [{"name": "prerequisite: packages", "status": BLOCKED, "detail": "; ".join(missing)}],
                             target="armsr-armv8", profile="full")
        print("BLOCKED", missing, flush=True)
        sys.exit(2)
    cfg = """mixed-port: 17890
mode: rule
log-level: debug
ipv6: false
allow-lan: false
dns:
  enable: true
  listen: 127.0.0.1:1053
  enhanced-mode: redir-host
  nameserver:
    - 10.0.2.3
tun:
  enable: true
  device: meow-tun
  stack: system
  auto-route: true
  auto-redirect: true
  dns-hijack: []
  route-address-dns: true
rules:
  - MATCH,DIRECT
"""
    with open(f"{SHARE_DIR}/{tag}-config.yaml","w") as f: f.write(cfg)
    init = """#!/bin/sh /etc/rc.common
USE_PROCD=1
START=95
PROG=/usr/bin/meow
start_service() {
  procd_open_instance
  procd_set_param command $PROG -d /etc/meow -f /etc/meow/config.yaml
  procd_set_param respawn 3600 5 5
  procd_set_param stdout 1
  procd_set_param stderr 1
  procd_close_instance
}
"""
    with open(f"{SHARE_DIR}/{tag}-init.sh","w") as f: f.write(init)
    with VM("aarch64", release, mem=512, name=f"ar-{tag}") as vm:
        vm.wait_net(timeout=150)
        def run(cmd, timeout=90):
            return vm.run(cmd, timeout=timeout)
        # install kmods + meow
        run("mkdir -p /etc/meow /etc/init.d /etc/nftables.d /tmp/kmods", timeout=30)
        for url, dest in [
            (f"{GUEST_HTTP}/{kmods}", "/tmp/kmods.tar.gz"),
            (f"{GUEST_HTTP}/{pkg}", dst),
            (f"{GUEST_HTTP}/{tag}-config.yaml", "/etc/meow/config.yaml"),
            (f"{GUEST_HTTP}/{tag}-init.sh", "/etc/init.d/meowtest"),
        ]:
            rc, o = run(f"wget -qO {dest} {url} && echo DL_OK", timeout=90)
            if rc != 0 or "DL_OK" not in o:
                rec("download_files", False, (o + url)[-200:]); break
        else:
            rc,out=run("chmod 755 /etc/init.d/meowtest && tar -xzf /tmp/kmods.tar.gz -C /tmp/kmods && echo PREP_OK", timeout=60)
            rec("download_files", "PREP_OK" in out, out[-200:])
        if not release.startswith("25."):
            rc,out=run("opkg install /tmp/kmods/*.ipk >/tmp/kmod.log 2>&1; r1=$?; "+inst+" >/tmp/meow.log 2>&1; r2=$?; echo R1=$r1 R2=$r2; tail -3 /tmp/meow.log", timeout=180)
        else:
            rc,out=run("apk add --allow-untrusted /tmp/kmods/*.apk >/tmp/kmod.log 2>&1; r1=$?; "+inst+" >/tmp/meow.log 2>&1; r2=$?; echo R1=$r1 R2=$r2; tail -3 /tmp/meow.log", timeout=240)
        rec("install_pkgs", "R1=0" in out and "R2=0" in out, out[-300:])
        rc,out=run("modprobe tun 2>/dev/null || true; /usr/bin/meow -v; ls -l /etc/nftables.d 2>/dev/null || echo NO_NFTABLES_D; command -v fw4 || echo NO_FW4", timeout=30)
        rec("preconditions", "Meow Meta" in out and "/sbin/fw4" in out, out[-300:])
        inc="/etc/nftables.d/0-meow-auto-redirect.nft"
        marker="# meow: managed fw4 accept include (removed on shutdown)"
        def start_svc():
            return run("/etc/init.d/meowtest start; src=$?; sleep 4; pidof meow; echo RC=$src", timeout=60)
        def stop_svc():
            return run("/etc/init.d/meowtest stop; sleep 3; pidof meow >/dev/null 2>&1 && echo STILL || echo STOPPED", timeout=60)
        # Scenario 1: normal managed include lifecycle
        run("rm -f "+inc, timeout=30)
        rc,out=start_svc()
        ok_start = rc==0 and "RC=0" in out
        wait=""
        for _ in range(8):
            rc,o=run(f"test -f {inc} && head -1 {inc}; nft list tables 2>/dev/null | awk '/table inet meow/{{print}}'; ip link show meow-tun 2>/dev/null | head -1", timeout=30)
            wait=o
            if marker in o and "table inet meow" in o:
                break
            time.sleep(2)
        rec("normal_include_and_table", ok_start and marker in wait and "table inet meow" in wait, wait[-300:])
        rc,out=stop_svc()
        rc2,o2=run(f"test -f {inc} && echo EXISTS || echo GONE; echo MARK_NFT; nft list tables 2>/dev/null; echo MARK_TUN; ip link show meow-tun 2>&1; echo MARK_END", timeout=30)
        pre = o2[:o2.rfind("MARK_END")]
        nft_part, tun_part = pre.rsplit("MARK_NFT", 1)[-1].split("MARK_TUN", 1)
        # `ip link show meow-tun` reports a missing device as an error naming
        # meow-tun ("does not exist" / "can't find device"), and the echoed
        # command also names it; only a successful link listing is a regression.
        tun_clean = ("meow-tun" not in tun_part
                     or "does not exist" in tun_part
                     or "can't find device" in tun_part)
        rec("normal_stop_cleanup", "STOPPED" in out and "GONE" in o2 and "table inet meow" not in nft_part and tun_clean, (out+o2)[-300:])
        # Scenario 2: legacy include migrated then removed
        run(f"mkdir -p /etc/nftables.d; wget -qO {inc} {GUEST_HTTP}/ar-legacy.nft && echo LEGACY_WRITTEN", timeout=30)
        rc,out=start_svc(); time.sleep(2)
        rc2,o2=run(f"head -1 {inc}; grep -c 'accept traffic from tun' {inc} 2>/dev/null || true", timeout=30)
        count_lines = [l.strip() for l in o2.replace("\r", "").splitlines() if l.strip().isdigit()]
        rec("legacy_migrated", rc==0 and "RC=0" in out and marker in o2 and "2" in count_lines, (out+o2)[-300:])
        rc,out=stop_svc()
        rc2,o2=run(f"test -f {inc} && echo EXISTS || echo GONE", timeout=30)
        rec("legacy_removed_after_stop", "STOPPED" in out and "GONE" in o2, (out+o2)[-200:])
        # Scenario 3: foreign file preserved on start/stop
        run(f"wget -qO {inc} {GUEST_HTTP}/ar-foreign.nft && echo FOREIGN_WRITTEN", timeout=30)
        rc,out=start_svc()
        rc2,o2=run(f"cat {inc}", timeout=30)
        rec("foreign_preserved_on_start", "user-owned firewall include" in o2 and "chain user_custom" in o2, (out+o2)[-300:])
        # meow should log refusal; check log if accessible
        rc,out=stop_svc()
        rc2,o2=run(f"cat {inc}", timeout=30)
        rec("foreign_preserved_on_stop", "user-owned firewall include" in o2, o2[-200:])
        # Scenario 4: non-UTF8 unreadable include preserved
        run(f"wget -qO {inc} {GUEST_HTTP}/ar-unreadable.nft && echo UNREADABLE_WRITTEN", timeout=30)
        rc,out=start_svc()
        rc2,o2=run(f"sha256sum {inc}", timeout=30)
        rec("unreadable_preserved_on_start", "ba778c0261008c8f71ae4061ad0162ffcbe63b52c91f89f236738131d1217ec7" in o2, (out+o2)[-300:])
        rc,out=stop_svc()
        rc2,o2=run(f"sha256sum {inc}", timeout=30)
        rec("unreadable_preserved_on_stop", "ba778c0261008c8f71ae4061ad0162ffcbe63b52c91f89f236738131d1217ec7" in o2, (out+o2)[-200:])
        run("rm -f "+inc, timeout=30)
        # save log lines from meow? via logread maybe
        rc,o=run("logread | tail -30", timeout=30)
        open(f"{WORK_ROOT}/openwrt-autoredirect-{tag}.log","w").write("\n".join(f"{a} {b} {c}" for a,b,c in RES)+"\n--- logread ---\n"+o+"\n")
    fails=[r for r in RES if not r[1]]
    print(f"SUMMARY {tag}: PASS={len(RES)-len(fails)} FAIL={len(fails)}")
    write_results_report(cli_report_path(f"openwrt-autoredirect-{tag}"), "openwrt-autoredirect", RES,
                         target="armsr-armv8", profile="full",
                         metadata={"release": release, "version": VERSION})
    if fails:
        for r in fails: print("FAILED", r)
        sys.exit(1)

if __name__ == "__main__":
    main()
