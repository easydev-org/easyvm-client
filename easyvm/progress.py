"""easyvm.progress — the log a person watching a 40-minute install actually needs.

= WHY THIS IS ITS OWN MODULE ==========================================================

    A CI log is read by somebody asking ONE question: "what is it doing, and is it stuck". Three
    things answer it, and none of them is a bare `print`:

        WHEN     a clock, so "still waiting" and "just started" are different lines
        WHAT     the step, the attempt, the percentage - the number that moves
        WHY      what the last observation was: OCR text, a similarity score, an error

    A wait that printed nothing for ten minutes reads as a hang. A download that printed once at
    "0 of 6 GiB" reads as a hang. The lines here are the ones that separate the two.

= THROTTLING IS THE HARD PART =========================================================

    An OCR comparison every second, printed, is a log nobody can read and a CI cost. A download that
    prints every megabyte is 6000 lines for one ISO. So the rule is:

        PRINT WHEN THE NUMBER MOVED ENOUGH, OR WHEN A SECOND HAS PASSED - whichever is less often.

    For a progress bar that is "a new 1% or 10 seconds"; for a wait it is "a new observation, at most
    once every few seconds". `Every` below is that rule, and it is one place rather than a condition
    copied into every loop.

= NOTHING HERE RAISES =================================================================

    A log line that throws would fail a leg for the sake of a percentage. Every function here is
    best-effort, and a pipe that closed early (`| head`) is ignored rather than raising BrokenPipe.
"""

from __future__ import annotations

import sys
import time

__all__ = ["step", "note", "progress", "Every", "human_bytes", "human_seconds",
           "say", "warn", "error"]


def human_bytes(n: float) -> str:
    """`6.0 GiB`, `940 MiB`, `12 KiB` - so a reader does not count zeros."""
    for unit, size in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= size:
            return "%.1f %s" % (n / size, unit)
    return "%d B" % n


def human_seconds(s: float) -> str:
    """`1m20s`, `45s`, `2h05m` - the shape a duration is read in, not 5000."""
    if s >= 3600:
        return "%dh%02dm" % (int(s // 3600), int(s % 3600 // 60))
    if s >= 60:
        return "%dm%02ds" % (int(s // 60), int(s % 60))
    return "%ds" % int(s)


def _out(line: str) -> None:
    """One line, flushed, and a closed pipe is not an error.

    `print(..., flush=True)` IS NOT ENOUGH UNDER A PIPE: when `log-stream` reads this through a pipe,
    Python block-buffers stdout, so a line sits in a 4 KiB buffer until it fills - which for a
    progress line every ten seconds means the "live" log is empty for minutes. The flush is what
    makes it live, and `BrokenPipeError` is caught because `| head` closes early by design.
    """
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, ValueError):
        pass


def say(text: str, indent: int = 2) -> None:
    """One indented line, flushed - the replacement for `print` everywhere in this package.

    `print` BLOCK-BUFFERS WHEN STDOUT IS A PIPE, AND IN CI IT ALWAYS IS. `log-stream` reads this
    process through a pipe, so a bare `print("=== boot the disk")` can sit in a 4 KiB buffer until
    enough other output fills it - which for a line printed once a minute means the "live" log is
    silent. Every line this package writes goes through here for that reason, and `flush=True` on
    each `print` would be the same thing written 22 times instead of once.
    """
    _out(" " * indent + text)


def warn(text: str) -> None:
    """A warning: flushed to stderr, so it is visible even when stdout is buffered by a reader."""
    try:
        sys.stderr.write("::warning::" + text + "\n")
        sys.stderr.flush()
    except (BrokenPipeError, ValueError):
        pass


def error(text: str) -> None:
    """An error, in the annotation syntax GitHub renders as a red line in the job summary."""
    try:
        sys.stderr.write("::error::" + text + "\n")
        sys.stderr.flush()
    except (BrokenPipeError, ValueError):
        pass


def step(name: str, kind: str = "") -> None:
    """A phase banner: `[12:34:56] === boot the disk`.

    THE CLOCK IS THE POINT. Two lines with the same text three minutes apart are a wait; the same
    text two seconds apart is a loop that is not moving. Without the time a reader cannot tell.
    """
    stamp = time.strftime("%H:%M:%S")
    _out("[%s] === %s%s" % (stamp, name, (" (%s)" % kind) if kind else ""))


def note(text: str) -> None:
    """A one-off observation, indented under the current step, WITH THE CLOCK.

    THE TIME IS WHAT MAKES A REPEATED NOTE USEFUL. `similarity 0.61 < 0.92` printed once says
    nothing; printed with a timestamp every five seconds it says "this page has been at 0.61 for two
    minutes", which is the difference between waiting and being stuck.
    """
    _out("    [%s] %s" % (time.strftime("%H:%M:%S"), text))


class Every:
    """`if it.due(): print(...)` - a throttle that respects BOTH a percentage and a clock.

    A PROGRESS BAR WANTS BOTH. "Every 1%" prints 100 lines for an ISO, which is fine, and then 100
    lines in the last ten seconds, which is not. "Every 10 seconds" says nothing while a transfer is
    stalled at the same byte. So a line is printed when EITHER the percentage moved by `percent` OR
    `seconds` have passed - and never more often than `min_seconds`.
    """

    def __init__(self, percent: float = 1.0, seconds: float = 10.0, min_seconds: float = 1.0):
        self.percent = percent
        self.seconds = seconds
        self.min_seconds = min_seconds
        self._last_at = 0.0
        self._last_pct = -1.0

    def due(self, fraction: float | None = None) -> bool:
        now = time.monotonic()
        if now - self._last_at < self.min_seconds:
            return False
        if fraction is None:
            if now - self._last_at >= self.seconds:
                self._last_at = now
                return True
            return False
        pct = fraction * 100.0
        # THE CLOCK WINS WHEN THE NUMBER HAS NOT MOVED, AND THAT IS THE WHOLE POINT.
        #
        # MEASURED by `tests/test_progress.py`: a transfer stalled at the same byte never printed,
        # because the percentage branch answered False before the clock branch was reached - so a
        # download that stopped making progress was the one case the log said nothing about. It read
        # as a hang, which is exactly what a progress line is supposed to distinguish.
        if pct - self._last_pct >= self.percent or self._last_pct < 0:
            self._last_at = now
            self._last_pct = pct
            return True
        if now - self._last_at >= self.seconds:
            self._last_at = now
            self._last_pct = pct
            return True
        return False


def progress(label: str, done: int, total: int, *, started: float,
             it: Every) -> None:
    """`a transfer that says where it is and how long it will take`.

        downloading ubuntu.iso   1.2 GiB / 6.0 GiB   20%   8.4 MiB/s   eta 9m40s

    THE RATE AND THE ETA ARE WHAT MAKE A LONG TRANSFER BEARABLE AND A STALL OBVIOUS: a rate that
    drops to 200 KiB/s is a different problem from one that stays at 8 MiB/s, and the reader sees
    which without doing arithmetic.
    """
    if not it.due(done / total if total else None):
        return
    elapsed = max(time.monotonic() - started, 1e-6)
    rate = done / elapsed
    eta = (total - done) / rate if rate > 0 else 0
    pct = (done / total * 100.0) if total else 0.0
    _out("    %-22s %s / %s  %5.1f%%  %s/s  eta %s"
         % (label, human_bytes(done), human_bytes(total), pct,
            human_bytes(rate), human_seconds(eta)))