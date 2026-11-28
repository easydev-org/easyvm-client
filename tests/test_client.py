"""The client against a fake daemon: the request shapes, the waits, and the failures.

NOTHING HERE NEEDS QEMU. What is being tested is the CONTRACT - that `launch` sends a flat argv,
that `wait_ssh` polls to its deadline and raises with what it saw, that a refusal becomes
`EasyVMError` rather than a silent `None` - and every one of those is a fact about this package,
not about the daemon.
"""

from __future__ import annotations

import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from easyvm import EasyVM, EasyVMError, SSH  # noqa: E402
from fake_daemon import FakeDaemon  # noqa: E402


@pytest.fixture()
def daemon():
    d = FakeDaemon().start()
    yield d
    d.stop()


@pytest.fixture()
def vm(daemon):
    return EasyVM(daemon.url, timeout=5)


def test_launch_sends_the_flat_argv(vm, daemon):
    vm.launch(disk="/work/disk.qcow2", args=["-m", "4096", "-smp", "4"], overlay=False)
    call = daemon.calls[-1]
    assert call["command"] == "launch"
    assert call["disk"] == "/work/disk.qcow2"
    # FLAT, one element per qemu token. A nested form would need reshaping on the daemon side and
    # is the shape the .walk `args:` used; this asserts the client does not reintroduce it.
    assert call["args"] == ["-m", "4096", "-smp", "4"]
    assert call["overlay"] is False


def test_launch_without_args_is_refused_locally(vm, daemon):
    with pytest.raises(ValueError, match="args"):
        vm.launch(disk="/work/d.qcow2", args=[])
    assert not [c for c in daemon.calls if c.get("command") == "launch"]


def test_a_refusal_becomes_an_error(vm, daemon):
    daemon.fail_next = "launch"
    with pytest.raises(EasyVMError, match="told to fail"):
        vm.launch(disk="/work/d.qcow2", args=["-m", "1"])


def test_screenshot_returns_the_png_and_the_size(vm):
    f = vm.screenshot()
    assert f.png.startswith(b"\x89PNG")
    assert (f.width, f.height) == (2, 2)


def test_screenshot_is_one_request_carrying_the_frame(vm, daemon):
    before = len(daemon.calls)
    frame = vm.screenshot()
    assert len(daemon.calls) - before == 1, "a second GET is a second screendump"
    assert frame.png.startswith(b"\x89PNG")


def test_screenshot_saves_to_the_path_it_is_given(vm, tmp_path):
    out = tmp_path / "shot.png"
    vm.screenshot(save=str(out))
    assert out.exists() and out.read_bytes().startswith(b"\x89PNG")


def test_wait_ssh_returns_when_ready(vm, daemon):
    daemon.state["ssh_ready"] = True
    vm.wait_ssh(timeout=5, poll=0.05)          # returns; a hang would fail the test by timeout


def test_wait_ssh_raises_with_what_it_last_saw(vm, daemon):
    daemon.state["message"] = "booting"
    with pytest.raises(EasyVMError, match="no ssh session"):
        vm.wait_ssh(timeout=0.4, poll=0.05)


def test_wait_stopped_raises_while_the_machine_runs(vm, daemon):
    daemon.state["qemu"] = {"running": True}
    with pytest.raises(EasyVMError, match="still running"):
        vm.wait_stopped(timeout=0.4, poll=0.05)


def test_recording_round_trip(vm, daemon):
    vm.start_recording("/work/run.mp4")
    assert daemon.calls[-1] == {"command": "startrecording", "path": "/work/run.mp4", "fps": 1}
    rec = vm.stop_recording()
    assert rec.path == "/work/run.mp4" and rec.frames == 42


def test_ssh_returns_status_and_output(vm):
    r = vm.ssh("uname -a", ssh=SSH("vmuser", "admin1"))
    assert r.ok and "Linux" in r.output


def test_poweroff_over_ssh_stops_the_machine(vm, daemon):
    daemon.state["ssh_ready"] = True
    vm.ssh("printf '%s\\n' 'admin1' | sudo -S -p '' poweroff")
    assert daemon.state["qemu"]["running"] is False


def test_no_hidden_retry_on_a_single_call(vm, daemon):
    """A method that talks to the daemon sends ONE request. Retrying is the caller's `for`."""
    before = len(daemon.calls)
    vm.click(10, 20)
    assert len(daemon.calls) - before == 1


def test_type_sends_the_measured_gap(vm, daemon):
    vm.type("admin1")
    assert daemon.calls[-1]["gap_ms"] == 200
    vm.type("admin1", gap_ms=50)
    assert daemon.calls[-1]["gap_ms"] == 50
