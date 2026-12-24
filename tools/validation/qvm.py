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

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pexpect

from validation_common import (
    HTTP_PORT,
    IMAGES_DIR,
    QEMU_DIR,
    SHARE_DIR,
    VM_ROOT,
    sha256_file,
)

SERVER_ARCH = {
    "x86_64": "x86_64",
    "aarch64": "aarch64",
    "armv7": "armv7",
    "mipsel": "mipsel",
    "mips": "mips",
}


def _gunzip(src: Path, dst: Path) -> None:
    if dst.exists() and dst.stat().st_size > 0:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with open(tmp, "wb") as f:
        subprocess.run(["gzip", "-dc", str(src)], stdout=f, stderr=subprocess.DEVNULL)
        f.flush()
        os.fsync(f.fileno())
    if tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"decompressed empty image from {src}")
    os.replace(tmp, dst)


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
        self.expected_image_sha256 = expected_image_sha256 or os.environ.get("MEOW_IMAGE_SHA256")
        self._prepare_base()
        if self.expected_image_sha256:
            if not self.base_image.is_file():
                raise RuntimeError(f"missing image for SHA check: {self.base_image}")
            actual = sha256_file(self.base_image)
            if actual.lower() != self.expected_image_sha256.lower():
                raise RuntimeError(
                    f"image SHA mismatch for {self.base_image}: got {actual}, "
                    f"expected {self.expected_image_sha256}"
                )
        if image:
            self.image = Path(image)
        elif copy_image:
            self.image = self._copy_base()
            self._owns_image = True
        else:
            self.image = self.base_image
        self.cmd = self._build_cmd()

    def _prepare_base(self) -> None:
        rel = self.release
        a = self.arch
        images = IMAGES_DIR
        if a == "x86_64":
            self.base_image = VM_ROOT / "images" / f"x86-64-{rel}.img"
            src = images / f"x86-64-{rel}-combined.img.gz"
        elif a == "aarch64":
            self.base_image = VM_ROOT / "images" / f"armsr-armv8-{rel}.img"
            self.kernel = str(images / f"armsr-armv8-{rel}-kernel.bin")
            src = images / f"armsr-armv8-{rel}-rootfs.img.gz"
        elif a == "armv7":
            self.base_image = VM_ROOT / "images" / f"armsr-armv7-{rel}.img"
            self.kernel = str(images / f"armsr-armv7-{rel}-kernel.bin")
            src = images / f"armsr-armv7-{rel}-rootfs.img.gz"
        elif a in ("mipsel", "mips"):
            endian = "le" if a == "mipsel" else "be"
            self.base_image = VM_ROOT / "images" / f"malta-{endian}-{rel}.img"
            self.kernel = str(images / f"malta-{endian}-{rel}-vmlinux.elf")
            src = images / f"malta-{endian}-{rel}-rootfs-ext4.img.gz"
        else:
            raise ValueError(f"unknown arch {a}")
        if not src.is_file():
            raise RuntimeError(
                f"missing OpenWrt image {src}; set MEOW_OPENWRT_IMAGES to the directory "
                f"holding the unpacked OpenWrt release images"
            )
        if a != "x86_64" and not Path(self.kernel).is_file():
            raise RuntimeError(f"missing OpenWrt kernel {self.kernel}")
        _gunzip(src, self.base_image)
        if not self.base_image.is_file() or self.base_image.stat().st_size == 0:
            raise RuntimeError(f"failed to prepare image {self.base_image}")

    def _copy_base(self) -> Path:
        inst_dir = VM_ROOT / "instances"
        inst_dir.mkdir(parents=True, exist_ok=True)
        dst = inst_dir / f"{self.name}.img"
        shutil.copyfile(self.base_image, dst)
        if not dst.is_file() or dst.stat().st_size != self.base_image.stat().st_size:
            raise RuntimeError(f"copy of base image failed: {dst}")
        return dst

    def _build_cmd(self) -> list[str]:
        a, mem, smp = self.arch, self.mem, self.smp
        net = "user,id=n0"
        for hp, gp in self.hostfwd:
            net += f",hostfwd=tcp:127.0.0.1:{hp}-:{gp}"
        qname = SERVER_ARCH.get(a, a)
        qemu = QEMU_DIR / f"qemu-system-{qname}"
        if not qemu.is_file():
            found = shutil.which(f"qemu-system-{qname}")
            if not found:
                raise RuntimeError(
                    f"qemu-system-{qname} not found; set MEOW_QEMU_DIR to its directory"
                )
            qemu = Path(found)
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
        self.pexpect = pexpect.spawn(
            self.cmd[0],
            self.cmd[1:],
            encoding="utf-8",
            timeout=30,
            codec_errors="replace",
        )
        self.pexpect.logfile = self.logfile
        bt = boot_timeout or self.boot_timeout
        try:
            self.pexpect.expect("Please press Enter to activate this console", timeout=bt)
        except pexpect.TIMEOUT:
            # Some images may present a login prompt instead.
            self.pexpect.expect(r"Please press Enter|login:", timeout=10)
        self.pexpect.sendline("")
        self.pexpect.expect(r"root@[^\r\n#]*#", timeout=90)
        rc, out = self.run("echo BOOT_OK", timeout=30)
        if rc != 0 or "BOOT_OK" not in out.splitlines():
            raise RuntimeError(f"{self.name}: serial command echo/RC marker failed: rc={rc} out={out[-400:]}")
        return self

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
        lines = out.replace("\r", "").split("\n")
        # Serial echo: the shell echoes the full command line with its marker;
        # drop that echoed command so assertions see only command output.
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and lines[0].strip() == full.strip():
            lines = lines[1:]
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
        SHARE_DIR.mkdir(parents=True, exist_ok=True)
        name = name or os.path.basename(path)
        dst = SHARE_DIR / name
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        dst.symlink_to(Path(path).resolve())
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

    def stop(self) -> None:
        if self.pexpect is not None:
            try:
                self.pexpect.sendline("sync; poweroff -f")
                self.pexpect.expect(pexpect.EOF, timeout=15)
            except Exception:
                try:
                    self.pexpect.close(force=True)
                except Exception:
                    pass
            else:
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
        if self._owns_image and self.image and self.image.exists():
            try:
                self.image.unlink()
            except OSError:
                pass
        self._owns_image = False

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
