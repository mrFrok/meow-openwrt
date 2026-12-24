#!/usr/bin/env python3
"""Kernel WireGuard data-path test: OpenWrt 24.10.5 aarch64 guest (kmod-wireguard) <-> wireguard-go server in isolated netns."""
import os, sys, time, base64, socket, subprocess, threading, json, http.server, functools, shutil
from pathlib import Path
from validation_common import (
    WORK_ROOT, SHARE_DIR, RELEASE_DIST, HTTP_PORT, VERSION, PASS, FAIL, BLOCKED,
    tool, write_results_report, cli_report_path, ensure_dirs, publish_share,
)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qvm import VM, PrerequisiteError, validate_prerequisites

RES = []
WG = os.path.expanduser(os.environ.get("MEOW_WG_GO", tool("wireguard-go")))
SHARE = str(SHARE_DIR)
PKG_DIR = Path(os.environ.get("MEOW_PKG_DIR", str(RELEASE_DIST))).expanduser()
PKG_VERSION = os.environ.get("MEOW_PKG_VERSION", VERSION)
GUEST_HTTP = f"http://10.0.2.2:{HTTP_PORT}"
NET = tool("nettool-linux-amd64")
NET_G = tool("nettool-linux-arm64")

def rec(name, ok, detail=""):
    RES.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

def b64hex(s):
    return base64.b64decode(s).hex()

def uapi_get(sock_path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(sock_path)
    s.sendall(b"get=1\n\n")
    data = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
        if b"\n\n" in data:
            break
    s.close()
    return data.decode(errors="ignore")

def main():
    work = os.path.join(str(WORK_ROOT), "wgtest")
    ensure_dirs()
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    pkg = f"meow-full_{PKG_VERSION}-1_aarch64_generic.ipk"
    kmods = "kmods-24.10.5-armsr-armv8.tar.gz"
    kmods_dir = Path(os.environ.get("MEOW_KMODS_DIR", str(PKG_DIR))).expanduser()
    SHARE_DIR.mkdir(parents=True, exist_ok=True)
    missing = list(validate_prerequisites("aarch64", "24.10.5"))
    for name, src, need_exec in (
        ("wireguard-go", Path(WG), True),
        ("nettool", Path(NET), True),
        ("nettool-guest", Path(NET_G), False),
        ("package", PKG_DIR / pkg, False),
        ("kmods", kmods_dir / kmods, False),
    ):
        if not src.is_file() or (need_exec and not os.access(src, os.X_OK)):
            missing.append(f"{name}: {src}")
            continue
        if src.name in (pkg, kmods) or name == "nettool-guest":
            publish_share(src)
    if missing:
        write_results_report(cli_report_path("openwrt-wg"), "openwrt-wg",
                             [{"name": "prerequisite: binaries/packages", "status": BLOCKED, "detail": "; ".join(missing)}],
                             target="armsr-armv8", profile="full")
        print("BLOCKED", missing, flush=True)
        sys.exit(2)
    # start HTTP server on the shared directory for guest downloads
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=SHARE)
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    # start wireguard-go server
    env = dict(os.environ)
    env["WG_PROCESS_FOREGROUND"] = "1"
    env["LOG_LEVEL"] = "verbose"
    wg_log = open(f"{work}/wireguard-go.log", "w")
    wgp = subprocess.Popen([WG, "wg0"], stdout=wg_log, stderr=subprocess.STDOUT, env=env)
    sock_path = "/run/wireguard/wg0.sock"
    for _ in range(50):
        if os.path.exists(sock_path):
            break
        time.sleep(0.1)
    rec("wireguard_go_socket", os.path.exists(sock_path), sock_path)
    if not os.path.exists(sock_path):
        try:
            print(open(f"{work}/wireguard-go.log").read()[-1000:])
        except OSError:
            pass
        for p in (wgp,):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill(); p.wait()
        wg_log.close()
        httpd.shutdown()
        httpd.server_close()
        cleanup_ok = wgp.poll() is not None
        rec("cleanup_processes", cleanup_ok, f"live={0 if cleanup_ok else 1}")
        write_results_report(cli_report_path("openwrt-wg"), "openwrt-wg", RES,
                             target="armsr-armv8", profile="full",
                             metadata={"version": VERSION, "package": pkg})
        sys.exit(1)
    server_priv = "CD/ldcCRQNt6GU7VWBLmb8V6KDaEFdwK0bnEf74miVA="
    client_pub = "RbRDuz1NsTwpUhkV65XUZ00VfLr/9o3pVdCkRWSX7yA="
    cfg = (f"set=1\nprivate_key={b64hex(server_priv)}\nlisten_port=25180\n"
           f"public_key={b64hex(client_pub)}\nallowed_ip=10.66.66.2/32\n\n")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5); s.connect(sock_path); s.sendall(cfg.encode())
    resp = s.recv(100).decode(errors="ignore"); s.close()
    rec("uapi_set", "errno=0" in resp, resp.strip())
    subprocess.run(["ip", "addr", "add", "10.66.66.1/24", "dev", "wg0"], check=False)
    subprocess.run(["ip", "link", "set", "wg0", "up"], check=False, capture_output=True)
    # target servers inside tunnel address
    t1 = subprocess.Popen([NET, "tcp-echo", "--listen", "10.66.66.1:19091", "--half-close"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t2 = subprocess.Popen([NET, "udp-echo", "--listen", "10.66.66.1:19092"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    try:
        with VM("aarch64", "24.10.5", mem=384, smp=2, name="wg-24") as vm:
            vm.wait_net(timeout=150)
            def run(cmd, timeout=90):
                return vm.run(cmd, timeout=timeout)
            rc, out = run(f"wget -qO /tmp/kmods.tar.gz {GUEST_HTTP}/{kmods} && echo DL_OK", timeout=90)
            rec("download_kmods", "DL_OK" in out, out[-150:])
            rc, out = run(f"mkdir -p /tmp/kmods && tar -xzf /tmp/kmods.tar.gz -C /tmp/kmods && wget -qO /tmp/meow.ipk {GUEST_HTTP}/{pkg} && echo DL2_OK", timeout=90)
            rec("download_meow", "DL2_OK" in out, out[-150:])
            rc, out = run("opkg install /tmp/kmods/*.ipk >/tmp/kmod.log 2>&1; r1=$?; opkg install /tmp/meow.ipk >/tmp/meow-inst.log 2>&1; r2=$?; echo R1=$r1 R2=$r2", timeout=180)
            rec("install_pkgs", "R1=0" in out and "R2=0" in out, out[-200:])
            rc, out = run("modprobe wireguard; ls /sys/module/wireguard >/dev/null && echo WG_MOD_OK; /usr/bin/meow -v", timeout=60)
            rec("kmod_wireguard", "WG_MOD_OK" in out and "Meow Meta" in out, out[-200:])
            rc, out = run(f"wget -qO /tmp/nettool {GUEST_HTTP}/{Path(NET_G).name} && chmod +x /tmp/nettool && echo NET_OK", timeout=90)
            cfgtext = """mixed-port: 17890
mode: rule
log-level: info
ipv6: false
allow-lan: false
external-controller: 127.0.0.1:19090
proxies:
  - name: wg
    type: wireguard
    server: 10.0.2.2
    port: 25180
    ip: 10.66.66.2
    private-key: CLVVf2Sn2oLcqBxqi+uGxunKddPgRu36zjg6aOkAcGc=
    public-key: /lJJv3aWkBDhpUf31zkK4nUjY0SfvVrEeMogpduRYws=
    allowed-ips:
      - 0.0.0.0/0
    udp: true
    remote-dns-resolve: false
rules:
  - MATCH,wg
"""
            with open(f"{work}/wg.yaml", "w") as f:
                f.write(cfgtext)
            # serve config from work dir? already HTTP server root SHARE; put file there
            with open(f"{SHARE}/wg-test.yaml", "w") as f:
                f.write(cfgtext)
            rc, out = run(f"wget -qO /tmp/wg.yaml {GUEST_HTTP}/wg-test.yaml && /usr/bin/meow -d /tmp/mhome -f /tmp/wg.yaml -t 2>&1 | tail -3", timeout=60)
            rec("meow_wg_config_validation", "passed" in out.lower() or "Configuration test" in out, out[-250:])
            rc, out = run("/usr/bin/meow -d /tmp/mhome -f /tmp/wg.yaml >/tmp/meow.log 2>&1 & echo $! >/tmp/meow.pid; sleep 3; echo STARTED", timeout=60)
            ok = False; last = ""
            for attempt in range(3):
                rc, out = run("/tmp/nettool tcp-test --proxy socks5://127.0.0.1:17890 --target 10.66.66.1:19091 --send-size 65536 --seed 42 --bidir --timeout 30s", timeout=60)
                last = out[-400:]
                if rc == 0 and "PASS" in out:
                    ok = True; break
                time.sleep(2)
            rec("kernel_wg_tcp", ok, last)
            rc, out = run("/tmp/nettool udp-test --proxy socks5://127.0.0.1:17890 --target 10.66.66.1:19092 --count 10 --sizes 64,512 --seed 42 --require-all --timeout 8s", timeout=40)
            rec("kernel_wg_udp", rc == 0 and "PASS" in out, out[-300:])
            rc, out = run("echo NETBEGIN; ls /sys/class/net | tr '\\n' ' '; echo; echo NETEND; grep -i -E 'mwg|wireguard' /tmp/meow.log | tail -10", timeout=30)
            net_part = out[:out.rfind("NETEND")] if "NETEND" in out else out
            net_part = net_part.rsplit("NETBEGIN", 1)[-1]
            rec("kernel_wg_link_present",
                any(name.startswith("mwg") for name in net_part.split()), out[-300:])
            # UAPI stats
            state = uapi_get(sock_path)
            sec = 0; tx = 0; rx = 0; ep = None
            for l in state.splitlines():
                if l.startswith("last_handshake_time_sec="): sec = int(l.split("=")[1])
                if l.startswith("tx_bytes="): tx = int(l.split("=")[1])
                if l.startswith("rx_bytes="): rx = int(l.split("=")[1])
                if l.startswith("endpoint="): ep = l.split("=",1)[1]
            rec("server_handshake_and_bytes", sec > 0 and tx > 0 and rx > 0, f"sec={sec} tx={tx} rx={rx} endpoint={ep}")
            # stop meow and check link cleanup
            rc, out = run("kill -TERM $(cat /tmp/meow.pid); i=0; while kill -0 $(cat /tmp/meow.pid) 2>/dev/null && [ $i -lt 20 ]; do sleep 1; i=$((i+1)); done; echo NETBEGIN; ls /sys/class/net; echo NETEND", timeout=60)
            pre = out[:out.rfind("NETEND")]
            net_part = pre.rsplit("NETBEGIN", 1)[-1]
            rec("kernel_wg_cleanup_on_stop", "mwg" not in net_part and "lo" in net_part and "eth0" in net_part, net_part[-300:])
    finally:
        for p in [t1, t2, wgp]:
            if p.poll() is None:
                p.terminate()
                try: p.wait(timeout=3)
                except Exception:
                    p.kill()
                    try: p.wait(timeout=3)
                    except Exception: pass
        httpd.shutdown()
        httpd.server_close()
        try:
            wg_log.close()
        except Exception:
            pass
    cleanup_ok = all(p.poll() is not None for p in [t1, t2, wgp])
    rec("cleanup_processes", cleanup_ok, f"live={sum(1 for p in [t1, t2, wgp] if p.poll() is None)}")
    with open(f"{work}/result.json", "w") as f:
        json.dump(RES, f, indent=2)
    fails = [r for r in RES if not r[1]]
    print(f"SUMMARY PASS={len(RES)-len(fails)} FAIL={len(fails)}")
    write_results_report(cli_report_path("openwrt-wg"), "openwrt-wg", RES,
                         target="armsr-armv8", profile="full",
                         metadata={"version": VERSION, "package": pkg})
    if fails:
        for r in fails: print("FAILED", r)
        sys.exit(1)

if __name__ == "__main__":
    main()
