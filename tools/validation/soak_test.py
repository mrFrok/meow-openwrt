#!/usr/bin/env python3
"""Local soak test for meow: TCP churn, UDP, DNS fake-IP, Hysteria2, VLESS gRPC/XHTTP, reloads, server restart.

All external binaries and servers are parameterised through environment
variables; no artefacts are written inside the repository.  Error counts are
split into intentional restart windows, intentional cold-reload cancellation
windows, and unexplained failures (which fail the run).
"""
import os, sys, time, socket, struct, subprocess, threading, json, shutil, signal, urllib.request, re, random, shlex
from validation_common import (
    REPO_ROOT, SERVERS_DIR, WORK_ROOT, VERSION, PASS, FAIL, BLOCKED, SKIP,
    NOT_APPLICABLE, sha256_file, tool, write_results_report,
)

ROOT = os.path.expanduser(os.environ.get("MEOW_SOAK_DIR", os.path.join(WORK_ROOT, "soak")))
SRV = os.path.expanduser(os.environ.get("MEOW_HARNESS_SERVERS", str(SERVERS_DIR)))
NET = tool("nettool-linux-amd64")
MEOW = os.path.expanduser(
    os.environ.get("MEOW_BINARY")
    or (sys.argv[1] if len(sys.argv) > 1 else str(REPO_ROOT / "target/release/meow"))
)
# Optional exec prefix for foreign-arch static release binaries, e.g.
# MEOW_BINARY_PREFIX="qemu-aarch64 -cpu cortex-a53". The SHA-256 binding and
# metadata still hash the real MEOW binary, not an emulator wrapper.
MEOW_PREFIX = shlex.split(os.environ.get("MEOW_BINARY_PREFIX", ""))
DURATION = int(os.environ.get("MEOW_DURATION", sys.argv[2] if len(sys.argv) > 2 else "3600"))
REPORT_PATH = os.path.expanduser(os.environ.get("MEOW_REPORT", os.path.join(ROOT, "summary.json")))
os.makedirs(ROOT, exist_ok=True)

MIXED = 17890
API = 19090
DNS = 1053
TARGET_TCP_BASE = 19100  # 19100 direct, 19101 grpc, 19102 xhttp-su, 19103 xhttp-pu, 19104 hy2
TARGET_UDP_BASE = 19200  # 19200 direct, 19201 hy2
TCP_PORTS = [int(x) for x in os.environ.get("SOAK_TCP_PORTS", "").split(",") if x.strip()] or [
    TARGET_TCP_BASE, TARGET_TCP_BASE + 1, TARGET_TCP_BASE + 2, TARGET_TCP_BASE + 3, TARGET_TCP_BASE + 4
]
UDP_PORTS = [int(x) for x in os.environ.get("SOAK_UDP_PORTS", "").split(",") if x.strip()] or [
    TARGET_UDP_BASE, TARGET_UDP_BASE + 1
]
TCP_WORKERS = int(os.environ.get("SOAK_TCP_WORKERS", "4"))
UDP_WORKERS = int(os.environ.get("SOAK_UDP_WORKERS", "2"))
DNS_WORKERS = int(os.environ.get("SOAK_DNS_WORKERS", "1"))
NNODES = 5

procs = {}
stop_flag = threading.Event()
errors = []
error_total = 0
reloads_ok = 0
reloads_fail = 0
restarts = 0
restart_windows = []
restart_events = []
reload_windows = []
REQUEST_TIMEOUT_S = float(os.environ.get("SOAK_REQUEST_TIMEOUT_S", "25"))
HY2_RESTART_IDLE_TIMEOUT_S = float(os.environ.get("SOAK_HY2_RESTART_IDLE_S", "30"))

def notify_error(msg):
    global error_total
    error_total += 1
    if len(errors) < 5000:
        errors.append({"t": time.time(), "msg": msg[:500]})

def wait_tcp(host, port, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection((host, port), 0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False

def start_proc(name, cmd, log=True):
    logf = open(f"{ROOT}/{name}.log", "ab") if log else subprocess.DEVNULL
    p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT)
    procs[name] = (p, logf, cmd)
    return p

def stop_proc(name, timeout=3):
    item = procs.pop(name, None)
    if not item:
        return True
    p, lf, cmd = item
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=timeout)
        except Exception:
            p.kill(); p.wait()
    still_alive = p.poll() is None
    if lf != subprocess.DEVNULL:
        try: lf.close()
        except Exception: pass
    return not still_alive

def restart_server(name, log=True):
    global restarts
    item = procs.get(name)
    if not item:
        return
    cmd = item[2]
    t0 = time.time()
    stop_proc(name)
    time.sleep(0.3)
    start_proc(name, cmd, log=log)
    restarts += 1
    t1 = time.time()
    restart_windows.append((t0, t1))
    restart_events.append((t0, t1, name))

# --- minimal mock DNS (for redir-host if needed) ---
class MockDNS:
    def __init__(self, port):
        self.port = port; self.stop = False
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.udp.bind(("127.0.0.1", port)); self.udp.settimeout(0.2)
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM); self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind(("127.0.0.1", port)); self.tcp.listen(8); self.tcp.settimeout(0.2)
        threading.Thread(target=self._run, daemon=True).start()
    def resp(self, q):
        if len(q) < 12: return b""
        qid, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", q[:12])
        i = 12
        while i < len(q) and q[i] != 0: i += 1 + q[i]
        qend = i + 5
        question = q[12:qend]
        qtype = struct.unpack("!H", q[qend-4:qend-2])[0]
        if qtype == 1:
            return struct.pack("!HHHHHH", qid, 0x8180, 1, 1, 0, 0) + question + b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton("127.0.0.1")
        return struct.pack("!HHHHHH", qid, 0x8180, 1, 0, 0, 0) + question
    def _run(self):
        import select
        while not self.stop:
            try:
                r, _, _ = select.select([self.udp, self.tcp], [], [], 0.2)
            except Exception:
                continue
            for s in r:
                try:
                    if s is self.udp:
                        d, peer = self.udp.recvfrom(2048); self.udp.sendto(self.resp(d), peer)
                    else:
                        c, _ = self.tcp.accept(); d = c.recv(2048)
                        if len(d) >= 2:
                            ln = struct.unpack("!H", d[:2])[0]; rb = self.resp(d[2:2+ln]); c.sendall(struct.pack("!H", len(rb)) + rb)
                        c.close()
                except Exception:
                    pass
    def close(self):
        self.stop = True
        try: self.udp.close()
        except Exception: pass
        try: self.tcp.close()
        except Exception: pass

def load_nodes():
    text = open(f"{SRV}/configs/meow-client-all.yaml").read()
    _, rest = text.split("\nproxies:\n", 1)
    pp, _ = rest.split("\nrules:\n", 1)
    chunks = re.split(r"(?m)^  - name: ", pp)
    nodes = {}
    for ch in chunks[1:]:
        lines = ch.rstrip("\n").split("\n")
        name = lines[0].strip()
        nodes[name] = "  - name: " + name + "\n" + "\n".join(lines[1:]) + "\n"
    return nodes

def make_config(nodes, reload_n=0):
    # copy only needed nodes; rewrite target ports remain same (client target is 127.0.0.1:1910x)
    use = ["vless-grpc-tls", "vless-xhttp-stream-up", "vless-xhttp-packet-up", "hy2"]
    prox = "".join(nodes[n] for n in use)
    return f"""mixed-port: {MIXED}
mode: rule
log-level: warning
allow-lan: false
ipv6: false
external-controller: 127.0.0.1:{API}
profile:
  store-fake-ip: false
dns:
  enable: true
  listen: 127.0.0.1:{DNS}
  enhanced-mode: fake-ip
  fake-ip-range: 198.18.0.1/16
  nameserver:
    - 127.0.0.1:19353
proxies:
{prox}rules:
  - DOMAIN,reload-{reload_n}.soak.test,REJECT
  - DST-PORT,{TARGET_TCP_BASE + 1},vless-grpc-tls
  - DST-PORT,{TARGET_TCP_BASE + 2},vless-xhttp-stream-up
  - DST-PORT,{TARGET_TCP_BASE + 3},vless-xhttp-packet-up
  - DST-PORT,{TARGET_TCP_BASE + 4},hy2
  - DST-PORT,{TARGET_UDP_BASE + 1},hy2
  - MATCH,DIRECT
"""

def dns_query(name, qid):
    q = struct.pack("!HHHHHH", qid & 0xffff, 0x0100, 1, 0, 0, 0)
    for l in name.split("."): q += bytes([len(l)]) + l.encode()
    q += b"\x00" + struct.pack("!HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(2)
    try:
        s.sendto(q, ("127.0.0.1", DNS)); d, _ = s.recvfrom(512)
        return d[3] & 0xf
    except Exception:
        return None
    finally:
        s.close()

def sample(pid):
    out = {}
    try:
        st = open(f"/proc/{pid}/status").read()
        for k in ["VmRSS", "VmHWM", "Threads"]:
            m = re.search(rf"^{k}:\s+(\d+)", st, re.M)
            if m: out[k.lower()] = int(m.group(1))
        sm = open(f"/proc/{pid}/smaps_rollup").read()
        m = re.search(r"^Pss:\s+(\d+)", sm, re.M)
        if m: out["pss"] = int(m.group(1))
        out["fds"] = len(os.listdir(f"/proc/{pid}/fd"))
        socks = 0
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                t = os.readlink(f"/proc/{pid}/fd/{fd}")
                if t.startswith("socket:["): socks += 1
            except Exception:
                pass
        out["sockets"] = socks
        stat = open(f"/proc/{pid}/stat").read().split()
        out["utime"] = int(stat[13]); out["stime"] = int(stat[14])
    except Exception as e:
        out["err"] = str(e)
    return out

def api_put(cfg_text):
    req = urllib.request.Request(f"http://127.0.0.1:{API}/configs", data=json.dumps({"payload": cfg_text}).encode(),
                                 headers={"Content-Type": "application/json"}, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200 <= r.status < 300
    except Exception as e:
        notify_error(f"reload failed: {e}")
        return False

def run_nettool(args, timeout=30):
    try:
        r = subprocess.run([NET, *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr)
    except subprocess.TimeoutExpired:
        return 99, "TIMEOUT"

def tcp_worker(idx, stop, stats):
    """Continuous TCP test across nodes/ports, abrupt closes; runs until stop."""
    rnd = random.Random(1000 + idx)
    ports = TCP_PORTS
    while not stop.is_set():
        port = ports[rnd.randrange(len(ports))]
        mode = rnd.random()
        if mode < 0.1:
            # abrupt close during transfer via raw socket
            try:
                s = socket.create_connection(("127.0.0.1", MIXED), timeout=5)
                s.sendall(b"\x05\x01\x00"); s.recv(2)
                host = b"127.0.0.1"; p = struct.pack("!H", port)
                s.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + p)
                s.recv(10)
                s.sendall(os.urandom(8192))
                s.close()
                stats["abrupt"] += 1
            except Exception as e:
                stats["err"] += 1
            continue
        size = rnd.choice([1024, 8192, 32768, 131072])
        args = ["tcp-test", "--proxy", f"socks5://127.0.0.1:{MIXED}", "--target", f"127.0.0.1:{port}",
                "--send-size", str(size), "--seed", str(rnd.randrange(1, 100000)),
                "--write-chunk", str(rnd.choice([1024, 4096, 32768])), "--timeout", "20s"]
        if rnd.random() < 0.5:
            args += ["--bidir"]
        rc, out = run_nettool(args, timeout=25)
        if rc == 0 and "PASS" in out:
            stats["tcp_ok"] += 1; stats["tcp_bytes"] += size * 2
        else:
            stats["tcp_fail"] += 1
            notify_error(f"tcp-test port={port} rc={rc}: {out[-200:]}")
        time.sleep(0.08)

def udp_worker(idx, stop, stats):
    rnd = random.Random(2000 + idx)
    ports = UDP_PORTS
    while not stop.is_set():
        port = ports[rnd.randrange(len(ports))]
        args = ["udp-test", "--proxy", f"socks5://127.0.0.1:{MIXED}", "--target", f"127.0.0.1:{port}",
                "--count", str(rnd.choice([10, 30])), "--sizes", "64,512,1200", "--seed", str(rnd.randrange(1, 100000)),
                "--require-all", "--timeout", "5s"]
        rc, out = run_nettool(args, timeout=12)
        if rc == 0 and "PASS" in out:
            stats["udp_ok"] += 1; stats["udp_bytes"] += 20000
        else:
            stats["udp_fail"] += 1
            notify_error(f"udp-test port={port} rc={rc}: {out[-200:]}")
        time.sleep(0.08)

def dns_worker(idx, stop, stats):
    i = 0
    while not stop.is_set():
        name = f"soak-{idx}-{i}.fake.test"
        rc = dns_query(name, i)
        if rc == 0:
            stats["dns_ok"] += 1
        else:
            stats["dns_fail"] += 1
            notify_error(f"dns {name} rc={rc}")
        i += 1
        time.sleep(0.02)

def main():
    global reloads_ok, reloads_fail
    prereq = []
    if not (os.path.isfile(MEOW) and os.access(MEOW, os.X_OK)):
        prereq.append({"name": "prerequisite: meow binary", "status": BLOCKED, "detail": f"not executable: {MEOW}"})
    else:
        expected_sha = os.environ.get("MEOW_BINARY_SHA256")
        if expected_sha:
            actual = sha256_file(MEOW)
            if actual.lower() != expected_sha.lower():
                prereq.append({"name": "prerequisite: meow binary SHA-256", "status": BLOCKED,
                               "detail": f"actual={actual} expected={expected_sha}"})
    if not (os.path.isfile(NET) and os.access(NET, os.X_OK)):
        from shutil import which
        if not which(NET):
            prereq.append({"name": "prerequisite: nettool", "status": BLOCKED, "detail": f"not found: {NET}"})
    for path in (f"{SRV}/bin/xray", f"{SRV}/bin/hysteria"):
        if not os.access(path, os.X_OK):
            prereq.append({"name": f"prerequisite: {os.path.basename(path)}", "status": BLOCKED, "detail": f"not executable: {path}"})
    for path in (f"{SRV}/configs/meow-client-all.yaml", f"{SRV}/configs/xray-server.json", f"{SRV}/configs/hysteria2.yaml"):
        if not os.path.isfile(path):
            prereq.append({"name": f"prerequisite: {os.path.basename(path)}", "status": BLOCKED, "detail": f"missing: {path}"})
    if prereq:
        write_results_report(REPORT_PATH, "soak", prereq, binary=MEOW,
                             target=os.environ.get("MEOW_TARGET"), profile=os.environ.get("MEOW_PROFILE"))
        sys.exit(2)
    shutil.rmtree(ROOT)
    os.makedirs(ROOT, exist_ok=True)
    home = f"{ROOT}/home"; os.makedirs(home, exist_ok=True)
    nodes = load_nodes()
    cfg0 = make_config(nodes, 0)
    # start servers/targets
    mdns = None
    meow = None
    mlog = None
    try:
        for i in range(NNODES):
            start_proc(f"tcp-echo-{i}", [NET, "tcp-echo", "--listen", f"127.0.0.1:{TARGET_TCP_BASE+i}", "--half-close"], log=False)
        for i in range(2):
            start_proc(f"udp-echo-{i}", [NET, "udp-echo", "--listen", f"127.0.0.1:{TARGET_UDP_BASE+i}"], log=False)
        xray_cmd = [f"{SRV}/bin/xray", "run", "-c", f"{SRV}/configs/xray-server.json"]
        hy2_cmd = [f"{SRV}/bin/hysteria", "server", "--disable-update-check", "-c", f"{SRV}/configs/hysteria2.yaml"]
        start_proc("xray", xray_cmd)
        start_proc("hy2", hy2_cmd)
        mdns = MockDNS(19353)
        for _p in (10443, 10444, 10445, 10446, 10447, 10448):
            wait_tcp("127.0.0.1", _p, 15)
        time.sleep(1.5)
        dead = [name for name, (p, _, _) in procs.items() if p.poll() is not None]
        if dead:
            raise RuntimeError(f"managed helper exited during startup (port conflict or missing config): {dead}")
        with open(f"{ROOT}/config.yaml", "w") as f:
            f.write(cfg0)
        mlog = open(f"{ROOT}/meow.log", "w")
        meow = subprocess.Popen(
            [*MEOW_PREFIX, MEOW, "-d", home, "-f", f"{ROOT}/config.yaml"],
            stdout=mlog,
            stderr=subprocess.STDOUT,
        )
        ok = wait_tcp("127.0.0.1", MIXED, 15)
        print(f"soak start: meow pid={meow.pid} mixed_ok={ok} duration={DURATION}s", flush=True)
        if not ok:
            raise RuntimeError("meow mixed listener did not start")
    except Exception as exc:
        if meow is not None and meow.poll() is None:
            meow.terminate()
            try:
                meow.wait(timeout=5)
            except Exception:
                meow.kill()
                meow.wait()
        if mlog is not None:
            try:
                mlog.close()
            except Exception:
                pass
        if mdns is not None:
            mdns.close()
        cleanup_ok = True
        for name in list(procs.keys()):
            cleanup_ok = stop_proc(name) and cleanup_ok
        try:
            log_tail = open(f"{ROOT}/meow.log", errors="ignore").read()[-2000:]
        except Exception:
            log_tail = ""
        write_results_report(
            REPORT_PATH, "soak",
            [
                {"name": "startup", "status": FAIL, "detail": repr(exc)},
                {"name": "cleanup_processes", "status": PASS if cleanup_ok else FAIL,
                 "detail": f"live_spawned={sum(1 for p, _, _ in procs.values() if p.poll() is None)}"},
            ],
            binary=MEOW, target=os.environ.get("MEOW_TARGET"), profile=os.environ.get("MEOW_PROFILE"),
            metadata={"startup_error": repr(exc), "meow_log_tail": log_tail},
        )
        print("SOAK_STARTUP_FAILED", repr(exc), flush=True)
        if log_tail:
            print(log_tail, flush=True)
        sys.exit(1)
    stats = {"tcp_ok": 0, "tcp_fail": 0, "tcp_bytes": 0, "udp_ok": 0, "udp_fail": 0, "udp_bytes": 0,
             "dns_ok": 0, "dns_fail": 0, "abrupt": 0, "err": 0}
    stop = threading.Event()
    threads = []
    for i in range(TCP_WORKERS):
        t = threading.Thread(target=tcp_worker, args=(i, stop, stats), daemon=True); t.start(); threads.append(t)
    for i in range(UDP_WORKERS):
        t = threading.Thread(target=udp_worker, args=(i, stop, stats), daemon=True); t.start(); threads.append(t)
    for i in range(DNS_WORKERS):
        t = threading.Thread(target=dns_worker, args=(i, stop, stats), daemon=True); t.start(); threads.append(t)
    samples = []
    start = time.time()
    last_reload = 0.0
    last_restart = 0.0
    reload_n = 0
    cpu_prev = None
    sample_gap = float(os.environ.get(
        "SOAK_SAMPLE_S", "30" if DURATION >= 120 else str(max(3, DURATION // 2))
    ))
    try:
        while time.time() - start < DURATION:
            remaining = DURATION - (time.time() - start)
            time.sleep(max(0.0, min(sample_gap, remaining)))
            elapsed = time.time() - start
            s = sample(meow.pid)
            s["t"] = elapsed
            if "utime" in s and cpu_prev:
                dt = elapsed - cpu_prev[0]
                s["cpu_pct"] = round(((s["utime"] + s["stime"]) - (cpu_prev[1] + cpu_prev[2])) / os.sysconf("SC_CLK_TCK") / dt * 100, 1)
            if "utime" in s:
                cpu_prev = (elapsed, s["utime"], s["stime"])
            # API connections count
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{API}/connections", timeout=5) as r:
                    j = json.loads(r.read())
                s["api_connections"] = len(j.get("connections", []))
                s["api_upload"] = j.get("uploadTotal", 0)
                s["api_download"] = j.get("downloadTotal", 0)
            except Exception as e:
                s["api_err"] = str(e)[:100]
            s["stats"] = dict(stats)
            s["errors_so_far"] = len(errors)
            samples.append(s)
            with open(f"{ROOT}/samples.jsonl", "a") as f:
                f.write(json.dumps(s) + "\n")
            print(f"t={int(elapsed)}s rss={s.get('vmrss')} pss={s.get('pss')} hwm={s.get('vmhwm')} thr={s.get('threads')} fds={s.get('fds')} socks={s.get('sockets')} cpu={s.get('cpu_pct')}% stats={stats} errors={len(errors)}", flush=True)
            if meow.poll() is not None:
                notify_error(f"meow exited rc={meow.returncode}"); break
            # periodic reload every 300s (SOAK_RELOAD_S for tests)
            if elapsed - last_reload >= float(os.environ.get("SOAK_RELOAD_S", "300")):
                reload_n += 1
                cfg = make_config(nodes, reload_n)
                t0 = time.time()
                okr = api_put(cfg)
                if okr:
                    reloads_ok += 1
                    # Cold reload cancels tracked TCP flows by design; tag a
                    # short window so unexplained networking errors remain
                    # distinct from expected in-flight cancellation.
                    # Store the raw window; error_class applies the tolerance once.
                    reload_windows.append((t0, time.time()))
                else:
                    reloads_fail += 1
                last_reload = elapsed
                print(f"reload #{reload_n} ok={okr} t={int(elapsed)}", flush=True)
            # periodic server restart every 600s (SOAK_RESTART_S for tests)
            if elapsed - last_restart >= float(os.environ.get("SOAK_RESTART_S", "600")):
                restart_server("xray")
                wait_tcp("127.0.0.1", 10443, 10)
                restart_server("hy2")
                last_restart = elapsed
                print(f"server restart t={int(elapsed)}", flush=True)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=2)
        # final SIGTERM and check exit
        if meow.poll() is None:
            meow.send_signal(signal.SIGTERM)
            try:
                rc = meow.wait(timeout=10)
            except subprocess.TimeoutExpired:
                meow.kill(); rc = meow.wait()
        else:
            rc = meow.returncode
        mlog.close()
        mdns.close()
        cleanup_ok = True
        for name in list(procs.keys()):
            cleanup_ok = stop_proc(name) and cleanup_ok
        summary = {"duration_s": time.time() - start, "exit_rc": rc, "stats": stats, "reloads_ok": reloads_ok,
                   "reloads_fail": reloads_fail, "restarts": restarts, "restart_windows": restart_windows,
                   "restart_events": restart_events,
                   "reload_windows": reload_windows, "samples": len(samples),
                   "errors": errors[:100], "error_count": error_total,
                   "meow_log_tail": open(f"{ROOT}/meow.log", errors="ignore").read()[-3000:]}
        # Classify every error without dropping it: errors inside an
        # intentional restart or cold-reload window are expected transients;
        # everything else is an unexplained failure and fails the verdict.
        hy2_ports = {TARGET_TCP_BASE + 4, TARGET_UDP_BASE + 1}
        xray_ports = {TARGET_TCP_BASE + 1, TARGET_TCP_BASE + 2, TARGET_TCP_BASE + 3}

        def error_class(error):
            t = error.get("t", 0.0)
            match = re.search(r"port=(\d+)", error.get("msg", ""))
            port = int(match.group(1)) if match else None
            # Intentional server restarts: the server is down for the stop/start
            # window plus in-flight request timeouts. Hysteria2 sessions also
            # wait out the QUIC idle timeout before the cached tier detects the
            # old server connection is gone; only the restarted service's ports
            # get its recovery allowance.
            for a, b, service in restart_events:
                if a - 0.5 <= t <= b + 3.0 and (port is None):
                    return "restart_window"
                if a - 0.5 <= t <= b + REQUEST_TIMEOUT_S + 2.0:
                    if service == "xray" and port in xray_ports:
                        return "restart_window"
                if a - 0.5 <= t <= b + HY2_RESTART_IDLE_TIMEOUT_S + REQUEST_TIMEOUT_S + 2.0:
                    if service == "hy2" and port in hy2_ports:
                        return "restart_window"
            for a, b in restart_windows:
                if a - 0.5 <= t <= b + 3.0:
                    return "restart_window"
            # Cold reload cancels tracked flows; a nettool client that started
            # before the reload can report its failure up to its own timeout.
            for a, b in reload_windows:
                if a - 0.5 <= t <= b + REQUEST_TIMEOUT_S:
                    return "reload_window"
            return "unexplained"

        classified = [dict(e, class_=error_class(e)) for e in errors]
        summary["errors_classified"] = classified[:100]
        counts_by_class = {"restart_window": 0, "reload_window": 0, "unexplained": 0}
        for e in classified:
            counts_by_class[e["class_"]] += 1
        # Errors beyond the stored detail cap are never silently dropped:
        # count them as unexplained so the verdict fails closed.
        counts_by_class["unexplained"] += max(0, error_total - len(classified))
        summary["error_classes"] = counts_by_class
        summary["error_count"] = error_total

        def traffic_row(name: str, workers: int, ok: int, fail: int) -> dict:
            if workers == 0:
                return {"name": name, "status": NOT_APPLICABLE, "detail": "disabled by SOAK_*_WORKERS=0"}
            passed = ok > 0 and (fail == 0 or counts_by_class["unexplained"] == 0)
            return {
                "name": name,
                "status": PASS if passed else FAIL,
                "detail": (f"ok={ok} fail={fail} "
                           f"expected_windows={counts_by_class['restart_window'] + counts_by_class['reload_window']}"),
            }

        results = [
            {"name": "startup", "status": PASS if DURATION > 0 else FAIL, "detail": "meow mixed listener started"},
            {"name": "exit_rc", "status": PASS if rc == 0 else FAIL, "detail": f"exit_rc={rc}"},
            {"name": "reloads", "status": PASS if reloads_fail == 0 and reloads_ok > 0 else (SKIP if reloads_ok + reloads_fail == 0 else FAIL),
             "detail": f"ok={reloads_ok} fail={reloads_fail}"},
            {"name": "restart_window_errors", "status": NOT_APPLICABLE,
             "detail": f"{counts_by_class['restart_window']} transient errors during {restarts} intentional server restarts"},
            {"name": "reload_window_errors", "status": NOT_APPLICABLE,
             "detail": f"{counts_by_class['reload_window']} transient errors during {reloads_ok} cold reloads"},
            {"name": "unexplained_errors", "status": PASS if counts_by_class["unexplained"] == 0 else FAIL,
             "detail": json.dumps([e for e in classified if e["class_"] == "unexplained"][:5])[:1500]},
            traffic_row("tcp", TCP_WORKERS, stats["tcp_ok"], stats["tcp_fail"]),
            traffic_row("udp", UDP_WORKERS, stats["udp_ok"], stats["udp_fail"]),
            traffic_row("dns", DNS_WORKERS, stats["dns_ok"], stats["dns_fail"]),
            {"name": "cleanup_processes", "status": PASS if cleanup_ok else FAIL,
             "detail": f"live_spawned={sum(1 for p, _, _ in procs.values() if p.poll() is None)}"},
        ]
        metadata = {
            "duration_s": summary["duration_s"], "stats": stats, "reloads_ok": reloads_ok,
            "reloads_fail": reloads_fail, "restarts": restarts, "error_count": error_total,
            "error_classes": counts_by_class, "errors": classified[:100], "samples": len(samples),
            "restart_windows": restart_windows, "restart_events": restart_events,
            "reload_windows": reload_windows,
            "error_recovery_s": {
                "request_timeout_s": REQUEST_TIMEOUT_S,
                "hy2_restart_idle_timeout_s": HY2_RESTART_IDLE_TIMEOUT_S,
            },
            "binary_prefix": MEOW_PREFIX,
        }
        report_path = write_results_report(
            REPORT_PATH, "soak", results, binary=MEOW,
            target=os.environ.get("MEOW_TARGET"), profile=os.environ.get("MEOW_PROFILE"),
            metadata=metadata,
        )
        # Preserve the legacy top-level summary keys for existing log parsers.
        data = json.loads(open(report_path).read())
        data.update({k: v for k, v in summary.items() if k != "errors_classified"})
        data["errors_classified"] = classified[:100]
        with open(report_path, "w") as f:
            json.dump(data, f, indent=2)
        print("SOAK_SUMMARY", json.dumps({k: v for k, v in summary.items()
                                          if k not in ("errors", "meow_log_tail", "errors_classified")})[:1500], flush=True)
        if errors:
            print("FIRST_ERRORS", json.dumps(errors[:5])[:1500], flush=True)
        sys.exit(0 if all(r["status"] != FAIL for r in results) else 1)

if __name__ == "__main__":
    main()
