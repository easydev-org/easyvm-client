"""Does the log say what a person watching needs: the clock, the progress, the OCR text, the score?

A LOG IS A FEATURE AND IT REGRESSES SILENTLY. A wait that stops printing a line an hour in looks
exactly like a healthy one until somebody reads it. These tests pin the four things that make a
40-minute install observable.
"""
from __future__ import annotations

import io
import pathlib
import sys
import time
from contextlib import redirect_stdout

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from easyvm.progress import Every, human_bytes, human_seconds, note, progress, step  # noqa: E402

PASS = 0
FAIL = 0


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


def test_a_step_prints_the_clock_and_the_name():
    buf = io.StringIO()
    with redirect_stdout(buf):
        step("wait for sshd", "10 minutes")
    line = buf.getvalue()
    assert line.startswith("[") and "] === wait for sshd" in line, line
    assert "(10 minutes)" in line, line
    # A TIME, not a duration: HH:MM:SS
    stamp = line[1:line.index("]")]
    assert len(stamp.split(":")) == 3, "the stamp is not HH:MM:SS: %r" % stamp


def test_a_note_has_a_clock_and_is_indented():
    buf = io.StringIO()
    with redirect_stdout(buf):
        note("similarity 0.610 < 0.920")
    line = buf.getvalue().rstrip("\n")
    assert line.startswith("    ["), "a note is not indented with a clock: %r" % line
    assert "similarity 0.610" in line


def test_progress_reports_the_rate_and_the_eta():
    buf = io.StringIO()
    it = Every(percent=0, seconds=0, min_seconds=0)
    with redirect_stdout(buf):
        progress("ubuntu.iso", 1024 ** 3, 6 * 1024 ** 3, started=time.monotonic() - 120, it=it)
    line = buf.getvalue()
    assert "1.0 GiB / 6.0 GiB" in line, line
    assert "%" in line and "eta " in line, line
    assert "/s" in line, "the rate is missing: %r" % line


def test_the_throttle_respects_both_the_percentage_and_the_clock():
    it = Every(percent=10, seconds=10, min_seconds=0)
    assert it.due(0.0) is True, "the first call must print"
    assert it.due(0.02) is False, "2% is not 10%"
    assert it.due(0.05) is False
    assert it.due(0.11) is True, "11% is a new ten"
    assert it.due(0.12) is False


def test_a_transfer_that_never_moves_still_prints_on_the_clock():
    """A stalled download at the same byte must still produce a line, or it reads as a hang."""
    it = Every(percent=10, seconds=0.05, min_seconds=0)
    assert it.due(0.5) is True
    assert it.due(0.5) is False, "the clock has not passed yet"
    time.sleep(0.06)
    assert it.due(0.5) is True, "the same byte with a second passed must print"


def test_human_units():
    assert human_bytes(6 * 1024 ** 3) == "6.0 GiB"
    assert human_bytes(940 * 1024 ** 2) == "940.0 MiB"
    assert human_bytes(512) == "512 B"
    assert human_seconds(80) == "1m20s"
    assert human_seconds(7500) == "2h05m"


def test_a_closed_pipe_does_not_raise():
    """`| head` closes the pipe; a progress line must not fail the leg."""
    class Boom(io.StringIO):
        def write(self, *a):
            raise BrokenPipeError()
    old = sys.stdout
    sys.stdout = Boom()
    try:
        step("anything")        # must not raise
        note("anything")
    finally:
        sys.stdout = old


def test_no_bare_print_anywhere_in_the_package():
    """A `print` in a piped process BLOCK-BUFFERS, so the "live" log is silent for minutes.

    THIS IS A REGRESSION GUARD, NOT A STYLE RULE. MEASURED: `log-stream` reads the runner through a
    pipe, and a `print("=== boot the disk")` can sit in a 4 KiB buffer until enough other output
    fills it. There were 22 of them when this test was written - every one of them a line that would
    appear late in a log people read to find out what is happening NOW.
    """
    import ast
    pkg = pathlib.Path(__file__).resolve().parents[1] / "easyvm"
    offenders = []
    for f in sorted(pkg.glob("*.py")):
        src = f.read_text()
        # A DOCSTRING IS NOT CODE. The first version of this check flagged `progress.py`'s own
        # docstring - `if it.due(): print(...)` - which is a sentence explaining the API, not a
        # buffered line. Walking the AST skips every string and every comment by construction.
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "print"):
                offenders.append("%s:%d print(...)" % (f.name, node.lineno))
    assert not offenders, "bare print() in the package (it block-buffers under a pipe):\n  " + \
        "\n  ".join(offenders)


def test_say_warn_and_error_flush():
    """Each must write immediately, because a reader is waiting on the line."""
    import easyvm.progress as prog

    class Watch(io.StringIO):
        def __init__(self):
            super().__init__()
            self.flushed = 0

        def flush(self):
            self.flushed += 1

    for fn, args, expect in [
        (prog.say, ("a line",), "a line"),
        (prog.warn, ("careful",), "::warning::careful"),
        (prog.error, ("broken",), "::error::broken"),
    ]:
        old_out, old_err = sys.stdout, sys.stderr
        w = Watch()
        stream = sys.stderr if fn in (prog.warn, prog.error) else sys.stdout
        if fn in (prog.warn, prog.error):
            sys.stderr = w
        else:
            sys.stdout = w
        try:
            fn(*args)
        finally:
            sys.stdout, sys.stderr = old_out, old_err
        assert expect in w.getvalue(), w.getvalue()
        assert w.flushed >= 1, "%s did not flush" % fn.__name__


def test_a_step_note_is_printed_and_kept():
    """`_Budget.note` MUST WRITE THE LINE OUT, not only store it.

    MEASURED on the first sd-linux python leg (run 46186924989): `wait_screen_text` called `note` on
    every poll and the live log showed three lines and then NINE MINUTES OF SILENCE - because `note`
    stored the observation in `self.last` and printed nothing. A wait that says nothing is
    indistinguishable from a hang.

    BOTH HALVES ARE NEEDED: the line, now; and `self.last`, so a timeout's message can quote what the
    step last saw.
    """
    from easyvm.asyncvm import _Budget
    buf = io.StringIO()
    b = _Budget(name="wait for vda", seconds=10, deadline=time.monotonic() + 10)
    with redirect_stdout(buf):
        b.note("waiting for 'vda'; screen said ''")
    out = buf.getvalue()
    assert "waiting for 'vda'" in out, "note printed nothing: %r" % out
    assert out.startswith("    ["), "note is not indented with a clock: %r" % out
    assert b.last == "waiting for 'vda'; screen said ''", b.last


def main() -> int:
    for name, fn in [
        ("a step prints the clock and the name", test_a_step_prints_the_clock_and_the_name),
        ("a note has a clock and is indented", test_a_note_has_a_clock_and_is_indented),
        ("progress reports the rate and the eta", test_progress_reports_the_rate_and_the_eta),
        ("the throttle respects percent and clock", test_the_throttle_respects_both_the_percentage_and_the_clock),
        ("a stalled transfer still prints", test_a_transfer_that_never_moves_still_prints_on_the_clock),
        ("human units", test_human_units),
        ("a closed pipe does not raise", test_a_closed_pipe_does_not_raise),
        ("no bare print in the package", test_no_bare_print_anywhere_in_the_package),
        ("say/warn/error flush", test_say_warn_and_error_flush),
        ("a step note is printed and kept", test_a_step_note_is_printed_and_kept),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())