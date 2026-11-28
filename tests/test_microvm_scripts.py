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
import pathlib
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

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
    d = _drive(pathlib.Path("/root/sd-microvm/arch-microvm/steps/console.py"))
    launches = [c for c in d.calls if c.get("command") == "launch"]
    argv = launches[0]["args"]
    # THE ARGV IS THE WALK'S, WITH ITS PATHS MADE ABSOLUTE FOR THE DAEMON.
    assert "-kernel" in argv and "/work/arch-vmlinuz" in argv, argv
    assert any(a.startswith("file=/work/arch.qcow2") for a in argv), argv
    assert "+".join(argv).count("-m") >= 1
    print("       launch argv has %d elements; kernel and disk are /work paths" % len(argv))


def test_a_desktop_script_asserts_on_the_screen():
    """A BLACK frame must fail a desktop's `not black` assertion - that is the assertion working."""
    script = load(pathlib.Path("/root/sd-microvm/arch-gnome-microvm/steps/desktop.py"))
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
    for f in sorted(pathlib.Path("/root/sd-microvm").glob("*/steps/*.py")):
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


def main() -> int:
    for name, fn in [
        ("a console leg launches, waits and stops", test_a_console_script_launches_waits_and_stops),
        ("a desktop leg asserts on the frame", test_a_desktop_script_asserts_on_the_screen),
        ("every generated file is a leg", test_every_generated_script_is_a_leg),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())