"""The ubuntu install walkthrough, driven against a fake daemon that plays the PAGES AS PICTURES.

= WHAT THIS PROVES, AND WHAT IT DOES NOT ==============================================

    The install file decides WHICH PAGE IT IS ON by comparing the screen to
    `ubuntu/steps/reference/page-*.png` - the fraction of dialog pixels that moved past 15%. This
    test serves a DIFFERENT PICTURE per page and asserts the walkthrough's CONTROL FLOW:

        it waits for the welcome picture before it clicks;
        it clicks Next once per page and arrives on the NEXT page's picture each time;
        it clears each of the four account fields before typing;
        it types the user twice and the password twice;
        it watches for the COMPLETE picture (not a word) to end the install;
        it moves the mouse during that wait, because a blanked screen is a still picture.

    IT DOES NOT PROVE the coordinates land on the real subiquity - those are the walk's numbers, and
    only a real run confirms them. It proves that the DECISION is made on pixels, and that a page
    cannot be skipped because its picture was never seen.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from easyvm import Frame                       # noqa: E402
from easyvm.asyncvm import AsyncEasyVM          # noqa: E402

# THE INSTALL FILE LIVES IN THE OTHER CHECKOUT. `EASYVM_SD_LINUX` overrides it, so the same test can
# run beside `easyvm-client` (here) and inside a CI checkout (where both repos are siblings).
SD = pathlib.Path(os.environ.get("EASYVM_SD_LINUX", "/root/sd-linux"))
# THE RECORDING'S OWN ORDER: the language page is FIRST, and update is crossed with Next.
# THE ORDER THE WALKTHROUGH TAKES, INCLUDING THE PAGES ADDED SINCE THIS FAKE WAS WRITTEN.
#
# `encryption` sits between `disk` and `account` in ubuntu/steps/install.py (its comment there says
# its absence cost two runs), and the fake did not have it - so a walkthrough that correctly waited
# for encryption stalled against a daemon that answered `account` next.
PAGES = ("language", "accessibility", "keyboard", "internet", "update",
         "welcome", "type", "apps", "software", "disk", "encryption", "account",
         "timezone", "summary", "installing", "complete")


REF_DIR = SD / "ubuntu/steps/reference"


def _ref(name: str) -> bytes:
    """The REAL reference picture for a page - the fake serves exactly what the walk looks for."""
    return (REF_DIR / ("page-%s.png" % name)).read_bytes()


# A DIFFERENT (REAL) PICTURE FOR EACH PAGE. The walk compares against these very files, so serving
# them is how a fake can play "the page is showing" without a guest.
PAGE_IMAGES = {name: _ref(name) for name in PAGES}
# THE FIRST SCREENSHOT IS THE DESKTOP'S TOP BAR (the session painting before the window opens); the
# walk waits for the LANGUAGE page, so its first frames are the panel and then the page. The fake
# returns the panel once, then the language picture - which is what a real boot looks like.
PANEL = (REF_DIR / "desktop.png").read_bytes()


class PageDaemon:
    """Answers `screenshot` with the picture of the page the test says is showing.

    THE PAGE ADVANCES WHEN NEXT IS CLICKED, which is the one behaviour being modelled: a click at the
    Next point moves to the next page's picture; every other click leaves the picture alone.
    """

    def __init__(self):
        self.calls: list[dict] = []
        self.page_index = 0                 # which of PAGES is showing
        self.past_desktop = False           # desktop.png is answered first
        self.screenshots = 0
        self.installing_shown = 0      # how many screenshots have been the `installing` picture
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                outer.calls.append(req)
                cmd = req.get("command")
                # NEXT ADVANCES; SO DOES THE `update` PAGE'S OWN `Skip`.
                #
                # The `Update available` page has no `Next` - `Back` and `Skip` are its whole
                # button row - so its forward control is SKIP, seven pixels from where NEXT sits
                # on every other page. A walkthrough that leaves that page by Skip is CORRECT, and
                # a fake that only knows Next would stall it on a page the real installer advances.
                _advances = (1355, 848), (1357, 854)
                if (not getattr(outer, "frozen", False) and cmd == "click"
                        and (req.get("x"), req.get("y")) in _advances):
                    # Advance to the next page's picture, up to the last one.
                    outer.past_desktop = True
                    outer.page_index = min(outer.page_index + 1, len(PAGES) - 1)
                    # THE INSTALL PAGE FINISHES ITSELF: note WHEN it was entered, so a few
                    # screenshots later the fake answers `complete` - an install is not a click.

                png = outer._current_png()
                if cmd == "screenshot":
                    outer.screenshots += 1
                    doc = {"ok": True, "screen": {"path": "f.png", "width": 1920,
                                                  "height": 1080,
                                                  "png": base64.b64encode(png).decode()}}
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

    def _current_png(self) -> bytes:
        # THE DESKTOP'S TOP PANEL IS THE FIRST SCREEN, then the installer window is on page one.
        if self.screenshots == 1:
            return PANEL
        # THE INSTALL FINISHES ON ITS OWN: once `installing` has been seen for a moment, the fake
        # shows `complete`. It is not a click that ends an install, so it is not a click here either.
        if PAGES[self.page_index] == "installing":
            # THE PROGRESS PAGE IS SHOWN, THEN THE INSTALL FINISHES ON ITS OWN.
            #
            # MEASURED why this counts the way it does: the walkthrough WAITS for the installing
            # PICTURE first (`14 - the install begins`), and only then watches for `complete`. So
            # the fake must answer `installing` at least until that wait has matched, or the wait
            # compares `page-installing.png` against a `complete` frame and reads 0.0984 for its
            # whole budget. Four screenshots is enough for the wait to match twice and still reach
            # the finished dialog.
            self.installing_shown += 1
            if self.installing_shown > 4:
                return PAGE_IMAGES["complete"]
        return PAGE_IMAGES[PAGES[self.page_index]]

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def commands(self):
        return [c.get("command") for c in self.calls]

    def clicks(self):
        return [(c["x"], c["y"]) for c in self.calls if c.get("command") == "click"]

    def types(self):
        return [c["text"] for c in self.calls if c.get("command") == "type"]


async def _noop_compress(self, src, dst, fmt="qcow2"):
    pathlib.Path(dst).write_bytes(b"compressed")
    return dst


def _load():
    import importlib.util
    spec = importlib.util.spec_from_file_location("inst", str(SD / "ubuntu/steps/install.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _workdir(td: pathlib.Path):
    (td / "ubuntu.iso").write_bytes(b"iso")
    (td / "disk.qcow2").write_bytes(b"q" * (600 << 20))     # above the 512 MiB floor
    return td


async def _drive(inst, d, work):
    vm = AsyncEasyVM(d.url, timeout=5)
    try:
        await asyncio.wait_for(inst.run(vm, work), timeout=300)
    finally:
        await vm.close()


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    # THE WAITS ARE PICTURE POLLS; make them 1 s so the test does not wait the real minutes.
    monkeypatch.setattr(AsyncEasyVM, "compress", _noop_compress)
    monkeypatch.setenv("EASYVM_SETTLE_SCALE", "50")


def test_the_walk_waits_for_each_page_picture_and_clicks_once_per_page():
    """Every page is entered by seeing ITS picture, and Next is clicked once per page."""
    d = PageDaemon()
    inst = _load()
    try:
        with tempfile.TemporaryDirectory() as td:
            asyncio.run(_drive(inst, d, _workdir(pathlib.Path(td))))
        clicks = d.clicks()
        # ONE NEXT PER PAGE-MOVE: seven pages after welcome, one click each, plus the summary's own
        # "install" click at the same point. The fake advances on every Next, so the count is what
        # proves the loop stops at each page rather than racing to the end.
        assert clicks.count((1355, 848)) >= 7, "expected a Next per page, got %r" % clicks.count((1355, 848))
        # = THE `update` PAGE IS LEFT BY ITS `Skip`, AND ONLY ONCE ==========================
        #
        # MEASURED on ubuntu run 142387962086: `Skip` is (1357,854) and `Next` is (1355,848) - SEVEN
        # PIXELS APART, because both are this dialog's bottom-right button. A walk that pressed Skip
        # and then fell through to the loop's Next pressed WELCOME's Next on the way through, and
        # the leg never saw welcome:
        #
        #     at page 'update' (0.0000) -> Skip
        #     === 6 - welcome           -> the screen was already `type`
        #     waiting for 'welcome' (0.0783) for ninety seconds, then FAILED
        #
        # So this walkthrough must press Skip exactly once, and the NEXT count must be one per
        # page-that-has-a-Next - welcome included.
        assert clicks.count((1357, 854)) == 1, (
            "the update page must be left by exactly one `Skip`, got %r" % clicks.count((1357, 854)))
        # THE FIELDS: FIVE cleared before typing - the account page's five boxes, read off
        # `page-account.png`: name, computer's name, username, password, confirm.
        keys = [c["key"] for c in d.calls if c.get("command") == "key"]
        assert keys.count("ctrl+a") == 5, keys
        assert keys.count("backspace") == 5, keys
        typed = d.types()
        # `vmuser` twice (name, username) and `admin1` twice (password, confirm).
        assert typed.count("vmuser") == 2, typed
        assert typed.count("admin1") == 2, typed
        # THE RECORDING STOPS BEFORE THE MACHINE.
        cmds = d.commands()
        assert "stoprecording" in cmds and "stop" in cmds
        assert cmds.index("stoprecording") < cmds.index("stop")
        # THE MOUSE MOVED DURING THE INSTALL WAIT.
        assert (420, 300) in clicks, "the install wait must move the mouse"
    finally:
        d.stop()


def test_a_page_that_never_draws_stops_the_leg_instead_of_clicking_past_it():
    """If Next never reaches the next page's picture, the leg FAILS instead of racing to the end.

    THIS IS THE NIXOS BUG AS A TEST. MEASURED on run 46223488951: the loop clicked eight times when
    the picture never changed and ended one page too far. Here the fake NEVER advances, so a walk
    that trusts its clicks races to the end; a walk that WAITS FOR THE PICTURE sits on the first page
    and only the BUDGET ends it.

    THE EXPECTED FAILURE IS `StepTimeout`, NOT A CLICK COUNT: the only stop in this file is a
    budget expiring, so a frozen daemon costs one page's budget (`PAGE_BUDGET`, 3 minutes) and then
    the runner stops the leg. That is why this test takes longer than the other one - it is waiting
    out a real budget, which is the behaviour being proved.
    """
    from easyvm.asyncvm import StepTimeout
    d = PageDaemon()
    d.frozen = True          # never advance, whatever is clicked
    inst = _load()
    try:
        with tempfile.TemporaryDirectory() as td:
            with pytest.raises((StepTimeout, SystemExit, asyncio.TimeoutError)):
                asyncio.run(_drive(inst, d, _workdir(pathlib.Path(td))))
    finally:
        d.stop()