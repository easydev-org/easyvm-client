"""Run the client tests without pytest.

WHY THIS FILE EXISTS: the machine this was written on has no network to install pytest into, and a
test that cannot run is not evidence. It implements just the parts of pytest the suite uses -
fixtures, `raises` - so `python3 tests/selftest.py` proves the same assertions.

The pytest file is the one to keep; this is the fallback for an offline box.
"""
from __future__ import annotations

import pathlib
import traceback

import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from easyvm import EasyVM, EasyVMError, SSH
from fake_daemon import FakeDaemon

PASS = 0
FAIL = 0


class raises:
    def __init__(self, exc, match=None):
        self.exc, self.match, self.value = exc, match, None

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            raise AssertionError("expected %s, nothing was raised" % self.exc.__name__)
        if not issubclass(et, self.exc):
            return False
        self.value = ev
        if self.match and self.match not in str(ev):
            raise AssertionError("message %r does not contain %r" % (str(ev), self.match))
        return True


def check(name, fn):
    global PASS, FAIL
    try:
        fn()
        print("  ok   %s" % name)
        PASS += 1
    except Exception:
        print("  FAIL %s" % name)
        traceback.print_exc()
        FAIL += 1


def main() -> int:
    d = FakeDaemon().start()
    try:
        vm = EasyVM(d.url, timeout=5)

        def launch_sends_flat_argv():
            vm.launch(disk="/work/disk.qcow2", args=["-m", "4096", "-smp", "4"], overlay=False)
            c = d.calls[-1]
            assert c["command"] == "launch"
            assert c["disk"] == "/work/disk.qcow2"
            assert c["args"] == ["-m", "4096", "-smp", "4"], "argv must be flat"
            assert c["overlay"] is False

        def launch_without_args_is_refused_locally():
            n = len(d.calls)
            with raises(ValueError, "args"):
                vm.launch(disk="/work/d.qcow2", args=[])
            assert len(d.calls) == n, "a local refusal must not reach the daemon"

        def a_refusal_becomes_an_error():
            d.fail_next = "launch"
            with raises(EasyVMError, "told to fail"):
                vm.launch(disk="/work/d.qcow2", args=["-m", "1"])

        def screenshot_returns_png_and_size():
            f = vm.screenshot()
            assert f.png.startswith(b"\x89PNG")
            assert (f.width, f.height) == (2, 2)

        def screenshot_is_one_request_with_the_frame_in_it():
            n = len(d.calls)
            f = vm.screenshot(save=None)
            assert len(d.calls) - n == 1, "screenshot must be ONE request; it sent %d" % (len(d.calls) - n)
            assert f.png.startswith(b"\x89PNG"), "the frame must arrive base64-decoded"

        def screenshot_saves():
            import tempfile
            p = pathlib.Path(tempfile.mkdtemp()) / "s.png"
            vm.screenshot(save=str(p))
            assert p.exists() and p.read_bytes().startswith(b"\x89PNG")

        def wait_ssh_returns_when_ready():
            d.state["ssh_ready"] = True
            vm.wait_ssh(timeout=5, poll=0.05)
            d.state["ssh_ready"] = False

        def wait_ssh_raises_with_last_seen():
            d.state["message"] = "booting"
            with raises(EasyVMError, "no ssh session"):
                vm.wait_ssh(timeout=0.4, poll=0.05)

        def wait_stopped_raises_while_running():
            d.state["qemu"] = {"running": True}
            with raises(EasyVMError, "still running"):
                vm.wait_stopped(timeout=0.4, poll=0.05)

        def recording_round_trip():
            vm.start_recording("/work/run.mp4")
            assert d.calls[-1] == {"command": "startrecording",
                                   "path": "/work/run.mp4", "fps": 1}
            rec = vm.stop_recording()
            assert rec.path == "/work/run.mp4" and rec.frames == 42

        def ssh_returns_status_and_output():
            r = vm.ssh("uname -a", ssh=SSH("vmuser", "admin1"))
            assert d.calls[-1]["ssh"]["user"] == "vmuser", "credentials must be on the wire"
            assert r.ok and "Linux" in r.output

        def poweroff_stops_the_machine():
            d.state["ssh_ready"] = True
            vm.ssh("printf '%s\\n' 'admin1' | sudo -S -p '' poweroff", ssh=SSH("vmuser", "admin1"))
            assert d.state["qemu"]["running"] is False

        def no_hidden_retry():
            n = len(d.calls)
            vm.click(10, 20)
            assert len(d.calls) - n == 1

        def paths_are_translated_only_for_the_daemon():
            # THE BUG THE PROBE WOULD HAVE HIT: two containers, one directory, two names.
            two = EasyVM(d.url, timeout=5, work="/__w/repo/repo", daemon_work="/work")
            assert two.remote_path("/__w/repo/repo/disk.qcow2") == "/work/disk.qcow2"
            assert two.remote_path("/__w/repo/repo") == "/work"
            assert two.remote_path("/etc/passwd") == "/etc/passwd"
            # ONE PROCESS: both names are the same, so nothing is rewritten.
            one = EasyVM(d.url, timeout=5, work="/work", daemon_work="/work")
            assert one.remote_path("/work/disk.qcow2") == "/work/disk.qcow2"

        def launch_sends_the_daemon_spelling_of_the_disk():
            two = EasyVM(d.url, timeout=5, work="/__w/repo/repo", daemon_work="/work")
            two.launch(disk="/__w/repo/repo/disk.qcow2",
                       args=["-drive", "file=/__w/repo/repo/disk.qcow2"], overlay=False)
            c = d.calls[-1]
            assert c["disk"] == "/work/disk.qcow2", c["disk"]
            assert c["args"][1] == "file=/work/disk.qcow2", c["args"]

        def type_sends_measured_gap():
            vm.type("admin1")
            assert d.calls[-1]["gap_ms"] == 200
            vm.type("admin1", gap_ms=50)
            assert d.calls[-1]["gap_ms"] == 50

        def unreachable_daemon_is_an_error():
            with raises(EasyVMError, "not answering"):
                EasyVM("http://127.0.0.1:9", timeout=1).state()

        for name, fn in [
            ("launch_sends_flat_argv", launch_sends_flat_argv),
            ("launch_without_args_is_refused_locally", launch_without_args_is_refused_locally),
            ("a_refusal_becomes_an_error", a_refusal_becomes_an_error),
            ("screenshot_returns_png_and_size", screenshot_returns_png_and_size),
            ("screenshot_is_one_request_with_the_frame_in_it", screenshot_is_one_request_with_the_frame_in_it),
            ("screenshot_saves", screenshot_saves),
            ("wait_ssh_returns_when_ready", wait_ssh_returns_when_ready),
            ("wait_ssh_raises_with_last_seen", wait_ssh_raises_with_last_seen),
            ("wait_stopped_raises_while_running", wait_stopped_raises_while_running),
            ("recording_round_trip", recording_round_trip),
            ("ssh_returns_status_and_output", ssh_returns_status_and_output),
            ("poweroff_stops_the_machine", poweroff_stops_the_machine),
            ("no_hidden_retry", no_hidden_retry),
            ("paths_are_translated_only_for_the_daemon", paths_are_translated_only_for_the_daemon),
            ("launch_sends_the_daemon_spelling_of_the_disk", launch_sends_the_daemon_spelling_of_the_disk),
            ("type_sends_measured_gap", type_sends_measured_gap),
            ("unreachable_daemon_is_an_error", unreachable_daemon_is_an_error),
        ]:
            check(name, fn)
    finally:
        d.stop()

    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
