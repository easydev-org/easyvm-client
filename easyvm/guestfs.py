"""easyvm.guestfs — a libguestfs-style image editor, as a GENERIC client primitive.

    from easyvm.guestfs import DiskEditor
    with DiskEditor(work="/tmp/edit", daemon="http://daemon:8080",
                    appliance_disk="/work/appl.raw", kernel="/work/microvm-bzImage",
                    append="console=ttyS0 root=/dev/vda rw") as ed:
        ed.open("/work/target.qcow2", format="qcow2")   # attached as the guest's /dev/vdb
        ed.run("mkfs.ext4 -F /dev/vdb")
        ed.run("mount /dev/vdb /mnt && echo hi > /mnt/x && umount /mnt")
        ed.close("/work/out.raw", format="raw", size_gib=128)

= WHAT IS GENERIC, AND WHAT IS NOT =====================================================

This module knows ONLY how to do the libguestfs thing: boot a caller-supplied APPLIANCE disk with a
TARGET disk attached as a second virtio-blk device, drive the guest with `qga exec`, and convert the
edited target to a raw/qcow2 file. It does NOT know which appliance to use, where its disk or kernel
comes from, or what tag a distribution publishes them under - those are the CALLER's decisions.

That split is deliberate. libguestfs is a general library; the appliance's CONTENT is supplied by the
distribution. A repository that builds Linux and BSD appliances names their disks; this module only
attaches whatever disk it is given. So `pip install easyvm-client` carries the editing CAPABILITY, and
each project decides what its appliances are.

= WHY A GUEST, AND NOT HOST TOOLS =======================================================

Editing an ext4/btrfs/UFS/ZFS image with host tools means reimplementing those filesystems (or driving
`qemu-nbd` + the host kernel). Booting an appliance that MOUNTS the target as a real disk lets the
guest's own kernel and its own `mkfs`/`mount`/`rsync` do the work - which is exactly libguestfs' reason
for existing, and it is why the appliance OS can be chosen to match the target filesystem.

= NO DAEMON OWNERSHIP HERE ==============================================================

This uses an EXISTING daemon (`daemon=`/`EASYVM_HTTP`), exactly like every other client method. It
does not start or stop the daemon - the engine's rule is "one owner of the machine, and it is the
daemon" - it only launches/stops a MACHINE on that daemon. The appliance boot and the target edit are
one `launch`, many `qga exec`s, one `stop`.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
from typing import Sequence

from .asyncvm import AsyncEasyVM

MACHINE = "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"
BOOT_BUDGET = 10 * 60
OP_TIMEOUT = 30 * 60


class GuestfsError(RuntimeError):
    """Raised when the appliance does not come up or an op fails."""


class DiskEditor:
    """Boot an appliance with a target disk on /dev/vdb; run ops in the guest; convert the result."""

    def __init__(self, work: pathlib.Path | str, *, daemon: str | None = None,
                 appliance_disk: pathlib.Path | str | None = None, kernel: pathlib.Path | str | None = None,
                 append: str = "console=ttyS0 root=/dev/vda rw",
                 machine: str = MACHINE, cpu: str = "Skylake-Client-v4",
                 mem_mib: int = 2048, smp: int = 4,
                 extra_args: Sequence[str] = (), daemon_work: str | None = None):
        self.work = pathlib.Path(work)
        self.daemon = daemon or os.environ.get("EASYVM_HTTP", "http://daemon:8080")
        self.daemon_work = daemon_work or os.environ.get("EASYVM_DAEMON_WORK", "/work")
        self.appliance_disk = pathlib.Path(appliance_disk) if appliance_disk else None
        self.kernel = pathlib.Path(kernel) if kernel else None
        self.append = append
        self.machine = machine
        self.cpu = cpu
        self.mem_mib = mem_mib
        self.smp = smp
        self.extra_args = list(extra_args)
        self.target: pathlib.Path | None = None
        self.target_fmt = "qcow2"
        self._vm: AsyncEasyVM | None = None
        self._booted = False

    # ------------------------------------------------------------------ inputs

    def open(self, source: pathlib.Path | str, *, format: str = "qcow2") -> "DiskEditor":
        """Attach the disk to EDIT as the appliance's second disk (/dev/vdb)."""
        if format not in ("qcow2", "raw", "vmdk", "vdi"):
            raise GuestfsError("unsupported source format %r" % format)
        self.target = pathlib.Path(source)
        self.target_fmt = format
        if not self.target.exists():
            raise GuestfsError("no source disk at %s" % self.target)
        return self

    # ------------------------------------------------------------------ argv

    def _argv(self) -> list[str]:
        if self.appliance_disk is None or self.kernel is None:
            raise GuestfsError("this editor needs appliance_disk and kernel to boot")
        if self.target is None:
            raise GuestfsError("call open(<target disk>) before editing")
        # THE TARGET MUST LIVE IN THE DAEMON'S WORK DIR: the argv names files RELATIVELY and qemu runs
        # there. Stage a copy if the caller's file is elsewhere; the caller keeps their original.
        target_name = self.target.name
        argv = [
            "-machine", self.machine, "-cpu", self.cpu, "-smp", str(self.smp), "-m", str(self.mem_mib),
            "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
            "-device", "virtio-serial-device",
            "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
            "-serial", "file:console.log",
            # /dev/vda - the appliance
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=appl" % self.appliance_disk.name,
            "-device", "virtio-blk-device,drive=appl",
            # /dev/vdb - the TARGET, opened with the format the caller named (not a guess)
            "-drive", "file=%s,if=none,format=%s,discard=unmap,id=target" % (target_name, self.target_fmt),
            "-device", "virtio-blk-device,drive=target",
            "-kernel", self.kernel.name,
            "-append", self.append,
        ]
        argv += self.extra_args
        return argv

    # ------------------------------------------------------------------ run

    async def _boot(self) -> None:
        work = self.work
        # STAGE THE TARGET INTO <work> so qemu (which runs in the daemon's work dir) finds it.
        staged = work / self.target.name
        if self.target.resolve() != staged.resolve():
            subprocess.run(["cp", "--sparse=always", "-f", str(self.target), str(staged)], check=True)
            self.target = staged
        self._vm = AsyncEasyVM(self.daemon, work=str(work), daemon_work=self.daemon_work)
        await self._vm.launch(disk=str(self.appliance_disk), args=self._argv(),
                              overlay=False, timeout_sec=BOOT_BUDGET)
        await self._wait_console(work / "console.log", "login:", BOOT_BUDGET)
        await self._wait_qga()
        self._booted = True

    async def _wait_console(self, console: pathlib.Path, marker: str, budget: int) -> None:
        import time
        deadline = time.time() + budget
        while time.time() < deadline:
            try:
                text = console.read_text(errors="replace")
            except FileNotFoundError:
                text = ""
            if marker in text:
                return
            await asyncio.sleep(2)
        tail = console.read_text(errors="replace")[-1000:] if console.exists() else "(no console)"
        raise GuestfsError("the appliance never printed %r:\n%s" % (marker, tail))

    async def _wait_qga(self) -> None:
        import time
        deadline = time.time() + 180
        while time.time() < deadline:
            try:
                await self._vm.qga("ping", timeout=10)
                return
            except Exception:  # noqa: BLE001
                await asyncio.sleep(3)
        raise GuestfsError("the guest agent never answered `ping`")

    async def arun(self, line: str, *, timeout: int = OP_TIMEOUT) -> "tuple[int, str]":
        """Run ONE shell line in the appliance (root, `sh -c <line>`). Returns (status, output)."""
        if not self._booted:
            raise GuestfsError("boot the editor first (use `with` or `await aboot()`)")
        res = await self._vm.qga(line, timeout=timeout)
        return int(getattr(res, "status", 0)), getattr(res, "output", "") or ""

    async def aclose(self, output: pathlib.Path | str, *, format: str = "raw",
                     size_gib: int | None = None, zstd: bool = False) -> pathlib.Path:
        if self._booted:
            try:
                await self._vm.qga("exec systemctl poweroff || poweroff", timeout=15)
            except Exception:  # noqa: BLE001
                pass
            try:
                await self._vm.stop()
            except Exception:  # noqa: BLE001
                pass
        self._booted = False
        return _convert(self.target, output, self.target_fmt, format=format,
                        size_gib=size_gib, zstd=zstd)

    # ------------------------------------------------------------------ sync surface

    def run(self, line: str, *, timeout: int = OP_TIMEOUT) -> "tuple[int, str]":
        return _run(self.arun(line, timeout=timeout))

    def close(self, output: pathlib.Path | str, *, format: str = "raw",
              size_gib: int | None = None, zstd: bool = False) -> pathlib.Path:
        return _run(self.aclose(output, format=format, size_gib=size_gib, zstd=zstd))

    def __enter__(self) -> "DiskEditor":
        _run(self._boot())
        return self

    def __exit__(self, *exc) -> None:
        if self._booted and self._vm is not None:
            try:
                _run(self._vm.stop())
            except Exception:  # noqa: BLE001
                pass


# = helpers: one event loop for the sync surface, and the qemu-img conversion =============

def _run(coro):
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            raise GuestfsError("the sync DiskEditor methods cannot be used inside a running loop; "
                               "use the `a*` coroutines")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


def _convert(src: pathlib.Path, output, src_fmt: str, *, format: str,
             size_gib: int | None, zstd: bool) -> pathlib.Path:
    """`qemu-img convert` the edited target to raw (sparse) or qcow2, optionally zstd."""
    out = pathlib.Path(output)
    if format not in ("raw", "qcow2"):
        raise GuestfsError("output format must be raw or qcow2, got %r" % format)
    if format == "raw":
        tmp = out.with_suffix(out.suffix + ".tmp")
        subprocess.run(["qemu-img", "convert", "-f", src_fmt, "-O", "raw", "-S", "0",
                        str(src), str(tmp)], check=True)
        tmp.rename(out)
        if size_gib:
            subprocess.run(["truncate", "-s", "%dG" % size_gib, str(out)], check=True)
    else:
        subprocess.run(["qemu-img", "convert", "-f", src_fmt, "-O", "qcow2", "-c",
                        str(src), str(out)], check=True)
    if zstd:
        packed = out.with_name(out.name + ".zst")
        subprocess.run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(out)], check=True)
        out.unlink()
        return packed
    return out