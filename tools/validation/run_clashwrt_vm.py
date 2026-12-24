#!/usr/bin/env python3
"""Run the ClashWrt + meow-openwrt guest suite inside a throwaway OpenWrt VM.

The large third-party ClashWrt guest bundle is not stored in the repository.
Point MEOW_CLASHWRT_BUNDLE at the bundle tarball (and optionally
MEOW_CLASHWRT_BUNDLE_SHA256 for a SHA-256 pin).  The harness serves it from
the host over QEMU slirp, extracts it in the guest, and patches the guest
`apictl delay` check to pass the controlled local /generate_204 URL instead
of falling back to an external Google endpoint.
"""
from __future__ import annotations

import functools
import http.server
import os
import shutil
import threading
import time
from pathlib import Path

from validation_common import (
    WORK_ROOT, PASS, FAIL, BLOCKED, VERSION, sha256_file, write_results_report,
    cli_report_path, ensure_dirs,
)
from qvm import PrerequisiteError, validate_prerequisites

BUNDLE = Path(os.environ.get(
    "MEOW_CLASHWRT_BUNDLE",
    WORK_ROOT / "clashwrt" / "clashwrt-guest-bundle.tar.gz",
)).expanduser()
BUNDLE_SHA256 = os.environ.get("MEOW_CLASHWRT_BUNDLE_SHA256")
HTTP_PORT = int(os.environ.get("MEOW_CLASHWRT_HTTP_PORT", "18081"))
ARCH = os.environ.get("MEOW_CLASHWRT_ARCH", "aarch64")
RELEASE = os.environ.get("MEOW_CLASHWRT_RELEASE", "24.10.5")
LOG_DIR = Path(os.environ.get("MEOW_CLASHWRT_DIR", WORK_ROOT / "clashwrt")).expanduser()
REPORT_PATH = Path(os.environ.get("MEOW_REPORT", cli_report_path("clashwrt"))).expanduser()
RESULTS: list[dict] = []


def record(name: str, status: str, detail: str = "") -> None:
    RESULTS.append({"name": name, "status": status, "detail": detail[:1800]})
    print(f"[{status}] {name}: {detail[-300:]}", flush=True)


class _Handler(http.server.BaseHTTPRequestHandler):
    """Serve exactly the bundle file and /generate_204; no directory listing."""

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/generate_204":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path != f"/{BUNDLE.name}":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            size = BUNDLE.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with BUNDLE.open("rb") as f:
                shutil.copyfileobj(f, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main() -> int:
    ensure_dirs()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not BUNDLE.is_file():
        record("prerequisite: clashwrt bundle", BLOCKED, f"missing: {BUNDLE}")
        write_results_report(REPORT_PATH, "clashwrt", RESULTS,
                             metadata={"bundle": str(BUNDLE)})
        return 2
    actual = sha256_file(BUNDLE)
    if BUNDLE_SHA256 and actual.lower() != BUNDLE_SHA256.lower():
        record("prerequisite: clashwrt bundle SHA-256", BLOCKED,
               f"actual={actual} expected={BUNDLE_SHA256}")
        write_results_report(REPORT_PATH, "clashwrt", RESULTS,
                             metadata={"bundle": str(BUNDLE), "bundle_sha256": actual})
        return 2
    missing = validate_prerequisites(ARCH, RELEASE)
    if missing:
        record("prerequisite: qemu/image", BLOCKED, "; ".join(missing))
        write_results_report(REPORT_PATH, "clashwrt", RESULTS,
                             metadata={"bundle": str(BUNDLE), "bundle_sha256": actual})
        return 2
    record("prerequisite: clashwrt bundle", PASS, f"{BUNDLE} sha256={actual}")

    handler = functools.partial(_Handler)
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    serve_url = f"http://10.0.2.2:{HTTP_PORT}/{BUNDLE.name}"

    vm = None
    try:
        from qvm import VM
        vm = VM(ARCH, RELEASE, mem=512, name="clashwrt-vm")
        vm.start()
        vm.wait_net(timeout=150)
        steps = [
            ("download", f"wget -qO /tmp/cw.tar.gz {serve_url} && ls -l /tmp/cw.tar.gz", 120),
            ("extract", "rm -rf /tmp/clashwrt-harness && tar -xzf /tmp/cw.tar.gz -C /tmp && ls /tmp/clashwrt-harness | head", 60),
            ("install", "sh /tmp/clashwrt-harness/install-offline.sh", 240),
            # The upstream guest test passes no URL to `apictl delay`, which
            # defaults to www.google.com.  Point it at the controlled local
            # endpoint already served by the guest test harness (no internet).
            ("local_delay_patch",
             "f=/tmp/clashwrt-harness/guest/test-api.sh; "
             "if ! grep -q 'delay Auto \"\\$PROBE_URL\"' \"$f\"; then "
             "sed -i 's|delay Auto 2>&1|delay Auto \"$PROBE_URL\" 2>\\&1|' \"$f\" || exit 1; "
             "fi; "
             "if grep -q 'apictl.sh\" delay Auto \"\\$PROBE_URL\"' \"$f\"; then "
             "echo LOCAL_OK; else echo LOCAL_MISSING; exit 1; fi", 30),
            ("run-all", "sh /tmp/clashwrt-harness/guest/run-all.sh", 360),
        ]
        for name, command, timeout in steps:
            try:
                rc, out = vm.run(command, timeout=timeout)
            except Exception as exc:
                record(name, FAIL, f"exception: {exc!r}")
                break
            (LOG_DIR / f"vm-{name}.log").write_text(out)
            print(f"=== {name} rc={rc} ===\n{out[-6000:]}", flush=True)
            lines = [line.strip() for line in out.replace("\r", "").splitlines()]
            if name == "local_delay_patch":
                ok = (rc == 0 and "LOCAL_OK" in lines
                      and "LOCAL_MISSING" not in lines)
                record(name, PASS if ok else FAIL, out[-500:])
            elif name == "run-all":
                ok = rc == 0 and "ALL HARNESS CHECKS PASSED" in lines and "FAIL:" not in out
                record(name, PASS if ok else FAIL, out[-2000:])
            elif name == "install":
                ok = rc == 0 and "/usr/bin/meow" in out
                record(name, PASS if ok else FAIL, out[-800:])
            else:
                record(name, PASS if rc == 0 else FAIL, out[-500:])
            if rc != 0 and name in ("download", "extract", "install", "local_delay_patch"):
                break
        # Verify the guest suite saw no external-network dependency by checking
        # the local patch actually remained in the executed test file.
        if vm is not None and not any(r["status"] == FAIL for r in RESULTS):
            rc, out = vm.run(
                "grep -q 'delay Auto \"\\$PROBE_URL\"' /tmp/clashwrt-harness/guest/test-api.sh && echo LOCAL_PRESENT",
                timeout=20,
            )
            present = [line.strip() for line in out.replace("\r", "").splitlines()]
            record("local_delay_endpoint_verified",
                   PASS if rc == 0 and "LOCAL_PRESENT" in present else FAIL, out[-200:])
    except Exception as exc:
        blocked = isinstance(exc, PrerequisiteError) or any(
            token in str(exc) for token in ("missing OpenWrt image", "missing OpenWrt kernel", "not found")
        )
        record("vm-execution", BLOCKED if blocked else FAIL, repr(exc))
    finally:
        if vm is not None:
            try:
                vm.stop()
            except Exception as exc:
                record("cleanup-vm", FAIL, repr(exc))
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        record("cleanup-host-http", PASS if not thread.is_alive() else FAIL,
               "local HTTP server stopped")
    write_results_report(REPORT_PATH, "clashwrt", RESULTS,
                         metadata={"bundle": str(BUNDLE), "bundle_sha256": actual,
                                   "arch": ARCH, "release": RELEASE, "version": VERSION})
    if any(r["status"] == FAIL for r in RESULTS):
        return 1
    if any(r["status"] == BLOCKED for r in RESULTS):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
