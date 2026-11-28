"""Does the async runner STOP the machine and the recording when a step's budget expires?

THIS IS THE CONTRACT THE PIPELINE DEPENDS ON. A leg whose wait overruns must not leave a qemu
holding /dev/kvm, and must still leave its mp4 - `easyvm.asyncrun._run`'s `finally` is what does
that, and a test that only checked "it exited non-zero" would not prove the cleanup ran.

THE FAKE DAEMON COUNTS THE CALLS, so the assertion is about what the runner SENT, not about what
the script did.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from easyvm import asyncrun  # noqa: E402

PASS = 0
FAIL = 0


class Recorder:
    """A daemon that answers everything and records the command names it was sent."""

    def __init__(self, stall_state: float = 0.0):
        self.calls: list[str] = []
        self.stall_state = stall_state
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                outer.calls.append(req.get("command", ""))
                cmd = req.get("command")
                if cmd == "state":
                    import time
                    time.sleep(outer.stall_state)
                    doc = {"ok": True, "state": {"status": "running", "ssh_ready": False,
                                                 "qemu": {"running": True}}}
                elif cmd == "stoprecording":
                    doc = {"ok": True, "recording": {"path": "run.mp4", "frames": 7, "seconds": 3.5}}
                else:
                    doc = {"ok": True, "state": {"status": "running"}}
                body = json.dumps(doc).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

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


SCRIPT = '''
import asyncio
from easyvm.asyncvm import budget

async def run(vm, work):
    await vm.start_recording(str(work / "run.mp4"))
    async with budget(2, "a wait that never finishes"):
        while True:
            await vm.state()
            await asyncio.sleep(0.2)
'''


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


def test_an_overrun_still_records_and_stops():
    srv = Recorder()
    try:
        with tempfile.TemporaryDirectory() as td:
            script = pathlib.Path(td) / "overrun.py"
            script.write_text(SCRIPT)
            code = asyncrun.main([str(script), "--work", td, "--daemon", srv.url])
        assert code == 1, "an overrun must exit non-zero, got %r" % code
        assert "startrecording" in srv.calls, "the script started a recording"
        assert "stoprecording" in srv.calls, \
            "the recording was NOT stopped - the mp4 would be lost. calls: %r" % srv.calls
        assert "stop" in srv.calls, \
            "the machine was NOT stopped - /dev/kvm would stay held. calls: %r" % srv.calls
        # AND IN THAT ORDER: the video before the machine, so the shutdown is in the video.
        i_rec = srv.calls.index("stoprecording")
        i_stop = srv.calls.index("stop")
        assert i_rec < i_stop, "the machine was stopped before the recording: %r" % srv.calls
        print("       calls: %s" % " ".join(srv.calls[:6]))
    finally:
        srv.stop()


def test_a_script_that_raises_is_still_cleaned_up():
    srv = Recorder()
    try:
        with tempfile.TemporaryDirectory() as td:
            script = pathlib.Path(td) / "boom.py"
            script.write_text("async def run(vm, work):\n    raise RuntimeError('boom')\n")
            code = asyncrun.main([str(script), "--work", td, "--daemon", srv.url])
        assert code == 1
        assert "stop" in srv.calls, "a raising script must still stop the machine: %r" % srv.calls
    finally:
        srv.stop()


def test_a_synchronous_script_is_refused_by_name():
    srv = Recorder()
    try:
        with tempfile.TemporaryDirectory() as td:
            script = pathlib.Path(td) / "sync.py"
            script.write_text("def run(vm, work):\n    pass\n")
            code = asyncrun.main([str(script), "--work", td, "--daemon", srv.url])
        assert code != 0, "a sync run() must be refused"
        assert "stop" in srv.calls, "the refusal must still stop the machine"
    finally:
        srv.stop()


def main() -> int:
    for name, fn in [
        ("an overrun still records and stops", test_an_overrun_still_records_and_stops),
        ("a script that raises is still cleaned up", test_a_script_that_raises_is_still_cleaned_up),
        ("a synchronous script is refused by name", test_a_synchronous_script_is_refused_by_name),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())