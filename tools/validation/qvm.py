#!/usr/bin/env python3
"""QEMU system-mode OpenWrt guest helper for the validation harness.

All images, writable overlays and logs live outside the repository:
  MEOW_OPENWRT_IMAGES  directory containing OpenWrt <arch>-<release> images
                       (default: $MEOW_VALIDATION_ROOT/images)
  MEOW_VM_ROOT         writable overlay/root disk directory
  MEOW_SHARE_DIR       host directory exposed to the guest over slirp HTTP
  MEOW_QEMU_DIR        directory containing qemu-system-<arch>
  MEOW_HTTP_PORT       host HTTP port for guest downloads (default 18080)

Run with no arguments for a small interactive smoke test.
"""
from __future__ import annotations

import atexit
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from pathlib import Path

import pexpect

from validation_common import (
    HTTP_PORT,
    IMAGES_DIR,
    QEMU_DIR,
    SHARE_DIR,
    VM_ROOT,
    publish_share,
    sha256_file,
)

SERVER_ARCH = {
    "x86_64": "x86_64",
    "aarch64": "aarch64",
    "armv7": "arm",
    "mipsel": "mipsel",
    "mips": "mips",
}


class PrerequisiteError(RuntimeError):
    """Missing host prerequisites (image, kernel, QEMU binary, SHA pin)."""


_ACTIVE_VMS: "weakref.WeakSet[VM]" = weakref.WeakSet()
_SIGNAL_HANDLERS_INSTALLED = False


def _cleanup_active_vms() -> None:
    for vm in list(_ACTIVE_VMS):
        try:
            vm.cleanup_immediately()
        except Exception:
            pass


def _install_signal_handlers() -> None:
    global _SIGNAL_HANDLERS_INSTALLED
    if _SIGNAL_HANDLERS_INSTALLED or threading.current_thread() is not threading.main_thread():
        return

    def handler(signum: int, _frame: object) -> None:
        _cleanup_active_vms()
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(sig) in (signal.SIG_DFL, None):
            signal.signal(sig, handler)
    _SIGNAL_HANDLERS_INSTALLED = True


atexit.register(_cleanup_active_vms)


def _image_spec(arch: str, release: str) -> tuple[Path, Path, Path | None]:
    """Return (decompressed base path, source image.gz, optional kernel)."""
    images = IMAGES_DIR
    if arch == "x86_64":
        return (
            VM_ROOT / "images" / f"x86-64-{release}.img",
            images / f"x86-64-{release}-combined.img.gz",
            None,
        )
    if arch == "aarch64":
        return (
            VM_ROOT / "images" / f"armsr-armv8-{release}.img",
            images / f"armsr-armv8-{release}-rootfs.img.gz",
            images / f"armsr-armv8-{release}-kernel.bin",
        )
    if arch == "armv7":
        return (
            VM_ROOT / "images" / f"armsr-armv7-{release}.img",
            images / f"armsr-armv7-{release}-rootfs.img.gz",
            images / f"armsr-armv7-{release}-kernel.bin",
        )
    if arch in ("mipsel", "mips"):
        endian = "le" if arch == "mipsel" else "be"
        return (
            VM_ROOT / "images" / f"malta-{endian}-{release}.img",
            images / f"malta-{endian}-{release}-rootfs-ext4.img.gz",
            images / f"malta-{endian}-{release}-vmlinux.elf",
        )
    raise ValueError(f"unknown arch {arch}")


def _find_qemu(arch: str) -> Path:
    qname = SERVER_ARCH.get(arch, arch)
    qemu = QEMU_DIR / f"qemu-system-{qname}"
    if qemu.is_file():
        return qemu
    found = shutil.which(f"qemu-system-{qname}")
    if found:
        return Path(found)
    raise PrerequisiteError(
        f"qemu-system-{qname} not found; set MEOW_QEMU_DIR to its directory"
    )


def validate_prerequisites(arch: str, release: str) -> list[str]:
    """Return human-readable missing prerequisites without touching images."""
    missing: list[str] = []
    try:
        _base, src, kernel = _image_spec(arch, release)
    except ValueError as exc:
        return [str(exc)]
    if not src.is_file():
        missing.append(
            f"missing OpenWrt image {src}; set MEOW_OPENWRT_IMAGES to the directory "
            "holding the unpacked OpenWrt release images"
        )
    if kernel is not None and not kernel.is_file():
        missing.append(f"missing OpenWrt kernel {kernel}")
    try:
        _find_qemu(arch)
    except PrerequisiteError as exc:
        missing.append(str(exc))
    return missing


def _gunzip(src: Path, dst: Path) -> None:
    if dst.exists() and dst.stat().st_size > 0:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            result = subprocess.run(
                ["gzip", "-dc", str(src)],
                stdout=f,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            f.flush()
            os.fsync(f.fileno())
        if result.returncode != 0:
            raise PrerequisiteError(
                f"gzip -dc {src} failed with rc={result.returncode}"
            )
        if tmp.stat().st_size == 0:
            raise PrerequisiteError(f"decompressed empty image from {src}")
        os.replace(tmp, dst)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _strip_ansi(s: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", s)


class VM:
    def __init__(
        self,
        arch: str = "x86_64",
        release: str = "24.10.5",
        mem: int = 256,
        smp: int = 2,
        name: str | None = None,
        image: str | None = None,
        copy_image: bool = True,
        hostfwd: list[tuple[int, int]] | None = None,
        extra_args: list[str] | None = None,
        log_dir: str | None = None,
        prompt_timeout: int = 180,
        boot_timeout: int = 180,
        expected_image_sha256: str | None = None,
    ):
        self.arch = arch
        self.release = release
        self.mem = mem
        self.smp = smp
        self.name = name or f"{arch}-{release}-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        self.log_dir = Path(log_dir) if log_dir else VM_ROOT / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        VM_ROOT.mkdir(parents=True, exist_ok=True)
        self.pexpect = None
        self.logfile = None
        self._marker_n = 0
        self.extra_args = extra_args or []
        self.hostfwd = hostfwd or []
        self.prompt_timeout = prompt_timeout
        self.boot_timeout = boot_timeout
        self.image: Path | None = None
        self.base_image: Path | None = None
        self._owns_image = False
        self.started = False
        self.expected_image_sha256 = expected_image_sha256 or os.environ.get("MEOW_IMAGE_SHA256")
        self._prepare_base()
        try:
            if self.expected_image_sha256:
                if not self.base_image.is_file():
                    raise PrerequisiteError(f"missing image for SHA check: {self.base_image}")
                actual = sha256_file(self.base_image)
                if actual.lower() != self.expected_image_sha256.lower():
                    raise PrerequisiteError(
                        f"image SHA mismatch for {self.base_image}: got {actual}, "
                        f"expected {self.expected_image_sha256}"
                    )
            if image:
                self.image = Path(image).expanduser()
            elif copy_image:
                self.image = self._copy_base()
                self._owns_image = True
            else:
                self.image = self.base_image
            self.cmd = self._build_cmd()
        except Exception:
            self._remove_owned_image()
            raise

    def _prepare_base(self) -> None:
        base, src, kernel = _image_spec(self.arch, self.release)
        self.base_image = base
        if kernel is not None:
            self.kernel = str(kernel)
            if not kernel.is_file():
                raise PrerequisiteError(f"missing OpenWrt kernel {kernel}")
        if not src.is_file():
            raise PrerequisiteError(
                f"missing OpenWrt image {src}; set MEOW_OPENWRT_IMAGES to the directory "
                f"holding the unpacked OpenWrt release images"
            )
        _gunzip(src, self.base_image)
        if not self.base_image.is_file() or self.base_image.stat().st_size == 0:
            raise PrerequisiteError(f"failed to prepare image {self.base_image}")

    def _copy_base(self) -> Path:
        inst_dir = VM_ROOT / "instances"
        inst_dir.mkdir(parents=True, exist_ok=True)
        dst = inst_dir / f"{self.name}.img"
        try:
            shutil.copyfile(self.base_image, dst)
            if not dst.is_file() or dst.stat().st_size != self.base_image.stat().st_size:
                raise RuntimeError(f"copy of base image failed: {dst}")
        except Exception:
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return dst

    def _build_cmd(self) -> list[str]:
        a, mem, smp = self.arch, self.mem, self.smp
        net = "user,id=n0"
        for hp, gp in self.hostfwd:
            net += f",hostfwd=tcp:127.0.0.1:{hp}-:{gp}"
        qemu = _find_qemu(a)
        args = [str(qemu)]
        if a == "x86_64":
            args += [
                "-M", "pc", "-cpu", "max", "-m", f"{mem}M", "-smp", str(smp),
                "-drive", f"file={self.image},format=raw,if=virtio",
                "-netdev", net, "-device", "virtio-net-pci,netdev=n0",
            ]
        elif a in ("aarch64", "armv7"):
            cpu = "cortex-a53" if a == "aarch64" else "cortex-a15"
            args += [
                "-M", "virt", "-cpu", cpu, "-m", f"{mem}M", "-smp", str(smp),
                "-kernel", self.kernel,
                "-drive", f"file={self.image},format=raw,if=virtio",
                "-append", "root=/dev/vda rootwait console=ttyAMA0",
                "-netdev", net, "-device", "e1000e,netdev=n0",
            ]
        elif a in ("mipsel", "mips"):
            args += [
                "-M", "malta", "-cpu", "24Kc", "-m", f"{mem}M", "-smp", str(smp),
                "-kernel", self.kernel,
                "-drive", f"file={self.image},format=raw,if=ide",
                "-append", "root=/dev/sda rootwait console=ttyS0",
                "-netdev", net, "-device", "pcnet,netdev=n0",
            ]
        else:
            raise ValueError(f"unknown arch {a}")
        args += ["-display", "none", "-monitor", "none", "-serial", "stdio", "-no-reboot"]
        args += self.extra_args
        return args

    def start(self, boot_timeout: int | None = None) -> "VM":
        log_path = self.log_dir / f"{self.name}.log"
        self.logfile = open(log_path, "w")
        _install_signal_handlers()
        try:
            self.pexpect = pexpect.spawn(
                self.cmd[0],
                self.cmd[1:],
                encoding="utf-8",
                timeout=30,
                codec_errors="replace",
            )
            self.pexpect.logfile = self.logfile
            _ACTIVE_VMS.add(self)
            bt = boot_timeout or self.boot_timeout
            try:
                self.pexpect.expect("Please press Enter to activate this console", timeout=bt)
            except pexpect.TIMEOUT:
                # Some images may present a login prompt instead.
                self.pexpect.expect(r"Please press Enter|login:", timeout=10)
            self.pexpect.sendline("")
            self.pexpect.expect(r"root@[^\r\n#]*#", timeout=90)
            # Disable guest serial echo: long lines wrap on the pty and would
            # otherwise leak fragments of the command line into command output,
            # producing false positives in marker checks.
            self.pexpect.sendline("stty -echo")
            self.pexpect.expect(r"root@[^\r\n#]*#", timeout=30)
            rc, out = self.run("echo BOOT_OK", timeout=30)
            lines = [line.strip() for line in out.replace("\r", "").splitlines()]
            if rc != 0 or "BOOT_OK" not in lines:
                raise RuntimeError(f"{self.name}: serial command echo/RC marker failed: rc={rc} out={out[-400:]}")
            self.started = True
            return self
        except Exception:
            self.stop()
            raise

    def cmd_simple(self, line: str, timeout: int = 60) -> str:
        """Send a command and wait for the prompt (no RC marker)."""
        self.pexpect.sendline(line)
        self.pexpect.expect(r"root@[^\r\n#]*#", timeout=timeout)
        return _strip_ansi(self.pexpect.before)

    def run(self, line: str, timeout: int = 60, quiet: bool = False) -> tuple[int, str]:
        """Run a shell command and return (rc, output) via a unique serial marker."""
        self._marker_n += 1
        mark = f"__QVM_RC{self._marker_n}__"
        full = f"{line}; echo {mark}$?{mark}"
        self.pexpect.sendline(full)
        self.pexpect.expect(re.escape(mark) + r"(\d+)" + re.escape(mark), timeout=timeout)
        rc = int(self.pexpect.match.group(1))
        out = _strip_ansi(self.pexpect.before)
        # Consume the trailing prompt so the next command starts cleanly.
        try:
            self.pexpect.expect(r"root@[^\r\n#]*#", timeout=15)
        except pexpect.TIMEOUT:
            pass
        # Serial echo: the shell may echo the full command line (often wrapped
        # by the pty at ~80 columns); strip that leading echo while tolerating
        # inserted CR/LF so assertions see only command output.
        def strip_echo(text: str, command: str) -> str:
            # QEMU/serial may emit the command twice (host and guest echo) and
            # wrap long lines with CR/LF inserted at arbitrary character
            # boundaries; strip every leading copy while tolerating those.
            i = 0
            matched_any = False
            while True:
                start = i
                while i < len(text) and text[i] in " \t\r\n":
                    i += 1
                j = 0
                pos = i
                while pos < len(text) and j < len(command):
                    if text[pos] == command[j]:
                        pos += 1
                        j += 1
                    elif text[pos] in "\r\n":
                        pos += 1
                    else:
                        break
                if j != len(command):
                    i = start
                    break
                matched_any = True
                i = pos
            if not matched_any:
                return text
            while i < len(text) and text[i] in " \t\r\n":
                i += 1
            return text[i:]

        out = strip_echo(out, full)
        lines = out.replace("\r", "").split("\n")
        while lines and not lines[0].strip():
            lines.pop(0)
        text = "\n".join(lines)
        if quiet:
            return rc, text
        return rc, text

    def wait_net(self, timeout: int = 150) -> tuple[int, str]:
        rc, out = self.run(
            f"i=0; while [ $i -lt {timeout} ] && [ ! -e /sys/class/net/br-lan ]; do sleep 1; i=$((i+1)); done; "
            "test -e /sys/class/net/br-lan && echo NET_UP || echo NET_DOWN",
            timeout=timeout + 30,
        )
        if "NET_UP" not in [l.strip() for l in out.splitlines()]:
            raise RuntimeError(f"{self.name}: br-lan did not appear: {out[-500:]}")
        rc, out = self.run(
            "ip addr flush dev br-lan; ip addr add 10.0.2.15/24 dev br-lan; "
            "ip link set br-lan up; ip route add default via 10.0.2.2; "
            "echo 'nameserver 10.0.2.3' > /tmp/resolv.conf; rm -f /etc/resolv.conf; cp /tmp/resolv.conf /etc/resolv.conf",
            timeout=30,
        )
        return rc, out

    def publish(self, path: str, name: str | None = None) -> str:
        """Symlink a host file into the shared HTTP dir; return guest URL."""
        name = name or os.path.basename(path)
        publish_share(path, name)
        return f"http://10.0.2.2:{HTTP_PORT}/{name}"

    def wget(self, host_path: str, guest_path: str, name: str | None = None, timeout: int = 120) -> tuple[int, str]:
        url = self.publish(host_path, name)
        return self.run(f"wget -qO '{guest_path}' '{url}'; echo DL_RC=$?", timeout=timeout)

    def wait_port(self, guest_host: str, guest_port: int, timeout: int = 30) -> bool:
        rc, out = self.run(
            f"i=0; while [ $i -lt {timeout} ]; do "
            f"nc -z {guest_host} {guest_port} 2>/dev/null && break; sleep 1; i=$((i+1)); done; "
            f"nc -z {guest_host} {guest_port} 2>/dev/null && echo PORT_UP || echo PORT_DOWN",
            timeout=timeout + 15,
        )
        return "PORT_UP" in out

    def _remove_owned_image(self) -> None:
        if self._owns_image and self.image and self.image.exists():
            try:
                self.image.unlink()
            except OSError:
                pass
        self._owns_image = False

    def cleanup_immediately(self) -> None:
        if self.pexpect is not None:
            try:
                self.pexpect.terminate(force=True)
            except Exception:
                pass
            try:
                self.pexpect.close(force=True)
            except Exception:
                pass
            self.pexpect = None
        if self.logfile is not None:
            try:
                self.logfile.close()
            except Exception:
                pass
            self.logfile = None
        self._remove_owned_image()
        self.started = False
        _ACTIVE_VMS.discard(self)

    def stop(self) -> None:
        if self.pexpect is not None:
            try:
                if self.started:
                    self.pexpect.sendline("sync; poweroff -f")
                    self.pexpect.expect(pexpect.EOF, timeout=15)
                else:
                    self.pexpect.terminate(force=True)
            except Exception:
                try:
                    self.pexpect.terminate(force=True)
                except Exception:
                    pass
            try:
                self.pexpect.close(force=True)
            except Exception:
                pass
            self.pexpect = None
        if self.logfile is not None:
            try:
                self.logfile.close()
            except Exception:
                pass
            self.logfile = None
        self._remove_owned_image()
        self.started = False
        _ACTIVE_VMS.discard(self)

    def __enter__(self) -> "VM":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


if __name__ == "__main__":
    arch = sys.argv[1] if len(sys.argv) > 1 else "x86_64"
    rel = sys.argv[2] if len(sys.argv) > 2 else "24.10.5"
    mem = int(sys.argv[3]) if len(sys.argv) > 3 else 256
    with VM(arch, rel, mem=mem) as vm:
        vm.wait_net()
        for command in (
            "cat /etc/openwrt_release",
            "uname -a",
            "ip addr show br-lan",
        ):
            rc, out = vm.run(command)
            print("###", command, "rc=", rc)
            print(out)
