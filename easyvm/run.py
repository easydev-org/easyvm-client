"""easyvm-run — run a Python walkthrough against a daemon.

    easyvm-run ssh.py [--work /work] [--daemon http://127.0.0.1:8080]

WHY A RUNNER AND NOT JUST `python ssh.py`

    Two things the CI needs that a bare `python` does not give: the daemon is started in the same
    container and takes a moment to answer, and a script that dies must leave the machine stopped
    rather than holding /dev/kvm. Both are the runner's, so the script itself stays a plain file
    that a person can also run by hand.

THE DAEMON IS NOT STARTED HERE. The container's command starts it (`easyvm serve ... &`) and the
runner waits for it, because the daemon is the long-lived process this container exists for.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import pathlib
import sys
import time
import traceback

from . import EasyVM, EasyVMError
from .progress import error, say, step, warn


def wait_for_daemon(vm: EasyVM, timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            vm.state()
            return
        except EasyVMError as e:
            last = e
            time.sleep(2)
    raise SystemExit("the daemon never answered within %.0fs: %s" % (timeout, last))


def load(path: pathlib.Path):
    """Import a walkthrough by path and return its module."""
    spec = importlib.util.spec_from_file_location("walkthrough", path)
    if spec is None or spec.loader is None:
        raise SystemExit("cannot load %s" % path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["walkthrough"] = mod
    spec.loader.exec_module(mod)
    return mod


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="easyvm-run")
    ap.add_argument("script", help="the walkthrough .py to run")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"),
                    help="the directory THIS process sees the shared work at")
    ap.add_argument("--daemon-work", default=os.environ.get("EASYVM_DAEMON_WORK", ""),
                    help="the name the DAEMON calls the same directory; empty means the same as --work")
    ap.add_argument("--daemon", default=os.environ.get("EASYVM_DAEMON", "http://127.0.0.1:8080"))
    ap.add_argument("--var", action="append", default=[], metavar="K=V",
                    help="a value the script reads with os.environ or ctx.var()")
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

    # TWO NAMES FOR ONE DIRECTORY, WHEN THE DAEMON IS ANOTHER CONTAINER. `--work` is what a script
    # and qemu-img must use; `--daemon-work` is what the request payloads must name.
    daemon_work = a.daemon_work or a.work
    if daemon_work != a.work:
        say("work=%s (the daemon calls it %s)" % (a.work, daemon_work), indent=0)
    vm = EasyVM(a.daemon, work=a.work, daemon_work=daemon_work)
    wait_for_daemon(vm)

    started = time.monotonic()
    code = 0
    try:
        mod = load(script)
        run = getattr(mod, "run", None) or getattr(mod, "main", None)
        if run is None:
            raise SystemExit("%s defines neither run() nor main()" % script)
        run(vm, pathlib.Path(a.work))
    except SystemExit as e:
        code = int(e.code or 0)
    except Exception:
        traceback.print_exc()
        code = 1
    finally:
        # A SCRIPT THAT FAILED STILL HAS A MACHINE, and leaving it running holds /dev/kvm for the
        # next leg. Stopping is unconditional; `stop` on an already-stopped machine is a no-op.
        try:
            vm.stop()
        except Exception as e:  # noqa: BLE001 - a stop failure must not mask the real error
            warn("could not stop the machine: %s" % e)

    (step if code == 0 else error)("walkthrough %s: %s in %.0fs"
                                   % (script.name, "PASSED" if code == 0 else "FAILED",
                                      time.monotonic() - started))
    return code


if __name__ == "__main__":
    sys.exit(main())
