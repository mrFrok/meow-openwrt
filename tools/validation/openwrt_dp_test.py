#!/usr/bin/env python3
"""OpenWrt armsr aarch64 data-plane + procd + TUN/DNS/auto-redirect-field test."""
import os, sys, time, subprocess, json, signal
from pathlib import Path
from validation_common import (
    WORK_ROOT, SHARE_DIR, RELEASE_DIST, HTTP_PORT, VERSION, PASS, FAIL, BLOCKED, SKIP,
    tool, write_results_report, cli_report_path, ensure_dirs, publish_share,
    ensure_share_server,
)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qvm import VM, PrerequisiteError, validate_prerequisites

NET = tool("nettool-linux-amd64")
NET_GUEST = tool("nettool-linux-arm64")
SHARE = str(SHARE_DIR)
PKG_DIR = Path(os.environ.get("MEOW_PKG_DIR", str(RELEASE_DIST))).expanduser()
PKG_VERSION = os.environ.get("MEOW_PKG_VERSION", VERSION)
GUEST_HTTP = f"http://10.0.2.2:{HTTP_PORT}"
RES = []
procs = []
def rec(name, ok, detail=""):
    RES.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

def start_bg(cmd):
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    procs.append(p)
    return p

def main():
    release = sys.argv[1] if len(sys.argv) > 1 else "24.10.5"
    tag = f"aarch64-{release}"
    ensure_dirs()
    ensure_share_server()
    pkg_file = (f"meow-full-{PKG_VERSION}-r1_aarch64_generic.apk" if release.startswith("25.")
                else f"meow-full_{PKG_VERSION}-1_aarch64_generic.ipk")
    kmods_dir = Path(os.environ.get("MEOW_KMODS_DIR", str(PKG_DIR))).expanduser()
    kmods_name = f"kmods-{release}-armsr-armv8.tar.gz"
    missing = []
    for name, src in (("nettool", Path(NET)), ("nettool-guest", Path(NET_GUEST)),
                      ("package", PKG_DIR / pkg_file), ("kmods", kmods_dir / kmods_name)):
        if not (src.is_file() and (name.startswith("package") or name.startswith("kmods") or os.access(src, os.X_OK))):
            missing.append(f"{name}: {src}")
    missing.extend(validate_prerequisites("aarch64", release))
    if missing:
        write_results_report(cli_report_path(f"openwrt-dp-{tag}"), "openwrt-dp",
                             [{"name": "prerequisite: data-plane inputs", "status": BLOCKED,
                               "detail": "; ".join(missing)}],
                             target="armsr-armv8", profile="full",
                             metadata={"release": release, "version": VERSION})
        print("BLOCKED", missing, flush=True)
        sys.exit(2)
    # host targets bound to all interfaces so guest reaches them via 10.0.2.2
    start_bg([NET, "tcp-echo", "--listen", "0.0.0.0:19181", "--half-close"])
    start_bg([NET, "udp-echo", "--listen", "0.0.0.0:19182"])
    start_bg([NET, "http-origin", "--listen", "0.0.0.0:19180"])
    time.sleep(0.4)
    try:
        with VM("aarch64", release, mem=512, name=f"dp-{tag}") as vm:
            vm.wait_net(timeout=150)
            def run(cmd, timeout=60, show=400):
                rc, out = vm.run(cmd, timeout=timeout)
                return rc, out
            # Upload tools and packages
            pkg_dst = "/tmp/meow-full.apk" if release.startswith("25.") else "/tmp/meow-full.ipk"
            SHARE_DIR.mkdir(parents=True, exist_ok=True)
            for src in (PKG_DIR / pkg_file, kmods_dir / kmods_name):
                publish_share(src)
            for fn, dst, url in [
                ("kmods.tar.gz", "/tmp/kmods.tar.gz", f"{GUEST_HTTP}/kmods-{release}-armsr-armv8.tar.gz"),
                (pkg_file, pkg_dst, f"{GUEST_HTTP}/{pkg_file}"),
            ]:
                rc, out = run(f"wget -qO {dst} '{url}'; ls -l {dst}", timeout=90)
                rec(f"download_{fn}", rc == 0 and "No such" not in out and "failed" not in out.lower(), out[-200:])
            # upload nettool arm64 via HTTP share symlink
            netname = "nettool-linux-arm64"
            publish_share(NET_GUEST, netname)
            rc, out = run(f"wget -qO /tmp/nettool {GUEST_HTTP}/{netname} && chmod +x /tmp/nettool && /tmp/nettool --help >/dev/null && echo NETTOOL_OK", timeout=60)
            rec("upload_nettool", "NETTOOL_OK" in out, out[-200:])
            # install kmods
            rc, out = run("rm -rf /tmp/kmods && mkdir -p /tmp/kmods && tar -xzf /tmp/kmods.tar.gz -C /tmp/kmods && ls /tmp/kmods | wc -l", timeout=60)
            rec("extract_kmods", rc == 0, out[-200:])
            if not release.startswith("25."):
                rc, out = run("opkg install /tmp/kmods/*.ipk >/tmp/kmod-install.log 2>&1; rc=$?; tail -5 /tmp/kmod-install.log; echo RC=$rc", timeout=120)
            else:
                rc, out = run("apk add --allow-untrusted /tmp/kmods/*.apk >/tmp/kmod-install.log 2>&1; rc=$?; tail -5 /tmp/kmod-install.log; echo RC=$rc", timeout=180)
            rec("install_kmods", "RC=0" in out, out[-400:])
            rc, out = run("modprobe tun 2>/dev/null || true; ls -l /dev/net/tun 2>&1; lsmod 2>/dev/null | head -3", timeout=30)
            if "/dev/net/tun" not in out:
                rc, out2 = run("mkdir -p /dev/net; mknod /dev/net/tun c 10 200 2>/dev/null || true; ls -l /dev/net/tun", timeout=30)
                out += out2
            rec("tun_device", "/dev/net/tun" in out, out[-200:])
            # install meow
            if not release.startswith("25."):
                rc, out = run("opkg install /tmp/meow-full.ipk >/tmp/meow-install.log 2>&1; rc=$?; tail -5 /tmp/meow-install.log; echo RC=$rc", timeout=90)
                rec("install_meow", "RC=0" in out and "meow-full" in out, out[-300:])
            else:
                rc, out = run("apk add --allow-untrusted /tmp/meow-full.apk >/tmp/meow-install.log 2>&1; rc=$?; tail -5 /tmp/meow-install.log; echo RC=$rc", timeout=90)
                rec("install_meow", "RC=0" in out, out[-300:])
            rc, out = run("/usr/bin/meow -v", timeout=30)
            rec("meow_version", f"Meow Meta {VERSION}" in out, out[-100:])
            # config + procd init
            cfg = """mixed-port: 17890
mode: rule
log-level: info
ipv6: false
allow-lan: false
external-controller: 127.0.0.1:19090
secret: test-secret
dns:
  enable: true
  listen: 127.0.0.1:1053
  enhanced-mode: redir-host
  nameserver:
    - 10.0.2.3
hosts:
  hijack.test: 127.0.0.1
tun:
  enable: true
  stack: system
  auto-route: true
  auto-detect-interface: false
  dns-hijack:
    - any:53
rules:
  - MATCH,DIRECT
"""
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
            # publish config/init through the host HTTP share (serial lines are short)
            with open(f"{SHARE_DIR}/dp-config.yaml", "w") as f:
                f.write(cfg)
            with open(f"{SHARE_DIR}/dp-init.sh", "w") as f:
                f.write(init)
            rc, out = run(f"mkdir -p /etc/meow; wget -qO /etc/meow/config.yaml {GUEST_HTTP}/dp-config.yaml && wget -qO /etc/init.d/meowtest {GUEST_HTTP}/dp-init.sh && chmod 755 /etc/init.d/meowtest && echo WROTE", timeout=30)
            rec("write_config_init", rc == 0 and "WROTE" in out, out[-200:])
            run("chmod 755 /etc/init.d/meowtest; /etc/init.d/meowtest enable 2>/dev/null || true", timeout=30)
            rc, out = run("/etc/init.d/meowtest start; src=$?; sleep 2; pidof meow; echo RC=$src", timeout=60)
            pid_lines = [l.strip() for l in out.replace("\r", "").splitlines() if "RC=" not in l and l.strip()]
            rec("procd_start", "RC=0" in out and any(any(c.isdigit() for c in l) for l in pid_lines), out[-300:])
            # wait API
            rc, out = run("i=0; while [ $i -lt 30 ]; do wget -qO- --header='Authorization: Bearer test-secret' http://127.0.0.1:19090/version >/tmp/ver 2>/dev/null && break; sleep 1; i=$((i+1)); done; cat /tmp/ver 2>/dev/null", timeout=45)
            rec("api_up", VERSION in out, out[-200:])
            rc, out = run("ip link show | awk '/meow-tun|tun/{print}' ; ip rule show | head -10", timeout=30)
            rec("tun_link_and_rules", "meow-tun" in out or "tun" in out, out[-400:])
            # wait TUN ready a bit / routes
            time.sleep(2)
            # TCP through TUN
            rc, out = run("/tmp/nettool tcp-test --target 10.0.2.2:19181 --send-size 262144 --seed 42 --bidir --write-chunk 4096 --read-chunk 8192 --timeout 20s", timeout=40)
            rec("tun_tcp_data", "PASS" in out and rc == 0, out[-300:])
            # UDP through TUN
            rc, out = run("/tmp/nettool udp-test --target 10.0.2.2:19182 --count 50 --sizes 64,512,1400 --seed 42 --require-all --timeout 8s", timeout=30)
            rec("tun_udp_data", "PASS" in out and rc == 0, out[-250:])
            # DNS hijack through TUN to 8.8.8.8:53 with hosts mapping
            rc, out = run("/tmp/nettool dns-query --server 8.8.8.8:53 --name hijack.test --type A --proto udp --repeat 3 --timeout 5s", timeout=30)
            rec("tun_dns_hijack", "PASS" in out and rc == 0, out[-250:])
            # mixed listener via loopback (local client)
            rc, out = run("/tmp/nettool tcp-test --proxy socks5://127.0.0.1:17890 --target 10.0.2.2:19181 --send-size 65536 --seed 7 --half-close --timeout 15s", timeout=30)
            rec("mixed_listener", "PASS" in out and rc == 0, out[-250:])
            # HTTP through mixed
            rc, out = run("/tmp/nettool http-client --proxy http://127.0.0.1:17890 --url http://10.0.2.2:19180/data?size=50000\\&seed=42 --timeout 15s", timeout=30)
            rec("http_proxy", "PASS" in out and rc == 0, out[-250:])
            # API connections/config
            rc, out = run("wget -qO- --header='Authorization: Bearer test-secret' http://127.0.0.1:19090/connections | head -c 500", timeout=30)
            rec("api_connections", "connections" in out or "uploadTotal" in out, out[-300:])
            rc, out = run("wget -qO- --header='Authorization: Bearer test-secret' http://127.0.0.1:19090/configs | head -c 400", timeout=30)
            rec("api_configs", "198.18" in out or "mixed-port" in out or "mode" in out, out[-300:])
            # stop service and check cleanup
            rc, out = run("/etc/init.d/meowtest stop; sleep 2; pidof meow >/dev/null 2>&1 && echo STILL || echo STOPPED; ip link show 2>&1 | awk '/meow-tun/{print}'; ip rule show | head -10", timeout=45)
            rec("procd_stop_cleanup", "STOPPED" in out and "meow-tun:" not in out and "9200:" not in out and "9201:" not in out, out[-500:])
            # direct traffic still works (guest slirp to host target)
            rc, out = run("/tmp/nettool tcp-test --target 10.0.2.2:19181 --send-size 4096 --seed 5 --timeout 10s", timeout=20)
            rec("post_stop_direct", "PASS" in out and rc == 0, out[-200:])
            # restart via procd, kill -9, ensure respawn / cleanup
            rc, out = run("/etc/init.d/meowtest start; src=$?; sleep 2; pidof meow; echo RC=$src", timeout=45)
            pid_lines = [l.strip() for l in out.replace("\r", "").splitlines() if "RC=" not in l and l.strip()]
            rec("procd_restart", rc == 0 and "RC=0" in out and any(any(c.isdigit() for c in l) for l in pid_lines), out[-200:])
            rc, out = run("p=$(pidof meow | awk '{print $1}'); kill -9 $p; sleep 7; pidof meow", timeout=30)
            rec("procd_respawn_after_sigkill", rc == 0 and any(c.isdigit() for c in out.splitlines()[-1] if c.isdigit()), out[-200:])
            rc, out = run("/etc/init.d/meowtest stop; sleep 2; pidof meow >/dev/null 2>&1 && echo STILL || echo STOPPED", timeout=45)
            rec("procd_stop_after_respawn", "STOPPED" in out, out[-200:])
            # Save full guest log tail via dmesg/log
            rc, out = run("logread 2>/dev/null | tail -20", timeout=30)
            open(f"{WORK_ROOT}/openwrt-dp-{tag}.log", "w").write("\n".join(f"{a} {b} {c}" for a,b,c in RES) + "\n--- logread ---\n" + out + "\n")
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try: p.wait(timeout=2)
                except Exception:
                    p.kill()
                    try: p.wait(timeout=2)
                    except Exception: pass
    cleanup_ok = all(p.poll() is not None for p in procs)
    rec("cleanup_processes", cleanup_ok, f"live={sum(1 for p in procs if p.poll() is None)}")
    fails = [r for r in RES if not r[1]]
    print(f"SUMMARY {tag}: PASS={len(RES)-len(fails)} FAIL={len(fails)}")
    report_path = os.environ.get("MEOW_REPORT", cli_report_path(f"openwrt-dp-{tag}"))
    write_results_report(report_path, "openwrt-dp", RES, target="armsr-armv8", profile="full",
                         metadata={"release": release, "version": VERSION})
    if fails:
        for r in fails: print("FAILED", r)
        sys.exit(1)

if __name__ == "__main__":
    main()
