#!/usr/bin/env python3
"""Shared plumbing for the meow-openwrt validation harnesses.

Everything is parameterised through environment variables so the same scripts
run on a workstation, a router-lab CI runner, or a throwaway QEMU host without
hard-coded user paths.  Results are emitted as JSON with
explicit PASS / FAIL / BLOCKED / SKIP / NOT APPLICABLE statuses and metadata
binding the run to the checkout, binary SHA-256, target and profile.

This module has no third-party dependencies.  A harness may be run directly
from the checkout; build artefacts, QEMU images and third-party reference
servers live outside the repository under `MEOW_VALIDATION_ROOT` (default
`~/.cache/meow-validation`).
"""
from __future__ import annotations

import atexit
import dataclasses
import errno
import functools
import hashlib
import http.server
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable


PASS = "PASS"
FAIL = "FAIL"
BLOCKED = "BLOCKED"
SKIP = "SKIP"
NOT_APPLICABLE = "NOT APPLICABLE"
STATUSES = (PASS, FAIL, BLOCKED, SKIP, NOT_APPLICABLE)


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


REPO_ROOT = Path(__file__).resolve().parents[2]
VALIDATION_ROOT = _env_path("MEOW_VALIDATION_ROOT", Path.home() / ".cache" / "meow-validation")
WORK_ROOT = _env_path("MEOW_WORK_ROOT", VALIDATION_ROOT / "work")
SHARE_DIR = _env_path("MEOW_SHARE_DIR", VALIDATION_ROOT / "share")
VM_ROOT = _env_path("MEOW_VM_ROOT", VALIDATION_ROOT / "vm")
IMAGES_DIR = _env_path("MEOW_OPENWRT_IMAGES", VALIDATION_ROOT / "images")
SERVERS_DIR = _env_path("MEOW_HARNESS_SERVERS", VALIDATION_ROOT / "servers")
TOOLS_DIR = _env_path("MEOW_TOOLS_DIR", VALIDATION_ROOT / "tools")
RELEASE_DIST = _env_path("MEOW_RELEASE_DIST", REPO_ROOT / "dist")
QEMU_DIR = _env_path("MEOW_QEMU_DIR", Path(shutil.which("qemu-system-aarch64") or "qemu-system-aarch64").parent)
HTTP_PORT = int(os.environ.get("MEOW_HTTP_PORT", "18080"))


def meow_version() -> str:
    explicit = os.environ.get("MEOW_VERSION")
    if explicit:
        return explicit
    try:
        for line in (REPO_ROOT / "Cargo.toml").read_text().splitlines():
            if line.startswith("version") and "=" in line:
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "0.0.0"


VERSION = meow_version()


def tool(name: str) -> str:
    """Resolve a third-party test tool (nettool, xray, ss, hysteria, ...)."""
    env_key = "MEOW_" + name.upper().replace("-", "_").replace(".", "_")
    if os.environ.get(env_key):
        return str(Path(os.environ[env_key]).expanduser())
    for candidate in (TOOLS_DIR / name, TOOLS_DIR / "bin" / name):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which(name)
    return found or name


def host_http_guest_url(path: str) -> str:
    return f"http://10.0.2.2:{HTTP_PORT}/{path.lstrip('/')}"


def sha256_file(path: str | os.PathLike[str]) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_sha256(path: str | os.PathLike[str], expected: str | None) -> tuple[bool, str]:
    if not Path(path).is_file():
        return False, f"missing: {path}"
    actual = sha256_file(path)
    if expected is None:
        return True, actual
    return actual.lower() == expected.strip().lower(), actual


def _git(*args: str) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def repo_metadata() -> dict[str, Any]:
    return {
        "commit": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "version": VERSION,
    }


def tool_versions() -> dict[str, str]:
    versions: dict[str, str] = {"python": platform.python_version(), "platform": platform.platform()}
    for name, args in (
        ("cargo", ["cargo", "--version"]),
        ("rustc", ["rustc", "--version"]),
        ("qemu-system-aarch64", ["qemu-system-aarch64", "--version"]),
    ):
        exe = shutil.which(args[0])
        if not exe:
            continue
        try:
            out = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
            if out.stdout:
                versions[name] = out.stdout.splitlines()[0].strip()
        except Exception:
            pass
    return versions


@dataclasses.dataclass
class Record:
    name: str
    status: str
    detail: str = ""
    target: str | None = None
    profile: str | None = None
    arch: str | None = None
    extra: dict[str, Any] = dataclasses.field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        detail = d.pop("detail")
        extra = d.pop("extra")
        d["detail"] = detail[:2000]
        if extra:
            d["extra"] = extra
        return d


class Report:
    """Collects explicit outcomes and writes a machine-readable report."""

    def __init__(
        self,
        name: str,
        *,
        binary: str | None = None,
        target: str | None = None,
        profile: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.started = time.time()
        self.records: list[Record] = []
        self.metadata: dict[str, Any] = {
            "harness": name,
            **repo_metadata(),
            "tools": tool_versions(),
            "target": target or os.environ.get("MEOW_TARGET"),
            "profile": profile or os.environ.get("MEOW_PROFILE"),
            "binary": binary,
        }
        if binary and Path(binary).is_file():
            self.metadata["binary_sha256"] = sha256_file(binary)
            self.metadata["binary_size"] = Path(binary).stat().st_size
        if metadata:
            self.metadata.update(metadata)

    def record(
        self,
        name: str,
        status: str | bool,
        detail: str = "",
        *,
        target: str | None = None,
        profile: str | None = None,
        arch: str | None = None,
        **extra: Any,
    ) -> str:
        if isinstance(status, bool):
            status = PASS if status else FAIL
        status = status.upper()
        if status not in STATUSES:
            raise ValueError(f"invalid status {status!r}")
        self.records.append(
            Record(
                name=name,
                status=status,
                detail=str(detail),
                target=target,
                profile=profile,
                arch=arch,
                extra=extra,
            )
        )
        last = str(detail).splitlines()[-1] if detail else ""
        print(f"[{status}] {name}: {last[:300]}", flush=True)
        return status

    def check(self, name: str, ok: bool, detail: str = "", **kw: Any) -> str:
        return self.record(name, PASS if ok else FAIL, detail, **kw)

    def blocked(self, name: str, detail: str = "", **kw: Any) -> str:
        return self.record(name, BLOCKED, detail, **kw)

    def skip(self, name: str, detail: str = "", **kw: Any) -> str:
        return self.record(name, SKIP, detail, **kw)

    def not_applicable(self, name: str, detail: str = "", **kw: Any) -> str:
        return self.record(name, NOT_APPLICABLE, detail, **kw)

    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in STATUSES}
        for r in self.records:
            out[r.status] += 1
        return out

    def failed(self) -> bool:
        return any(r.status == FAIL for r in self.records)

    def verdict(self) -> str:
        if self.failed():
            return FAIL
        if any(r.status == BLOCKED for r in self.records):
            return BLOCKED
        if any(r.status == PASS for r in self.records):
            return PASS
        return SKIP

    def write(self, path: str | os.PathLike[str] | None = None) -> Path:
        if path is None:
            suffix = os.environ.get("MEOW_REPORT_SUFFIX", "")
            path = WORK_ROOT / f"{self.name}{suffix}.json"
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": 1,
            "name": self.name,
            "verdict": self.verdict(),
            "duration_s": round(time.time() - self.started, 2),
            "metadata": self.metadata,
            "counts": self.counts(),
            "results": [r.as_dict() for r in self.records],
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
        print(f"REPORT {path} verdict={payload['verdict']} counts={payload['counts']}", flush=True)
        return path


class CleanupStack:
    """Best-effort cleanup guards; exits never leave spawned processes behind."""

    def __init__(self) -> None:
        self._callbacks: list[tuple[str, Any]] = []

    def add(self, name: str, fn: Any) -> None:
        self._callbacks.append((name, fn))

    def terminate(self, proc: Any, timeout: float = 3.0) -> None:
        def stop(p: Any = proc) -> None:
            if p is None or p.poll() is not None:
                return
            p.terminate()
            try:
                p.wait(timeout=timeout)
            except Exception:
                p.kill()
                try:
                    p.wait(timeout=2)
                except Exception:
                    pass
        self.add("process", stop)

    def remove_tree(self, path: str | os.PathLike[str] | None) -> None:
        def rm(p: Any = path) -> None:
            if p:
                shutil.rmtree(p, ignore_errors=True)
        self.add("tree", rm)

    def remove_file(self, path: str | os.PathLike[str] | None) -> None:
        def rm(p: Any = path) -> None:
            if p:
                try:
                    os.remove(p)
                except FileNotFoundError:
                    pass
        self.add("file", rm)

    def run(self) -> None:
        while self._callbacks:
            name, fn = self._callbacks.pop()
            try:
                fn()
            except Exception as exc:
                print(f"cleanup {name}: {exc}", file=sys.stderr)

    def __enter__(self) -> "CleanupStack":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.run()


def require_file(path: str | os.PathLike[str], expected_sha256: str | None = None) -> tuple[bool, str]:
    ok, detail = verify_sha256(path, expected_sha256)
    if not ok:
        return False, f"{path}: {detail}"
    return True, f"{path} sha256={detail}"


def prune_old_work(root: Path, *, max_age_hours: float = 24.0) -> None:
    """Remove old harness work directories opportunistically (no artefacts in repo)."""
    if not root.is_dir():
        return
    cutoff = time.time() - max_age_hours * 3600
    for child in root.iterdir():
        try:
            if child.stat().st_mtime < cutoff:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        except OSError:
            pass


_SHARE_SERVER: Any = None


def ensure_share_server() -> None:
    """Serve SHARE_DIR on HTTP_PORT for guest slirp downloads if not already.

    An externally started server on the same port is reused (bind EADDRINUSE)
    so scripts and run_ram_matrix can run standalone without double-serving.
    """
    global _SHARE_SERVER
    if _SHARE_SERVER is not None:
        return
    SHARE_DIR.mkdir(parents=True, exist_ok=True)

    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            pass

    handler = functools.partial(_QuietHandler, directory=str(SHARE_DIR))
    try:
        httpd = http.server.ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), handler)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, errno.EACCES):
            return
        raise
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def close() -> None:
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
        try:
            thread.join(timeout=3)
        except Exception:
            pass

    atexit.register(close)
    _SHARE_SERVER = close


def ensure_dirs() -> None:
    for p in (VALIDATION_ROOT, WORK_ROOT, SHARE_DIR, VM_ROOT):
        p.mkdir(parents=True, exist_ok=True)


def cli_report_path(default_name: str) -> Path:
    env = os.environ.get("MEOW_REPORT")
    if env:
        return Path(env).expanduser()
    return WORK_ROOT / f"{default_name}.json"


def publish_share(src: str | os.PathLike[str], name: str | None = None) -> Path:
    """Atomically publish a host file into SHARE_DIR for guest HTTP downloads."""
    SHARE_DIR.mkdir(parents=True, exist_ok=True)
    source = Path(src).expanduser().resolve()
    name = name or source.name
    dst = SHARE_DIR / name
    tmp = SHARE_DIR / f".{name}.{os.getpid()}.{int(time.time() * 1e6)}.tmp"
    os.symlink(source, tmp)
    os.replace(tmp, dst)
    return dst


def write_results_report(
    path: str | os.PathLike[str],
    name: str,
    results: Iterable[Any],
    *,
    binary: str | None = None,
    target: str | None = None,
    profile: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Path:
    """Write the shared report schema from legacy tuple/dict result lists."""
    records: list[dict[str, Any]] = []
    for item in results:
        if isinstance(item, dict):
            status = item.get("status")
            if not status:
                status = PASS if item.get("ok") else FAIL
            status = str(status).upper()
            if status not in STATUSES:
                raise ValueError(f"invalid status {status!r} in result {item.get('name', 'unnamed')!r}")
            records.append(
                {
                    "name": str(item.get("name", "unnamed")),
                    "status": status,
                    "detail": str(item.get("detail", ""))[:2000],
                    **{
                        k: v
                        for k, v in item.items()
                        if k not in ("name", "status", "detail", "ok")
                    },
                }
            )
        elif isinstance(item, (tuple, list)):
            ok = bool(item[1]) if len(item) > 1 else False
            detail = str(item[2]) if len(item) > 2 else ""
            records.append(
                {
                    "name": str(item[0]),
                    "status": PASS if ok else FAIL,
                    "detail": detail[:2000],
                }
            )
        else:
            records.append({"name": str(item), "status": FAIL, "detail": "unrecognized result"})
    counts = {s: 0 for s in STATUSES}
    for r in records:
        counts[r["status"]] += 1
    if counts[FAIL]:
        verdict = FAIL
    elif counts[BLOCKED]:
        verdict = BLOCKED
    elif counts[PASS]:
        verdict = PASS
    else:
        verdict = SKIP
    meta = {
        "harness": name,
        **repo_metadata(),
        "tools": tool_versions(),
        "binary": binary,
        "target": target or os.environ.get("MEOW_TARGET"),
        "profile": profile or os.environ.get("MEOW_PROFILE"),
    }
    if binary and Path(binary).is_file():
        meta["binary_sha256"] = sha256_file(binary)
        meta["binary_size"] = Path(binary).stat().st_size
    if metadata:
        meta.update(metadata)
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(
        json.dumps(
            {
                "schema": 1,
                "name": name,
                "verdict": verdict,
                "metadata": meta,
                "counts": counts,
                "results": records,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    os.replace(tmp, out)
    print(f"REPORT {out} verdict={verdict} counts={counts}", flush=True)
    return out


def check_sha_or_block(report: Report, name: str, path: str, expected: str | None = None) -> bool:
    ok, detail = verify_sha256(path, expected)
    if not ok:
        report.blocked(name, detail)
    return ok
