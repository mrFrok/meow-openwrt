#!/usr/bin/env python3
"""QEMU user-mode functional matrix across arches/profiles with real local servers.

Paths and third-party servers are supplied via environment variables
(MEOW_RELEASE_DIST, MEOW_HARNESS_SERVERS, MEOW_TOOLS_DIR, MEOW_WORK_ROOT).
TCG is slower than hardware; scale timeouts explicitly with
MEOW_TCG_TIMEOUT_SCALE instead of hiding timeouts.
"""
import os, re, sys, time, socket, struct, subprocess, threading, json, shutil, urllib.request, urllib.error, signal
from validation_common import (
    WORK_ROOT, SERVERS_DIR, RELEASE_DIST, REPO_ROOT, VERSION, PASS, FAIL, BLOCKED, SKIP,
    NOT_APPLICABLE, tool, sha256_file, write_results_report, cli_report_path,
)

DIST = os.path.expanduser(os.environ.get("MEOW_RELEASE_DIST", str(RELEASE_DIST)))
SRV = os.path.expanduser(os.environ.get("MEOW_HARNESS_SERVERS", str(SERVERS_DIR)))
NET = tool("nettool-linux-amd64")
WORK = os.path.expanduser(os.environ.get("MEOW_QEMU_WORK", os.path.join(str(WORK_ROOT), "qemu-user-work")))
TIMEOUT_SCALE = float(os.environ.get("MEOW_TCG_TIMEOUT_SCALE", "1.0"))
os.makedirs(WORK, exist_ok=True)

def scaled(value):
    return max(1.0, value * TIMEOUT_SCALE)

def scaled_timeout_arg(seconds):
    return f"{max(1, int(round(seconds * TIMEOUT_SCALE)))}s"

PORT_MIXED = 18200
PORT_API = 19100
PORT_DNS = 18253
MOCK_DNS_PORT = 19253
TARGET_HTTP = 19090
TARGET_TCP = 19091
TARGET_UDP = 19092

RUNNERS = {
    "aarch64": ["qemu-aarch64", "-cpu", "cortex-a53"],
    "armv7": ["qemu-arm", "-cpu", "cortex-a15"],
    "armv7-a9": ["qemu-arm", "-cpu", "cortex-a9"],
    "armv7-sf": ["qemu-arm", "-cpu", "cortex-a9"],  # QEMU vfp=off leaves HWCAP_NEON set; no-NEON path is tested via qemu_arm_nofpu.py
    "mipsel": ["qemu-mipsel", "-cpu", "24Kc"],
    "mips": ["qemu-mips", "-cpu", "24Kc"],
}

procs = []
res = []
def start_bg(name, cmd, log=True):
    lf = open(f"{WORK}/qemu-user-{name}.log", "wb") if log else subprocess.DEVNULL
    p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT)
    procs.append((p, lf))
    return p

def stop_bg():
    ok = True
    for p, lf in procs:
        if p.poll() is None:
            p.terminate()
            try: p.wait(timeout=3)
            except Exception: p.kill(); p.wait()
        if p.poll() is None:
            ok = False
        if lf != subprocess.DEVNULL:
            try: lf.close()
            except Exception: pass
    procs.clear()
    return ok

def wait_tcp(host, port, timeout=10):
    end = time.time() + scaled(timeout)
    while time.time() < end:
        try:
            with socket.create_connection((host, port), 0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False

# ---- minimal mock DNS server (UDP + TCP) ----
class MockDNS:
    def __init__(self, port):
        self.port = port
        self.stop = False
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.udp.bind(("127.0.0.1", port))
        self.udp.settimeout(0.2)
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind(("127.0.0.1", port))
        self.tcp.listen(16)
        self.tcp.settimeout(0.2)
        self.queries = []
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()
    def response(self, q):
        if len(q) < 12: return b""
        qid, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", q[:12])
        # find end of question
        i = 12
        while i < len(q) and q[i] != 0:
            i += 1 + q[i]
        if i >= len(q): return b""
        qend = i + 5
        question = q[12:qend]
        qtype = struct.unpack("!H", q[qend-4:qend-2])[0]
        name_parts = []
        j = 12
        while q[j] != 0:
            l = q[j]; name_parts.append(q[j+1:j+1+l].decode(errors="ignore")); j += 1 + l
        name = ".".join(name_parts)
        self.queries.append((name, qtype))
        hdr = struct.pack("!HHHHHH", qid, 0x8180 | (flags & 0x0100), 1, 0, 0, 0)
        if qtype == 1:
            hdr = struct.pack("!HHHHHH", qid, 0x8180 | (flags & 0x0100), 1, 1, 0, 0)
            ans = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton("127.0.0.1")
            return hdr + question + ans
        return hdr + question
    def _run(self):
        import select
        while not self.stop:
            try:
                r, _, _ = select.select([self.udp, self.tcp], [], [], 0.2)
            except Exception:
                continue
            for s in r:
                if s is self.udp:
                    try:
                        data, peer = self.udp.recvfrom(2048)
                        self.udp.sendto(self.response(data), peer)
                    except Exception:
                        pass
                else:
                    try:
                        c, _ = self.tcp.accept()
                        data = c.recv(2048)
                        if data:
                            if len(data) >= 2:
                                ln = struct.unpack("!H", data[:2])[0]
                                q = data[2:2+ln]
                                resp = self.response(q)
                                c.sendall(struct.pack("!H", len(resp)) + resp)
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
    proxies_part, _ = rest.split("\nrules:\n", 1)
    chunks = re.split(r"(?m)^  - name: ", proxies_part)
    nodes = {}
    for ch in chunks[1:]:
        lines = ch.rstrip("\n").split("\n")
        name = lines[0].strip()
        nodes[name] = "  - name: " + name + "\n" + "\n".join(lines[1:]) + "\n"
    return nodes

def dns_query(port, name, qid=0x1234, timeout=2.0):
    q = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for l in name.split("."):
        q += bytes([len(l)]) + l.encode()
    q += b"\x00" + struct.pack("!HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(scaled(timeout))
    try:
        s.sendto(q, ("127.0.0.1", port))
        data, _ = s.recvfrom(512)
        rcode = data[3] & 0xf
        an = struct.unpack("!H", data[6:8])[0]
        # use answer section parse simple
        i = 12
        while data[i] != 0: i += 1 + data[i]
        i += 5
        ip = None
        if an:
            if data[i] & 0xc0 == 0xc0:
                i += 2
            else:
                while data[i] != 0: i += 1 + data[i]
                i += 1
            typ, cls, ttl, rdlen = struct.unpack("!HHIH", data[i:i+10])
            if typ == 1 and rdlen == 4:
                ip = socket.inet_ntoa(data[i+10:i+14])
        return rcode, an, ip
    except Exception as e:
        return None, 0, str(e)
    finally:
        s.close()

def nettool(*args, timeout=40):
    try:
        r = subprocess.run([NET, *args], capture_output=True, text=True, timeout=scaled(timeout))
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return 99, "TIMEOUT"

def record(name, ok, detail="", profile=None, arch=None, group="core", status=None):
    status = status or (PASS if ok else FAIL)
    ok = status == PASS
    res.append({"arch": arch, "profile": profile, "group": group, "name": name,
                "ok": ok, "status": status, "detail": detail[:1500]})
    print(f"[{status}] {arch}/{profile}/{group}/{name}: {detail.splitlines()[-1] if detail else ''}", flush=True)

def write_file(path, text):
    with open(path, "w") as f:
        f.write(text)

class MeowProc:
    def __init__(self, arch, profile, home, cfg, tag):
        self.arch = arch; self.profile = profile
        self.home = home; self.cfg = cfg; self.tag = tag
        self.log = f"{home}/{tag}.log"
        self.p = None
    def binary(self):
        return f"{DIST}/meow-{self.profile}-{self.arch}"
    def runner(self):
        return RUNNERS[self.arch] + [self.binary()]
    def validate(self):
        r = subprocess.run(self.runner() + ["-d", self.home, "-f", self.cfg, "-t"], capture_output=True, text=True, timeout=scaled(60))
        return r.returncode, (r.stdout + r.stderr)
    def start(self, wait_port=PORT_MIXED, timeout=12):
        os.makedirs(self.home, exist_ok=True)
        self.lf = open(self.log, "w")
        env = dict(os.environ)
        env["RUST_LOG"] = "warn"
        self.p = subprocess.Popen(self.runner() + ["-d", self.home, "-f", self.cfg], stdout=self.lf, stderr=subprocess.STDOUT, env=env)
        if wait_port:
            end = time.time() + scaled(timeout)
            while time.time() < end:
                if self.p.poll() is not None:
                    return False
                try:
                    with socket.create_connection(("127.0.0.1", wait_port), 0.2):
                        return True
                except OSError:
                    time.sleep(0.05)
            return False
        return True
    def stop(self, sig=signal.SIGTERM):
        rc = None
        if self.p is not None:
            if self.p.poll() is None:
                self.p.send_signal(sig)
                try:
                    rc = self.p.wait(timeout=scaled(10))
                except subprocess.TimeoutExpired:
                    self.p.kill(); rc = self.p.wait()
            else:
                rc = self.p.returncode
            try: self.lf.close()
            except Exception: pass
        return rc
    def logtail(self, n=500):
        try:
            return open(self.log, errors="ignore").read()[-n:]
        except Exception:
            return ""

def make_base_config(rule_line, name="x", extra=""):
    prox = f"proxies:\n{rule_line}\n" if rule_line else ""
    return f"""mixed-port: {PORT_MIXED}
mode: rule
log-level: warning
allow-lan: false
ipv6: false
external-controller: 127.0.0.1:{PORT_API}
dns:
  enable: true
  listen: 127.0.0.1:{PORT_DNS}
  enhanced-mode: redir-host
  nameserver:
    - 127.0.0.1:{MOCK_DNS_PORT}
{extra}
{prox}rules:
  - MATCH,DIRECT
"""

def test_core(arch, profile):
    binary = f"{DIST}/meow-{profile}-{arch}"
    ok_bin = os.path.exists(binary)
    if not ok_bin:
        record("binary_present", False, binary, arch=arch, profile=profile, status=BLOCKED); return
    r = subprocess.run(RUNNERS[arch] + [binary, "-v"], capture_output=True, text=True, timeout=scaled(30))
    record("version", r.returncode == 0 and f"Meow Meta {VERSION}" in (r.stdout + r.stderr), (r.stdout+r.stderr)[-120:], arch=arch, profile=profile)
    home = f"{WORK}/{arch}-{profile}-core"
    shutil.rmtree(home, ignore_errors=True)
    cfg = f"{WORK}/{arch}-{profile}-core.yaml"
    write_file(cfg, make_base_config("", extra=""))
    # invalid config
    bad = f"{WORK}/{arch}-{profile}-bad.yaml"
    write_file(bad, "mixed-port: not-a-port\nbogus: true\n")
    r = subprocess.run(RUNNERS[arch] + [binary, "-d", home, "-f", bad, "-t"], capture_output=True, text=True, timeout=scaled(60))
    record("invalid_config_rejected", r.returncode != 0, (r.stdout+r.stderr)[-160:], arch=arch, profile=profile)
    m = MeowProc(arch, profile, home, cfg, "core")
    try:
        if not m.start():
            record("start_mixed", False, m.logtail(), arch=arch, profile=profile); return
        record("start_mixed", True, "mixed+api up", arch=arch, profile=profile)
        # HTTP proxy origin
        rc, out = nettool("http-client", "--proxy", f"http://127.0.0.1:{PORT_MIXED}",
                          "--url", f"http://127.0.0.1:{TARGET_HTTP}/data?size=20000&seed=42", "--timeout", scaled_timeout_arg(20))
        record("http_proxy", rc == 0 and "PASS" in out, out[-220:], arch=arch, profile=profile)
        # SOCKS TCP bidir
        rc, out = nettool("tcp-test", "--proxy", f"socks5://127.0.0.1:{PORT_MIXED}",
                          "--target", f"127.0.0.1:{TARGET_TCP}", "--send-size", "65536", "--seed", "42",
                          "--bidir", "--timeout", scaled_timeout_arg(20))
        record("socks_tcp", rc == 0 and "PASS" in out, out[-220:], arch=arch, profile=profile)
        # UDP relay
        rc, out = nettool("udp-test", "--proxy", f"socks5://127.0.0.1:{PORT_MIXED}",
                          "--target", f"127.0.0.1:{TARGET_UDP}", "--count", "10", "--sizes", "64,512,1200",
                          "--seed", "42", "--require-all", "--timeout", scaled_timeout_arg(6))
        record("socks_udp", rc == 0 and "PASS" in out, out[-220:], arch=arch, profile=profile)
        # DNS
        rc, out = nettool("dns-query", "--server", f"127.0.0.1:{PORT_DNS}", "--name", "direct.demo.test",
                          "--type", "A", "--proto", "udp", "--repeat", "2", "--timeout", scaled_timeout_arg(5))
        record("dns_udp", rc == 0 and "PASS" in out, out[-200:], arch=arch, profile=profile)
        rc, out = nettool("dns-query", "--server", f"127.0.0.1:{PORT_DNS}", "--name", "direct.demo.test",
                          "--type", "A", "--proto", "tcp", "--repeat", "1", "--timeout", scaled_timeout_arg(5))
        record("dns_tcp", rc == 0 and "PASS" in out, out[-200:], arch=arch, profile=profile)
        # API + reload
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT_API}/version", timeout=scaled(5)) as resp:
                body = resp.read().decode()
            record("api_version", VERSION in body, body[-120:], arch=arch, profile=profile)
            payload = {"mixed-port": PORT_MIXED, "mode": "rule", "log-level": "warning", "allow-lan": False,
                       "ipv6": False, "external-controller": f"127.0.0.1:{PORT_API}",
                       "dns": {"enable": True, "listen": f"127.0.0.1:{PORT_DNS}", "enhanced-mode": "redir-host",
                               "nameserver": [f"127.0.0.1:{MOCK_DNS_PORT}"]},
                       "rules": ["DOMAIN,reload.demo.test,REJECT", "MATCH,DIRECT"]}
            body_yaml = ""
            for k, v in payload.items():
                if k == "dns":
                    body_yaml += "dns:\n  enable: true\n  listen: 127.0.0.1:%d\n  enhanced-mode: redir-host\n  nameserver:\n    - 127.0.0.1:%d\n" % (PORT_DNS, MOCK_DNS_PORT)
                elif k == "rules":
                    body_yaml += "rules:\n  - DOMAIN,reload.demo.test,REJECT\n  - MATCH,DIRECT\n"
                elif isinstance(v, bool):
                    body_yaml += f"{k}: {'true' if v else 'false'}\n"
                else:
                    body_yaml += f"{k}: {v}\n"
            req = urllib.request.Request(f"http://127.0.0.1:{PORT_API}/configs",
                                         data=json.dumps({"payload": body_yaml}).encode(),
                                         headers={"Content-Type": "application/json"}, method="PUT")
            with urllib.request.urlopen(req, timeout=scaled(10)) as resp:
                rcput = resp.status
            record("api_reload_put", rcput in (200, 204), f"status={rcput}", arch=arch, profile=profile)
            rc, out = nettool("tcp-test", "--proxy", f"socks5://127.0.0.1:{PORT_MIXED}",
                              "--target", f"127.0.0.1:{TARGET_TCP}", "--send-size", "4096", "--seed", "7", "--timeout", scaled_timeout_arg(15))
            record("after_reload_tcp", rc == 0 and "PASS" in out, out[-200:], arch=arch, profile=profile)
        except Exception as e:
            record("api_reload", False, repr(e), arch=arch, profile=profile)
        # stop & verify cleanup
        rc = m.stop()
        record("sigterm_exit", rc == 0, f"rc={rc}", arch=arch, profile=profile)
        # port must be free
        s = socket.socket(); s.settimeout(1); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        free = True
        try:
            s.bind(("127.0.0.1", PORT_MIXED))
        except OSError:
            free = False
        s.close()
        record("port_released", free, "", arch=arch, profile=profile)
    finally:
        if m.p and m.p.poll() is None:
            m.stop()
    # Persistent FileStore test
    home2 = f"{WORK}/{arch}-{profile}-file"
    shutil.rmtree(home2, ignore_errors=True)
    cfg2 = f"{WORK}/{arch}-{profile}-file.yaml"
    write_file(cfg2, f"""mixed-port: {PORT_MIXED}
mode: rule
log-level: warning
ipv6: false
profile:
  store-fake-ip: true
dns:
  enable: true
  listen: 127.0.0.1:{PORT_DNS}
  enhanced-mode: fake-ip
  fake-ip-range: 198.18.0.1/16
  nameserver:
    - 127.0.0.1:{MOCK_DNS_PORT}
rules:
  - MATCH,DIRECT
""")
    m2 = MeowProc(arch, profile, home2, cfg2, "file1")
    try:
        if not m2.start(wait_port=PORT_MIXED):
            record("filestore_start", False, m2.logtail(), arch=arch, profile=profile); return
        # wait dns
        ip1 = None
        for _ in range(30):
            rc_, an, ip = dns_query(PORT_DNS, "persist.qemu.test")
            if rc_ == 0 and ip:
                ip1 = ip; break
            time.sleep(0.1)
        ok = ip1 is not None and ip1.startswith("198.18.")
        record("fakeip_answer", ok, f"ip={ip1}", arch=arch, profile=profile)
        rcstop = m2.stop()
        fpath = f"{home2}/fakeip-v4.json"
        content = ""
        try: content = open(fpath).read()
        except Exception: pass
        record("filestore_flush_on_sigterm", rcstop == 0 and "persist.qemu.test" in content, f"rc={rcstop} file={content[:160]}", arch=arch, profile=profile)
        m3 = MeowProc(arch, profile, home2, cfg2, "file2")
        try:
            if not m3.start(wait_port=PORT_MIXED):
                record("filestore_restart", False, m3.logtail(), arch=arch, profile=profile); return
            ip2 = None
            for _ in range(30):
                rc_, an, ip = dns_query(PORT_DNS, "persist.qemu.test")
                if rc_ == 0 and ip:
                    ip2 = ip; break
                time.sleep(0.1)
            record("filestore_persist_restart", ip2 == ip1 and ip2 is not None, f"{ip1}->{ip2}", arch=arch, profile=profile)
            rc3 = m3.stop()
            record("filestore_sigterm2", rc3 == 0, f"rc={rc3}", arch=arch, profile=profile)
        finally:
            if m3.p and m3.p.poll() is None: m3.stop()
    finally:
        if m2.p and m2.p.poll() is None: m2.stop()

def test_nodes(arch, profile, nodes, node_names):
    for nname in node_names:
        if nname not in nodes:
            record("node_exists", False, nname, arch=arch, profile=profile, group="node", status=BLOCKED); continue
        home = f"{WORK}/{arch}-{profile}-{nname}"
        shutil.rmtree(home, ignore_errors=True)
        cfg = f"{WORK}/{arch}-{profile}-{nname}.yaml"
        text = f"""mixed-port: {PORT_MIXED}
mode: rule
log-level: warning
allow-lan: false
ipv6: false
external-controller: 127.0.0.1:{PORT_API}
proxies:
{nodes[nname]}rules:
  - MATCH,{nname}
"""
        write_file(cfg, text)
        m = MeowProc(arch, profile, home, cfg, f"node-{nname}")
        rc, vout = m.validate()
        if rc != 0:
            record(f"node_{nname}_validate", False, vout[-400:], arch=arch, profile=profile, group="node"); continue
        try:
            if not m.start(wait_port=PORT_MIXED, timeout=15):
                record(f"node_{nname}_start", False, m.logtail(), arch=arch, profile=profile, group="node"); continue
            size = "131072" if ("grpc" in nname or "xhttp" in nname or "vless" in nname) else "65536"
            rc1, out1 = nettool("tcp-test", "--proxy", f"socks5://127.0.0.1:{PORT_MIXED}",
                                "--target", f"127.0.0.1:{TARGET_TCP}", "--send-size", size, "--seed", "42",
                                "--bidir", "--timeout", scaled_timeout_arg(30), timeout=40)
            ok1 = rc1 == 0 and "PASS" in out1
            record(f"node_{nname}_tcp", ok1, out1[-250:], arch=arch, profile=profile, group="node")
            rc2, out2 = nettool("udp-test", "--proxy", f"socks5://127.0.0.1:{PORT_MIXED}",
                                "--target", f"127.0.0.1:{TARGET_UDP}", "--count", "5", "--sizes", "64,512",
                                "--seed", "42", "--require-all", "--timeout", scaled_timeout_arg(5), timeout=20)
            ok2 = rc2 == 0 and "PASS" in out2
            record(f"node_{nname}_udp", ok2, out2[-250:], arch=arch, profile=profile, group="node")
        finally:
            rcstop = m.stop()
            if rcstop not in (0, None):
                record(f"node_{nname}_exit", False, f"rc={rcstop} {m.logtail()}", arch=arch, profile=profile, group="node")

def main():
    arches = sys.argv[1].split(",") if len(sys.argv) > 1 else ["aarch64","armv7","armv7-a9","armv7-sf","mipsel","mips"]
    profiles = sys.argv[2].split(",") if len(sys.argv) > 2 else ["tiny","lightweight","full"]
    report_path = os.environ.get(
        "MEOW_REPORT", os.path.join(WORK, "qemu-user-matrix-" + "_".join(arches) + ".json")
    )
    missing = []
    for arch in arches:
        if arch not in RUNNERS:
            missing.append(("prerequisite: runner " + arch, BLOCKED, "unknown arch"))
            continue
        exe = RUNNERS[arch][0]
        if shutil.which(exe) is None:
            missing.append((f"prerequisite: {exe}", BLOCKED, f"{exe} not on PATH"))
    if not (os.path.isfile(NET) and os.access(NET, os.X_OK)):
        missing.append(("prerequisite: nettool", BLOCKED, f"not executable: {NET}"))
    for path in (
        f"{SRV}/bin/xray", f"{SRV}/bin/sing-box", f"{SRV}/bin/ssserver", f"{SRV}/bin/hysteria",
        f"{SRV}/configs/xray-server.json", f"{SRV}/configs/sing-box-server.json",
        f"{SRV}/configs/ssserver.json", f"{SRV}/configs/hysteria2.yaml",
        f"{SRV}/configs/hysteria2-salamander.yaml", f"{SRV}/configs/hysteria2-gecko.yaml",
        f"{SRV}/configs/meow-client-all.yaml",
    ):
        if not os.path.exists(path):
            missing.append((f"prerequisite: {os.path.basename(path)}", BLOCKED, f"missing: {path}"))
    for arch in arches:
        for profile in profiles:
            binary = f"{DIST}/meow-{profile}-{arch}"
            if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
                missing.append((f"prerequisite: binary {arch}/{profile}", BLOCKED,
                                f"not executable: {binary}"))
    if missing:
        entries = [{"name": n, "status": s, "detail": d} for n, s, d in missing]
        write_results_report(report_path, "qemu-user-matrix", entries,
                             metadata={"arches": arches, "profiles": profiles})
        sys.exit(2)
    mdns = None
    cleanup_ok = True
    try:
        # start targets
        start_bg("http-origin", [NET, "http-origin", "--listen", f"127.0.0.1:{TARGET_HTTP}"], log=False)
        start_bg("tcp-echo", [NET, "tcp-echo", "--listen", f"127.0.0.1:{TARGET_TCP}", "--half-close"], log=False)
        start_bg("udp-echo", [NET, "udp-echo", "--listen", f"127.0.0.1:{TARGET_UDP}"], log=False)
        start_bg("xray", [f"{SRV}/bin/xray", "run", "-c", f"{SRV}/configs/xray-server.json"])
        start_bg("singbox", [f"{SRV}/bin/sing-box", "run", "-c", f"{SRV}/configs/sing-box-server.json"])
        start_bg("ssserver", [f"{SRV}/bin/ssserver", "-c", f"{SRV}/configs/ssserver.json"])
        start_bg("hy2", [f"{SRV}/bin/hysteria", "server", "--disable-update-check", "-c", f"{SRV}/configs/hysteria2.yaml"])
        start_bg("hy2-salamander", [f"{SRV}/bin/hysteria", "server", "--disable-update-check", "-c", f"{SRV}/configs/hysteria2-salamander.yaml"])
        start_bg("hy2-gecko", [f"{SRV}/bin/hysteria", "server", "--disable-update-check", "-c", f"{SRV}/configs/hysteria2-gecko.yaml"])
        wait_tcp("127.0.0.1", TARGET_HTTP, 5)
        wait_tcp("127.0.0.1", TARGET_TCP, 5)
        wait_tcp("127.0.0.1", 10443, 10)
        wait_tcp("127.0.0.1", 28443, 10)
        wait_tcp("127.0.0.1", 18388, 10)
        time.sleep(1.5)
        mdns = MockDNS(MOCK_DNS_PORT)
        nodes = load_nodes()
        tiny_nodes = ["vless-grpc-tls", "vless-xhttp-stream-up", "vless-xhttp-packet-up", "trojan-tls", "hy2"]
        light_nodes = tiny_nodes + ["ss-aead", "vmess-tcp", "anytls"]
        full_nodes = [n for n in nodes if n != "wireguard"]
        for arch in arches:
            for profile in profiles:
                print(f"===== {arch} / {profile} =====", flush=True)
                test_core(arch, profile)
                if profile == "tiny":
                    test_nodes(arch, profile, nodes, tiny_nodes)
                elif profile == "lightweight":
                    test_nodes(arch, profile, nodes, light_nodes)
                elif profile == "full":
                    test_nodes(arch, profile, nodes, full_nodes)
    except Exception as exc:
        record("harness_exception", False, repr(exc), group="harness")
    finally:
        if mdns is not None:
            mdns.close()
        cleanup_ok = stop_bg()
    record("cleanup_processes", cleanup_ok, f"live_spawned={len(procs)}", group="harness", status=PASS if cleanup_ok else FAIL)
    fails = [r for r in res if r["status"] == FAIL]
    blocked = [r for r in res if r["status"] == BLOCKED]
    print(f"\nSUMMARY PASS={len(res)-len(fails)-len(blocked)} FAIL={len(fails)} BLOCKED={len(blocked)} total={len(res)}", flush=True)
    from collections import Counter
    c = Counter((r["arch"], r["profile"], r["status"]) for r in res)
    for a in arches:
        for p in profiles:
            print(f"{a}/{p}: pass={c[(a,p,PASS)]} fail={c[(a,p,FAIL)]} blocked={c[(a,p,BLOCKED)]}")
    report = write_results_report(
        report_path, "qemu-user-matrix", res,
        metadata={"arches": arches, "profiles": profiles, "timeout_scale": TIMEOUT_SCALE,
                  "release_dist": DIST, "servers": SRV},
    )
    if fails:
        for r in fails:
            print("FAILED", r["arch"], r["profile"], r["group"], r["name"], r["detail"][-300:].replace("\n", " | "), flush=True)
        sys.exit(1)
    if blocked:
        for r in blocked:
            print("BLOCKED", r["name"], r["detail"][-300:], flush=True)
        sys.exit(2)

if __name__ == "__main__":
    main()
