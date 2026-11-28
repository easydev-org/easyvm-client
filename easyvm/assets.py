"""easyvm.assets — the one place that knows WHERE a file comes from, and it is two functions.

= THE LAYERING, STATED BECAUSE IT IS THE WHOLE DESIGN =================================

    prepare     UPSTREAM -> ghcr.  A build (a rootfs assembled with chroot and mke2fs, an ISO
                downloaded and hashed) and every produced file pushed to its OWN tag. This is the
                only thing that talks to a vendor's URL.

    install     ghcr -> the work directory.  NO FALLBACK. If the tag is not in the package, the leg
                fails and names the tag; it does not reach past ghcr to a mirror that may have
                moved, because "the build worked yesterday and the vendor deleted the ISO" is a
                failure the pipeline must SHOW rather than paper over for another six months.

    THAT SPLIT IS WHY A LEG IS REPRODUCIBLE. `install` depends on bytes this organisation
    published, not on whatever a mirror serves this afternoon.

= WHY CONCURRENCY, AND WHERE IT MATTERS ===============================================

    A microvm is three files (a kernel, an initramfs, a disk) and the disk is often a few hundred
    megabytes while the other two are tens. Fetching them one after another wastes the link: the
    three are independent, so they are three `asyncio` tasks with `gather`, and the leg waits for
    the slowest rather than the sum.

    `pull_many` and `push_many` both use `asyncio.to_thread` around the blocking registry calls -
    `urllib` is C-level blocking and cannot be cancelled by `wait_for`, and pretending otherwise
    would be the same mistake the synchronous waits made.
"""

from __future__ import annotations

import asyncio
import pathlib
from typing import Iterable, Sequence

from .oci import Registry

__all__ = ["pull_many", "push_many", "MissingAsset"]


class MissingAsset(RuntimeError):
    """A tag is not in the package. `install` fails on this; it never falls back to upstream."""


async def pull_many(registry: Registry, wanted: dict[str, str],
                    dest_dir: str | pathlib.Path, *, attempts: int = 8) -> dict[str, pathlib.Path]:
    """Fetch several tags AT ONCE, each to `dest_dir/<the key>`.

        await pull_many(reg, {
            "alpine-vmlinuz":   "rootfs-alpine-vmlinuz",
            "alpine-initramfs": "rootfs-alpine-initramfs",
            "alpine.qcow2":     "rootfs-alpine-disk",
        }, work)

    THE KEY IS THE FILENAME, THE VALUE IS THE TAG. They are not the same string - a tag has no
    suffix and a filename has one - and conflating them is how a stage came to ask for
    `ubuntu.iso.tar` when what it needed was `ubuntu.iso`.

    EVERY FAILURE NAMES ITS TAG. A `gather` that raised the first error would hide that the OTHER
    two also failed; this reports all of them, because "one of three files is missing" and "the
    package is wrong" are different diagnoses.
    """
    dest_dir = pathlib.Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    async def one(name: str, tag: str) -> pathlib.Path:
        try:
            return await asyncio.to_thread(
                registry.pull, tag, dest_dir / name, attempts=attempts)
        except RuntimeError as e:
            raise MissingAsset("pull %s -> %s: %s" % (tag, name, e)) from e

    results = await asyncio.gather(
        *(one(name, tag) for name, tag in wanted.items()), return_exceptions=True)

    paths: dict[str, pathlib.Path] = {}
    failures: list[str] = []
    for name, result in zip(wanted, results):
        if isinstance(result, BaseException):
            failures.append(str(result))
            continue
        paths[name] = result
    if failures:
        raise MissingAsset("; ".join(failures))
    return paths


async def push_many(registry: Registry, produced: Iterable[tuple[str, str | pathlib.Path]],
                    *, media_type: str | None = None) -> dict[str, str]:
    """Publish several files AT ONCE, each to its OWN tag.

        await push_many(reg, [
            ("rootfs-alpine-vmlinuz",   work / "alpine-vmlinuz"),
            ("rootfs-alpine-initramfs", work / "alpine-initramfs"),
            ("rootfs-alpine-disk",      work / "alpine.qcow2"),
        ])

    ONE TAG PER FILE, WHICH IS THE REPOSITORY'S RULE. An ISO, a qcow2 and a kernel each get their
    own tag so a consumer fetches the one thing it needs and nothing else; a bundle of files that
    must travel together is possible (a manifest is a list of layers) and is NOT what this does.

    A TAG IS WRITTEN ONLY AFTER ITS BLOB IS UPLOADED, so a failed push leaves the previous version
    of that tag intact rather than a tag pointing at half a file.
    """
    items = [(tag, pathlib.Path(p)) for tag, p in produced]
    if not items:
        raise RuntimeError("push_many got nothing to push")

    kwargs = {"media_type": media_type} if media_type else {}

    async def one(tag: str, path: pathlib.Path) -> tuple[str, str]:
        try:
            digest = await asyncio.to_thread(registry.push, tag, path, **kwargs)
            return tag, digest
        except RuntimeError as e:
            raise RuntimeError("push %s (%s): %s" % (tag, path.name, e)) from e

    results = await asyncio.gather(*(one(tag, path) for tag, path in items),
                                   return_exceptions=True)
    out: dict[str, str] = {}
    failures: list[str] = []
    for (tag, _), result in zip(items, results):
        if isinstance(result, BaseException):
            failures.append(str(result))
            continue
        out[tag] = result[1]
    if failures:
        raise RuntimeError("; ".join(failures))
    return out