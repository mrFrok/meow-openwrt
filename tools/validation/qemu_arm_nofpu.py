#!/usr/bin/env python3
"""Run an ARM binary under qemu-arm with vfp/neon disabled and AT_HWCAP_NEON
cleared before guest startup (openQEMU 11.2 still advertises bit 12 when
vfp=off), so BoringSSL/ring select their non-NEON paths like on BCM4708.

Transparent wrapper: guest stdio is inherited, signals are forwarded to qemu,
exit status mirrors the guest.
"""
import os, socket, subprocess, sys, time, signal, ctypes, errno

QEMU_ARM = os.environ.get("QEMU_ARM_BIN", "qemu-arm")
CPU = "cortex-a9,vfp=off"

def cksum(s: str) -> int:
    return sum(s.encode()) & 0xff

class RSP:
    def __init__(self, sock):
        self.s = sock
        self.buf = b""
    def send(self, payload: str, wait_ack=True):
        self.s.sendall(f"${payload}#{cksum(payload):02x}".encode())
        if wait_ack:
            while True:
                b = self.s.recv(1)
                if not b: raise EOFError
                if b == b"+": return
                if b == b"-": raise RuntimeError("rsp nack")
    def recv(self) -> str:
        while True:
            b = self.s.recv(1)
            if not b: raise EOFError
            if b == b"$": break
        out = bytearray()
        while True:
            b = self.s.recv(1)
            if not b: raise EOFError
            if b == b"#": break
            out += b
        cs = self.s.recv(2)
        self.s.sendall(b"+")
        return out.decode("ascii", "replace")

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p

def set_pdeathsig():
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except Exception:
        pass

def patch_auxv(rsp):
    rsp.send("?")
    stop = rsp.recv()
    if not stop.startswith("T"):
        raise RuntimeError(f"unexpected stop {stop!r}")
    rsp.send("g")
    g = rsp.recv()
    if len(g) < 16 * 8:
        raise RuntimeError("short g packet")
    vals = [int.from_bytes(bytes.fromhex(g[i*8:(i+1)*8]), "little")
            for i in range(len(g)//8)]
    sp = vals[13]
    def r32(a):
        rsp.send(f"m{a:x},4")
        r = rsp.recv()
        if len(r) != 8 or r.startswith("E"):
            raise RuntimeError(f"read {a:x}: {r!r}")
        return int.from_bytes(bytes.fromhex(r), "little")
    def w32(a, v):
        rsp.send(f"M{a:x},4:{v.to_bytes(4, 'little').hex()}")
        r = rsp.recv()
        if r != "OK":
            raise RuntimeError(f"write {a:x}: {r!r}")
    argc = r32(sp)
    q = sp + 4 + (argc + 1) * 4
    while r32(q) != 0:
        q += 4
    q += 4
    while r32(q) != 0:
        q += 4
    q += 4
    for _ in range(256):
        k = r32(q)
        if k == 0:
            break
        if k == 16:  # AT_HWCAP
            v = r32(q + 4)
            w32(q + 4, v & ~(1 << 12))  # clear HWCAP_NEON
            break
        q += 8

def main():
    guest = sys.argv[1:]
    if not guest:
        print("usage: qemu_arm_nofpu.py <guest-binary> [args...]", file=sys.stderr)
        return 2
    proc = None
    sock = None
    last_err = None
    for attempt in range(5):
        port = free_port()
        cmd = [QEMU_ARM, "-cpu", CPU, "-g", str(port)] + guest
        proc = subprocess.Popen(cmd, preexec_fn=set_pdeathsig)
        try:
            end = time.time() + 3
            while True:
                try:
                    sock = socket.create_connection(("127.0.0.1", port), timeout=0.5)
                    break
                except OSError as e:
                    if proc.poll() is not None:
                        raise RuntimeError(f"qemu exited early rc={proc.returncode}")
                    if time.time() > end:
                        raise
                    time.sleep(0.02)
            break
        except Exception as e:
            last_err = e
            if proc.poll() is None:
                proc.kill(); proc.wait()
            sock = None
    if sock is None:
        print(f"qemu_arm_nofpu: connect failed: {last_err}", file=sys.stderr)
        return 125
    sock.settimeout(None)

    stop_req = {"sig": None}
    def forward(signum, _frame):
        stop_req["sig"] = signum
        try:
            if proc.poll() is None:
                proc.send_signal(signum)
        except Exception:
            pass
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, forward)

    rc = 125
    try:
        sock.settimeout(10)
        rsp = RSP(sock)
        patch_auxv(rsp)
        sock.settimeout(None)
        rsp.send("c")
        # Wait for target stop/exit packet while forwarding signals.
        while True:
            r = rsp.recv()
            if r.startswith("W"):
                try:
                    rc = int(r[1:3], 16)
                except Exception:
                    rc = 0
                # qemu exits after its W packet is acked
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill(); proc.wait()
                break
            elif r.startswith("X"):
                try:
                    rc = 128 + int(r[1:3], 16)
                except Exception:
                    rc = 1
                proc.kill(); proc.wait()
                break
            elif r.startswith("S") or r.startswith("T"):
                sig = 4
                try:
                    sig = int(r[1:3], 16)
                except Exception:
                    pass
                proc.kill(); proc.wait()
                rc = 128 + sig
                break
            # ignore other notifications (O, etc.) and keep reading
    except (EOFError, BrokenPipeError):
        try:
            rc = proc.wait(timeout=5)
        except Exception:
            proc.kill(); proc.wait()
            rc = 125
    finally:
        try:
            sock.close()
        except Exception:
            pass
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=2)
            except Exception:
                proc.kill(); proc.wait()
    return rc

if __name__ == "__main__":
    sys.exit(main())
