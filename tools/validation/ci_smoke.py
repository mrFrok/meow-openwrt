#!/usr/bin/env python3
"""Fast, dependency-free self-check for tools/validation.

This is the CI-level validation harness gate: it compiles every harness script,
checks path parameterisation, exercises the shared JSON report statuses, and
verifies the quick P0/P1 regression tests are present.  It never runs a long
soak or requires QEMU/images/third-party binaries.
"""
from __future__ import annotations

import json
import os
import py_compile
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from validation_common import (  # noqa: E402
    PASS, FAIL, BLOCKED, SKIP, NOT_APPLICABLE, Report, write_results_report,
)


def main() -> int:
    errors: list[str] = []
    for path in sorted(HERE.glob("*.py")):
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"py_compile {path.name}: {exc}")
    # No script may hard-code the author's home or the old external harness root.
    forbidden = ("/home/" + "mrfrok", "/tmp/" + "opencode")
    for path in sorted(HERE.glob("*.py")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for needle in forbidden:
            if needle in text:
                errors.append(f"{path.name}: contains hard-coded path {needle!r}")
    with tempfile.TemporaryDirectory(prefix="meow-validation-selfcheck-") as td:
        report_path = Path(td) / "report.json"
        write_results_report(
            report_path,
            "selfcheck",
            [
                {"name": "pass", "status": PASS},
                {"name": "fail", "status": FAIL},
                {"name": "blocked", "status": BLOCKED},
                {"name": "skip", "status": SKIP},
                {"name": "na", "status": NOT_APPLICABLE},
            ],
        )
        payload = json.loads(report_path.read_text())
        statuses = {r["status"] for r in payload["results"]}
        expected = {PASS, FAIL, BLOCKED, SKIP, NOT_APPLICABLE}
        if statuses != expected:
            errors.append(f"report statuses mismatch: {sorted(statuses)}")
        if payload.get("verdict") != FAIL:
            errors.append(f"verdict mismatch: {payload.get('verdict')}")
        if "commit" not in payload.get("metadata", {}) or "binary" not in payload["metadata"]:
            errors.append("report metadata missing commit/binary binding")
    # Check the P0/P1 regression tests are present in-tree (the CI `unit tests`
    # step runs them; this catches accidental deletion/ignore weakening).
    checks = {
        "crates/meow-proxy/src/vless/conn.rs": [
            "deferred_pending_write_blocks_flush_and_read_until_same_buffer_retry",
            "deferred_pending_write_does_not_strand_separate_reader_task",
            "deferred_pending_shutdown_must_not_drop_payload_on_plain_inner",
            "deferred_pending_write_after_cancel_replays_stashed_frame_once",
        ],
        "crates/meow-dns/src/fakeip.rs": [
            "file_store_shutdown_freezes_mutations_and_persists_final_state",
            "file_store_shutdown_failure_preserves_old_target_and_dirty_state",
            "file_store_shutdown_races_concurrent_puts_without_late_mutations",
        ],
        "crates/meow-dns/src/server_admission_tests.rs": [
            "graceful_stop_releases_sockets_and_drains_idle_tcp_clients",
        ],
    }
    root = HERE.parents[1]
    for rel, needles in checks.items():
        p = root / rel
        if not p.is_file():
            errors.append(f"missing regression test file: {rel}")
            continue
        text = p.read_text()
        for needle in needles:
            if needle not in text:
                errors.append(f"{rel}: missing regression test {needle}")
        if "deferred_pending_shutdown_must_not_drop_payload_on_plain_inner" in text:
            idx = text.find("deferred_pending_shutdown_must_not_drop_payload_on_plain_inner")
            before = text[max(0, idx - 200):idx]
            if "#[ignore" in before:
                errors.append("plain-inner shutdown regression test is still ignored")
    if errors:
        for e in errors:
            print(f"FAIL {e}", file=sys.stderr)
        return 1
    print("PASS tools/validation self-check")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
