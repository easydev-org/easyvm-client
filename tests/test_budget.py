"""Does a budget actually cut off a STALLED request, or only a slow loop?

THIS IS THE TEST THAT MATTERS. A `for i in range(30): sleep(20)` passes a naive timeout test and
fails on a real runner, because one iteration can block for its own timeout inside a socket read.
The only way to prove the difference is a server that ACCEPTS the request and then never answers -
and to assert the STEP finishes at its budget rather than at budget + the server's delay.

`http.server` is used rather than aiohttp so the stall is real: the handler reads the request and
then sleeps, which is exactly the shape of an sshd that completes the TCP handshake and never
greets.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from easyvm.asyncvm import AsyncEasyVM, StepTimeout, budget  # noqa: E402

PASS = 0
FAIL = 0


class StallServer:
    """Answers /api/command by HANGING for `stall` seconds, then answering."""

    def __init__(self, stall: float):
        self.stall = stall
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                # THE STALL. A real guest's sshd does this after `connect`: the socket is open and
                # nothing arrives.
                time.sleep(outer.stall)
                body = b'{"ok": true, "state": {"status": "running"}}'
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
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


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


def test_a_stalled_request_is_cut_at_the_budget():
    """A server that hangs 30 s, a step with a 2 s budget: the step must end in ~2 s, not 30."""
    srv = StallServer(stall=30.0)
    try:
        async def body():
            vm = AsyncEasyVM(srv.url, timeout=60)   # the REQUEST timeout is long on purpose
            try:
                async with budget(2.0, "wait for sshd") as step:
                    await vm.wait_ssh(step)
            finally:
                await vm.close()

        started = time.monotonic()
        try:
            asyncio.run(asyncio.wait_for(body(), timeout=20))
            raise AssertionError("the budget should have expired")
        except StepTimeout as e:
            elapsed = time.monotonic() - started
            assert "wait for sshd" in str(e), e
            assert 1.5 <= elapsed <= 5.0, \
                "the step took %.1fs for a 2s budget against a 30s stall - it is NOT cancellable" % elapsed
            print("       budget expired at %.2fs (server stalls %.0fs)" % (elapsed, srv.stall))
    finally:
        srv.stop()


def test_the_last_observation_is_reported():
    srv = StallServer(stall=5.0)
    try:
        async def body():
            vm = AsyncEasyVM(srv.url, timeout=60)
            try:
                async with budget(1.0, "probe") as step:
                    step.note("ssh_ready=False")
                    await step.sleep(5)
            finally:
                await vm.close()
        try:
            asyncio.run(asyncio.wait_for(body(), timeout=10))
            raise AssertionError("should have expired")
        except StepTimeout as e:
            assert "ssh_ready=False" in str(e), e
    finally:
        srv.stop()


def test_a_fast_answer_is_not_delayed():
    """The budget must not add latency to a step that finishes."""
    srv = StallServer(stall=0.0)
    try:
        async def body():
            vm = AsyncEasyVM(srv.url, timeout=10)
            try:
                async with budget(30.0, "quick") as step:
                    await vm.state()
                return time.monotonic()
            finally:
                await vm.close()
        started = time.monotonic()
        asyncio.run(asyncio.wait_for(body(), timeout=10))
        assert time.monotonic() - started < 3, "a fast step waited for its budget"
    finally:
        srv.stop()


def main() -> int:
    for name, fn in [
        ("a stalled request is cut at the budget", test_a_stalled_request_is_cut_at_the_budget),
        ("the last observation is in the timeout", test_the_last_observation_is_reported),
        ("a fast answer is not delayed", test_a_fast_answer_is_not_delayed),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())