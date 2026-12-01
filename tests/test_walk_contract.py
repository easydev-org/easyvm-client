"""THE WALKTHROUGH CONTRACT, DRIVEN BY A THREE-PAGE INSTALLER THAT EXISTS ONLY FOR THIS TEST.

= WHAT THIS REPLACES, AND WHY ==========================================================

This file used to load `ubuntu/steps/install.py` and drive it against a fake daemon. That made the
test DEPEND ON A DISTRIBUTION:

    * ubuntu's page list was copied into the fake, so adding a page to ubuntu broke the fake
      (`encryption` did exactly that), and removing one left the fake waiting for a page that no
      longer existed;
    * ubuntu's click points were copied too, so a coordinate fix in the leg broke the fake's idea
      of which click advances a page;
    * every fixture bug had to be found on a real run first, because the test could never say
      "the fake is stale" - it could only say "the walk failed".

Three fixture repairs in one session, all from ubuntu moving rather than from the contract being
wrong. A test whose subject is THE CONTRACT should not move when a distribution does.

= WHAT THE CONTRACT IS ================================================================

The rules every leg relies on, and nothing about any particular installer:

    1  A PAGE IS ENTERED BY SEEING ITS PICTURE. `wait_for_page` returns when the frame matches the
       page's own reference, and not before - so a page cannot be skipped.

    2  A WAIT THAT NEVER SEES ITS PAGE FAILS. It does not click on, and it does not "carry on": the
       budget expiring is the end of the leg (`StepTimeout`). MEASURED on nixos run 46223488951,
       where a loop clicked eight times at a picture that never changed and ended one page too far.

    3  A PAGE IS LEFT BY ITS OWN CONTROL, EXACTLY ONCE. MEASURED on ubuntu run 142387962086:
       `Next` was (1355,848) and the update page's `Skip` was (1357,854) - SEVEN PIXELS APART, both
       being the dialog's bottom-right button - so pressing Skip and then falling through to the
       loop's Next pressed the NEXT page's Next as well and skipped a whole page. The walk must
       click its page's forward control once and then WAIT for the page that click opens.

    4  THE PICTURE IS THE PROOF, NOT THE CLICK. A click that the guest ignored leaves the same
       picture, so the next wait times out - see 2.

The installer below is three real PNGs held in memory, written to a temp dir, and served by a fake
daemon that advances only when the page's own forward control is clicked. It is small on purpose:
its whole job is to be a walkthrough the contract can be checked against.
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

# `lib.walk` IS THE MODULE UNDER TEST for the shared rules, and it lives in the sd-linux checkout.
# The CI job puts both repositories side by side and sets EASYVM_SD_LINUX; a local run beside
# `/root/sd-linux` works with the default.
_SD = pathlib.Path(os.environ.get("EASYVM_SD_LINUX", "/root/sd-linux"))
sys.path.insert(0, str(_SD))

from easyvm.asyncvm import AsyncEasyVM, StepTimeout  # noqa: E402

# = THE THREE PAGES, AS PICTURES THIS FILE OWNS ========================================
#
# A page is "a large solid block of one colour with a small marker", which is enough for the picture
# comparison to tell them apart and completely independent of any installer's artwork. MEASURED
# separation, over the whole 1920x1080 frame: each is 0.0000 from itself and 1.0000 from the others
# (the blocks are disjoint and maximally different), which is the property the comparison needs.
WIDTH, HEIGHT = 1920, 1080
RECT = (0, 0, WIDTH, HEIGHT)

# Each page: (a background level, and the rectangle of a marker block).
_PAGES = {
    "first": (30, (100, 100, 300, 300)),
    "second": (60, (700, 400, 900, 600)),
    "third": (90, (1400, 700, 1700, 900)),
}
ORDER = ("first", "second", "third")


def _png(level: int, marker) -> bytes:
    """A 1920x1080 grey frame with one brighter block - the page's whole identity."""
    from PIL import Image
    img = Image.new("L", (WIDTH, HEIGHT), level)
    x1, y1, x2, y2 = marker
    for y in range(y1, y2):
        for x in range(x1, x2):
            img.putpixel((x, y), 255)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


PAGE_PNG = {name: _png(level, marker) for name, (level, marker) in _PAGES.items()}

# THE CLICK POINTS THE WALK BELOW USES. Two of them are deliberately SEVEN PIXELS APART, which is
# the shape that made ubuntu skip a page: `NEXT` and `SKIP` are different meanings on the same
# button position.
NEXT = (900, 900)
SKIP = (900, 907)


class _FakeDaemon:
    """Serves one page's picture, and advances only when THAT page's forward control is clicked.

    THE ADVANCE TABLE IS THE WHOLE MODEL: `first` is left by NEXT, `second` by SKIP, `third` is the
    end. A click anywhere else changes nothing - which is how a real installer swallows a press that
    lands beside its button, and why the walk must wait for the picture rather than assume.
    """

    def __init__(self, advance_at=None):
        self.calls: list[dict] = []
        self.page = 0
        self.frozen = False
        own = self

        # WHICH POINT ADVANCES WHICH PAGE. The default needs no coordination with the walk: page 0
        # is left by NEXT, page 1 by SKIP - so the walk below clicks each page's own control.
        # The double-press test passes {0: NEXT, 1: NEXT} instead, which is the shape that made
        # ubuntu skip a page (two pages advanced by the same button).
        self._advance_at = advance_at or {0: NEXT, 1: SKIP}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                own.calls.append(req)
                cmd = req.get("command")
                if not own.frozen and cmd == "click":
                    point = (req.get("x"), req.get("y"))
                    if own._advance_at.get(own.page) == point:
                        own.page = min(own.page + 1, len(ORDER) - 1)
                if cmd == "screenshot":
                    doc = {"ok": True, "screen": {
                        "path": "f.png", "width": WIDTH, "height": HEIGHT,
                        "png": base64.b64encode(PAGE_PNG[ORDER[own.page]]).decode()}}
                elif cmd == "stoprecording":
                    doc = {"ok": True, "recording": {"path": "r.mp4", "frames": 1, "seconds": 1.0}}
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
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    def clicks(self):
        return [(c["x"], c["y"]) for c in self.calls if c.get("command") == "click"]

    def stop(self):
        self.srv.shutdown()


def _ref_dir(td: pathlib.Path) -> pathlib.Path:
    d = td / "reference"
    d.mkdir()
    for name, png in PAGE_PNG.items():
        (d / ("page-%s.png" % name)).write_bytes(png)
    return d


async def _walk(vm, refs: pathlib.Path) -> None:
    """THE WALKTHROUGH UNDER TEST. It uses only the shared rules, and knows only three pages."""
    from lib import walk  # the same module all twelve legs import

    def diff(name):
        return lambda f: walk.one_picture(f, refs / ("page-%s.png" % name), RECT)

    from easyvm.asyncvm import budget
    # page -> the point that leaves it
    for name, forward in (("first", NEXT), ("second", SKIP), ("third", None)):
        async with budget(20, "the %s page" % name) as step:
            await walk.wait_for_page(step, vm, name, diff(name))
        if forward is None:
            break
        await vm.click(*forward)


def _drive(d: _FakeDaemon, refs: pathlib.Path, timeout: float = 60):
    vm = AsyncEasyVM(d.url, timeout=5)
    try:
        return asyncio.run(asyncio.wait_for(_walk(vm, refs), timeout=timeout))
    finally:
        asyncio.run(vm.close())


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    # THE WAITS POLL; make a poll short so a failing wait costs a second, not its real budget.
    monkeypatch.setenv("EASYVM_SETTLE_SCALE", "50")


def test_a_page_is_entered_by_its_picture_and_left_by_one_click():
    """RULES 1 AND 3: every page is seen before it is left, and left by exactly one press."""
    d = _FakeDaemon()
    try:
        with tempfile.TemporaryDirectory() as td:
            _drive(d, _ref_dir(pathlib.Path(td)))
        clicks = d.clicks()
        # rule 3: `first` is left by NEXT once, `second` by SKIP once, `third` ends the walk.
        assert clicks.count(NEXT) == 1, "first must be left by exactly one Next: %r" % clicks
        assert clicks.count(SKIP) == 1, "second must be left by exactly one Skip: %r" % clicks
        # and the walk really reached the last page - the fake's index is where it ended.
        assert d.page == len(ORDER) - 1, "the walk did not reach the last page"
    finally:
        d.stop()


def test_a_click_that_the_guest_ignored_fails_the_leg_instead_of_clicking_on():
    """RULES 2 AND 4: a press the guest swallows leaves the picture, and the wait then FAILS.

    THIS IS THE NIXOS BUG (run 46223488951) AS A TEST: a loop that trusted its clicks clicked eight
    times at a picture that never changed and ended one page too far. Here the fake never advances,
    so the second page is never seen - and the only acceptable end is `StepTimeout`, not a walk that
    presses on.
    """
    d = _FakeDaemon()
    d.frozen = True
    try:
        with tempfile.TemporaryDirectory() as td:
            with pytest.raises(StepTimeout):
                _drive(d, _ref_dir(pathlib.Path(td)))
    finally:
        d.stop()


def test_a_second_click_on_the_same_page_is_the_page_skip_bug():
    """RULE 3, AS A FAILURE: pressing the forward control and then clicking AGAIN skips a page.

    The fake advances on `NEXT`; a walk that presses it twice in a row lands on `third` without ever
    waiting for `second`'s picture. This asserts the fake CAN show that bug - so the passing test
    above means something, rather than a fake that would have said "fine" to anything.
    """
    d = _FakeDaemon(advance_at={0: NEXT, 1: NEXT})
    try:
        with tempfile.TemporaryDirectory() as td:
            refs = _ref_dir(pathlib.Path(td))

            async def double_press(vm):
                from easyvm.asyncvm import budget
                from lib import walk

                def diff(name):
                    return lambda f: walk.one_picture(f, refs / ("page-%s.png" % name), RECT)

                async with budget(20, "first") as step:
                    await walk.wait_for_page(step, vm, "first", diff("first"))
                await vm.click(*NEXT)
                await vm.click(*NEXT)          # THE BUG: a second press without waiting
                # the walk is now on `third`; waiting for `second` can never succeed
                async with budget(5, "second (should already be gone)") as step:
                    await walk.wait_for_page(step, vm, "second", diff("second"))

            vm = AsyncEasyVM(d.url, timeout=5)
            try:
                with pytest.raises(StepTimeout):
                    asyncio.run(asyncio.wait_for(double_press(vm), timeout=60))
            finally:
                asyncio.run(vm.close())
    finally:
        d.stop()
