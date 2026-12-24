#!/usr/bin/env python3
"""OpenWrt package lifecycle tests in QEMU system-mode (armsr aarch64)."""
import os, sys, time, json
from pathlib import Path
from validation_common import (
    WORK_ROOT, SHARE_DIR, RELEASE_DIST, HTTP_PORT, VERSION, PASS, FAIL, BLOCKED,
    write_results_report, cli_report_path, ensure_dirs, publish_share,
    ensure_share_server,
)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qvm import VM, PrerequisiteError, validate_prerequisites

PKG_DIR = Path(os.environ.get("MEOW_PKG_DIR", str(RELEASE_DIST))).expanduser()
PKG_VERSION = os.environ.get("MEOW_PKG_VERSION", VERSION)
GUEST_HTTP = f"http://10.0.2.2:{HTTP_PORT}"
RESULTS = []
def record(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

def run(vm, cmd, timeout=45):
    rc, out = vm.run(cmd, timeout=timeout)
    return rc, out

def expect(vm, name, cmd, needle=None, timeout=45, rc_zero=True):
    rc, out = run(vm, cmd, timeout)
    ok = (rc == 0 if rc_zero else rc != 0)
    if needle is not None:
        ok = ok and needle in out
    record(name, ok, f"rc={rc} out={out[-260:].replace(chr(10),' | ')}")
    return rc, out

def main():
    release = sys.argv[1] if len(sys.argv) > 1 else "24.10.5"
    use_apk = release.startswith("25.")
    tag = f"aarch64-{release}"
    if not use_apk:
        files = {
            "tiny": f"meow-tiny_{PKG_VERSION}-1_aarch64_generic.ipk",
            "light": f"meow_{PKG_VERSION}-1_aarch64_generic.ipk",
            "full": f"meow-full_{PKG_VERSION}-1_aarch64_generic.ipk",
            "upx": f"meow-tiny-upx_{PKG_VERSION}-1_aarch64_generic.ipk",
            "tiny2": f"meow-tiny_{PKG_VERSION}-2_aarch64_generic.ipk",
        }
    else:
        files = {
            "tiny": f"meow-tiny-{PKG_VERSION}-r1_aarch64_generic.apk",
            "light": f"meow-{PKG_VERSION}-r1_aarch64_generic.apk",
            "full": f"meow-full-{PKG_VERSION}-r1_aarch64_generic.apk",
            "upx": f"meow-tiny-upx-{PKG_VERSION}-r1_aarch64_generic.apk",
            "tiny2": f"meow-tiny-{PKG_VERSION}-r2_aarch64_generic.apk",
        }
    ensure_dirs()
    ensure_share_server()
    missing = validate_prerequisites("aarch64", release)
    for fn in files.values():
        src = PKG_DIR / fn
        if not src.is_file():
            missing.append(str(src))
        else:
            publish_share(src)
    if missing:
        write_results_report(cli_report_path(f"pkg-{tag}"), "pkg-lifecycle",
                             [{"name": "prerequisite: packages", "status": BLOCKED, "detail": "; ".join(missing)}],
                             target="armsr-armv8", profile="tiny/lightweight/full/upx")
        print("BLOCKED", missing, flush=True)
        sys.exit(2)
    with VM("aarch64", release, mem=384, name=f"pkg-{tag}") as vm:
        vm.wait_net(timeout=150)
        rc, out = run(vm, "cat /etc/openwrt_release")
        record("os_release", "OpenWrt" in out and release in out, out.replace("\n", " | ")[-200:])
        for key, fn in files.items():
            expect(vm, f"download_{key}", f"wget -qO /tmp/{fn} {GUEST_HTTP}/{fn}; ls -l /tmp/{fn}", fn, timeout=60)
        # install tiny
        if not use_apk:
            inst = lambda fn: f"sh -c 'opkg install /tmp/{fn} >/tmp/pkg.out 2>&1; rc=$?; tail -8 /tmp/pkg.out; exit $rc'"
            rem = ("for p in meow-tiny meow meow-full meow-tiny-upx; do "
                   "opkg remove \"$p\" >/dev/null 2>&1 || true; done")
            listcmd = "opkg list-installed | awk '/^meow/{print}'"
        else:
            inst = lambda fn: f"sh -c 'apk add --allow-untrusted /tmp/{fn} >/tmp/pkg.out 2>&1; rc=$?; tail -8 /tmp/pkg.out; exit $rc'"
            rem = ("for p in meow-tiny meow meow-full meow-tiny-upx; do "
                   "apk del \"$p\" >/dev/null 2>&1 || true; done")
            listcmd = "apk list --installed | awk '/meow/{print}'"
        expect(vm, "install_tiny", inst(files["tiny"]), timeout=90)
        expect(vm, "tiny_version", "/usr/bin/meow -v", f"Meow Meta {VERSION}")
        expect(vm, "tiny_listed", listcmd, "meow-tiny" if not use_apk else "meow-tiny")
        # conflict lightweight while tiny installed
        rc, out = run(vm, inst(files["light"]), timeout=90)
        record("conflict_tiny_blocks_light", rc != 0 and ("conflict" in out.lower() or "breaks" in out.lower() or "unable to select" in out.lower()),
               f"rc={rc} out={out[-300:].replace(chr(10),' | ')}")
        # ensure tiny still installed
        expect(vm, "tiny_still_present_after_conflict", "/usr/bin/meow -v", f"Meow Meta {VERSION}")
        # upgrade tiny 1 -> 2
        expect(vm, "upgrade_tiny_to_v2", inst(files["tiny2"]), "meow-tiny", timeout=90)
        if not use_apk:
            expect(vm, "tiny_version_after_upgrade", "opkg list-installed meow-tiny | awk '{print $3}'", f"{PKG_VERSION}-2")
        else:
            expect(vm, "tiny_version_after_upgrade", "apk list --installed meow-tiny | awk '{print $1}'", f"meow-tiny-{PKG_VERSION}-r2")
        # config persisted outside package ownership
        expect(vm, "write_user_config", "mkdir -p /etc/meow && echo 'mixed-port: 17890' > /etc/meow/config.yaml && sha256sum /etc/meow/config.yaml > /tmp/cfg.sha && cat /tmp/cfg.sha", "config.yaml")
        # remove all, install light
        expect(vm, "remove_all_before_switch", rem + "; " + listcmd, timeout=60)
        rc_chk, out_chk = run(vm, listcmd)
        # qvm.run echoes the command line (which contains the awk pattern
        # `/meow/`), so a substring test is always positive; inspect only
        # package-list result lines that start with a meow package name.
        leaked = [l for l in out_chk.replace("\r", "").splitlines()
                  if l.strip().startswith("meow")]
        record("no_meow_after_remove", not leaked, (out_chk[-200:] if not leaked else " | ".join(leaked[:3])))
        expect(vm, "install_light", inst(files["light"]), timeout=90)
        expect(vm, "light_version", "/usr/bin/meow -v", f"Meow Meta {VERSION}")
        expect(vm, "config_survives_switch", "sha256sum -c /tmp/cfg.sha", "OK")
        # conflict tiny while light installed
        rc, out = run(vm, inst(files["tiny"]), timeout=90)
        record("conflict_light_blocks_tiny", rc != 0 and ("conflict" in out.lower() or "breaks" in out.lower() or "unable to select" in out.lower()),
               f"rc={rc} out={out[-300:].replace(chr(10),' | ')}")
        expect(vm, "remove_light_install_full", rem + "; " + inst(files["full"]), timeout=120)
        expect(vm, "full_listed", listcmd, "meow-full")
        expect(vm, "full_version", "/usr/bin/meow -v", f"Meow Meta {VERSION}")
        expect(vm, "config_survives_full", "sha256sum -c /tmp/cfg.sha", "OK")
        expect(vm, "remove_full_install_upx", rem + "; " + inst(files["upx"]), timeout=120)
        expect(vm, "upx_listed", listcmd, "meow-tiny-upx")
        expect(vm, "upx_version", "/usr/bin/meow -v", f"Meow Meta {VERSION}")
        rc, out = run(vm, "wc -c < /usr/bin/meow")
        try:
            sz = int(out.strip().splitlines()[-1].strip())
        except Exception:
            sz = -1
        record("upx_binary_size", 1000000 < sz < 4000000, f"size={sz}")
        # cleanup
        expect(vm, "remove_final", rem + "; " + listcmd, timeout=60)
        # package manager metadata presence
        if not use_apk:
            expect(vm, "opkg_metadata_arch", f"tar -xzOf /tmp/{files['tiny']} ./control.tar.gz | tar -xzOf - ./control | head -20", "Architecture: aarch64_generic")
        else:
            expect(vm, "apk_metadata",
                   f"apk info --allow-untrusted -a /tmp/{files['tiny']} 2>&1 | head -20",
                   "meow-tiny", timeout=30)
    fails = [r for r in RESULTS if not r[1]]
    print(f"\nSUMMARY {tag}: PASS={len(RESULTS)-len(fails)} FAIL={len(fails)}")
    write_results_report(os.environ.get("MEOW_REPORT", cli_report_path(f"pkg-{tag}")),
                         "pkg-lifecycle", RESULTS, target="armsr-armv8", profile="tiny/lightweight/full/upx",
                         metadata={"release": release, "version": PKG_VERSION})
    if fails:
        for r in fails:
            print("FAILED", r)
        sys.exit(1)

if __name__ == "__main__":
    main()
