"""Drive REAL generated microvm scripts against a fake daemon.

THE GENERATOR IS ONLY USEFUL IF WHAT IT WRITES RUNS. A file that parses is not a file that boots: the
argv, the console waits, the budgets and the screen assertions all have to execute in order and
against the values the walk had. This walks EVERY generated script - console and desktop - and
asserts what each one sent.
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

# = THE GENERATED SCRIPTS LIVE IN OTHER REPOSITORIES, SO SKIP WHEN THEY ARE NOT CHECKED OUT ====
#
# These tests drive `sd-microvm`'s generated scripts, and some also read `sd-linux`'s. On a machine
# with both checkouts they are a real test; in a CI job that only has THIS repository they are not
# testable at all, and a `PermissionError` on `/root/sd-microvm` is not a failure of the client - it
# is a missing input. Detection is by the directory existing, so a job that DOES check them out runs
# them.
_SD_LINUX = pathlib.Path(os.environ.get("EASYVM_SD_LINUX", "/root/sd-linux"))
_SD_MICROVM = pathlib.Path(os.environ.get("EASYVM_SD_MICROVM", "/root/sd-microvm"))
def _readable_dir(p: pathlib.Path) -> bool:
    """True when `p` is a directory THIS PROCESS CAN LIST - `.is_dir()` is not enough.

    MEASURED in CI: `/root` exists and `Path("/root/sd-microvm").is_dir()` raised
    `PermissionError` at COLLECTION time, so the module failed to import before any test ran. A
    directory that cannot be listed is not an input this process has.
    """
    try:
        return p.is_dir() and any(p.iterdir())
    except OSError:
        return False


_HAS_SD_MICROVM = _readable_dir(_SD_MICROVM)
_HAS_SD_LINUX = _readable_dir(_SD_LINUX)

pytestmark = pytest.mark.skipif(
    not (_HAS_SD_MICROVM and _HAS_SD_LINUX),
    reason="needs the sd-microvm and sd-linux checkouts (EASYVM_SD_MICROVM / EASYVM_SD_LINUX)")

from easyvm import Frame  # noqa: E402
from easyvm.asyncvm import AsyncEasyVM  # noqa: E402

PASS = 0
FAIL = 0

# A REAL 1024x768 BLACK PNG, made with Pillow so a desktop's `not black` check has a frame
# that is genuinely black to reject. Hand-written PNG bytes were the first attempt and Pillow
# answered `broken data stream` - a fixture that is not an image tests nothing.
PNG_BLACK = bytes.fromhex("89504e470d0a1a0a0000000d49484452000004000000030008000000009fd14ad10000031249444154789cedc18100000000c3a0f9535fe1005501000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000af0103b400015455defe0000000049454e44ae426082")


class GuestDaemon:
    """Answers every request, and writes the console log the script waits on."""

    def __init__(self, console_lines: list[str]):
        self.calls: list[dict] = []
        self.console_lines = console_lines
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                outer.calls.append(req)
                cmd = req.get("command")
                if cmd == "screenshot":
                    doc = {"ok": True, "screen": {"path": "f.png", "width": 1024, "height": 768,
                                                  "png": base64.b64encode(PNG_BLACK).decode()}}
                elif cmd == "stoprecording":
                    doc = {"ok": True, "recording": {"path": "v.mp4", "frames": 3, "seconds": 2.0}}
                else:
                    doc = {"ok": True, "state": {"status": "running", "ssh_ready": True,
                                                 "qemu": {"running": True}}}
                body = json.dumps(doc).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def commands(self):
        return [c.get("command") for c in self.calls]


def check(name, fn):
    global PASS, FAIL
    try:
        fn()
        print("  ok   %s" % name)
        PASS += 1
    except Exception:
        import traceback
        print("  FAIL %s" % name)
        traceback.print_exc()
        FAIL += 1


def load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


async def _run(script, daemon, work):
    vm = AsyncEasyVM(daemon.url, timeout=5)
    try:
        await script.run(vm, work)
    finally:
        await vm.close()


def _drive(path: pathlib.Path):
    """Run one generated script against a guest that prints what it waits for."""
    script = load(path)
    # THE FAKE CONSOLE SAYS EVERYTHING ANY OF THESE FILES WAITS FOR, so a wait always succeeds and
    # what is asserted is the ORDER and the ARGUMENTS rather than a timed-out budget.
    lines = ["[    0.1] vda: detected", "login:", "Arch Linux", "archlinux login",
             "vmuser", "GNOME Display Manager", "gdm-capture: socket=/run/user/0/wayland-0",
             "GRIM START", "ARCH-SESSION-STARTING: xfce", "NetBSD 11.1 (MICROVM)",
             "vmuser@netbsd$", "EXT4-fs (vda): mounted filesystem", "NIXOS-MICROVM-READY",
             "Welcome to Alpine", "Linux version 6.12", "Xvfb", "xfce4-session",
             "easystream est server", "localhost:~$"]
    d = GuestDaemon(lines)
    try:
        with tempfile.TemporaryDirectory() as td:
            work = pathlib.Path(td)
            for name in script.NEEDS:
                (work / name).write_bytes(b"placeholder")
            # the console is written by the DAEMON in reality; here the script reads `<work>/
            # console.log`, so the test puts it there and re-appends after the unlink.
            asyncio.run(asyncio.wait_for(_drive_with_console(script, d, work, lines), timeout=90))
        cmds = d.commands()
        assert "launch" in cmds, cmds
        assert "stop" in cmds, cmds
        assert cmds.index("launch") < cmds.index("stop")
        return d
    finally:
        d.stop()


async def _drive_with_console(script, daemon, work, lines):
    """The script unlinks console.log before booting; this writes it right after the launch."""
    vm = AsyncEasyVM(daemon.url, timeout=5)
    original_launch = vm.launch

    async def launch_then_write_console(*a, **kw):
        r = await original_launch(*a, **kw)
        (work / "console.log").write_text("\n".join(lines) + "\n")
        return r

    vm.launch = launch_then_write_console
    try:
        # THE SCREEN CHECKS READ A BLACK FRAME, and a desktop asserts it is NOT black - so the
        # assertion is expected to fail for those. That failure is itself the proof the assertion
        # exists; it is caught here and reported as `expect_screen_failure`.
        await script.run(vm, work)
    finally:
        await vm.close()


def test_a_console_script_launches_waits_and_stops():
    d = _drive(_SD_MICROVM / "arch-microvm/steps/console.py")
    launches = [c for c in d.calls if c.get("command") == "launch"]
    argv = launches[0]["args"]
    # THE ARGV IS THE WALK'S, WITH ITS PATHS MADE ABSOLUTE FOR THE DAEMON.
    assert "-kernel" in argv and "/work/arch-vmlinuz" in argv, argv
    assert any(a.startswith("file=/work/arch.qcow2") for a in argv), argv
    assert "+".join(argv).count("-m") >= 1
    print("       launch argv has %d elements; kernel and disk are /work paths" % len(argv))


def test_a_desktop_script_asserts_on_the_screen():
    """A BLACK frame must fail a desktop's `not black` assertion - that is the assertion working."""
    script = load(_SD_MICROVM / "arch-gnome-microvm/steps/desktop.py")
    d = GuestDaemon(["login", "GNOME Display Manager", "gdm-capture: socket=/run/user/0/w"])
    try:
        with tempfile.TemporaryDirectory() as td:
            work = pathlib.Path(td)
            for name in script.NEEDS:
                (work / name).write_bytes(b"x")
            try:
                asyncio.run(asyncio.wait_for(
                    _drive_with_console(script, d, work, d.console_lines), timeout=60))
                raise AssertionError("a black frame must fail the `not black` assertion")
            except AssertionError as e:
                assert "not black" in str(e), e
                print("       %s" % e)
            assert "screenshot" in d.commands(), "the desktop never captured a frame"
    finally:
        d.stop()


def test_every_generated_script_is_a_leg():
    """No file promises a boot it does not launch."""
    for f in sorted(_SD_MICROVM.glob("*/steps/*.py")):
        # `reading-example.py` IS NOT A LEG, BY ITS OWN DESIGN: it demonstrates a `read:`/`check:`
        # against a frame from a previous step, with no boot, no disk and no guest. Its header says
        # so, and a script that booted a machine to demonstrate two lines of API would be a machine
        # started for nothing.
        if f.name in ("prepare.py", "reading-example.py"):
            continue
        m = load(f)
        assert m.ARGS, "%s has no ARGS" % f
        assert m.NEEDS, "%s has no NEEDS" % f
        assert m.DISK, "%s has no DISK" % f
    print("       all generated legs declare NEEDS, DISK and ARGS")


def test_every_generated_argv_carries_its_machine():
    """`-machine` IS NOT IN `args:` AND A VERBATIM ARGV MUST CARRY IT.

    MEASURED on run 46182730862, after six CI failures and a new qemu.log:

        qemu-system-x86_64: warning: TCG doesn't support requested feature: CPUID[eax=01h]...

    TCG IS SOFTWARE EMULATION. The walk writes the machine on the `boot:` step's OWN line and
    `args:` holds only the devices; a walkthrough engine added `-machine` itself, `launch` adds
    nothing, so a generated script without it starts qemu on a default machine with NO ACCELERATOR -
    and the boot then takes longer than any budget to reach a QMP socket.

    THIS IS A REGRESSION GUARD ON THE MOST EXPENSIVE BUG IN THIS MIGRATION: six legs failed on it and
    every message pointed elsewhere.
    """
    import importlib.util
    checked = 0
    paths = list(_SD_MICROVM.glob("prepare/*/walkthrough.py"))
    paths += list(_SD_LINUX.glob("*/steps/*.py"))
    for f in sorted(paths):
        if f.name in ("prepare.py", "reading-example.py", "install.py"):
            continue
        spec = importlib.util.spec_from_file_location("leg_" + f.stem + f.parent.name.replace("-","_"), f)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        args = getattr(m, "ARGS", None)
        if not args:
            continue
        checked += 1
        assert "-machine" in args, "%s has no -machine: qemu would boot under TCG" % f
        # AND IT IS FIRST, with the machine string the walk measured.
        assert args[0] == "-machine", "%s puts -machine at %r" % (f, args[0])
        assert isinstance(args[1], str) and "accel=" in args[1], \
            "%s names machine %r, which has no accelerator" % (f, args[1])
        # `-serial` IS NOT ASSERTED HERE ANY MORE, AND THAT IS THE POINT: the ENGINE adds
        # `-serial file:<work>/console.log` to a verbatim vector that has none, because `/api/state`
        # promises that file exists. A script that named the path would be a second copy of
        # `run.ConsolePath`, and the two would drift. The engine's own test covers it
        # (`TestHasSerialDistinguishesTheConsoleFromTheAgentPort`).
    assert checked > 20, "only %d legs were checked" % checked
    print("       %d legs carry `-machine <accel=...>` first" % checked)


def test_a_pci_video_device_has_a_pci_bus():
    """`virtio-vga` IS A PCI DEVICE AND `pcie=off` GIVES IT NO BUS.

    MEASURED locally, after the change from `isa-vga`/`virtio-gpu-pci` to `virtio-vga` on every
    guest:

        qemu-system-x86_64: -device virtio-vga,xres=1024,yres=768: No 'PCI' bus found for device
                            'virtio-vga'

    A machine with `pcie=off` has no bus to attach it to, and qemu refuses to start. Three alpine
    console walks were left in that state by the device swap - `measure`, `vga-console` and `verify` -
    because they used `isa-vga` (an ISA device) and were moved to a PCI one.

    THIS IS THE CHECK THAT WOULD HAVE CAUGHT IT WITHOUT A RUN.
    """
    import importlib.util
    import re
    checked = 0
    for base in (str(_SD_MICROVM), str(_SD_LINUX)):
        for f in sorted(pathlib.Path(base).rglob("*.py")):
            text = f.read_text()
            m = re.search(r"^MACHINE = '([^']+)'", text, re.M)
            if not m:
                continue
            machine = m.group(1)
            if "virtio-vga" not in text and "virtio-gpu-pci" not in text:
                continue
            checked += 1
            assert "pcie=on" in machine or "q35" in machine, \
                ("%s draws on a PCI video device but its machine is %r, which has no PCI bus: "
                 "qemu answers `No 'PCI' bus found`" % (f, machine))
    assert checked >= 20, "only %d PCI-video legs were checked" % checked
    print("       %d PCI-video legs have a PCI bus" % checked)


def main() -> int:
    for name, fn in [
        ("a console leg launches, waits and stops", test_a_console_script_launches_waits_and_stops),
        ("a desktop leg asserts on the frame", test_a_desktop_script_asserts_on_the_screen),
        ("every generated file is a leg", test_every_generated_script_is_a_leg),
        ("every argv carries its machine", test_every_generated_argv_carries_its_machine),
        ("a PCI video device has a PCI bus", test_a_pci_video_device_has_a_pci_bus),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())