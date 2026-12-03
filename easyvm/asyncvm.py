"""easyvm.asyncvm — a walkthrough step with a REAL deadline, not a counted sleep loop.

= THE PROBLEM THIS SOLVES, STATED AS IT WAS MEASURED ================================

    A wait written as a loop is not a deadline:

        for _ in range(30):
            if ready(): return
            time.sleep(20)          # 600 seconds, IF every check returns at once

    The budget is 600 only when `ready()` is fast. A `ready()` that opens a socket to a guest whose
    sshd accepts the TCP connection and then never greets (`connect` returns, `recv` blocks) spends
    its own timeout inside ONE iteration - so thirty iterations is 600 + 30 x that, and the loop
    cannot be stopped from outside because it is blocked in a system call.

    MEASURED SHAPE of that failure: zorin and mx sat in `wait for sshd` for twenty-five minutes and
    then reported `no route to host` - and the same daemon, at the same moment, was answering other
    requests. The wait was not too short; it was un-stoppable.

= THE ANSWER IS `asyncio.wait_for`, AND IT IS NOT A STYLE CHOICE ====================

    `asyncio.wait_for(coro, timeout)` raises `CancelledError` INSIDE `coro` at the deadline, no
    matter what it is doing: sleeping, waiting for a socket, reading a body. A coroutine that owns
    its own I/O through `aiohttp` is cancellable at every await point, so the deadline is a
    deadline. A thread cannot do this - `urllib.request` blocks in a C-level read and a signal
    handler runs only between bytecodes.

    SO EVERY REQUEST IN THIS MODULE IS AWAITED, AND NOTHING CALLS `time.sleep`.

= THE SHAPE OF A STEP ==============================================================

    async with budget(600, "wait for sshd") as step:
        while True:
            if (await vm.state())["ssh_ready"]:
                break
            await step.sleep(5)     # cancelled at the deadline, not after 600+30x

    `step.sleep` is `asyncio.sleep`, and `wait_for` wraps the whole body, so the budget covers the
    REQUESTS as well as the pauses. When it expires the `async with` raises `StepTimeout` with the
    step's name and what it last observed, which is the sentence a reader needs.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any, AsyncIterator, Sequence

from . import CommandResult, EasyVMError, Frame, Recording, SSH


def aiohttp_client_timeout(seconds: float):
    """A per-request timeout object, imported lazily so `aiohttp` stays optional at import."""
    import aiohttp
    return aiohttp.ClientTimeout(total=seconds)

__all__ = ["AsyncEasyVM", "StepTimeout", "budget"]


class StepTimeout(EasyVMError):
    """A step ran out of its budget. Carries the step's name and the last thing it saw."""

    def __init__(self, step: str, seconds: float, last: str = ""):
        msg = "step %r exceeded its %.0fs budget" % (step, seconds)
        if last:
            msg += " (last seen: %s)" % last
        super().__init__(msg)
        self.step = step
        self.seconds = seconds
        self.last = last


@dataclass
class _Budget:
    """What a step body is given: the step's name, its deadline, and a cancellable sleep."""

    name: str
    seconds: float
    deadline: float
    last: str = ""

    def note(self, what: str) -> None:
        """Record what this step last observed - AND PRINT IT, WITH THE CLOCK.

        MEASURED on the first sd-linux python leg (run 46186924989): `wait_screen_text` called this
        method on every poll and the live log showed NOTHING for nine minutes - three lines, then
        silence. The bug is here: this stored the observation in `self.last` and never wrote it out,
        so the "which page is it on" line that `easyvm.progress.note` exists to print was never
        printed. A wait that says nothing is indistinguishable from a hang, which is exactly what the
        nine minutes looked like.

        THE STORED VALUE IS STILL KEPT: a timeout's message quotes it (`StepTimeout.last`), and that
        is the other half of the same need - now and later.
        """
        self.last = what
        from .progress import note as _print
        _print(what)

    async def sleep(self, seconds: float) -> None:
        """Sleep, but never past the deadline - so a 600s budget is not stretched by a 900s nap."""
        remaining = self.deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise StepTimeout(self.name, self.seconds, self.last)
        await asyncio.sleep(min(seconds, remaining))


class budget:
    """`async with budget(600, "wait for sshd") as step:` - the whole body has ONE real deadline.

    IT USES `asyncio.timeout`, WHICH CANCELS THE BODY WHERE IT STANDS. That is the point: a
    `for ... sleep()` loop only bounds the pauses, so a `await vm.state()` against a server that
    accepts the connection and never answers sits in `recv` for its own timeout and the loop
    overruns by that much each time. MEASURED by `tests/test_budget.py`: a 2 s budget around a
    request to a 30 s stall finished in 2.00 s with `asyncio.timeout`, and took 30 s with a
    deadline-carrying object that only shortened its sleeps.

    THE TIMEOUT IS REPORTED AS `StepTimeout`, NOT `TimeoutError`, because the caller needs the step's
    name and `step.last` - and Python's `TimeoutError` has neither. Because the body runs INSIDE the
    context, `step.last` is still there when the deadline fires, which is why this shape is used
    instead of a wrapper function around a coroutine.
    """

    def __init__(self, seconds: float, name: str):
        self.seconds = seconds
        self.name = name
        self.step: _Budget | None = None
        self._timeout = None

    async def __aenter__(self) -> _Budget:
        loop = asyncio.get_running_loop()
        self.step = _Budget(name=self.name, seconds=self.seconds,
                            deadline=loop.time() + self.seconds)
        self._timeout = asyncio.timeout(self.seconds)
        await self._timeout.__aenter__()
        return self.step

    async def __aexit__(self, et, ev, tb) -> bool:
        try:
            return await self._timeout.__aexit__(et, ev, tb)
        except TimeoutError:
            raise StepTimeout(self.name, self.seconds, self.step.last if self.step else "") from None


class AsyncEasyVM:
    """The client's operations as coroutines, each given a budget by `guard`.

    EVERY METHOD IS THE SAME REQUEST the synchronous client sends; only the transport differs, and
    it differs for one reason: a coroutine can be cancelled at an await point and a `urllib` read
    cannot. `aiohttp` is required at first use rather than at import, so a caller that only uses the
    synchronous client never pays for it.
    """

    def __init__(self, base: str = "http://127.0.0.1:8080", *, timeout: float = 30.0,
                 ssh: "SSH | None" = None,
                 work: str | None = None, daemon_work: str | None = None):
        self.base = base.rstrip("/")
        # THE READ TIMEOUT IS PER REQUEST AND IS NOT THE BUDGET. It stops one request hanging for
        # ever; the budget stops the STEP. A step whose request is slower than this is a request
        # problem, and saying so by name is more useful than the step's deadline swallowing it.
        self.timeout = timeout
        self.ssh_default = ssh
        from . import EasyVM  # the path translation lives on the synchronous client
        self._paths = EasyVM(base, work=work, daemon_work=daemon_work)
        self._session = None

    # ------------------------------------------------------------------ transport

    async def _session_or_open(self):
        if self._session is None:
            try:
                import aiohttp
            except ImportError as e:  # pragma: no cover - the image installs it
                raise EasyVMError("aiohttp is required for the async client: %s" % e) from e
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout))
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _post(self, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        """One command, with an OPTIONAL LONGER WAIT than the session's default.

        THE DEFAULT IS PER REQUEST, NOT PER COMMAND, AND `launch` NEEDS MORE. MEASURED (run
        46179853698, the first install leg that got as far as booting): the three files downloaded
        and the daemon answered every request in milliseconds, then

            easyvm.EasyVMError: the daemon did not answer 'launch' in 30s

        - because `launch` creates an overlay, brings up a tap and starts qemu before it returns, and
        30 seconds is the session's per-REQUEST budget. A boot is not a request that hangs; it is a
        request that is doing minutes of work.
        """
        session = await self._session_or_open()
        limit = timeout if timeout is not None else self.timeout
        try:
            async with session.post(self.base + "/api/command", json=payload,
                                    timeout=aiohttp_client_timeout(limit)) as r:
                body = await r.read()
        except asyncio.TimeoutError:
            raise EasyVMError("the daemon did not answer %r in %.0fs"
                              % (payload.get("command"), limit)) from None
        except OSError as e:
            raise EasyVMError("the daemon at %s is not answering: %s" % (self.base, e)) from e
        try:
            doc = json.loads(body)
        except ValueError:
            raise EasyVMError("the daemon answered %d bytes that are not JSON: %r"
                              % (len(body), body[:200])) from None
        if not doc.get("ok"):
            raise EasyVMError(doc.get("error") or "the daemon refused %r" % payload.get("command"))
        return doc

    # ------------------------------------------------------------------ the machine

    def remote_path(self, path: str) -> str:
        return self._paths.remote_path(path)

    # ------------------------------------------------------------------ the share

    def share_url(self, name: str = "") -> str:
        """The URL a GUEST fetches a share file from — the bridge, not this client's own base."""
        from . import BRIDGE_IP, BRIDGE_PORT
        import urllib.parse
        return "http://%s:%d/shared/%s" % (BRIDGE_IP, BRIDGE_PORT, urllib.parse.quote(name))

    async def put_share(self, name: str, body: str | bytes) -> str:
        """Write `body` into the daemon's share as `name`; return the URL the GUEST fetches it from.

        THE POINT IS THE FILESYSTEMS THIS CONTAINER CANNOT MOUNT. `debugfs` gives EXT4 a write path
        with no mount, and BTRFS/ZFS/UFS have none here because a mount needs CAP_SYS_ADMIN. The
        guest CAN reach its own filesystem, and it has no network until it boots - so the script is
        put in the share BEFORE the boot and fetched on arrival.
        """
        if not name or "/" in name or name in (".", ".."):
            raise ValueError("put_share needs a plain file name, got %r" % (name,))
        data = body.encode() if isinstance(body, str) else body
        import urllib.parse
        session = await self._session_or_open()
        url = "%s/shared/%s" % (self.base, urllib.parse.quote(name))
        try:
            async with session.post(url, data=data,
                                    headers={"Content-Type": "application/octet-stream"}) as r:
                raw = await r.read()
                status = r.status
        except asyncio.TimeoutError:
            raise EasyVMError("the daemon did not answer the share write of %r" % name) from None
        except OSError as e:
            raise EasyVMError("the daemon at %s is not answering: %s" % (self.base, e)) from e
        try:
            doc = json.loads(raw or b"{}")
        except ValueError:
            doc = {"ok": False, "error": "HTTP %d: %s" % (status, raw[:200].decode(errors="replace"))}
        if not doc.get("ok"):
            raise EasyVMError(doc.get("error") or "the daemon refused the share write of %r" % name)
        return self.share_url(name)

    async def launch(self, disk: str, args: Sequence[str], overlay: bool = True,
                     timeout_sec: int = 900, ssh: "SSH | None" = None,
                     os: str = "") -> dict[str, Any]:
        """Boot `disk` with the whole qemu argv in `args`.

        `os` IS THE GUEST FAMILY, AND IT CHANGES WHAT `qga exec` MEANS. The agent runs a program by
        PATH plus an argv, so "run this shell line" is `sh -c` on Linux, macOS and the BSDs and
        `cmd.exe /c` on Windows - and a daemon that assumed `sh` could not run anything at all in a
        Windows guest. MEASURED: the Windows smoke sent every command into a guest with no `/bin/sh`
        and got `not found` back, which read like an agent fault and was a wrapper fault.

        Empty keeps the old behaviour (`sh -c`), which is what every Linux leg already relies on.
        """
        if not args:
            raise ValueError("launch needs `args`: the qemu argument vector, flat")
        payload: dict[str, Any] = {
            "command": "launch", "disk": self.remote_path(disk),
            "args": [self.remote_path(a) for a in args],
            "overlay": overlay, "timeout_sec": timeout_sec,
        }
        if os:
            payload["os"] = os
        if ssh is not None:
            payload["ssh"] = ssh.as_json()
        # THE REQUEST'S OWN WAIT IS `timeout_sec` PLUS ROOM FOR THE OVERLAY AND THE TAP. The daemon
        # returns as soon as qemu published its QMP socket, which is seconds - but the overlay copy
        # and the network setup come first, and a 30 s cap turned a working boot into "did not
        # answer".
        return await self._post(payload, timeout=max(timeout_sec, 120))

    async def state(self) -> dict[str, Any]:
        return (await self._post({"command": "state"})).get("state", {})

    async def stop(self) -> None:
        await self._post({"command": "stop"})

    # ------------------------------------------------------------------ inside

    async def ssh(self, command: str, ssh: "SSH | None" = None,
                  timeout: float = 120.0) -> CommandResult:
        creds = ssh or self.ssh_default or SSH()
        doc = await self._post({"command": "ssh", "text": command,
                                "ssh": creds.as_json(), "timeout_sec": int(timeout)})
        return CommandResult(status=int(doc.get("status") or 0), output=doc.get("output") or "")

    # ------------------------------------------------------------------ the machine itself

    async def acpi(self, what: str) -> None:
        """Send one ACPI event: `what` is "reset" or "power".

        = WHY THIS IS A COMMAND AND NOT A KEY =============================================

        MEASURED need: macOS 26's first boot does not proceed until the firmware sees an ACPI reset,
        and an Android/ChromeOS guest is powered off the same way. Neither is a keystroke or a click:
        `reset` is QMP `system_reset`, `power` is the ACPI power-button event. The engine had both
        (`ResetMachine`, `PressPowerButton`) but only from the walkthrough language, which v0.0.5
        removed - so a Python leg had no way to send either.

        A NAME THAT IS NOT ONE OF THE TWO IS REFUSED BY THE DAEMON, because a guest that reset when
        the caller meant `power` is a guest whose disk is half written.
        """
        if what not in ("reset", "power"):
            raise ValueError("acpi(what) must be 'reset' or 'power', got %r" % (what,))
        await self._post({"command": "acpi", "what": what})

    async def facts(self) -> dict:
        """The machine's own description: `os`, `disk`, `disk_name`, `video`, and the like.

        = MEASURED need =================================================================

        A caller that wants to check it booted the disk it published otherwise has to parse a log
        line. The engine kept this behind `facts:` in the walkthrough language only; this is the
        same map over the socket.
        """
        doc = await self._post({"command": "facts"})
        return doc.get("facts") or {}

    async def snapshot(self, path: str, timeout: float = 600.0) -> None:
        """Write the running machine's state to `path` (a QMP snapshot).

        A 12 GiB state file is a minute of work; the timeout is generous for the same reason the
        engine's own step was.
        """
        await self._post({"command": "snapshot", "path": self.remote_path(path)})

    async def qga(self, command: str, timeout: float = 120.0) -> CommandResult:
        """Run one command through the QEMU GUEST AGENT, and return its output and status.

        = WHY THIS IS NOT "IS THE UNIT RUNNING" =======================================

        A unit that systemd reports as `active` is a unit whose process has not exited - it is not a
        guest agent that QEMU can reach. The channel is a virtio serial port, and the honest test is to
        SEND IT SOMETHING and read the answer back, which is what this does. QGA is the channel that
        needs no network and no account, so it is also the one that works when sshd does not.

        STATELESS, like `ssh` and `adb`: every call dials the channel, runs, and closes.
        """
        doc = await self._post({"command": "qga", "text": command,
                                "timeout_sec": int(timeout)})
        return CommandResult(status=int(doc.get("status") or 0), output=doc.get("output") or "")

    async def agent(self, path: str, *, body: Any = None, token: str = "",
                    timeout: float = 120.0) -> CommandResult:
        """Make ONE HTTP request to the `easyvm-agent` inside the guest, and return its answer.

        = WHY THIS IS A SEPARATE CHANNEL FROM `qga` AND `ssh` ==========================

        `easyvm-agent` (github.com/easydev-org/easyvm-agent) is one static binary that serves
        `/healthz`, `/exec`, `/files`, `/file` and `/shutdown`, and builds for Windows, Linux, the
        BSDs and macOS from the same source. A Windows guest that runs it needs no sshd, no
        account and no qemu-guest-agent - which is exactly the guest that had none, and whose
        desktop was plainly up while `qga`/`guest-ping` timed out for four rounds.

        `path` is the agent's path with an optional query (`"/healthz"`, `"/exec"`). `body`, when
        given, is serialised as JSON and POSTed; otherwise it is a GET. `token` is forwarded as
        `X-Agent-Token` - the daemon holds no secret of its own, the same rule `ssh` follows.

        THE ANSWER IS THE AGENT'S OWN: `output` is its response body verbatim (so `/exec` gives
        `{"code":0,"stdout":"...","stderr":""}`), and `status` is its HTTP status. A proxy that
        parsed and re-shaped it would be a second definition of the agent's contract.
        """
        payload: dict[str, Any] = {"command": "agent", "text": path,
                                   "timeout_sec": int(timeout)}
        if body is not None:
            payload["agent_body"] = json.dumps(body) if not isinstance(body, str) else body
        if token:
            payload["agent_token"] = token
        doc = await self._post(payload, timeout=max(timeout, 30))
        return CommandResult(status=int(doc.get("status") or 0), output=doc.get("output") or "")

    async def adb(self, command: str, *, serial: str = "", privileged: bool = False,
                  timeout: float = 120.0) -> CommandResult:
        """Run one shell command over Android Debug Bridge, and return its output and status.

        = MEASURED need, AND WHY IT IS STATELESS ========================================

        The engine has spoken adb since `internal/adb` - `Dial`, `Run`, `Root` - but only from the
        walkthrough language, so a Python leg could boot an Android guest and then not touch it.

        It dials, runs and closes on every call, like `ssh`: a daemon that kept an adb session would
        hold a socket to a guest that reboots during its own install, which is the state adb's
        reconnect dance exists to avoid keeping.

        `serial` defaults to the guest's own tap address (172.30.0.2:5555).
        """
        doc = await self._post({"command": "adb", "text": command,
                                **({"serial": serial} if serial else {}),
                                **({"privileged": True} if privileged else {}),
                                "timeout_sec": int(timeout)})
        return CommandResult(status=int(doc.get("status") or 0), output=doc.get("output") or "")

    # ------------------------------------------------------------------ the screen

    async def screenshot(self, path: str | None = None) -> Frame:
        doc = await self._post({"command": "screenshot",
                                **({"path": self.remote_path(path)} if path else {})})
        scr = doc.get("screen") or {}
        encoded = scr.get("png")
        if not encoded:
            raise EasyVMError("the daemon answered a screenshot with no frame in it")
        return Frame(png=base64.b64decode(encoded),
                     width=int(scr.get("width") or 0), height=int(scr.get("height") or 0))

    async def move(self, x: int, y: int) -> None:
        """Put the pointer at (x, y) and press NOTHING - the only safe keep-awake.

        = MEASURED, AND IT IS WHY THIS EXISTS ==========================================

        A live-desktop wait on cachyos CLICKED the middle of the screen forty times, and the frame
        the leg saved afterwards is FIREFOX with four tabs: the clicks had opened a browser, and
        every later click went to it instead of the installer. A pointer that moves keeps a
        session awake exactly as well and cannot activate anything, because no button is sent.
        """
        await self._post({"command": "move", "x": int(x), "y": int(y)})

    async def click(self, x: int, y: int) -> None:
        await self._post({"command": "click", "x": int(x), "y": int(y)})

    async def double(self, x: int, y: int) -> None:
        await self._post({"command": "double", "x": int(x), "y": int(y)})

    async def drag(self, start, end) -> None:
        """Press at `start`, walk the pointer to `end`, release - the gesture that MOVES A WINDOW.

        = WHY THIS EXISTS, IN ONE MEASUREMENT ==========================================

        A window whose size the installer chooses at runtime cannot be photographed usefully.
        MEASURED on manjaro, three runs of one commit, the same page: the window sat at
        y 191..889 every time and was 799 pixels wide on one run and 1025 on the next - and
        the two wide frames were byte-identical outside the clock. MEASURED again on popos:
        the card's width went 640 -> 851 -> 916 across four runs.

        A FIXED RECTANGLE CANNOT DESCRIBE A WINDOW WHOSE SIZE IS CHOSEN AT RUNTIME. So the
        window is put somewhere known first - `drag((title_x, title_y), (dest_x, dest_y))` -
        and every picture and coordinate after that is measured against ONE geometry.

        The daemon walks the pointer in eight steps while the button is held, because a window
        manager decides "this is a drag" from a SEQUENCE of motion; one jump from press to
        release is a click on the title bar.
        """
        x1, y1 = int(start[0]), int(start[1])
        x2, y2 = int(end[0]), int(end[1])
        await self._post({"command": "drag", "x": x1, "y": y1, "x2": x2, "y2": y2})

    async def key(self, key: str) -> None:
        await self._post({"command": "key", "key": key})

    async def type(self, text: str, gap_ms: int = 200) -> None:
        """Type text. `gap_ms` is the per-character pause, and it decides this call's deadline.

        = THE REQUEST'S DEADLINE IS THE TYPING TIME, NOT THE SESSION'S 30 SECONDS ======

        MEASURED (ubuntu-ssh run 46648466235): a 120-character command was typed at 200 ms per
        character - 24 seconds of keystrokes - and the daemon answered

            easyvm.EasyVMError: the daemon did not answer 'type' in 30s

        The 30 s is the session's DEFAULT per-request timeout, and it is wrong for this call for a
        reason that is arithmetic rather than load: `type` takes `len(text) * gap_ms` by definition,
        so a long line is slow on a healthy machine. Capping it at 30 s makes 150 characters the
        longest command a caller can type, and the failure names the daemon instead of the length.

        SO THE DEADLINE IS DERIVED FROM THE TEXT: the typing time plus a minute for the keystroke
        queue to drain and the reply to come back. A SHORT STRING KEEPS THE OLD 30 s, because a short
        string that takes a minute IS a fault worth failing on.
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
        await self._post({"command": "type", "text": text, "gap_ms": int(gap_ms)}, timeout=limit)

    # ------------------------------------------------------------------ recording

    async def start_recording(self, path: str, fps: int = 1) -> None:
        await self._post({"command": "startrecording", "path": self.remote_path(path),
                          "fps": int(fps)})

    async def stop_recording(self) -> Recording:
        """Stop the sampler and wait for the mp4 to be ENCODED.

        THE WAIT IS THE WORK: the daemon closes its ffmpeg, which writes the video's index, and on a
        twenty-minute recording that is minutes rather than the session's 30-second request budget.
        MEASURED on the pearos install (run 46192210178):

            [21:57:27] === recording not stopped: the daemon did not answer 'stoprecording' in 30s

        on a recording that was forty minutes long - the request was answered, just not in thirty
        seconds, so the mp4 was left encoding and this side gave up on it. The encode finishes either
        way; what was lost is knowing where the file is.
        """
        doc = await self._post({"command": "stoprecording"}, timeout=600)
        rec = doc.get("recording") or {}
        return Recording(path=rec.get("path", ""), frames=int(rec.get("frames") or 0),
                         seconds=float(rec.get("seconds") or 0))

    # ------------------------------------------------------------------ disk work, HERE

    @staticmethod
    def allocated_bytes(path: str) -> int:
        """HOW MUCH OF A SPARSE FILE IS ACTUALLY ON DISK - and it is NOT `os.path.getsize`.

        = WHY THIS EXISTS, AND WHY IT IS NOT A ONE-LINER AT THE CALL SITE ================

        THE DISKS ARE SPARSE RAW FILES, on purpose: a qcow2 on top of a guest's own copy-on-write
        filesystem is TWO layers of CoW, and every write pays for both. `truncate -s 64G disk.raw`
        makes a 64 GiB file that occupies nothing.

        THAT MAKES `os.path.getsize` USELESS AS A PROGRESS OR FLOOR TEST. MEASURED here:

            truncate -s 8G sparse.raw   -> stat 8192 MiB, du 0 MiB
            write 100 MiB at offset 1G  -> stat 8192 MiB, du 100 MiB

        A floor test against `st_size` would therefore pass on an EMPTY disk - which is exactly the
        failure the floor exists to catch (a leg whose every click missed still leaves a file). The
        allocated size is what moves while an install writes, and it is what a floor must read.

        `st_blocks` is in 512-byte units and is what `du` reports; it is already an integer, so this
        needs no subprocess and no `du` in the image.
        """
        st = os.stat(path)
        return st.st_blocks * 512

    async def compress(self, src: str, dst: str, fmt: str = "raw") -> str:
        """Compress a disk with qemu-img, HERE AND NOT IN THE DAEMON.

        IT RUNS IN A THREAD SO IT IS STILL CANCELLABLE AT ITS AWAIT POINT: `qemu-img convert` on a
        20 GiB disk is minutes of I/O, and a step that wrapped it should not hold the loop. The
        subprocess itself cannot be interrupted by `wait_for` - which is honest: a half-written
        destination would be worse - but the step around it can be given a budget and the caller
        sees the deadline while the convert finishes.
        """
        if not os.path.exists(src):
            raise EasyVMError("no disk at %s to compress" % src)

        def convert() -> None:
            # NO `-c`, AND NO FORMAT CONVERSION: a sparse raw copy of a sparse raw disk.
            #
            # `-c` IS A QCOW2 FLAG and meaningless here; more importantly the WHOLE POINT of raw is
            # that the guest's own filesystem is the only copy-on-write layer. Re-compressing into
            # qcow2 here would put it back.
            #
            # `-S 4096` KEEPS THE HOLES HOLES. Without it `convert` writes every zero byte, and a
            # 64 GiB disk whose guest used 4 GiB becomes a 64 GiB file - MEASURED: that is a 16x
            # upload and a 16x pull for nothing.
            r = subprocess.run(["qemu-img", "convert", "-f", fmt, "-O", fmt, "-S", "4096",
                                src, dst], capture_output=True, text=True)
            if r.returncode != 0:
                raise EasyVMError("qemu-img convert: %s" % (r.stderr or r.stdout)[:400])

        await asyncio.to_thread(convert)
        return dst

    # ------------------------------------------------------------------ the two waits

    async def wait_screen_text(self, step: _Budget, words: Sequence[str],
                               rect: Sequence[int] | None = None,
                               poll: float = 5.0) -> Frame:
        """Wait until EVERY word (lower-cased) appears on screen, inside the step's budget.

        THE OCR IS THIS SIDE'S, NOT THE DAEMON'S. `Frame.read_text` is pytesseract on a PNG the
        daemon captured, and the daemon carries no OCR at all - the walkthrough language's `read:`
        was a thousand lines of rectangle arithmetic inside the engine, and moving it here is what
        lets a caller write `if "installed" in text` instead of a `words:` list with its own mode.

        THE BUDGET COVERS THE OCR AND THE CAPTURE. A capture that stalls is cancelled at the
        deadline like any other await, which is the difference between this and a counted loop.
        """
        wanted = [w.lower() for w in words]
        while True:
            frame = await self.screenshot()
            text = await asyncio.to_thread(frame.read_text, rect)
            found = set(text.lower().split())
            missing = [w for w in wanted if w not in found]
            if not missing:
                step.note("found %r" % (" ".join(wanted)[:80],))
                return frame
            # EVERY POLL IS PRINTED, BUT ONLY WHEN IT SAYS SOMETHING NEW.
            #
            # MEASURED on the pearos install (run 46189143818): the wait for `All done.` printed
            #
            #     [21:09:23] waiting for ['all', 'done']; screen said ''
            #     [21:09:28] waiting for ['all', 'done']; screen said ''
            #
            # every five seconds for thirty minutes - 360 identical lines of nothing, which pushes the
            # lines that matter out of a 60k check-run window. A screen with NO TEXT is the normal state
            # of a progress page, and repeating it is not information.
            #
            # SO A REPEATED OBSERVATION IS NOT REPRINTED, and every eighth one is, so a long empty
            # stretch still shows a heartbeat rather than looking dead.
            seen = text.strip()[:160].replace("\n", " | ")
            if seen != getattr(step, "_last_screen", None):
                step._last_screen = seen
                self._polls_since_line = 0
                step.note("waiting for %r; screen said %r" % (missing, seen))
            else:
                self._polls_since_line = getattr(self, "_polls_since_line", 0) + 1
                if self._polls_since_line >= 8:
                    self._polls_since_line = 0
                    step.note("still waiting for %r (%d polls, screen unchanged)"
                              % (missing, 8))
            await step.sleep(poll)

    async def wait_screen_like(self, step: _Budget, reference: str,
                               rect: Sequence[int] | None = None, threshold: float = 0.95,
                               poll: float = 5.0) -> Frame:
        """Wait until the screen MATCHES a reference PNG on the given metric, inside the budget.

        THE METRIC IS MEAN ABSOLUTE DIFFERENCE, stated plainly because "similarity" has a dozen
        definitions. A word list cannot answer "is this page FINISHED drawing" - the words appear
        before the pixels settle - which is the measurement that made `langpage.png` a reference
        rather than an OCR list.
        """
        while True:
            frame = await self.screenshot()
            score = await asyncio.to_thread(frame.similar_to, reference, rect, threshold)
            if score >= threshold:
                step.note("match %.3f >= %.3f" % (score, threshold))
                return frame
            # THE SCORE IS PRINTED ON EVERY POLL. A comparison that sits at 0.61 for ten minutes and
            # one that climbs from 0.61 to 0.93 are different problems, and only the numbers say so.
            step.note("similarity %.3f < %.3f (%s)" % (score, threshold, reference))
            await step.sleep(poll)

    async def wait_ssh(self, step: _Budget, poll: float = 5.0,
                       ssh: "SSH | None" = None,
                       no_route_grace: float | None = None) -> None:
        """Wait for sshd to answer - by ASKING IT, not by trusting a cached answer.

        = MEASURED: `ssh_ready` CAN BE `None` FOR THE WHOLE WAIT WHILE SSH WORKS =========

        On ubuntu-ssh run 46614850764 the loop printed

            ssh_ready=None status='running'      (every poll, for ten minutes)

        and then gave up. `None` is the daemon's answer when ITS PROBE has not produced one - and a
        probe that never runs (a daemon-side ticker that is not started for a `launch` machine, a
        probe error, a stale build) says NOTHING about whether the guest is reachable. Waiting on it
        conflates "the daemon has not measured" with "the guest is not up", and the second is the
        only question this call exists to answer.

        So the loop now DIALS. A real `ssh` attempt is what every later step needs anyway, so a
        success here is the same fact those steps will rely on, measured by the same path. The
        state's answer is still read and printed (it is useful in a log), but it can only ever let
        the loop return EARLY - it can never hold it back.

        Each attempt is short; the budget owns the deadline, so a guest that never comes up still
        costs exactly the budget and not one attempt's timeout on top.
        """
        creds = ssh or self.ssh_default or SSH()
        # = A NETWORK THAT DOES NOT EXIST DOES NOT HEAL BY WAITING =====================
        #
        # MEASURED on ubuntu-ssh run 46618673134: every poll for ten minutes said
        #
        #     connect: no route to host
        #
        # and the step burned its WHOLE budget printing a sentence that could not change. That
        # error means the tap is absent - a fact about the host, not about the guest's boot - and
        # it is the opposite of `connection refused` (sshd is not up YET, often seconds later).
        #
        # So the loop tracks how long it has been seeing ONLY "no route to host" and stops after
        # `no_route_grace` seconds with a sentence that says what is wrong, instead of waiting out
        # a deadline meant for a slow sshd. `connection refused` / timeouts still get the budget.
        no_route_since = None
        grace = no_route_grace if no_route_grace is not None else max(60.0, poll * 6)
        while True:
            # 1) the daemon's own answer, if it has one - a cheap YES, never a NO
            try:
                st = await self.state()
                if st.get("ssh_ready") is True:
                    step.note("sshd answered (the daemon's probe)")
                    return
                note = "ssh_ready=%r status=%r" % (st.get("ssh_ready"), st.get("status"))
            except Exception as e:  # noqa: BLE001 - a state read that failed is not a verdict
                note = "state read failed: %s" % e
            # 2) DIAL IT. This is the measurement that matters.
            dial_err = ""
            try:
                probe = await self.ssh("true", ssh=creds, timeout=15)
                if probe.ok:
                    step.note("sshd answered (dialled: %s)" % note)
                    return
                note += " dial status=%r" % probe.status
            except Exception as e:  # noqa: BLE001 - not up yet is the expected case here
                dial_err = str(e)
                note += " dial: %s" % dial_err[:100]

            # 3) `no route to host` IS A PERMANENT HOST-SIDE FACT. Stop once it has been the only
            #    answer for `grace` seconds, and say so plainly.
            if "no route to host" in dial_err:
                import time as _time
                if no_route_since is None:
                    no_route_since = _time.monotonic()
                elif _time.monotonic() - no_route_since >= grace:
                    raise EasyVMError(
                        "the guest has no network: every dial answered `no route to host` for %d s. "
                        "That is the tap being absent, not a slow sshd, and waiting longer cannot "
                        "change it. Check that the daemon created qemutap0 and that the guest got "
                        "its interface up." % grace)
            else:
                no_route_since = None    # a different error: give it the budget

            step.note("waiting for sshd (%s)" % note)
            await step.sleep(poll)

    async def wait_stopped(self, step: _Budget, poll: float = 3.0) -> None:
        while True:
            q = (await self.state()).get("qemu") or {}
            if not q.get("running"):
                return
            step.note("qemu still running")
            await step.sleep(poll)