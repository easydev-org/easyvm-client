"""easyvm — the Python bindings for an easyvm daemon.

    from easyvm import EasyVM

    vm = EasyVM("http://127.0.0.1:8080")
    vm.launch(disk="/work/disk.qcow2", args=["-machine", "q35,accel=kvm,vmport=off", ...])
    vm.wait_ssh()
    print(vm.ssh("uname -a").output)

WHAT LIVES HERE AND WHAT DOES NOT

    This package is the CONTROL layer: every decision, every wait, every comparison. The daemon
    drives a machine and scrubs frames into a video; it does not know what a step is, it cannot
    read a screen and it does not compress a disk. Those are here, in Python, where an `if` is an
    `if` and a retry is a `for`.

    MEASURED, and it is why the .walk language is gone: a screen comparison that needed "these two
    words in this rectangle, at this scale" became a four-level YAML vocabulary (`see:` with
    `rect:`, `scale:`, `words:` and a `mode:`). In Python the same thing is

        vm.read_text(rect=(800, 445, 1120, 528)).lower().split() >= {"vm", "user"}

    and the reader can see what it does.

NO HIDDEN RETRIES

    The methods that talk to the daemon raise `EasyVMError` with the daemon's own message. The
    `wait_*` methods poll until a deadline and then raise with what they last saw, because a wait
    that silently returns is a test that silently passes.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

__all__ = ["EasyVM", "EasyVMError", "Frame", "CommandResult", "Recording"]

__version__ = "0.1.0"


class EasyVMError(RuntimeError):
    """The daemon refused a request, or a wait ran out of time."""


@dataclass
class Frame:
    """One captured screen. `image` is a PIL.Image when Pillow is installed."""

    png: bytes
    width: int
    height: int

    @property
    def image(self):
        from PIL import Image  # imported here so the client works without Pillow
        return Image.open(io.BytesIO(self.png))

    def save(self, path: str) -> str:
        with open(path, "wb") as f:
            f.write(self.png)
        return path

    def read_text(self, rect: Sequence[int] | None = None) -> str:
        """The text pytesseract finds, optionally inside (x1, y1, x2, y2).

        OCR IS NOT THE DAEMON'S JOB. It was `internal/run/ocr.go` - a thousand lines of rectangle
        arithmetic and word matching inside the engine - and moving it here means the engine
        carries no OCR at all while the caller gets a real function with a real return value.
        """
        import pytesseract
        img = self.image
        if rect is not None:
            x1, y1, x2, y2 = rect
            img = img.crop((x1, y1, x2, y2))
        return pytesseract.image_to_string(img)

    def words(self, rect: Sequence[int] | None = None) -> set[str]:
        """Lower-case words, for `has_words`."""
        return set(self.read_text(rect).lower().split())

    def has_words(self, wanted: Iterable[str], rect: Sequence[int] | None = None) -> bool:
        """True when EVERY word appears. Upper-case by case-folding, as the engine did."""
        return {w.lower() for w in wanted} <= self.words(rect)

    def similar_to(self, reference: str, rect: Sequence[int] | None = None,
                   threshold: float = 0.95) -> float:
        """Mean structural similarity against a reference PNG, 0..1.

        A DIFFERENT QUESTION FROM OCR, and the engine conflated them: `check mode: like` compared
        pixels and `check mode: text` read words, and a walk that needed both needed two steps.
        """
        from PIL import Image
        import numpy as np

        a = self.image.convert("L")
        b = Image.open(reference).convert("L")
        if rect is not None:
            x1, y1, x2, y2 = rect
            a = a.crop((x1, y1, x2, y2))
            b = b.crop((x1, y1, x2, y2))
        if a.size != b.size:
            b = b.resize(a.size)
        av = np.asarray(a, dtype=np.float64)
        bv = np.asarray(b, dtype=np.float64)
        # Mean absolute difference, normalised: 1.0 is identical. Stated plainly because
        # "similarity" has a dozen definitions and a caller must know which one it got.
        return float(1.0 - (np.abs(av - bv).mean() / 255.0))


@dataclass
class CommandResult:
    status: int
    output: str

    @property
    def ok(self) -> bool:
        return self.status == 0


@dataclass
class Recording:
    path: str
    frames: int = 0
    seconds: float = 0.0


class EasyVM:
    """A client for one easyvm daemon.

    THE DAEMON IS THE ONLY OWNER OF THE MACHINE. Two clients sending opposite requests is a
    machine that does both; the daemon serialises and this class does not try to.
    """

    def __init__(self, base: str = "http://127.0.0.1:8080", timeout: float = 30.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    # ------------------------------------------------------------------ transport

    def _post(self, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base + "/api/command", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                doc = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise EasyVMError("POST %s: %s %s" % (payload.get("command"), e.code,
                                                  e.read()[:400].decode(errors="replace"))) from e
        except urllib.error.URLError as e:
            raise EasyVMError("the daemon at %s is not answering: %s" % (self.base, e.reason)) from e
        if not doc.get("ok"):
            raise EasyVMError(doc.get("error") or "the daemon refused %r" % payload.get("command"))
        return doc

    def _get(self, path: str, timeout: float | None = None) -> bytes:
        try:
            with urllib.request.urlopen(self.base + path, timeout=timeout or self.timeout) as r:
                return r.read()
        except urllib.error.URLError as e:
            raise EasyVMError("GET %s: %s" % (path, e)) from e

    # ------------------------------------------------------------------ the machine

    def launch(self, disk: str, args: Sequence[str], overlay: bool = True,
               timeout_sec: int = 900) -> dict[str, Any]:
        """Start a machine. `args` is the WHOLE qemu argv, flat, one element per token.

        NO ARGUMENT IS DERIVED. `-m`, `-smp`, the firmware, the NIC model and the tablet are the
        caller's, because every one of them was measured on a real guest and a default invented
        here would be a default that is wrong for eight of the nine distributions.

        `overlay` is the one thing the daemon does: when true it puts a throwaway qcow2 diff in
        front of `disk` and rewrites the `file=` that names it, so a failed run cannot leave a
        published disk half-written.
        """
        if not args:
            raise ValueError("launch needs `args`: the qemu argument vector, flat")
        return self._post({"command": "launch", "disk": disk, "args": list(args),
                           "overlay": overlay, "timeout_sec": timeout_sec})

    def state(self) -> dict[str, Any]:
        return self._post({"command": "state"}).get("state", {})

    def stop(self) -> None:
        self._post({"command": "stop"})

    def ssh_ready(self) -> bool:
        return bool(self.state().get("ssh_ready"))

    def wait_ssh(self, timeout: float = 1800.0, poll: float = 5.0) -> None:
        """Block until an ssh session answers, or raise saying what it last saw.

        THE DEADLINE IS THE CALLER'S, and it is generous on purpose: a freshly seeded Ubuntu with
        GNOME, snapd and packagekit was measured taking longer than ten minutes to answer on 22
        while the host diagnosis showed the port OPEN - the daemon was late, not absent.
        """
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            st = self.state()
            if st.get("ssh_ready"):
                return
            last = st.get("message") or st.get("status")
            time.sleep(poll)
        raise EasyVMError("no ssh session within %.0fs (last: %r)" % (timeout, last))

    def wait_stopped(self, timeout: float = 300.0, poll: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            q = self.state().get("qemu") or {}
            if not q.get("running"):
                return
            time.sleep(poll)
        raise EasyVMError("the machine was still running after %.0fs" % timeout)

    # ------------------------------------------------------------------ the screen

    def screenshot(self, path: str | None = None, save: str | None = None) -> Frame:
        """Capture the screen.

        `path` NAMES A FILE ON THE DAEMON (it writes the PNG there for a post-mortem - the same
        directory the recording lands in, so a failure has both). `save` WRITES IT HERE. They are
        two different things and conflating them was a bug the self-test caught: a caller asking
        for `path="/work/shot.png"` got a frame in memory and no file on its own side, because the
        daemon's /work and the client's /work are only the same when the directory is mounted.
        """
        doc = self._post({"command": "screenshot", **({"path": path} if path else {})})
        scr = doc.get("screen") or {}
        png = self._get("/screen.png")
        frame = Frame(png=png, width=int(scr.get("width") or 0), height=int(scr.get("height") or 0))
        if save:
            frame.save(save)
        return frame

    def click(self, x: int, y: int) -> None:
        self._post({"command": "click", "x": int(x), "y": int(y)})

    def double(self, x: int, y: int) -> None:
        self._post({"command": "double", "x": int(x), "y": int(y)})

    def key(self, key: str) -> None:
        self._post({"command": "key", "key": key})

    def type(self, text: str, gap_ms: int = 200) -> None:
        """Type text. `gap_ms` is the per-character pause, and 200 is the measured default.

        MEASURED over ten runs: at 20 ms the guest's keyboard path re-consumed or dropped
        events - `suddo`, `systeeemctl`, and a doubled `;` that turned into a shell syntax error
        which discarded the rest of the line. The number is a measurement, not a preference.
        """
        self._post({"command": "type", "text": text, "gap_ms": int(gap_ms)})

    # ------------------------------------------------------------------ inside the guest

    def ssh(self, command: str, timeout: float = 120.0) -> CommandResult:
        doc = self._post({"command": "ssh", "text": command}, timeout=timeout + 30)
        return CommandResult(status=int(doc.get("status") or 0), output=doc.get("output") or "")

    def qga(self, command: str, timeout: float = 120.0) -> CommandResult:
        doc = self._post({"command": "qga", "text": command}, timeout=timeout + 30)
        return CommandResult(status=int(doc.get("status") or 0), output=doc.get("output") or "")

    # ------------------------------------------------------------------ the recording

    def start_recording(self, path: str, fps: int = 1) -> None:
        """Begin recording. The DAEMON samples and encodes; this only says where.

        IT IS THE DAEMON'S JOB AND IT STAYS THERE: a screenshot a second has to come from the same
        QMP connection that owns the machine, and a client polling `screenshot` would compete with
        its own clicks for that connection.
        """
        self._post({"command": "startrecording", "path": path, "fps": int(fps)})

    def stop_recording(self) -> Recording:
        doc = self._post({"command": "stoprecording"}, timeout=self.timeout * 4)
        rec = doc.get("recording") or {}
        return Recording(path=rec.get("path", ""), frames=int(rec.get("frames") or 0),
                         seconds=float(rec.get("seconds") or 0))

    # ------------------------------------------------------------------ disk work, on THIS side

    def compress(self, src: str, dst: str, fmt: str = "qcow2") -> str:
        """Compress a disk with qemu-img, HERE AND NOT IN THE DAEMON.

        THE ENGINE DOES NOT TOUCH A FINISHED DISK. It started the machine; what happens to the
        bytes afterwards - compress, rename, upload - is the pipeline's, and putting it here is
        what lets the daemon image drop `qemu-img`'s other roles and lets a caller choose a format
        the engine never heard of.
        """
        if not os.path.exists(src):
            raise EasyVMError("no disk at %s to compress" % src)
        r = subprocess.run(["qemu-img", "convert", "-f", fmt, "-O", fmt, "-c", src, dst],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise EasyVMError("qemu-img convert: %s" % (r.stderr or r.stdout)[:400])
        return dst
