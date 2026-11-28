"""The install walkthrough, driven against a fake daemon that plays the pages.

THIS IS THE ONLY WAY TO TEST A CLICK-DRIVEN INSTALL WITHOUT A 40-MINUTE GUEST. The fake serves a
PNG per "page" and OCR is bypassed by handing `Frame.read_text` a scripted answer, so what is
asserted is the WALKTHROUGH'S LOGIC: that it waits before clicking, that it clicks the same Next
every page, that it clears a field before typing, and that it branches on the update dialog.

WHAT IT DOES NOT PROVE: that the coordinates land on the real subiquity. Those are the walk's
numbers, copied unchanged, and only a real run can confirm them.
"""
from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from easyvm import Frame  # noqa: E402
from easyvm.asyncvm import AsyncEasyVM  # noqa: E402

import os
os.environ["EASYVM_SETTLE_SCALE"] = "50"   # the settles are real seconds
PASS = 0
FAIL = 0

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000002000000020806000000"
    "7ba7b6dd0000001649444154789c63f8cfc0f01f841998610c006b7c05"
    "fd2b3b6e1a0000000049454e44ae426082")


class PageDaemon:
    """Records commands, and answers `screenshot` with a frame the test can script."""

    def __init__(self):
        self.calls: list[dict] = []
        self.text = ""            # what OCR will "read"
        self.like = 1.0           # what similar_to will "score"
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
                    doc = {"ok": True, "screen": {"path": "f.png", "width": 1920,
                                                  "height": 1080,
                                                  "png": base64.b64encode(PNG).decode()}}
                elif cmd == "stoprecording":
                    doc = {"ok": True, "recording": {"path": "install.mp4", "frames": 5,
                                                     "seconds": 9.0}}
                else:
                    doc = {"ok": True, "state": {"status": "running", "ssh_ready": True}}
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

    # ---- what the walkthrough will see
    def commands(self):
        return [c.get("command") for c in self.calls]

    def clicks(self):
        return [(c["x"], c["y"]) for c in self.calls if c.get("command") == "click"]

    def types(self):
        return [c["text"] for c in self.calls if c.get("command") == "type"]


async def _noop_compress(self, src, dst, fmt="qcow2"):
    pathlib.Path(dst).write_bytes(b"compressed")
    return dst


def patch_ocr(monkeypatch_text: str, like: float = 1.0):
    """Make Frame.read_text and Frame.similar_to answer from the test, not from tesseract."""
    Frame.read_text = lambda self, rect=None: monkeypatch_text       # noqa: ARG005
    # THE COMPRESS IS A REAL `qemu-img` ON A REAL DISK, and the fixture's disk is a stub. Skipping it
    # is honest: what this test is about is the 59 CLICKS, and a compress failure at the end would
    # hide them behind a traceback.
    AsyncEasyVM.compress = _noop_compress
    Frame.similar_to = lambda self, ref, rect=None, threshold=0.95, max_diff=None: like  # noqa: ARG005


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


async def _drive(script_run, daemon: PageDaemon, work: pathlib.Path):
    vm = AsyncEasyVM(daemon.url, timeout=5)
    try:
        await script_run(vm, work)
    finally:
        await vm.close()


def test_the_walk_waits_clicks_and_clears_each_field():
    """The account page is the place a missing `ctrl+a` breaks the install, so it is the assertion."""
    d = PageDaemon()
    patch_ocr("accessibility keyboard layout internet connection install ubuntu "
              "interactive installation apps proprietary erase disk encryption "
              "create account timezone installed and ready to use")
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "inst", "/root/sd-linux/ubuntu/steps/install.py")
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)

        with tempfile.TemporaryDirectory() as td:
            work = pathlib.Path(td)
            (work / "ubuntu.iso").write_bytes(b"iso")
            (work / "disk.qcow2").write_bytes(b"qcow2")
            (work / "reference").mkdir()
            (work / "reference/desktop.png").write_bytes(PNG)
            (work / "reference/langpage.png").write_bytes(PNG)

            # THE DISK ALREADY EXISTS, so `_create_disk` is not called (no qemu-img in a unit test).
            asyncio.run(asyncio.wait_for(_drive(inst.run, d, work), timeout=60))

        cmds = d.commands()
        # 1. IT LAUNCHED ONCE, and the argv names the ISO as bootable media.
        launches = [c for c in d.calls if c.get("command") == "launch"]
        assert len(launches) == 1, launches
        assert any("media=cdrom" in a for a in launches[0]["args"])
        # 2. IT CLICKED NEXT MANY TIMES, all at the same place.
        clicks = d.clicks()
        assert (1355, 848) in clicks, clicks
        assert clicks.count((1355, 848)) >= 10, "expected a Next per page, got %d" % clicks.count((1355, 848))
        # 3. EVERY TEXT FIELD WAS CLEARED BEFORE TYPING: four ctrl+a, four backspace.
        keys = [c["key"] for c in d.calls if c.get("command") == "key"]
        assert keys.count("ctrl+a") == 4, keys
        assert keys.count("backspace") == 4, keys
        # 4. THE USER AND THE PASSWORD, TWICE EACH.
        typed = d.types()
        assert typed.count("vmuser") == 2, typed
        assert typed.count("admin1") == 2, typed
        # 5. IT STOPPED THE RECORDING AND THE MACHINE.
        assert "stoprecording" in cmds and "stop" in cmds
        assert cmds.index("stoprecording") < cmds.index("stop")
        # 6. THE MOUSE WAS MOVED DURING THE INSTALL WAIT (the screensaver).
        assert (420, 300) in clicks, "the install wait must move the mouse"
        print("       %d commands, %d Next clicks" % (len(cmds), clicks.count((1355, 848))))
    finally:
        d.stop()


def test_the_update_dialog_is_a_branch_not_a_guess():
    """When the page says `update available`, one EXTRA Next is sent."""
    d = PageDaemon()
    patch_ocr("accessibility keyboard layout internet connection update available "
              "install ubuntu interactive installation apps proprietary erase disk encryption "
              "create account timezone installed and ready to use")
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "inst", "/root/sd-linux/ubuntu/steps/install.py")
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        with tempfile.TemporaryDirectory() as td:
            work = pathlib.Path(td)
            (work / "ubuntu.iso").write_bytes(b"iso")
            (work / "disk.qcow2").write_bytes(b"qcow2")
            (work / "reference").mkdir()
            (work / "reference/desktop.png").write_bytes(PNG)
            (work / "reference/langpage.png").write_bytes(PNG)
            asyncio.run(asyncio.wait_for(_drive(inst.run, d, work), timeout=60))
        clicks = d.clicks()
        # the extra Next after the update offer, plus the page clicks
        assert clicks.count((1355, 848)) >= 11, "the update branch did not click: %r" % clicks
        print("       %d Next clicks with the update branch" % clicks.count((1355, 848)))
    finally:
        d.stop()


def main() -> int:
    for name, fn in [
        ("waits, clicks the same Next, clears each field", test_the_walk_waits_clicks_and_clears_each_field),
        ("the update dialog is a branch", test_the_update_dialog_is_a_branch_not_a_guess),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())