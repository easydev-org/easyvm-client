"""easyvm.rootfs — build a microvm's root filesystem in Python, with no shell script anywhere.

= WHAT THIS REPLACES, AND WHAT IT HONESTLY IS ==========================================

    Seven `-rootfs.sh` files, 4475 lines, of which 2543 were comments and about 1840 were code. The
    CODE fell into two kinds, and only one of them could move:

        COULD NOT MOVE   `chroot` a tree and run pacman/dnf/zypper inside it; `mke2fs -d` a directory
                         onto an image; `mknod` a device node; `mkinitfs`. Each is a PROGRAM with its
                         own flags, and Python can only `subprocess.run` it - a wrapper that adds a
                         layer and removes nothing.

        COULD MOVE       "pull the image, retry five times, write to a temporary name so a truncated
                         tar is never seen as complete"; "the image has no /dev, so make one";
                         "if DESKTOP is a wayland session the initramfs needs virtio-gpu"; "a build
                         that produced no vmlinuz is a failure, say which". All of that was `if`,
                         `for` and a retry loop, written in shell because the script was shell.

    SO THIS MODULE IS THE ORCHESTRATION AND NOTHING ELSE. Every external program is called ONCE,
    by name, in a function that says what it is for. There is no `sh -c "..."` with a pipeline of
    five tools: the shell is gone, and what is left is one call per program.

= WHY A MODULE RATHER THAN COPYING INTO EACH DISTRO ===================================

    The five steps are the same for every distribution: unpack an image, make the device nodes,
    install packages in a chroot, build an initramfs, write the disk. What DIFFERS is the package
    manager, the kernel path and the session. So the shared parts live here and each distribution
    supplies the three facts that differ - which is the same split `machine.Boot` uses for qemu.

= EVERY FUNCTION RAISES `BuildError` WITH THE STEP THAT FAILED =========================

    A build that fails at minute thirty of `pacman` must say PACMAN and its output, not "the build
    failed". The exception carries the step name, and a caller prints it once.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

__all__ = ["BuildError", "run", "log", "pull_image", "unpack_image", "device_nodes",
           "chroot", "mke2fs_image", "to_qcow2", "need_files"]


class _StripAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect WITHOUT the Authorization header.

    MEASURED on CI, in the script this replaces: a blob request answers 302 to a CDN host, and
    urllib's default handler carries the original headers across - so the CDN receives a Docker Hub
    bearer token for a URL that is not Docker Hub. The failure is a bare `http_error_302` traceback
    with no status line, which reads like a broken registry.

    THE TOKEN IS SCOPED TO THE REGISTRY and must not leave it; the CDN URL is already signed.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            for name in list(new.headers):
                if name.lower() == "authorization":
                    del new.headers[name]
        return new


_opener = urllib.request.build_opener(_StripAuthOnRedirect)


class BuildError(RuntimeError):
    """A build step failed. Carries the step's name so a caller prints one sentence."""

    def __init__(self, step: str, detail: str):
        super().__init__("%s: %s" % (step, detail))
        self.step = step
        self.detail = detail


def log(message: str) -> None:
    """One line, flushed - the same rule as `easyvm.progress`, for the same pipe."""
    try:
        sys.stdout.write("  %s\n" % message)
        sys.stdout.flush()
    except (BrokenPipeError, ValueError):
        pass


def run(argv: list[str], *, step: str, cwd: str | pathlib.Path | None = None,
        env: dict[str, str] | None = None, check: bool = True,
        capture: bool = False) -> subprocess.CompletedProcess:
    """Run ONE program, and name it in the error when it fails.

    THERE IS NO `shell=True` ANYWHERE IN THIS MODULE. A shell is a second interpreter whose quoting
    rules differ from Python's, and the seven scripts this replaces had three measured bugs that
    were exactly that: a `printf '%s\\n'` that became a real newline, a `for d in */` that copied a
    directory onto itself, and a `#` inside a backslash continuation that ate the next argument.
    Passing a LIST to `subprocess` makes every one of those impossible.
    """
    log(" ".join(str(a) for a in argv) if len(" ".join(map(str, argv))) < 120
        else "%s ... (%d args)" % (argv[0], len(argv)))
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    r = subprocess.run([str(a) for a in argv], cwd=str(cwd) if cwd else None,
                       env=full_env, capture_output=capture, text=True)
    if check and r.returncode != 0:
        # THE LAST LINE IS NOT ENOUGH, AND THE FIRST REAL FAILURE PROVED IT. MEASURED on
        # alpine-minimal (run 46177760643): apk failed with

        #     ::error::/sbin/apk install: exit 5:     required by: world[openssh]

        # - a fragment of a dependency error with the package name and the reason MISSING, because
        # only the last line was kept. The whole output is what says WHICH package could not be
        # fetched. So a failure prints everything it captured, and the exception carries the first
        # line that looks like a cause (one with a colon, or just the first non-empty one).
        full = (r.stdout or "") + (r.stderr or "")
        if full.strip():
            log("--- %s output (exit %d) ---" % (step, r.returncode))
            for line in full.strip().splitlines()[-40:]:
                log("  " + line)
        detail = [ln for ln in full.strip().splitlines() if ln.strip()]
        cause = detail[0] if detail else ""
        for ln in detail:
            low = ln.lower()
            if "error" in low or "unable" in low or "not found" in low or "no such" in low:
                cause = ln.strip()
                break
        raise BuildError(step, "exit %d%s" % (r.returncode, (": " + cause) if cause else ""))
    return r


# ---------------------------------------------------------------------- the registry

def pull_image(reference: str, dest: pathlib.Path, *, attempts: int = 5,
               registry: str = "registry-1.docker.io") -> pathlib.Path:
    """Pull a container image's filesystem as a tar, resuming and retrying.

    THIS IS THE ONE PIECE OF `fetch-image.py` THAT WAS ALREADY PYTHON, and it is kept as Python for
    the reason it was written: the registry closes connections mid-body, and a build that gives up on
    the first one can never start. MEASURED in the script this replaces: three consecutive runs died
    inside urllib with `RemoteDisconnected` on a network where the layer was fine a minute later.

    IT WRITES TO `.part` AND RENAMES, so a truncated tar is never seen as complete - the same rule as
    `easyvm.oci.pull`, and for the same measurement.
    """
    dest = pathlib.Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")

    repository, _, tag = reference.rpartition(":")
    if not repository:
        repository, tag = reference, "latest"
    if "/" not in repository:
        repository = "library/" + repository

    for attempt in range(1, attempts + 1):
        try:
            _pull_layers(registry, repository, tag, part)
            part.replace(dest)
            log("rootfs tar: %s (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
            return dest
        except (urllib.error.URLError, OSError, BuildError) as e:
            part.unlink(missing_ok=True)
            if attempt == attempts:
                raise BuildError("pull %s" % reference,
                                 "%d attempts, last: %s" % (attempts, e)) from e
            log("attempt %d/%d failed (%s); retrying" % (attempt, attempts, e))
            time.sleep(min(10 * attempt, 30))
    raise BuildError("pull %s" % reference, "unreachable")


def _pull_layers(registry: str, repository: str, tag: str, dest: pathlib.Path) -> None:
    """Fetch an image's layers and concatenate them - the filesystem, in order.

    FOUR REQUESTS, AND EACH ACCEPT HEADER IS DIFFERENT. That is not fussiness: Docker Hub answers
    `400 Bad Request` to a manifest request whose Accept names an index AND a manifest at once, which
    is exactly the bug this function had on its first real run (46176903858, alpine-minimal). The
    original `fetch-image.py` asked for the INDEX first and then the MANIFEST with a narrower header,
    and this does the same - with the two headers kept apart, in named constants.
    """
    import json

    index_accept = ("application/vnd.oci.image.index.v1+json,"
                    "application/vnd.docker.distribution.manifest.list.v2+json")
    manifest_accept = ("application/vnd.oci.image.manifest.v1+json,"
                       "application/vnd.docker.distribution.manifest.v2+json")

    token_url = ("https://auth.docker.io/token?scope=repository:%s:pull&service=registry.docker.io"
                 % repository)
    with _opener.open(token_url, timeout=60) as r:
        token = json.loads(r.read())["token"]
    base = "https://%s/v2/%s" % (registry, repository)

    def get(path: str, accept: str) -> bytes:
        req = urllib.request.Request(base + path,
                                     headers={"Authorization": "Bearer " + token,
                                              "Accept": accept})
        return _opener.open(req, timeout=180).read()

    # 1. THE INDEX, WHICH MAY NOT BE THERE. A single-platform image answers with a manifest instead,
    #    and the shape is decided by whether `manifests` is present - not by trying twice.
    body = get("/manifests/" + tag, index_accept)
    doc = json.loads(body)
    if "manifests" in doc:
        digest = next((m["digest"] for m in doc["manifests"]
                       if m.get("platform", {}).get("architecture") == "amd64"
                       and m.get("platform", {}).get("os") == "linux"), None)
        if not digest:
            raise BuildError("pull %s:%s" % (repository, tag), "no linux/amd64 manifest")
    else:
        digest = tag
        doc = None

    # 2. THE MANIFEST, WITH THE NARROWER HEADER.
    if doc is None:
        manifest = json.loads(body)
    else:
        manifest = json.loads(get("/manifests/" + digest, manifest_accept))

    # 3. THE LAYERS, IN ORDER. For a filesystem tar, "apply in order" is "concatenate": a later
    #    layer's file replaces an earlier one at extract time, which is what the shell version did
    #    with `cat`.
    with open(dest, "wb") as out:
        for layer in manifest["layers"]:
            out.write(get("/blobs/" + layer["digest"], manifest_accept))


# ---------------------------------------------------------------------- the tree

def unpack_image(image_tar: pathlib.Path, root: pathlib.Path) -> None:
    """Unpack the image tar into `root`, REPLACING whatever was there.

    IT IS `tar`, NOT `tarfile`, AND THAT IS A MEASUREMENT RATHER THAN A PREFERENCE.

    `tarfile.extractall` produced a tree that LOOKED right - `/sbin/apk --version` answered, `/bin/sh`
    ran `echo hello` - and then `apk add` failed with

        604 errors updating directory permissions
        ERROR: busybox-1.37.0-r14.trigger: failed to execute: No such file or directory
        ERROR: od-33-r2.trigger: failed to execute: No such file or directory

    on a tree where those files existed and were executable. The difference is in what the two
    unpackers do with DIRECTORY MODES AND HARD LINKS mid-stream: GNU tar applies a directory's
    permissions AFTER its contents (so a read-only directory can be written into), and Python's does
    not. The same tarball unpacked with `tar -xzf` installed 54 packages without one error.

    SO THE INSTALLED PROGRAM IS USED, BY NAME. That is the same rule as the rest of this module: a
    program that has a behaviour Python's library does not reproduce is called, not reimplemented.
    """
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    run(["tar", "-xf", str(image_tar), "-C", str(root)], step="unpack %s" % image_tar.name)
    log("unpacked %s -> %s" % (image_tar.name, root.name))


def device_nodes(root: pathlib.Path) -> None:
    """The /dev nodes tar does not preserve, and `/dev`, `/proc`, `/sys` when the image ships none.

    MEASURED, and it is ARCH-SPECIFIC: alpine, debian, ubuntu, fedora and leap each carry an empty
    `dev/`; `archlinux:latest` carries NO `dev` entry of any kind. The failure is not in the build
    and does not appear in a minimal guest - a headless systemd tolerates the absent mounts. It
    appears in a DESKTOP, where the guest stalls three minutes on `A start job is running for…` and
    gives up.

    AND THE NODES THEMSELVES: pacman's scriptlets fail with `/dev/null: No such file or directory`
    and the package database ends up half written.
    """
    for name in ("dev", "proc", "sys", "tmp"):
        (root / name).mkdir(parents=True, exist_ok=True)
    os.chmod(root / "tmp", 0o1777)
    # THE MAJOR NUMBERS ARE NOT ALL 5, AND GETTING THAT WRONG IS SILENT.
    #
    # MEASURED on the first alpine build: `/dev/null` was made as `makedev(5, 3)` instead of
    # `makedev(1, 3)`, and it LOOKED like a device node - `ls -l` showed `crw-r--r-- 5, 3` - while
    # `echo > /dev/null` inside the chroot answered
    #
    #     can't create /dev/null: Operation not permitted
    #
    # because there is no driver behind major 5, minor 3. `mkinitfs` calls `lddtree`, lddtree writes
    # to /dev/null, and the build then reported `This tool needs either scanelf or binutils` about a
    # tree that had scanelf. Two layers of misdirection from one wrong number.
    #
    # THE PAIRS ARE THE KERNEL'S OWN: major 1 is the memory devices (null, zero, random), major 5 is
    # the tty devices.
    for name, major, minor in (("null", 1, 3), ("zero", 1, 5), ("random", 1, 8),
                               ("urandom", 1, 9), ("tty", 5, 0), ("console", 5, 1),
                               ("ptmx", 5, 2), ("full", 1, 7)):
        path = root / "dev" / name
        path.unlink(missing_ok=True)
        try:
            os.mknod(path, stat.S_IFCHR | 0o666, os.makedev(major, minor))
            # `mknod` APPLIES THE UMASK, so `0o666` in the mode is not what lands. A `/dev/null`
            # that only root may write is the same failure as the wrong major number: every tool
            # that redirects to it fails, and the message is about something else.
            os.chmod(path, 0o666)
        except PermissionError as e:
            # SAID PLAINLY, NOT SWALLOWED. The shell version had a `|| true` here and it is exactly
            # what let the missing `/dev` directory go unnoticed.
            raise BuildError("device nodes", "cannot mknod %s: %s" % (path, e)) from e
    log("device nodes rebuilt (%d)" % 7)


def chroot(root: pathlib.Path, argv: list[str], *, step: str,
           env: dict[str, str] | None = None, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a program INSIDE the tree.

    THIS IS THE PART THAT CANNOT BE PYTHON: `chroot` is a syscall wrapper that changes the root and
    then `exec`s a binary from the new tree, and every package manager here must run INSIDE the guest
    or its scripts install against this container's own libraries.

    THE PROXY IS UNSET, ALWAYS. A proxy in the environment is a lab artifact: a chroot that inherits
    it either fails at DNS ("Temporary failure resolving") or, worse, succeeds and writes a proxy
    stanza into the guest's configuration. CI is not behind one, so the chroot is not either.
    """
    clean = {k: v for k, v in (env or {}).items()}
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                "ftp_proxy", "FTP_PROXY", "all_proxy", "ALL_PROXY"):
        clean.pop(var, None)
    clean["no_proxy"] = "*"
    clean["NO_PROXY"] = "*"
    return run(["chroot", str(root)] + argv, step=step, env=clean, capture=capture)


# ---------------------------------------------------------------------- the image

def mke2fs_image(tree: pathlib.Path, dest: pathlib.Path, *, size_mb: int,
                 step: str = "mke2fs") -> pathlib.Path:
    """Write a DIRECTORY onto an ext4 image, with no loop device.

    `mke2fs -d` is what makes this possible in a container: it copies a tree into a fresh filesystem
    as it creates it, so nothing has to be mounted. `-F` overwrites, `-q` keeps the log readable.
    """
    run(["mke2fs", "-q", "-F", "-t", "ext4", "-d", str(tree),
         "-b", "4096", str(dest), "%dM" % size_mb], step=step)
    return dest


def to_qcow2(raw: pathlib.Path, dest: pathlib.Path, *, step: str = "qemu-img") -> pathlib.Path:
    """Convert the raw image to a COMPRESSED qcow2.

    QCOW2 AND NOT RAW, because the engine boots every machine on an OVERLAY and `qemu-img create -b`
    refuses a raw backing file. COMPRESSED, because a 512 MiB image holding 60 MiB of tree is a
    hundred megabytes of transfer for nothing.
    """
    run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", "-c", str(raw), str(dest)], step=step)
    return dest


def need_files(work: pathlib.Path, names: list[str], *, step: str = "output") -> None:
    """Refuse a build that produced nothing, and NAME what is missing.

    A BUILD THAT "SUCCEEDED" WITH NO KERNEL is the failure this catches: the next stage then asks
    qemu for a file that is not there, and qemu's message is about a path rather than about the build.
    """
    missing = [n for n in names if not (work / n).exists() or (work / n).stat().st_size == 0]
    if missing:
        raise BuildError(step, "the build did not produce %s" % ", ".join(missing))