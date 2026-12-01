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

import base64
import io
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

__all__ = ["EasyVM", "EasyVMError", "Frame", "CommandResult", "Recording", "SSH", "BRIDGE_IP"]

__version__ = "0.1.0"

# THE ADDRESS A GUEST REACHES THE DAEMON ON, AND IT IS NOT `self.base`.
#
# `self.base` is the daemon's address FROM HERE - `http://127.0.0.1:8080` in a container of its own,
# `http://daemon:8080` in CI. The guest is behind a tap on a fixed bridge, and the daemon answers
# there too (`internal/net.BridgeIP`, the same bridge the DHCP server hands out leases on). A URL
# built from `self.base` would name a host the guest has never heard of, so a `curl` in the guest
# would fail with a name-resolution error that reads like a broken network.
BRIDGE_IP = "172.30.0.1"
# The daemon's HTTP port, which the guest reaches on the bridge. It is the same listener as the API.
BRIDGE_PORT = 8080


class EasyVMError(RuntimeError):
    """The daemon refused a request, or a wait ran out of time."""


@dataclass
class SSH:
    """Who to log in as, for ONE call.

    THE DAEMON KEEPS NO ACCOUNT. Every `ssh()` carries the user and the password, and the daemon
    dials and closes. That is a deliberate trade: a password that outlives its request is a
    credential the daemon could authenticate a request nobody sent with, and this package's whole
    point is that the control layer is explicit.
    """

    user: str = "vmuser"
    password: str = "admin1"
    port: int = 2222

    def as_json(self) -> dict[str, Any]:
        return {"user": self.user, "password": self.password, "port": self.port}


# = DECODING IS THE COST, NOT THE COMPARISON ==========================================
#
# MEASURED: `differs_from` took 0.114 s per call and almost all of it was DECODE. `Frame.image`
# re-opened the frame's own PNG on every access, and the reference PNG was opened from disk on
# every call. A page wait compares once per poll, so even a live run pays this - but a tool that
# re-scans an 1800-frame recording compares 1800 x pages times, which was 50 minutes of PNG
# decoding for arithmetic that takes milliseconds.
#
# Both are cached. A reference picture does not change during a run, so the key includes mtime and
# size: an edited file is still re-read. A Frame's png never changes, so its decoded image is
# cached on the instance.
_REF_CACHE: dict = {}


def _decode_cached(path: str, mode: str = "L"):
    """A decoded PIL image for `path`, reused until the file's mtime or size changes."""
    import os as _os
    from PIL import Image
    try:
        st = _os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, mode)
    except OSError:
        return Image.open(path).convert(mode)
    hit = _REF_CACHE.get(key)
    if hit is None:
        hit = Image.open(path).convert(mode)
        hit.load()
        _REF_CACHE[key] = hit
    return hit


@dataclass
class Frame:
    """One captured screen. `image` is a PIL.Image when Pillow is installed."""

    png: bytes
    width: int
    height: int

    @property
    def image(self):
        from PIL import Image  # imported here so the client works without Pillow
        img = getattr(self, "_image_cache", None)
        if img is None:
            img = Image.open(io.BytesIO(self.png))
            img.load()
            self._image_cache = img
        return img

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

    def locate(self, needle: str, rect: Sequence[int] | None = None,
               *, min_confidence: float = 40.0) -> tuple[int, int] | None:
        """WHERE A WORD ACTUALLY IS, or None - the centre of the first word containing `needle`.

        READ THE REASON OFF ANDUINOS' PARTITIONS PAGE (run 46215901995). Its OCR is

            Btrfs — recommended   Erase every partition ... Enables shared-space subvolumes ...
            ext4 — classic

        and the walk clicks `(960, 545)` for `ext4`. That point is not on the `ext4 — classic` row:
        the frame changes (the click lands on the page) and btrfs stays selected. THE WALK'S NUMBER WAS
        MEASURED ON AN OLDER LAYOUT and no run had ever proven the radio moved - which is why four
        legs formatted btrfs and never wrote the disk.

        A caller that has to click a NAMED row should ask the page where that row is, not where it was
        when the walk was written. `pytesseract.image_to_data` is the same engine as `read_text`; it
        just keeps the boxes.
        """
        import pytesseract
        img = self.image
        offset = (0, 0)
        if rect is not None:
            x1, y1, x2, y2 = rect
            img = img.crop((x1, y1, x2, y2))
            offset = (x1, y1)
        data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        low = needle.lower()
        best = None
        for i, word in enumerate(data.get("text") or []):
            try:
                conf = float(data["conf"][i])
            except (TypeError, ValueError):
                continue
            if conf < min_confidence or low not in (word or "").lower():
                continue
            x = int(data["left"][i]) + int(data["width"][i]) // 2 + offset[0]
            y = int(data["top"][i]) + int(data["height"][i]) // 2 + offset[1]
            if best is None or x < best[0]:
                best = (x, y)
        return best

    def words(self, rect: Sequence[int] | None = None) -> set[str]:
        """Lower-case words, for `has_words`."""
        return set(self.read_text(rect).lower().split())

    def has_words(self, wanted: Iterable[str], rect: Sequence[int] | None = None) -> bool:
        """True when EVERY word appears. Upper-case by case-folding, as the engine did."""
        return {w.lower() for w in wanted} <= self.words(rect)

    def text_in(self, rect: Sequence[int] | None = None) -> str:
        """The OCR text of a region, as one lower-cased string with runs collapsed.

        THE WALK'S `mode: text` WITH A `words:` LIST IS THIS, in one line a reader can follow:
        every listed word must appear, and a call site writes
        `"alpine" in frame.text_in((0, 0, 720, 400))`. The engine used to own a thousand lines of
        rectangle arithmetic for the same question.
        """
        return " ".join(self.read_text(rect).lower().split())

    def says(self, words: Sequence[str], rect: Sequence[int] | None = None) -> bool:
        """True when EVERY word appears in the region - the walk's conjunction, not any."""
        text = self.text_in(rect)
        return all(w.lower() in text for w in words)

    def mean_brightness(self, rect: Sequence[int] | None = None) -> float:
        """The frame's MEAN luminance, 0..255; 0.0 is a black screen.

        THE WALK ASKED THIS AS `mode: mean_between range [1, 255]`, and it is the first of the two
        questions a headless desktop has to answer: a machine with no GPU records a uniformly BLACK
        frame. MEASURED on arch-gnome: the real desktop has a mean of 59, a dead frame 0.0.
        """
        import numpy as np
        img = self.image.convert("L")
        if rect is not None:
            img = img.crop(tuple(rect))
        return float(np.asarray(img, dtype=np.float64).mean())

    def brightness_spread(self, rect: Sequence[int] | None = None) -> float:
        """The MEAN DEVIATION of luminance, 0..; ~0 is one flat colour.

        THE SECOND QUESTION, AND IT IS NOT THE FIRST ONE. A shell that started but never painted a
        desktop records a uniformly COLOURED frame: its mean is not zero, so `mean_brightness`
        passes, and only the spread says nothing is on it. MEASURED on a real desktop: 21., against
        0.03 for a flat frame.
        """
        import numpy as np
        img = self.image.convert("L")
        if rect is not None:
            img = img.crop(tuple(rect))
        a = np.asarray(img, dtype=np.float64)
        m = a.mean()
        return float(np.abs(a - m).mean())

    def similarity_to_frame(self, other: "Frame", rect: Sequence[int] | None = None) -> float:
        """How much this frame looks like ANOTHER FRAME: 1.0 is identical, 0 is maximally different.

        THIS IS THE METRIC `similar_to` USES, TAKEN BETWEEN TWO CAPTURES INSTEAD OF A CAPTURE AND A
        PNG ON DISK. Mean absolute difference over the greyscale pixels, normalised - stated because
        "similarity" has a dozen definitions and a caller must know which one it got.

        WHY IT EXISTS. MEASURED on nixos (run 46223488951): a page was identified by OCR words, the
        login page carried the same word as the users page, and the leg clicked one page too far.
        TEXT IS A LOSSY SUMMARY OF A PICTURE - two different pages can say the same word, and a page
        that is only half painted says a word it is about to replace. The pixels do not have that
        problem: a page that changed IS a different page, and a page that stopped changing has
        finished painting. So a caller compares PICTURES, and keeps OCR for what only OCR can do
        (reading a value somebody typed).
        """
        from PIL import Image
        import io
        import numpy as np

        a = self.image.convert("L")
        b = Image.open(io.BytesIO(other.png)).convert("L")
        if rect is not None:
            x1, y1, x2, y2 = rect
            a = a.crop((x1, y1, x2, y2))
            b = b.crop((x1, y1, x2, y2))
        if a.size != b.size:
            b = b.resize(a.size)
        av = np.asarray(a, dtype=np.float64)
        bv = np.asarray(b, dtype=np.float64)
        return float(1.0 - (np.abs(av - bv).mean() / 255.0))

    def differs_from_frame(self, other: "Frame", rect: Sequence[int] | None = None,
                           *, threshold: float = 0.15) -> float:
        """`differs_from` between TWO CAPTURES - the fraction of pixels that moved.

        The path form reads a PNG from disk; this one takes the frame a caller already holds, which
        is what a page-to-page comparison between two screenshots needs.
        """
        from PIL import Image
        import io
        import numpy as np

        a = self.image.convert("L")
        b = Image.open(io.BytesIO(other.png)).convert("L")
        if rect is not None:
            x1, y1, x2, y2 = rect
            a = a.crop((x1, y1, x2, y2))
            b = b.crop((x1, y1, x2, y2))
        if a.size != b.size:
            b = b.resize(a.size)
        av = np.asarray(a, dtype=np.float64)
        bv = np.asarray(b, dtype=np.float64)
        return float((np.abs(av - bv) > threshold * 255.0).mean())

    def differs_from(self, reference: str, rect: Sequence[int] | None = None,
                     *, threshold: float = 0.15) -> float:
        """The FRACTION OF PIXELS that differ from a reference by MORE THAN `threshold*255`.

        WHY THE MEAN IS NOT ENOUGH ON AN INSTALLER. Every page of ubuntu's wizard is the same purple
        desktop with a white dialog in the middle, so the MEAN difference between two pages is small
        (.02-0.05) and a mean-matching test cannot tell them apart. MEASURED from a successful run's
        recording, over the window rectangle: two DIFFERENT pages differ in at least 3.2% of pixels
        by more than 15%, and the SAME page differs in 0.%. That is a gap a threshold sits in
        comfortably, and it is a statement about the picture rather than about a word on it.

        `similar_to` answers "how alike on average"; this answers "how much of it is somewhere else",
        which is the question a page identity asks.
        """
        from PIL import Image
        import numpy as np

        a = self.image.convert("L")
        b = _decode_cached(reference, "L")
        if rect is not None:
            x1, y1, x2, y2 = rect
            a = a.crop((x1, y1, x2, y2))
            b = b.crop((x1, y1, x2, y2))
        if a.size != b.size:
            b = b.resize(a.size)
        av = np.asarray(a, dtype=np.float64)
        bv = np.asarray(b, dtype=np.float64)
        return float((np.abs(av - bv) > threshold * 255.0).mean())

    def similar_to(self, reference: str, rect: Sequence[int] | None = None,
                   threshold: float = 0.95, max_diff: float | None = None) -> float:
        """How much this frame looks like a reference PNG: 1.0 is identical, 0 is maximally different.

        THE METRIC IS MEAN ABSOLUTE DIFFERENCE, normalised. Stated plainly because "similarity" has
        a dozen definitions and a caller must know which one it got: this one is a per-pixel average,
        so it is stable against small brightness drift and NOT against movement - a screen that
        shifted one pixel scores much lower than one that merely dimmed.

        `max_diff` CATCHES THE LOCAL FAULT THE AVERAGE HIDES. A 1920x1080 screen with one 40x40
        error dialog in a corner barely moves the mean, so `threshold=0.98` still passes. When
        `max_diff` is given, the fraction of pixels differing by more than `max_diff * 255` must not
        exceed 1%, and failing that raises `EasyVMError` naming the fraction - a passed threshold is
        not a passed picture.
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
        diff = np.abs(av - bv)
        score = float(1.0 - (diff.mean() / 255.0))

        if max_diff is not None:
            # THE SHARE OF PIXELS THAT DIFFER BY MORE THAN max_diff OF FULL SCALE. 1% is the budget:
            # enough for a cursor and a clock digit, not enough for a dialog box.
            bad = float((diff > max_diff * 255.0).mean())
            if bad > 0.01:
                raise EasyVMError(
                    "the screen matches %s on average (%.3f) but %.1f%% of its pixels differ by "
                    "more than %.0f%% - a local fault the average hid"
                    % (reference, score, bad * 100.0, max_diff * 100.0))
        return score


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

    def __init__(self, base: str = "http://127.0.0.1:8080", timeout: float = 30.0,
                 ssh: "SSH | None" = None,
                 work: str | None = None, daemon_work: str | None = None):
        self.base = base.rstrip("/")
        self.timeout = timeout
        # THE DEFAULT CREDENTIALS ARE THE CLIENT'S, NOT THE DAEMON'S. A script that drives a dozen
        # commands against one guest may set them once here; the daemon still receives them on every
        # request and still keeps none of them.
        self.ssh_default = ssh
        # THE SAME DIRECTORY HAS TWO NAMES WHEN THE DAEMON IS ANOTHER CONTAINER.
        #
        #	work         what THIS process - the script, qemu-img, the uploader - calls it
        #	daemon_work  what the DAEMON calls it, because its own `--work` is a different mount
        #
        # MEASURED in a `container:` job with the daemon in `services:` (probe run 46164305962): the
        # job sees the workspace at `/__w/easyvm/easyvm`, the daemon sees the same bytes at `/work`,
        # and a volume line pinned them to one host directory. A path handed to the daemon in the
        # job's spelling would name nothing inside the daemon, and a `vm.compress` run in the
        # daemon's spelling would name nothing on this side.
        #
        # SO EVERY PATH THIS CLASS SENDS IS TRANSLATED, AND EVERY PATH IT OPENS LOCALLY IS NOT.
        # `None` on either side disables translation, which is right when both are the same process
        # (`docker run` with `-v $PWD:/work`, where the script also calls it `/work`).
        self.work = work.rstrip("/") if work else None
        self.daemon_work = daemon_work.rstrip("/") if daemon_work else None

    # ------------------------------------------------------------------ paths

    def local_path(self, path: str) -> str:
        """A path as THIS process should open it."""
        return path

    def remote_path(self, path: str) -> str:
        """A path as the DAEMON should open it: `local` translated to its own work directory.

        IT ALSO HANDLES THE SPELLING A QEMU ARGUMENT USES. A `-drive` value is `file=/work/disk.qcow2,if=none`,
        so a whole-string compare misses it and the guest is pointed at a path that exists only on
        this side. MEASURED by a test that sent `file=/__w/repo/repo/disk.qcow2` and got it back
        unchanged.
        """
        if not path:
            return path
        p = str(path)
        if not self.work or not self.daemon_work or self.work == self.daemon_work:
            return p
        if p.startswith("file="):
            return "file=" + self.remote_path(p[len("file="):])
        if p == self.work:
            return self.daemon_work
        prefix = self.work.rstrip("/") + "/"
        if p.startswith(prefix):
            return self.daemon_work + p[len(self.work):]
        return p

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

    # ------------------------------------------------------------------ the share

    def share_url(self, name: str = "") -> str:
        """The URL a GUEST fetches a share file from - the bridge, not this client's own base.

        = WHY THIS IS A METHOD AND NOT A CONSTANT ======================================

        The daemon serves the share on the same listener as `/api/state`, so the PORT is whatever the
        daemon chose, and a test that listens elsewhere needs the URL that matches. The HOST is the
        guest-facing one: see `BRIDGE_IP`.
        """
        return "http://%s:%d/shared/%s" % (BRIDGE_IP, BRIDGE_PORT, urllib.parse.quote(name))

    def put_share(self, name: str, body: str | bytes) -> str:
        """Write `body` into the daemon's share as `name`, and return the URL a guest fetches it from.

        = WHY THE SHARE HAS A WRITE SIDE AT ALL ========================================

        Configuring a published disk from here needs the disk's own tools: `debugfs` and `mke2fs`
        edit EXT4 without mounting it, and NOTHING here can edit BTRFS/ZFS/UFS, because this
        container has no CAP_SYS_ADMIN and therefore cannot mount them. The GUEST can reach all of
        them, though - it is booted from that filesystem - and the guest has no network until it
        boots. So the script must already be waiting when it does:

            vm.put_share("seed.sh", SCRIPT)                       # here, before the boot
            vm.type("curl -fsSL %s | sudo -S bash" % vm.share_url("seed.sh"))

        THE BODY IS SENT AS-IS, bytes or str utf-8. A caller that writes a shell script cares about
        its bytes, not about a JSON round trip of them.
        """
        if not name or "/" in name or name in (".", ".."):
            raise ValueError("put_share needs a plain file name, got %r" % (name,))
        data = body.encode() if isinstance(body, str) else body
        url = "%s/shared/%s" % (self.base, urllib.parse.quote(name))
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                doc = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise EasyVMError("POST %s: %s %s" % (name, e.code,
                                                  e.read()[:400].decode(errors="replace"))) from e
        except urllib.error.URLError as e:
            raise EasyVMError("the daemon at %s is not answering: %s" % (self.base, e.reason)) from e
        if not doc.get("ok"):
            raise EasyVMError(doc.get("error") or "the daemon refused the share write of %r" % name)
        return self.share_url(name)

    # ------------------------------------------------------------------ the machine

    def launch(self, disk: str, args: Sequence[str], overlay: bool = True,
               timeout_sec: int = 900, ssh: "SSH | None" = None) -> dict[str, Any]:
        """Start a machine. `args` is the WHOLE qemu argv, flat, one element per token.

        NO ARGUMENT IS DERIVED. `-m`, `-smp`, the firmware, the NIC model and the tablet are the
        caller's, because every one of them was measured on a real guest and a default invented
        here would be a default that is wrong for eight of the nine distributions.

        `overlay` is the one thing the daemon does: when true it puts a throwaway qcow2 diff in
        front of `disk` and rewrites the `file=` that names it, so a failed run cannot leave a
        published disk half-written.

        `ssh` IS OPTIONAL AND IS ONLY FOR THE DAEMON'S READINESS PROBE. The daemon does not keep an
        account - every `ssh()` call carries its own - so this exists so that `state()["ssh_ready"]`
        can answer without the caller running commands. Without it, poll with `ssh()`.
        """
        if not args:
            raise ValueError("launch needs `args`: the qemu argument vector, flat")
        payload: dict[str, Any] = {"command": "launch", "disk": self.remote_path(disk),
                                   "args": [self.remote_path(a) for a in args],
                                   "overlay": overlay, "timeout_sec": timeout_sec}
        if ssh is not None:
            payload["ssh"] = ssh.as_json()
        return self._post(payload)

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
        """Capture the screen. ONE capture, ONE request, and the bytes come back with it.

        THE FRAME IS IN THE RESPONSE, base64-decoded here, so there is no second `GET /screen.png`
        that would run a second `screendump` - on a guest that is animating those are two different
        pictures, and a comparison against a reference wants the one it asked for.

        `path` NAMES A FILE THE DAEMON ALSO WRITES, for a post-mortem; `save` WRITES IT HERE. They
        are two different things and conflating them was a bug the self-test caught: a caller asking
        for `path="/work/shot.png"` got a frame in memory and no file on its own side.
        """
        doc = self._post({"command": "screenshot",
                          **({"path": self.remote_path(path)} if path else {})})
        scr = doc.get("screen") or {}
        encoded = scr.get("png")
        if not encoded:
            raise EasyVMError("the daemon answered a screenshot with no frame in it")
        png = base64.b64decode(encoded)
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

        THE REQUEST'S DEADLINE IS THE TYPING TIME: `type` takes `len(text) * gap_ms` by definition, so
        a 120-character command at 200 ms is 24 seconds before any load is counted. The session's
        default is 30 s and was MEASURED to fail on exactly that (ubuntu-ssh run 46648466235). A short
        string keeps the old default, because a short string that takes a minute IS a fault.
        """
        # = THE COST IS TWO QMP ROUND TRIPS PER CHARACTER, NOT ONE =================
        #
        # MEASURED in the daemon (`Driver.sendStrokes`): each character is a key-down, THEN the
        # per-character gap, THEN a SECOND key-up on its own request. The second release is what stops
        # the guest's kernel autores repeating a key whose up-event it dropped - measured on a real
        # zorin disk, where three `minus` strokes rendered twelve dashes - so it cannot be removed to
        # make typing faster.
        #
        # THE CONSEQUENCE FOR THIS DEADLINE IS ARITHMETIC: a 120-character command at 200 ms is at
        # LEAST 24 seconds of gaps plus 240 QMP round trips, and the measured run (46648466235)
        # answered `the daemon did not answer 'type' in 30s`. Counting the round trips as a second
        # gap's worth is the honest estimate without a measurement of their cost.
        #
        # THE DEFAULT IS STILL THE FLOOR, so a short line keeps a 30-second deadline and a hung daemon
        # on a one-character keystroke is reported in 30 s rather than 90.
        # = THE ESTIMATE IS A FLOOR, NOT A CEILING, AND THAT IS THE SECOND MEASUREMENT =====
        #
        # MEASURED again, on the mint disk: a 72-character line (28.8 s of gaps by this arithmetic)
        # was computed as `typing <= 30` and therefore GIVEN THE 30 s DEFAULT - and it timed out,
        # because the spec's own allowance for 72 QMP round trips is what pushed it past. The
        # arithmetic is an ESTIMATE OF THE GAPS, and a deadline built from an estimate of one term
        # must not be the deadline for the whole call.
        #
        # SO THE TYPING TIME GETS A MINUTE OF SLACK ALWAYS, and the default is only used when even
        # that is smaller - which for a short line means a hung daemon is still reported quickly.
        typing = len(text) * gap_ms / 1000.0 * 2
        limit = max(self.timeout, typing + 60.0)
        self._post({"command": "type", "text": text, "gap_ms": int(gap_ms)}, timeout=limit)

    # ------------------------------------------------------------------ inside the guest

    def ssh(self, command: str, ssh: SSH | None = None, timeout: float = 120.0) -> CommandResult:
        """Run a command in the guest, WITH THE CREDENTIALS ON THIS CALL.

        THERE IS NO DEFAULT ACCOUNT ON THE DAEMON. `ssh="admin1"`-style state was removed on
        purpose: a password the daemon remembers is a password it can authenticate a request nobody
        sent with. Pass `SSH(user=..., password=...)` every time - the default is the account every
        disk in this tree was built with (`vmuser` / `admin1`), so the common case needs nothing.
        """
        creds = ssh or self.ssh_default or SSH()
        doc = self._post({"command": "ssh", "text": command, "ssh": creds.as_json(),
                          "timeout_sec": int(timeout)}, timeout=timeout + 30)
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
        self._post({"command": "startrecording", "path": self.remote_path(path),
                    "fps": int(fps)})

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
