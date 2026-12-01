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


def _frame(pixel_at):
    """A Frame whose pixels are whatever `pixel_at(x, y)` returns - built here, no daemon."""
    import io
    from PIL import Image
    from easyvm import Frame
    img = Image.new("L", (200, 120))
    for y in range(120):
        for x in range(200):
            img.putpixel((x, y), pixel_at(x, y))
    b = io.BytesIO()
    img.save(b, "PNG")
    return Frame(png=b.getvalue(), width=200, height=120)


def test_a_page_difference_is_a_fraction_of_pixels_not_a_mean():
    """`differs_from` answers "how much of the picture is somewhere else".

    MEASURED against a real installer: every page is the same purple desktop around a white dialog,
    so the MEAN difference between two pages is small and cannot tell them apart; the FRACTION of
    pixels that moved by more than 15% is 0.000 for the same page and 0.024 or more for a different
    one. This pins both halves.
    """
    base = _frame(lambda x, y: 40 if x < 100 else 220)
    same = _frame(lambda x, y: 40 if x < 100 else 220)
    # A REGION OF THE PICTURE MOVED: 50x60 of a 200x120 frame is exactly 12.5% of its pixels.
    moved = _frame(lambda x, y: (40 if x < 100 else 220) if not (100 <= x < 150 and y < 60) else 60)
    assert base.differs_from_frame(same, threshold=0.15) == 0.0
    frac = base.differs_from_frame(moved, threshold=0.15)
    assert abs(frac - 0.125) < 0.01, "50x60 of 200x120 moved but the fraction was %r" % frac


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


# = THE SHARE, WHICH IS HOW A GUEST THAT CANNOT BE CONFIGURED OFFLINE IS CONFIGURED ============
#
# This container has no CAP_SYS_ADMIN, so it cannot mount a disk, so BTRFS/ZFS/UFS cannot be
# written from here at all. The guest can reach its own filesystem - so the script is PUT in the
# share before the boot and FETCHED by the guest once it has a network.
def test_put_share_sends_the_script_bytes(vm, daemon):
    script = "#!/bin/sh\nusermod -p x vmuser\n"
    url = vm.put_share("seed.sh", script)
    assert daemon.shared["seed.sh"] == script.encode()
    assert url == "http://172.30.0.1:8080/shared/seed.sh"


def test_put_share_answers_the_guest_facing_url_not_the_client_base(vm, daemon):
    """THE HOST IN THE URL IS THE BRIDGE, NOT `self.base`. A guest cannot resolve `127.0.0.1`,
    and a URL built from the client's own address would make every `curl` in the guest fail with a
    name-resolution error that reads like a broken network."""
    url = vm.put_share("seed.sh", "true\n")
    assert daemon.url not in url
    assert url.startswith("http://172.30.0.1:8080/shared/")


def test_put_share_refuses_a_name_that_is_a_path(vm, daemon):
    for bad in ("../escape", "a/b", "", ".."):
        with pytest.raises(ValueError):
            vm.put_share(bad, "true\n")
    assert not daemon.shared


def test_the_async_client_writes_the_same_share(daemon):
    """The async client is the one the walkthroughs use, so it needs the same writer."""
    import asyncio
    from easyvm.asyncvm import AsyncEasyVM

    async def go():
        vm = AsyncEasyVM(daemon.url, timeout=5)
        try:
            return await vm.put_share("seed.sh", "echo hi\n")
        finally:
            await vm.close()

    url = asyncio.run(go())
    assert daemon.shared["seed.sh"] == b"echo hi\n"
    assert url == "http://172.30.0.1:8080/shared/seed.sh"


# = A LONG TYPED LINE MUST NOT FAIL ON THE SESSION'S 30-SECOND DEFAULT ==========================
#
# MEASURED (ubuntu-ssh run 46648466235): typing a 120-character command at 200 ms per character - 24
# seconds of keystrokes - answered
#
#     easyvm.EasyVMError: the daemon did not answer 'type' in 30s
#
# `type` takes `len(text) * gap_ms` BY DEFINITION, so a long line is slow on a healthy machine and the
# deadline has to be derived from the text rather than from the session's default.
def test_type_gets_a_deadline_long_enough_for_the_text(vm, daemon):
    seen = {}
    real = vm._post

    def spy(payload, timeout=None):
        seen["timeout"] = timeout
        return real(payload, timeout=timeout)

    vm._post = spy
    # 120 characters is 24 s of gaps PLUS 240 QMP round trips - MEASURED to exceed the 30 s default
    # (run 46648466235). The deadline must be derived from the text, not from the session's default.
    vm.type("x" * 120, gap_ms=200)
    assert seen["timeout"] is not None and seen["timeout"] > 60, \
        "a 120-character line must not be capped at the 30 s default: %r" % (seen["timeout"],)


def test_a_short_type_still_gets_the_session_default(vm, daemon):
    seen = {}
    real = vm._post

    def spy(payload, timeout=None):
        seen["timeout"] = timeout
        return real(payload, timeout=timeout)

    vm._post = spy
    # A SHORT STRING STILL GETS A FLOOR OF A MINUTE: the estimate covers the GAPS, and the QMP round
    # trips for the same characters are a second term. MEASURED on the mint disk: a 72-character line
    # was computed as 28.8 s of gaps, given the old 30 s default, and timed out.
    vm.type("x", gap_ms=200)                # 0.2 s of typing
    assert seen["timeout"] is not None and seen["timeout"] >= 60, \
        "a short string needs at least a minute, because the gaps are only one of the costs: %r" \
        % (seen["timeout"],)
