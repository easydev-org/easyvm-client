"""easyvm.asyncrun — run a walkthrough as coroutines, with a hard budget per step.

= WHY A SECOND RUNNER ==============================================================

    `easyvm-run` runs a synchronous script and is what every leg uses today. It has one defect that
    took three failed legs to see: its waits are loops, so their budgets are only true when each
    iteration returns quickly. A `wait_ssh` whose socket connects and then stalls spends 30 seconds
    inside ONE iteration, and thirty iterations is then 600 + 30x30 - and nothing outside the script
    can stop it, because the process is blocked in a read.

    This runner runs the SAME walkthrough as coroutines. Every step's body is wrapped in
    `asyncio.wait_for`, so the deadline cancels it wherever it is - inside a request, inside a
    sleep - and the runner then STOPS THE MACHINE, STOPS THE RECORDING (which encodes the mp4) and
    exits non-zero. That is the "熔断" the pipeline needs: a leg that overruns costs its budget, not
    its budget plus whatever the guest was doing.

= WHAT A WALKTHROUGH LOOKS LIKE HERE ================================================

    async def run(vm, work):                       # `vm` is AsyncEasyVM
        async with budget(1800, "install") as step:
            await install(vm, step, work)

    `budget` is re-exported so a script imports it from here and nothing else.

= THE FINALISATION IS NOT OPTIONAL AND NOT THE SCRIPT'S ==============================

    A script can forget a `finally`. The runner cannot: on ANY exit - success, a raised error, a
    `StepTimeout`, or Ctrl-C - it runs the same three things in order: stop the machine (releases
    /dev/kvm), stop the recording (the daemon encodes the mp4 and this prints where), and report.
    A recording stopped before the machine is stopped would miss the shutdown; a machine stopped
    before the recording would fail to screendump. The order is the point.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import pathlib
import sys
import time
import traceback

from .asyncvm import AsyncEasyVM, StepTimeout, budget
from .progress import error, say, step, warn

__all__ = ["main", "budget", "StepTimeout"]


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location("walkthrough", path)
    if spec is None or spec.loader is None:
        raise SystemExit("cannot load %s" % path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["walkthrough"] = mod
    spec.loader.exec_module(mod)
    return mod


async def _wait_for_daemon(vm: AsyncEasyVM, timeout: float = 120.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    last: Exception | None = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            await vm.state()
            return
        except Exception as e:  # noqa: BLE001 - any refusal means "not yet"
            last = e
            await asyncio.sleep(2)
    raise SystemExit("the daemon never answered within %.0fs: %s" % (timeout, last))


async def _run(script: pathlib.Path, work: pathlib.Path, daemon: str,
               work_name: str, daemon_work: str) -> int:
    vm = AsyncEasyVM(daemon, work=work_name, daemon_work=daemon_work)
    started = time.monotonic()
    code = 0
    recording = False
    failed_step = ""
    try:
        await _wait_for_daemon(vm)
        mod = _load(script)
        run = getattr(mod, "run", None) or getattr(mod, "main", None)
        if run is None:
            raise SystemExit("%s defines neither run() nor main()" % script)
        # THE SCRIPT IS A COROUTINE. `iscoroutinefunction` is checked rather than assumed so a
        # synchronous `run` gets a sentence instead of `await NoneType`.
        import inspect
        if not inspect.iscoroutinefunction(run):
            raise SystemExit("%s: run() must be `async def` for the async runner; use easyvm-run "
                             "for a synchronous walkthrough" % script)
        recording = True
        await run(vm, work)
    except StepTimeout as e:
        # THE MESSAGE IS THE WHOLE POINT: which step, how long, and what it last saw.
        error(str(e))
        code = 1
        failed_step = getattr(e, "step", "") or ""
    except SystemExit as e:
        # `SystemExit` CARRIES EITHER A CODE OR A MESSAGE, and `int()` on a message raises. A script
        # that raised `SystemExit("...")` - which is how this runner refuses a synchronous `run()`,
        # and how a walkthrough refuses a missing disk - must become a non-zero code with the
        # message printed, not a `ValueError` inside the handler.
        if isinstance(e.code, str):
            error(str(e.code))
            code = 1
        else:
            code = int(e.code or 0)
    except asyncio.CancelledError:
        error("the run was cancelled")
        code = 1
    except Exception:  # noqa: BLE001 - a walkthrough's own error is the verdict
        traceback.print_exc()
        code = 1
    finally:
        # A FAILED RUN LEAVES ITS OWN SCREEN, AT THE RESOLUTION THE SCRIPT COMPARES.
        #
        # MEASURED: the recording is 1280x800 and the frames a walkthrough compares are 1920x1080, so
        # a reference picture cut from the mp4 is a picture at the WRONG SIZE - an encryption page
        # that looked identical to its reference differed by 0.12. This is the only place that can
        # write the real frame without every walkthrough doing it: the runner knows the work
        # directory, and it is here on ANY exit, including a StepTimeout.
        if code != 0 and recording:
            try:
                frame = await vm.screenshot()
                # THE FILE NAME SAYS WHICH PAGE IT IS: a leg that failed waiting for `encryption`
                # leaves `screen-at-failure--encryption.png`, and that frame IS the encryption page -
                # so it can be used as the reference without cutting anything out of a recording.
                safe = "".join(c if (c.isalnum() or c in "._-") else "-"
                               for c in failed_step)[:60]
                target = pathlib.Path(work) / (
                    "screen-at-failure--%s.png" % safe if safe else "screen-at-failure.png")
                target.write_bytes(frame.png)
                warn("the screen at failure: %s (%dx%d, %d bytes)"
                     % (target.name, frame.width, frame.height, len(frame.png)))
            except Exception as e:  # noqa: BLE001 - a screenshot must never hide the real error
                warn("could not take the screen at failure: %s" % e)
        # IN THIS ORDER, AND IN THIS ORDER ONLY. The recording is stopped FIRST so the shutdown the
        # script asked for is in the video; then the machine goes, which releases /dev/kvm for the
        # next leg. Each is attempted even if the one before it failed - a failed encode must not
        # leave a qemu running.
        if recording:
            try:
                rec = await vm.stop_recording()
                say("recording: %s (%d frames, %.0fs)" % (rec.path, rec.frames, rec.seconds))
            except Exception as e:  # noqa: BLE001
                warn("could not stop the recording: %s" % e)
        try:
            await vm.stop()
        except Exception as e:  # noqa: BLE001 - a stop failure must not mask the real error
            warn("could not stop the machine: %s" % e)
        await vm.close()

    (step if code == 0 else error)("walkthrough %s: %s in %.0fs"
                                   % (script.name, "PASSED" if code == 0 else "FAILED",
                                      time.monotonic() - started))
    return code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="easyvm-run-async")
    ap.add_argument("script", help="the walkthrough .py to run (async def run(vm, work))")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"),
                    help="the directory THIS process sees the shared work at")
    ap.add_argument("--daemon-work", default=os.environ.get("EASYVM_DAEMON_WORK", ""),
                    help="the name the DAEMON calls the same directory; empty means --work")
    ap.add_argument("--daemon", default=os.environ.get("EASYVM_DAEMON", "http://127.0.0.1:8080"))
    ap.add_argument("--var", action="append", default=[], metavar="K=V")
    a = ap.parse_args(argv)

    script = pathlib.Path(a.script)
    if not script.exists():
        raise SystemExit("no such walkthrough: %s" % script)

    for kv in a.var:
        if "=" not in kv:
            raise SystemExit("--var needs K=V, got %r" % kv)
        k, v = kv.split("=", 1)
        os.environ[k] = v
    os.environ.setdefault("EASYVM_WORK", a.work)

    daemon_work = a.daemon_work or a.work
    if daemon_work != a.work:
        say("work=%s (the daemon calls it %s)" % (a.work, daemon_work), indent=0)
    return asyncio.run(_run(script, pathlib.Path(a.work), a.daemon, a.work, daemon_work))


if __name__ == "__main__":
    sys.exit(main())