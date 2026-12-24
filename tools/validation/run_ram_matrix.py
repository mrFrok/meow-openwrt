#!/usr/bin/env python3
"""Run the OpenWrt RAM matrix in isolated netns instances (max 3 at once)."""
import json, os, shlex, shutil, subprocess, sys, time
from pathlib import Path
from validation_common import (
    WORK_ROOT, SHARE_DIR, REPO_ROOT, PASS, FAIL, BLOCKED, SKIP,
    cli_report_path, write_results_report,
)

HARNESS = str(Path(__file__).resolve().with_name("openwrt_ram_test.py"))
OUT = os.path.expanduser(os.environ.get("MEOW_RAM_MATRIX_DIR", str(Path(WORK_ROOT) / "ram-matrix")))
Path(OUT).mkdir(parents=True, exist_ok=True)

# arch, profile, mem_mib, stages
RUNS = [
    ("mipsel", "tiny", 64, "10,20,50"),
    ("mipsel", "lightweight", 64, "10,20,50"),
    ("mipsel", "full", 64, "10,20,50"),
    ("aarch64", "tiny", 128, "50,100,200"),
    ("aarch64", "lightweight", 128, "50,100,200"),
    ("aarch64", "full", 128, "50,100,200"),
    ("aarch64", "tiny", 256, "100,256,512"),
    ("aarch64", "lightweight", 256, "100,256,512"),
    ("aarch64", "full", 256, "100,256,512"),
    ("aarch64", "tiny", 512, "100,256,512"),
    ("aarch64", "lightweight", 512, "100,256,512"),
    ("aarch64", "full", 512, "100,256,512"),
]

MAX_PARALLEL = int(os.environ.get("RAM_PARALLEL", "3"))
TIMEOUT = int(os.environ.get("RAM_TIMEOUT", "600"))

def launch(arch, profile, mem, stages):
    tag = f"{arch}-{profile}-{mem}"
    log = f"{OUT}/{tag}.log"
    json_path = str(Path(WORK_ROOT) / f"ram-{arch}-{profile}-{mem}.json")
    try: os.remove(json_path)
    except FileNotFoundError: pass
    # Isolated netns: fixed hostfwd/target ports are safe per instance.
    # A per-job SHARE_DIR avoids concurrent symlink/replace races between
    # parallel RAM matrix jobs.
    http_port = os.environ.get("MEOW_HTTP_PORT", "18080")
    share_dir = Path(OUT) / f"share-{tag}"
    shutil.rmtree(share_dir, ignore_errors=True)
    share_dir.mkdir(parents=True, exist_ok=True)
    script = (
        "ip link set lo up; "
        f"{shlex.quote(sys.executable)} -m http.server {int(http_port)} --directory {shlex.quote(str(share_dir))} >/dev/null 2>&1 & H=$!; "
        f"RAM_ARCH={shlex.quote(arch)} MEOW_RAM_RESULT={shlex.quote(json_path)} "
        f"MEOW_SHARE_DIR={shlex.quote(str(share_dir))} "
        f"{shlex.quote(sys.executable)} {shlex.quote(HARNESS)} {shlex.quote(profile)} {mem} {shlex.quote(stages)}; rc=$?; "
        "kill $H 2>/dev/null; exit $rc"
    )
    lf = open(log, "w")
    p = subprocess.Popen(["unshare", "-Urn", "sh", "-c", script],
                         stdout=lf, stderr=subprocess.STDOUT,
                         start_new_session=True)
    return {"tag": tag, "arch": arch, "profile": profile, "mem": mem,
            "stages": stages, "p": p, "log": lf, "log_path": log,
            "json_path": json_path, "share_dir": share_dir,
            "t0": time.time(), "timed_out": False}

def reap(job):
    rc = job["p"].poll()
    if rc is None:
        return False
    job["log"].close()
    shutil.rmtree(job.get("share_dir", ""), ignore_errors=True)
    job["rc"] = rc
    job["elapsed"] = round(time.time() - job["t0"], 1)
    res = None
    try: res = json.load(open(job["json_path"]))
    except Exception as e: res = {"json_error": repr(e)}
    job["result"] = res
    print(f"[{job['tag']}] done rc={rc} elapsed={job['elapsed']}s "
          f"errors={len(res.get('errors', [])) if isinstance(res, dict) else '?'} "
          f"flush={res.get('filestore_flush_on_sigterm') if isinstance(res, dict) else '?'}", flush=True)
    return True

def main():
    if shutil.which("unshare") is None:
        results = [{"name": "prerequisite: unshare", "status": BLOCKED,
                    "detail": "util-linux unshare is required for isolated netns"}]
        write_results_report(os.environ.get("MEOW_REPORT", f"{OUT}/summary.json"),
                             "openwrt-ram-matrix", results)
        raise SystemExit(2)
    Path(SHARE_DIR).mkdir(parents=True, exist_ok=True)
    pending = list(RUNS)
    active = []
    done = []
    while pending or active:
        while pending and len(active) < MAX_PARALLEL:
            run = pending.pop(0)
            job = launch(*run)
            active.append(job)
            print(f"[{job['tag']}] started pid={job['p'].pid}", flush=True)
        for job in list(active):
            if reap(job):
                active.remove(job); done.append(job)
            elif time.time() - job["t0"] > TIMEOUT:
                print(f"[{job['tag']}] TIMEOUT after {TIMEOUT}s, killing", flush=True)
                try:
                    os.killpg(job["p"].pid, 15)
                    job["p"].wait(timeout=5)
                except Exception:
                    try: os.killpg(job["p"].pid, 9)
                    except Exception: pass
                    job["p"].wait()
                job["timed_out"] = True
                reap(job)
                active.remove(job); done.append(job)
        if active:
            time.sleep(1)
    summary = []
    report_rows = []
    for job in sorted(done, key=lambda j: (j["mem"], j["arch"], j["profile"])):
        res = job.get("result") or {}
        stages = res.get("stages_res", [])
        row = {
            "tag": job["tag"], "rc": job["rc"], "elapsed_s": job["elapsed"],
            "errors": res.get("errors", []),
            "idle": res.get("idle"), "settle": res.get("settle"),
            "peak": res.get("peak"), "oom_count": res.get("oom_count"),
            "filestore_flush_on_sigterm": res.get("filestore_flush_on_sigterm"),
            "dns_init_ok": res.get("dns_init_ok"),
            "stages": [{"n": s.get("n"), "load_rc": s.get("load_rc"),
                        "alive": s.get("alive"), "max_rss": s.get("max_rss"),
                        "max_pss": s.get("max_pss"), "min_avail": s.get("min_avail"),
                        "dns_ok": s.get("dns_ok"), "load_timeout_s": s.get("load_timeout_s"),
                        "load_error": s.get("load_error"),
                        "post": {k: s.get("post", {}).get(k) for k in ("VmRSS","VmHWM","FDs","Threads","MemAvailable")}}
                       for s in stages],
            "timed_out": job.get("timed_out", False),
        }
        summary.append(row)
        errors = res.get("errors", [])
        stage_timeouts = [s["n"] for s in row["stages"] if s.get("load_rc") not in (0, 1)]
        if job.get("timed_out") or res.get("blocked"):
            status = BLOCKED if res.get("blocked") else FAIL
        elif (job["rc"] == 0 and not errors and res.get("oom_count") == 0
              and res.get("filestore_flush_on_sigterm") is True and not stage_timeouts):
            status = PASS
        else:
            status = FAIL
        report_rows.append({
            "name": f"ram:{job['tag']}",
            "status": status,
            "detail": json.dumps({
                "rc": job["rc"], "errors": errors, "oom_count": res.get("oom_count"),
                "filestore_flush_on_sigterm": res.get("filestore_flush_on_sigterm"),
                "dns_init_ok": res.get("dns_init_ok"), "load_timeout_stages": stage_timeouts,
                "timed_out": job.get("timed_out", False),
            })[:1800],
            "raw": row,
        })
    share_cleaned = all(not job["share_dir"].exists() for job in done)
    report_rows.append({
        "name": "cleanup-share-dirs",
        "status": PASS if share_cleaned else FAIL,
        "detail": f"remaining={[job['tag'] for job in done if job['share_dir'].exists()]}",
    })
    legacy_path = Path(OUT) / "summary-legacy.json"
    legacy_path.write_text(json.dumps(summary, indent=2))
    report_path = write_results_report(
        os.environ.get("MEOW_REPORT", f"{OUT}/summary.json"),
        "openwrt-ram-matrix", report_rows,
        metadata={"runs": summary, "max_parallel": MAX_PARALLEL, "timeout_s": TIMEOUT},
    )
    print("MATRIX_DONE", len(summary), flush=True)
    if any(r["status"] == FAIL for r in report_rows):
        raise SystemExit(1)
    if any(r["status"] == BLOCKED for r in report_rows):
        raise SystemExit(2)

if __name__ == "__main__":
    main()
