"""Do `pull_many`/`push_many` run AT ONCE, and do they report ALL failures?

THE CONCURRENCY IS THE FEATURE, so it is measured rather than assumed: a fake registry that sleeps in
each call would take 3x as long if the calls were serial. The test asserts the elapsed time is close
to ONE call's, not three.

THE FAILURE MESSAGE IS THE OTHER HALF. A `gather` that re-raised the first exception would tell a
reader "one file is missing" when in fact all three are - different diagnoses, different fix.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from easyvm.assets import MissingAsset, pull_many, push_many  # noqa: E402

PASS = 0
FAIL = 0


class FakeRegistry:
    """A registry whose every call costs `delay`, so serial vs concurrent is visible."""

    def __init__(self, delay: float = 0.3, fail_tags: set[str] | None = None):
        self.delay = delay
        self.fail_tags = fail_tags or set()
        self.pulled: list[str] = []
        self.pushed: list[tuple[str, str]] = []

    def pull(self, tag, dest, *, attempts=8):
        time.sleep(self.delay)
        if tag in self.fail_tags:
            raise RuntimeError("%s is not in the package" % tag)
        pathlib.Path(dest).write_bytes(b"x" * 8)
        self.pulled.append(tag)
        return pathlib.Path(dest)

    def push(self, tag, path, **kw):
        time.sleep(self.delay)
        if tag in self.fail_tags:
            raise RuntimeError("denied")
        self.pushed.append((tag, pathlib.Path(path).name))
        return "sha256:" + "0" * 64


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


def test_three_files_pull_concurrently():
    reg = FakeRegistry(delay=0.3)
    with tempfile.TemporaryDirectory() as td:
        started = time.monotonic()
        paths = asyncio.run(pull_many(reg, {
            "alpine-vmlinuz": "rootfs-alpine-vmlinuz",
            "alpine-initramfs": "rootfs-alpine-initramfs",
            "alpine.qcow2": "rootfs-alpine-disk",
        }, td))
        elapsed = time.monotonic() - started
        # THE FILES ARE CHECKED INSIDE THE `with`: the directory is removed when it ends, so an
        # assertion after it would test the fixture rather than the pull.
        assert len(paths) == 3, paths
        assert set(paths) == {"alpine-vmlinuz", "alpine-initramfs", "alpine.qcow2"}
        for name, p in paths.items():
            assert pathlib.Path(p).exists(), name
    # THREE 0.3 s CALLS SERIAL IS 0.9 s; concurrent is ~0.3 s.
    assert elapsed < 0.7, "the pulls were serial: %.2fs for three 0.3s calls" % elapsed
    print("       three pulls in %.2fs (serial would be 0.90s)" % elapsed)


def test_each_file_gets_its_own_tag():
    reg = FakeRegistry(delay=0.0)
    with tempfile.TemporaryDirectory() as td:
        work = pathlib.Path(td)
        for n in ("alpine-vmlinuz", "alpine-initramfs", "alpine.qcow2"):
            (work / n).write_bytes(b"data")
        digests = asyncio.run(push_many(reg, [
            ("rootfs-alpine-vmlinuz", work / "alpine-vmlinuz"),
            ("rootfs-alpine-initramfs", work / "alpine-initramfs"),
            ("rootfs-alpine-disk", work / "alpine.qcow2"),
        ]))
    assert len(digests) == 3, digests
    tags = sorted(t for t, _ in reg.pushed)
    assert tags == ["rootfs-alpine-disk", "rootfs-alpine-initramfs", "rootfs-alpine-vmlinuz"], tags
    print("       tags: %s" % ", ".join(tags))


def test_every_failure_is_reported_not_only_the_first():
    reg = FakeRegistry(delay=0.0, fail_tags={"rootfs-alpine-vmlinuz", "rootfs-alpine-disk"})
    with tempfile.TemporaryDirectory() as td:
        try:
            asyncio.run(pull_many(reg, {
                "alpine-vmlinuz": "rootfs-alpine-vmlinuz",
                "alpine-initramfs": "rootfs-alpine-initramfs",
                "alpine.qcow2": "rootfs-alpine-disk",
            }, td))
            raise AssertionError("should have failed")
        except MissingAsset as e:
            msg = str(e)
            assert "rootfs-alpine-vmlinuz" in msg, msg
            assert "rootfs-alpine-disk" in msg, msg
            assert "rootfs-alpine-initramfs" not in msg, "a tag that worked is named: %s" % msg
            print("       both failures named, the working tag not")


def test_a_push_failure_does_not_stop_the_others():
    """Each file is independent: one denied tag must not cancel the two that would succeed."""
    reg = FakeRegistry(delay=0.1, fail_tags={"rootfs-alpine-disk"})
    with tempfile.TemporaryDirectory() as td:
        work = pathlib.Path(td)
        for n in ("a", "b", "c"):
            (work / n).write_bytes(b"d")
        try:
            asyncio.run(push_many(reg, [
                ("tag-a", work / "a"), ("tag-b", work / "b"), ("rootfs-alpine-disk", work / "c")]))
            raise AssertionError("should have failed")
        except RuntimeError as e:
            assert "rootfs-alpine-disk" in str(e)
    # THE TWO THAT COULD BE PUSHED WERE, because gather ran them all before reporting.
    assert sorted(t for t, _ in reg.pushed) == ["tag-a", "tag-b"], reg.pushed
    print("       the two good tags pushed, the denied one named")


def main() -> int:
    for name, fn in [
        ("three files pull concurrently", test_three_files_pull_concurrently),
        ("each file gets its own tag", test_each_file_gets_its_own_tag),
        ("every failure is reported", test_every_failure_is_reported_not_only_the_first),
        ("a denied push does not stop the others", test_a_push_failure_does_not_stop_the_others),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())