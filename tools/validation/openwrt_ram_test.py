#!/usr/bin/env python3
"""OpenWrt armsr aarch64/mipsel memory test under RAM limit: profile + load stages.

All paths, binaries, packages and result locations are parameterised via
environment variables (see tools/validation/README.md).  Peak RSS/VmHWM are
reported separately from PSS; a guest without smaps_rollup records PSS as
unavailable instead of substituting RSS.  Loadgen failures/timeouts are
appended to `errors` and fail the run instead of being silently ignored.
"""
import os, sys, time, json, socket, struct, subprocess, signal, re, threading
from pathlib import Path
from validation_common import (
    WORK_ROOT, SHARE_DIR, RELEASE_DIST, HTTP_PORT, VERSION, tool, publish_share,
    PASS, FAIL, BLOCKED, SKIP, NOT_APPLICABLE, repo_metadata, sha256_file,
    write_results_report, ensure_share_server,
)
from qvm import VM, PrerequisiteError, validate_prerequisites

NET = tool("nettool-linux-amd64")
NET_G = tool("nettool-linux-arm64")
PKG_DIR = Path(os.environ.get("MEOW_PKG_DIR", str(RELEASE_DIST))).expanduser()
PKG_VERSION = os.environ.get("MEOW_PKG_VERSION", VERSION)
RAM_ARCH = os.environ.get("RAM_ARCH", "aarch64")
OARCH = os.environ.get("RAM_OARCH", {
    "aarch64": "aarch64_generic",
    "mipsel": "mipsel_24kc",
    "mips": "mips_24kc",
}[RAM_ARCH])

def dns_query(port, name, qid):
    # Minimal DNS A query over TCP: QEMU usernet hostfwd forwards TCP only
    # (there is no UDP hostfwd), and meow's DNS server listens on both.
    q = struct.pack("!HHHHHH", qid & 0xffff, 0x0100, 1, 0, 0, 0)
    for label in name.split("."):
        q += bytes([len(label)]) + label.encode()
    q += b"\x00" + struct.pack("!HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(("127.0.0.1", port))
        s.sendall(struct.pack("!H", len(q)) + q)
        hdr = b""
        while len(hdr) < 2:
            part = s.recv(2 - len(hdr))
            if not part:
                raise EOFError("EOF in DNS length prefix")
            hdr += part
        need = struct.unpack("!H", hdr)[0]
        data = b""
        while len(data) < need:
            part = s.recv(need - len(data))
            if not part:
                raise EOFError("EOF in DNS response")
            data += part
        rcode = data[3] & 0x0f
        ancount = struct.unpack("!H", data[6:8])[0]
        idx = 12
        while data[idx] != 0:
            idx += 1 + data[idx]
        idx += 1 + 4
        ip = None
        if ancount and len(data) >= idx + 16:
            j = idx
            if data[j] & 0xc0 == 0xc0:
                j += 2
            else:
                while data[j] != 0:
                    j += 1 + data[j]
                j += 1
            typ, cls, ttl, rdlen = struct.unpack("!HHIH", data[j:j+10])
            if typ == 1 and rdlen == 4:
                ip = socket.inet_ntoa(data[j+10:j+14])
        return rcode, ancount, ip
    except Exception as e:
        return None, 0, str(e)
    finally:
        s.close()

def run_guest(vm, cmd, timeout=60):
    return vm.run(cmd, timeout=timeout)

def parse_rss(out):
    # find RSS/PSS lines printed by guest
    vals = {}
    for l in out.splitlines():
        m = re.search(r"(VmRSS|VmHWM|Pss|MemAvailable|Threads|FDs)=(\d+)", l)
        if m:
            vals[m.group(1)] = int(m.group(2))
    return vals

def sample_cmd():
    return ("p=$(pidof meow | awk '{print $1}'); "
            "echo PID=${p:-0}; "
            "awk '/VmRSS|VmHWM|Threads/{sub(\":\",\"\",$1); print $1\"=\"$2}' /proc/$p/status 2>/dev/null; "
            "awk '/^Pss:/{print \"Pss=\"$2}' /proc/$p/smaps_rollup 2>/dev/null; "
            "echo FDs=$(ls /proc/$p/fd 2>/dev/null | wc -l); "
            "awk '/MemAvailable/{print \"MemAvailable=\"$2}' /proc/meminfo")

def main():
    profile = sys.argv[1] if len(sys.argv) > 1 else "tiny"
    mem = int(sys.argv[2]) if len(sys.argv) > 2 else 128
    stages_arg = sys.argv[3] if len(sys.argv) > 3 else "100,256,512,1000"
    stages = [int(x) for x in stages_arg.split(",") if x.strip()]
    tag = f"{RAM_ARCH}-{profile}-{mem}"
    guest_http = f"http://10.0.2.2:{HTTP_PORT}"
    host_mixed = 27890
    host_dns = 27953
    result = {"profile": profile, "mem_mib": mem, "stages": stages, "samples": {},
              "errors": [], "blocked": [], "results": []}
    pkg_override = os.environ.get("MEOW_PACKAGE_FILE")
    if pkg_override:
        pkg_override = os.path.expanduser(pkg_override)
        pkg = os.path.basename(pkg_override)
        pkg_src = Path(pkg_override)
    else:
        pkg = f"meow-tiny_{PKG_VERSION}-1_{OARCH}.ipk"
        if profile == "lightweight":
            pkg = f"meow_{PKG_VERSION}-1_{OARCH}.ipk"
        elif profile == "full":
            pkg = f"meow-full_{PKG_VERSION}-1_{OARCH}.ipk"
        pkg_src = PKG_DIR / pkg
    for name, path in (("nettool-linux-amd64", NET), ("nettool-linux-arm64", NET_G)):
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            result["blocked"].append(f"missing executable {name}: {path}")
    if not pkg_src.is_file():
        result["blocked"].append(f"missing package {pkg}: {pkg_src}")
    for miss in validate_prerequisites(RAM_ARCH, "24.10.5"):
        result["blocked"].append(miss)
    if result["blocked"]:
        out_path = os.environ.get("MEOW_RAM_RESULT", os.path.join(str(WORK_ROOT), f"ram-{tag}.json"))
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)
        write_results_report(
            os.environ.get("MEOW_RAM_REPORT", os.path.join(str(WORK_ROOT), f"ram-report-{tag}.json")),
            "openwrt-ram", [{"name": f"prerequisite: {b}", "status": BLOCKED, "detail": b}
                            for b in result["blocked"]],
            target=RAM_ARCH, profile=profile, metadata={"result_file": out_path},
        )
        print("BLOCKED", result["blocked"], flush=True)
        sys.exit(2)
    Path(SHARE_DIR).mkdir(parents=True, exist_ok=True)
    ensure_share_server()
    for link_name, src in (("nettool-linux-arm64", NET_G), (pkg, str(pkg_src))):
        publish_share(src, link_name)
    # host targets
    targets = []
    for cmd in [
        [NET, "tcp-echo", "--listen", "0.0.0.0:19181", "--half-close"],
        [NET, "udp-echo", "--listen", "0.0.0.0:19182"],
        [NET, "http-origin", "--listen", "0.0.0.0:19180"],
    ]:
        targets.append(subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    time.sleep(0.3)
    instance_image = None
    try:
        # publish nettool + config
        cfg = """mixed-port: 17890
allow-lan: true
bind-address: "0.0.0.0"
mode: rule
log-level: warning
ipv6: false
external-controller: 127.0.0.1:19090
profile:
  store-fake-ip: true
dns:
  enable: true
  listen: 0.0.0.0:1053
  enhanced-mode: fake-ip
  fake-ip-range: 198.18.0.1/16
  nameserver:
    - 10.0.2.3
rules:
  - MATCH,DIRECT
"""
        with open(f"{SHARE_DIR}/ram-{tag}.yaml", "w") as f:
            f.write(cfg)
        with VM(RAM_ARCH, "24.10.5", mem=mem, smp=1, name=f"ram-{RAM_ARCH}-{tag}",
                hostfwd=[(host_mixed, 17890), (host_dns, 1053)]) as vm:
            instance_image = vm.image
            vm.wait_net(timeout=180)
            # stop non-essential OpenWrt services so the 64/128 MiB guest can
            # approach the router's minimal footprint (the default armsr image
            # runs several desktop-ish daemons).
            run_guest(vm, "for s in firewall4 firewall dnsmasq odhcpd uhttpd rpcd dropbear logd ntpd sysntpd; do [ -x /etc/init.d/$s ] && /etc/init.d/$s stop >/dev/null 2>&1; done; echo SVCS_STOPPED; awk '/MemTotal|MemAvailable/{print}' /proc/meminfo", timeout=60)
            rc, out = run_guest(vm, f"wget -qO /tmp/meow.ipk {guest_http}/{pkg} && echo DL_OK", timeout=120)
            if not any(l.strip() == "DL_OK" for l in out.replace("\r", "").splitlines()):
                result["errors"].append("download package failed: " + out[-300:]); raise RuntimeError("pkg")
            rc, out = run_guest(vm, "opkg install /tmp/meow.ipk >/tmp/pi.log 2>&1; rc=$?; tail -3 /tmp/pi.log; echo RC=$rc", timeout=120)
            if not any(l.strip().endswith("RC=0") for l in out.replace("\r", "").splitlines()):
                result["errors"].append("install failed: " + out[-400:]); raise RuntimeError("install")
            run_guest(vm, "rm -f /tmp/meow.ipk", timeout=30)
            rc, out = run_guest(vm, f"wget -qO /tmp/cfg.yaml {guest_http}/ram-{tag}.yaml && mkdir -p /tmp/mhome && sync && echo 3 > /proc/sys/vm/drop_caches && echo CFG_OK; awk '/MemTotal|MemAvailable/{{print}}' /proc/meminfo", timeout=60)
            result["after_prep_mem"] = out[-200:]
            rc, out = run_guest(vm, "/usr/bin/meow -t -d /tmp/mhome -f /tmp/cfg.yaml 2>&1 | tail -3; echo TESTDONE", timeout=60)
            rc, out = run_guest(vm, "/usr/bin/meow -d /tmp/mhome -f /tmp/cfg.yaml >/tmp/meow.log 2>&1 & echo $! >/tmp/meow.pid; sleep 3; echo STARTED; cat /tmp/meow.pid", timeout=60)
            # check hostfwd ready via HTTP client
            ok = False
            for _ in range(30):
                r = subprocess.run([NET, "http-client", "--proxy", f"http://127.0.0.1:{host_mixed}",
                                    "--url", "http://10.0.2.2:19180/data?size=1000&seed=1", "--timeout", "5s"],
                                   capture_output=True, text=True)
                if r.returncode == 0 and "PASS" in r.stdout:
                    ok = True; break
                time.sleep(1)
            if not ok:
                rc, log = run_guest(vm, "tail -c 1500 /tmp/meow.log; echo; awk '/MemTotal|MemAvailable/{print}' /proc/meminfo; dmesg | tail -20", timeout=30)
                result["errors"].append("mixed hostfwd not ready: " + log[-1200:]); raise RuntimeError("start")
            time.sleep(1)
            rc, out = run_guest(vm, sample_cmd(), timeout=30)
            idle = parse_rss(out)
            result["idle"] = idle
            print(f"[{tag}] idle {idle}", flush=True)
            peak = {}

            def record_sample(vals):
                for k, v in vals.items():
                    if k in ("VmRSS", "Pss", "VmHWM") and v > peak.get(k, 0):
                        peak[k] = v
                    if k == "MemAvailable" and ("MemAvailableMin" not in peak or v < peak["MemAvailableMin"]):
                        peak["MemAvailableMin"] = v
                    if k in ("Threads", "FDs"):
                        peak[k] = max(peak.get(k, 0), v)

            record_sample(idle)
            # fake-ip churn baseline
            dns_ok = 0
            for i in range(50):
                rc_, an, ip = dns_query(host_dns, f"init-{i}.ram.test", 0x1000 + i)
                if rc_ == 0 and ip and ip.startswith("198.18."):
                    dns_ok += 1
            result["dns_init_ok"] = dns_ok
            if dns_ok != 50:
                result["errors"].append(f"dns init: {dns_ok}/50 fake-IP queries succeeded")
            stages_res = []
            for n in stages:
                # Loadgen: N total connections, capped in-flight (TCG/slirp
                # overloads above ~32 simultaneous connections), adaptive
                # timeout and explicit failure recording — never swallow rc.
                max_in_flight = int(os.environ.get("RAM_MAX_IN_FLIGHT",
                                                   str(min(n, 32))))
                hold_ms = int(os.environ.get("RAM_HOLD_MS", "1000"))
                load_timeout_s = int(os.environ.get(
                    "RAM_LOAD_TIMEOUT_S",
                    str(max(45, min(300, 30 + (n // max_in_flight + 1) * 8)))))
                cmd = [NET, "loadgen", "--proxy", f"socks5://127.0.0.1:{host_mixed}",
                       "--target", "10.0.2.2:19181", "--connections", str(n),
                       "--max-in-flight", str(max_in_flight), "--hold-ms", str(hold_ms),
                       "--payload-size", "128", "--timeout", f"{load_timeout_s}s"]
                lp = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                samples = []
                t0 = time.time()
                while lp.poll() is None and time.time() - t0 < load_timeout_s + 30:
                    rc, out = run_guest(vm, sample_cmd(), timeout=30)
                    vals = parse_rss(out)
                    if vals:
                        samples.append(vals); record_sample(vals)
                    time.sleep(0.6)
                if lp.poll() is None:
                    lp.kill()
                    lout, lerr = lp.communicate()
                    result["errors"].append(
                        f"stage {n}: loadgen did not exit within {load_timeout_s + 30}s")
                else:
                    try:
                        lout, lerr = lp.communicate(timeout=20)
                    except subprocess.TimeoutExpired:
                        lp.kill(); lout, lerr = lp.communicate()
                        result["errors"].append(f"stage {n}: loadgen output timeout")
                # run some fake-IP DNS churn concurrently? after load; do 100 unique names
                dns_ok_s = 0
                for i in range(100):
                    rc_, an, ip = dns_query(host_dns, f"s{n}-{i}.ram.test", 0x2000 + n + i)
                    if rc_ == 0 and ip and ip.startswith("198.18."):
                        dns_ok_s += 1
                if dns_ok_s != 100:
                    result["errors"].append(f"stage {n}: dns fake-IP {dns_ok_s}/100")
                rc, out = run_guest(vm, sample_cmd(), timeout=30)
                post = parse_rss(out); record_sample(post)
                mpid = re.search(r"(?m)^PID=(\d+)\s*$", out)
                alive = bool(mpid and mpid.group(1) != "0")
                summary_line = ""
                for line in reversed((lout or "").replace("\r", "").splitlines()):
                    if "success=" in line or "opened=" in line:
                        summary_line = line.strip(); break
                stat_m = {}
                for key in ("attempts", "opened", "success", "errors", "canceled", "bytes"):
                    mm = re.search(rf"(?:^|\s){key}=(\d+)", summary_line)
                    if mm: stat_m[key] = int(mm.group(1))
                load_error = None
                if lp.returncode != 0:
                    load_error = (f"stage {n}: loadgen rc={lp.returncode} "
                                  f"timeout={load_timeout_s}s summary={summary_line[-240:]}")
                    result["errors"].append(load_error)
                all_vals = samples + ([post] if post else [])
                stage_rec = {"n": n, "load_rc": lp.returncode,
                             "load_timeout_s": load_timeout_s,
                             "load_error": load_error,
                             "load_summary": summary_line[-400:],
                             "load_stats": stat_m,
                             "load_out": (lout or "")[-400:],
                             "load_err": (lerr or "")[-200:], "samples": len(samples),
                             "max_rss": max((s.get("VmRSS", 0) for s in all_vals), default=0),
                             "max_pss": max((s.get("Pss", 0) for s in all_vals), default=0),
                             "pss_available": any("Pss" in s for s in all_vals),
                             "min_avail": min((s.get("MemAvailable") for s in all_vals if "MemAvailable" in s), default=0),
                             "post": post, "alive": alive, "dns_ok": dns_ok_s}
                stages_res.append(stage_rec)
                print(f"[{tag}] stage {n}: rc={lp.returncode} alive={alive} maxRSS={stage_rec['max_rss']}kB maxPSS={stage_rec['max_pss']}kB timeout={load_timeout_s}s minAvail={stage_rec['min_avail']}kB post={post} dns={dns_ok_s}/100", flush=True)
                if not alive:
                    result["errors"].append(f"stage {n}: meow process not alive after load")
                # If the process died, stop further stages; otherwise continue.
                if not alive:
                    break
            result["stages_res"] = stages_res
            result["peak"] = peak
            # post-load settle
            time.sleep(3)
            rc, out = run_guest(vm, sample_cmd(), timeout=30)
            result["settle"] = parse_rss(out)
            flush_name = f"flush-{tag}.ram.test"
            dns_query(host_dns, flush_name, 0x7777)
            rc, oom = run_guest(vm, "echo DMESG_OOM=$(dmesg | grep -ci -E 'out of memory|oom-kill|killed process'); echo LOG_OOM=$(logread | grep -ci -E 'out of memory|oom-kill|killed process')", timeout=30)
            result["oom"] = oom.strip()[-400:]
            nums = re.findall(r"(?:DMESG_OOM|LOG_OOM)=(\d+)", oom)
            result["oom_count"] = sum(int(n) for n in nums) if nums else None
            # check process alive and file store
            rc, out = run_guest(vm, "pidof meow; ls -l /tmp/mhome/fakeip-v4.json 2>/dev/null || echo NO_FILE", timeout=30)
            result["after"] = out.strip()[-300:]
            # stop via SIGTERM and wait
            rc, out = run_guest(vm, f"kill -TERM $(cat /tmp/meow.pid); i=0; while kill -0 $(cat /tmp/meow.pid) 2>/dev/null && [ $i -lt 30 ]; do sleep 1; i=$((i+1)); done; echo STOPPED; tail -3 /tmp/meow.log; ls -l /tmp/mhome/fakeip-v4.json 2>/dev/null || echo NO_FILE; grep -q '{flush_name}' /tmp/mhome/fakeip-v4.json 2>/dev/null && echo FLUSH_OK || echo FLUSH_MISSING", timeout=60)
            result["stop"] = out.strip()[-500:]
            out_lines = [l.strip() for l in out.replace("\r", "").splitlines()]
            result["filestore_flush_on_sigterm"] = ("FLUSH_OK" in out_lines and "FLUSH_MISSING" not in out_lines)
            print(f"[{tag}] settle {result['settle']} after {result['after']}", flush=True)
            print(f"[{tag}] stop flush={result['filestore_flush_on_sigterm']} oom={result.get('oom_count')}", flush=True)
    except PrerequisiteError as e:
        result["blocked"].append(str(e))
        print(f"[{tag}] BLOCKED {e}", flush=True)
    except Exception as e:
        result["errors"].append(f"exception: {e!r}")
        print(f"[{tag}] ERROR {e!r}", flush=True)
    finally:
        for t in targets:
            if t.poll() is None:
                t.terminate()
                try: t.wait(timeout=2)
                except Exception:
                    t.kill()
                    try: t.wait(timeout=2)
                    except Exception: pass
    cleanup_ok = all(t.poll() is not None for t in targets)
    result["cleanup_ok"] = cleanup_ok
    result["vm_image_cleaned"] = bool(instance_image) and not Path(instance_image).exists()
    result["vm_instance_created"] = instance_image is not None
    result["binary_package"] = str(pkg_src)
    result["binary_package_sha256"] = sha256_file(pkg_src) if pkg_src.is_file() else None
    result["metadata"] = {
        **repo_metadata(),
        "binary_package": pkg,
        "binary_package_sha256": result["binary_package_sha256"],
        "arch": RAM_ARCH,
        "profile": profile,
    }
    rows = []
    if result.get("blocked"):
        rows = [{"name": f"prerequisite: {b}", "status": BLOCKED, "detail": b}
                for b in result["blocked"]]
    else:
        rows.append({
            "name": "vm-load-and-dns",
            "status": PASS if not result["errors"] and result.get("dns_init_ok") == 50 else FAIL,
            "detail": "; ".join(result["errors"])[:1200]
            or f"dns_init_ok={result.get('dns_init_ok')}",
        })
    for s in result.get("stages_res", []):
        st = PASS if (s.get("load_rc") == 0 and s.get("alive")
                      and not s.get("load_error") and s.get("dns_ok") == 100) else FAIL
        rows.append({"name": f"stage:{s['n']}", "status": st,
                     "detail": json.dumps({
                         "load_rc": s.get("load_rc"), "load_timeout_s": s.get("load_timeout_s"),
                         "alive": s.get("alive"), "max_rss": s.get("max_rss"),
                         "max_pss": s.get("max_pss"), "pss_available": s.get("pss_available"),
                         "min_avail": s.get("min_avail"), "dns_ok": s.get("dns_ok"),
                         "load_stats": s.get("load_stats"), "error": s.get("load_error"),
                     })[:1800]})
    if "settle" in result:
        rows.append({"name": "settle", "status": PASS, "detail": json.dumps(result["settle"])})
        pss_available = ("Pss" in result.get("settle", {}) or "Pss" in result.get("idle", {})
                         or any(s.get("pss_available") for s in result.get("stages_res", [])))
        if not pss_available:
            rows.append({"name": "pss-measurement", "status": NOT_APPLICABLE,
                         "detail": "guest kernel has no /proc/<pid>/smaps_rollup Pss; RSS/VmHWM reported separately"})
    if result.get("oom_count") is not None:
        rows.append({"name": "oom", "status": PASS if result["oom_count"] == 0 else FAIL,
                     "detail": f"oom_count={result['oom_count']}"})
    if "filestore_flush_on_sigterm" in result:
        rows.append({"name": "filestore-flush-sigterm",
                     "status": PASS if result["filestore_flush_on_sigterm"] else FAIL,
                     "detail": f"flush={result['filestore_flush_on_sigterm']}"})
    if result.get("blocked"):
        rows.append({"name": "cleanup", "status": PASS if cleanup_ok else FAIL,
                     "detail": f"targets_alive={sum(1 for t in targets if t.poll() is None)} "
                               "vm_instance_created=False"})
    else:
        rows.append({"name": "cleanup",
                     "status": PASS if cleanup_ok and result["vm_image_cleaned"] else FAIL,
                     "detail": f"targets_alive={sum(1 for t in targets if t.poll() is None)} "
                               f"vm_image_cleaned={result['vm_image_cleaned']}"})
    result["results"] = rows
    result["verdict"] = (FAIL if any(r["status"] == FAIL for r in rows)
                         else BLOCKED if any(r["status"] == BLOCKED for r in rows) else PASS)
    out_path = os.environ.get("MEOW_RAM_RESULT", os.path.join(str(WORK_ROOT), f"ram-{tag}.json"))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    write_results_report(
        os.environ.get("MEOW_RAM_REPORT", os.path.join(str(WORK_ROOT), f"ram-report-{tag}.json")),
        "openwrt-ram", rows, target=RAM_ARCH, profile=profile,
        metadata=result["metadata"],
    )
    print("RESULT_FILE", out_path, flush=True)
    if result["verdict"] == FAIL:
        sys.exit(1)
    if result["verdict"] == BLOCKED:
        sys.exit(2)

if __name__ == "__main__":
    main()
