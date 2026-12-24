#!/usr/bin/env python3
import os, sys, time, json
from pathlib import Path
from validation_common import (
    WORK_ROOT, SHARE_DIR, RELEASE_DIST, HTTP_PORT, VERSION, PASS, FAIL, BLOCKED,
    tool, write_results_report, cli_report_path, ensure_dirs, publish_share,
    ensure_share_server,
)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qvm import VM, PrerequisiteError, validate_prerequisites

ARCH = sys.argv[1]
REL = sys.argv[2] if len(sys.argv) > 2 else "24.10.5"
if ARCH == "mipsel":
    OARCH, NET, MODE = "mipsel_24kc", "nettool-linux-mipsle", "mipsel"
elif ARCH == "mips":
    OARCH, NET, MODE = "mips_24kc", "nettool-linux-mips", "mips"
elif ARCH == "armv7":
    OARCH, NET, MODE = "arm_cortex-a15_neon-vfpv4", "nettool-linux-armv7", "armv7"
elif ARCH == "aarch64":
    OARCH, NET, MODE = "aarch64_generic", "nettool-linux-arm64", "aarch64"
else:
    raise SystemExit("arch?")
NET_NAME = NET
NET = tool(NET_NAME)
PKG_DIR = Path(os.environ.get("MEOW_PKG_DIR", str(RELEASE_DIST))).expanduser()
PKG_VERSION = os.environ.get("MEOW_PKG_VERSION", VERSION)
GUEST_HTTP = f"http://10.0.2.2:{HTTP_PORT}"

RES = []
def rec(name, ok, detail=""):
    RES.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

def main():
    tag = f"{ARCH}-{REL}"
    if not REL.startswith("25."):
        pkgs = {
            "tiny": f"meow-tiny_{PKG_VERSION}-1_{OARCH}.ipk",
            "full": f"meow-full_{PKG_VERSION}-1_{OARCH}.ipk",
            "upx": f"meow-tiny-upx_{PKG_VERSION}-1_{OARCH}.ipk",
        }
        pkgcmd = "opkg"
    else:
        pkgs = {
            "tiny": f"meow-tiny-{PKG_VERSION}-r1_{OARCH}.apk",
            "full": f"meow-full-{PKG_VERSION}-r1_{OARCH}.apk",
            "upx": f"meow-tiny-upx-{PKG_VERSION}-r1_{OARCH}.apk",
        }
        pkgcmd = "apk"
    ensure_dirs()
    ensure_share_server()
    missing = []
    if not (os.path.isfile(NET) and os.access(NET, os.X_OK)):
        missing.append(("prerequisite: nettool", BLOCKED, f"not executable: {NET}"))
    for fn in pkgs.values():
        if not (PKG_DIR / fn).is_file():
            missing.append((f"prerequisite: package {fn}", BLOCKED, f"missing: {PKG_DIR / fn}"))
    for miss in validate_prerequisites(ARCH, REL):
        missing.append(("prerequisite: qemu/image", BLOCKED, miss))
    if missing:
        write_results_report(cli_report_path(f"smoke-{tag}"), "openwrt-arch-smoke",
                             [{"name": n, "status": s, "detail": d} for n, s, d in missing],
                             target=ARCH, profile="tiny/full/upx", metadata={"release": REL})
        print("BLOCKED", missing, flush=True)
        sys.exit(2)
    SHARE_DIR.mkdir(parents=True, exist_ok=True)
    # publish nettool + packages into the shared HTTP directory
    for src in [Path(NET)] + [PKG_DIR / fn for fn in pkgs.values()]:
        publish_share(src)
    # publish simple config
    cfg = "mixed-port: 17890\nmode: rule\nlog-level: info\nipv6: false\nallow-lan: false\nrules:\n  - MATCH,DIRECT\n"
    with open(f"{SHARE_DIR}/smoke-{tag}.yaml", "w") as f:
        f.write(cfg)
    with VM(ARCH, REL, mem=384, smp=1, name=f"smoke-{tag}", prompt_timeout=300) as vm:
        vm.wait_net(timeout=240)
        def run(cmd, timeout=180):
            return vm.run(cmd, timeout=timeout)
        rc, out = run("cat /etc/openwrt_release | awk -F= '/DISTRIB_ARCH|DISTRIB_RELEASE/{print}'", timeout=30)
        rec("os_release", ("arm_cortex-a15" in out) or (ARCH in out) or ("mips" in out) or ("aarch64" in out), out[-200:])
        # upload nettool
        rc, out = run(f"wget -qO /tmp/nettool {GUEST_HTTP}/{NET_NAME} && chmod +x /tmp/nettool && /tmp/nettool --help >/dev/null && echo NET_OK", timeout=120)
        rec("upload_nettool", rc == 0 and "NET_OK" in out, out[-200:])
        rc, out = run(f"wget -qO /tmp/smoke.yaml {GUEST_HTTP}/smoke-{tag}.yaml && echo CFG_OK", timeout=60)
        rec("upload_cfg", rc == 0 and "CFG_OK" in out, out[-100:])
        labels = []
        for k, fn in pkgs.items():
            rc, out = run(f"wget -qO /tmp/{fn} {GUEST_HTTP}/{fn} && echo DL_{k}_OK", timeout=120)
            rec(f"download_{k}", rc == 0 and f"DL_{k}_OK" in out, out[-150:])
        def install(k):
            fn = pkgs[k]
            if pkgcmd == "opkg":
                return run(f"opkg install /tmp/{fn} >/tmp/pi.log 2>&1; rc=$?; tail -3 /tmp/pi.log; echo RC=$rc", timeout=180)
            else:
                return run(f"apk add --allow-untrusted /tmp/{fn} >/tmp/pi.log 2>&1; rc=$?; tail -3 /tmp/pi.log; echo RC=$rc", timeout=180)
        def remove_all():
            if pkgcmd == "opkg":
                return run("for p in meow-tiny meow meow-full meow-tiny-upx; do opkg remove \"$p\" >/dev/null 2>&1 || true; done; echo REMOVED", timeout=120)
            else:
                return run("for p in meow-tiny meow meow-full meow-tiny-upx; do apk del \"$p\" >/dev/null 2>&1 || true; done; echo REMOVED", timeout=120)
        def proxy_roundtrip(tag2):
            rc0, out0 = run("/tmp/nettool tcp-echo --listen 127.0.0.1:19181 --half-close >/tmp/echo.log 2>&1 & echo $! >/tmp/echo.pid; /usr/bin/meow -d /tmp/mhome -f /tmp/smoke.yaml >/tmp/meow.log 2>&1 & echo $! >/tmp/meow.pid; sleep 3; echo STARTED", timeout=120)
            ok = False; last = ""
            for attempt in range(6):
                rc, out = run("/tmp/nettool tcp-test --proxy socks5://127.0.0.1:17890 --target 127.0.0.1:19181 --send-size 32768 --seed 42 --bidir --timeout 60s", timeout=90)
                last = out[-250:]
                if rc == 0 and "PASS" in out:
                    ok = True; break
                time.sleep(2)
            rec(f"{tag2}_proxy_roundtrip", ok, last)
            run("for f in /tmp/meow.pid /tmp/echo.pid; do [ -f $f ] && kill $(cat $f) 2>/dev/null || true; done; sleep 2; echo STOP", timeout=60)
            rc, out = run("tail -5 /tmp/meow.log 2>/dev/null; echo ---; tail -3 /tmp/echo.log 2>/dev/null", timeout=30)
            print(out[-300:], flush=True)
        rc, out = install("tiny")
        rec("install_tiny", "RC=0" in out, out[-250:])
        rc, out = run("/usr/bin/meow -v", timeout=60)
        rec("tiny_version", f"Meow Meta {VERSION}" in out, out[-100:])
        proxy_roundtrip("tiny")
        rc, out = remove_all()
        rc, out = install("full")
        rec("install_full", "RC=0" in out, out[-250:])
        rc, out = run("/usr/bin/meow -v", timeout=60)
        rec("full_version", f"Meow Meta {VERSION}" in out, out[-100:])
        proxy_roundtrip("full")
        rc, out = remove_all()
        rc, out = install("upx")
        rec("install_upx", "RC=0" in out, out[-250:])
        rc, out = run("/usr/bin/meow -v", timeout=60)
        rec("upx_version", f"Meow Meta {VERSION}" in out, out[-100:])
        rc, out = run("wc -c < /usr/bin/meow", timeout=60)
        try:
            import re
            m = re.findall(r"\b(\d{6,9})\b", out)
            sz = int(m[-1]) if m else -1
        except Exception:
            sz = -1
        rec("upx_size", 2000000 < sz < 5000000, f"size={sz}")
    fails = [r for r in RES if not r[1]]
    print(f"SUMMARY {tag}: PASS={len(RES)-len(fails)} FAIL={len(fails)}")
    out_path = os.environ.get("MEOW_REPORT", cli_report_path(f"smoke-{tag}"))
    write_results_report(out_path, "openwrt-arch-smoke", RES, target=ARCH, profile="tiny/full/upx",
                         metadata={"release": REL, "version": VERSION, "package_version": PKG_VERSION})
    if fails:
        for r in fails: print("FAILED", r)
        sys.exit(1)

if __name__ == "__main__":
    main()
