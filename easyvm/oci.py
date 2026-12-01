"""easyvm.oci — talk to a registry for ONE file, with resume, in Python.

= WHY THIS IS NOT `oras` =============================================================

    `oras pull` has no resume. MEASURED in this repository's own history, on a 28 GiB blob over a
    long-lived HTTP/2 stream: four attempts of five to six minutes each, every one reset at
    `PROTOCOL_ERROR`, and the file never got past the first - because each attempt starts at byte
    zero. More attempts do not make progress; they make more failures.

    So a blob is fetched with three plain HTTP calls and `Range:`. The registry is a normal OCI
    distribution endpoint: a token, a manifest for the digest and the size, then the blob into a
    `<dest>.part` that asks for "the rest" on the next attempt.

    THE PUSH IS A SINGLE-BLOB MANIFEST, which is all this repository ever publishes: one file per
    tag. A multi-file artifact is a tar by the caller's choice, not this module's rule - the
    microvm's kernel+initramfs+disk is one tar because it travels as one tag, not because OCI
    cannot hold three files.

= WHAT IT DELIBERATELY DOES NOT DO ==================================================

    No fallback to another tag or registry. A caller names one tag; "the tag is not there" is the
    caller's sentence to write, because a fallback that hides it is how a stage comes to build from
    last month's disk.

    No progress bar. It prints a line per attempt, which is what a CI log wants.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import time
import urllib.error
import urllib.parse
import urllib.request

from .progress import Every, human_bytes, progress, say, step

__all__ = ["Registry", "OCIMediaType"]

# THE MEDIA TYPES THIS REPOSITORY WRITES. `ARTIFACT` is a plain blob with no config, which is what a
# disk or an ISO is; `IMAGE` would need a config blob and a layer, which is a container and not this.
class OCIMediaType:
    ARTIFACT = "application/vnd.oci.image.manifest.v1+json"
    LAYER = "application/vnd.easydev.artifact"


class Registry:
    """One registry, one repository, one token.

    THE TOKEN IS FETCHED ONCE AND REUSED. A pull scope is enough for both directions here because
    GitHub's token endpoint grants what the caller's credential allows; `actions:read` and
    `packages:write` are the job's permissions, not this module's business.
    """

    def __init__(self, host: str = "ghcr.io", repository: str = "",
                 token: str | None = None, *, timeout: float = 120.0):
        self.host = host.rstrip("/")
        self.repository = repository.lower()
        self._token = token or os.environ.get("GITHUB_TOKEN", "")
        self.timeout = timeout

    # ------------------------------------------------------------------ transport

    def _auth_header(self, scope_action: str = "pull,push") -> dict[str, str]:
        if not self._token:
            # AN ANONYMOUS PULL IS LEGAL AND IS WHAT A PUBLIC PACKAGE ALLOWS. A push without a token
            # is answered `DENIED`, which reads like a permission problem, so it is refused here by
            # name instead.
            if "push" in scope_action:
                raise RuntimeError("a push needs a token; set GITHUB_TOKEN or pass token=")
            return {}
        # BASIC, NOT BEARER - AND GETTING THIS WRONG IS THREE 403s IN A ROW.
        #
        # MEASURED (run 46173063087, the first microvm prepare): the build produced all three files
        # and the three concurrent pushes each answered
        #
        #	RuntimeError: HTTP Error 403: Forbidden; HTTP Error 403: Forbidden; HTTP Error 403: Forbidden
        #
        # The token endpoint wants the CREDENTIAL, and `.github/pull-artifact.sh` - which has been
        # pulling from this registry for months - sends it as `curl -u "x:$GITHUB_TOKEN"`. A Bearer
        # header containing a GitHub PAT is not that credential, so the endpoint refuses and every
        # later call inherits the refusal.
        #
        # THE USERNAME IS THE LITERAL `x`: GitHub's token endpoint ignores it and some registries
        # require it to be present. `GITHUB_TOKEN` goes in the password position.
        import base64
        basic = base64.b64encode(("x:" + self._token).encode()).decode()
        url = ("https://%s/token?scope=repository:%s:%s&service=%s"
               % (self.host, self.repository, scope_action, self.host))
        req = urllib.request.Request(url, headers={"Authorization": "Basic " + basic})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            scope_token = json.loads(r.read()).get("token", "")
        if not scope_token:
            raise RuntimeError("the registry issued no token for %s:%s" % (self.repository, scope_action))
        return {"Authorization": "Bearer " + scope_token}

    # ------------------------------------------------------------------ pull

    def manifest(self, tag: str) -> dict:
        """The manifest for `tag`, or a `RuntimeError` naming the tag."""
        accept = ", ".join([OCIMediaType.ARTIFACT,
                            "application/vnd.docker.distribution.manifest.v2+json"])
        url = "https://%s/v2/%s/manifests/%s" % (self.host, self.repository, tag)
        req = urllib.request.Request(url, headers={**self._auth_header("pull"), "Accept": accept})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError("%s:%s needs a credential (HTTP %d); set GITHUB_TOKEN"
                                   % (self.repository, tag, e.code)) from e
            if e.code == 404:
                raise RuntimeError("%s:%s is not in the package" % (self.repository, tag)) from e
            raise

    def pull_all(self, tag: str, dest_dir: str | pathlib.Path, *,
                 attempts: int = 8) -> list[pathlib.Path]:
        """Fetch EVERY file of `tag` into `dest_dir`, each under its own title.

        A TAG IS A SET OF FILES. `push(tag, [a, b, c])` wrote three layers, so `pull_all` puts three
        files back - named from each layer's `org.opencontainers.image.title`, which is what the
        publisher wrote as the filename. The microvm's kernel, initramfs and disk arrive as three
        files rather than one tar for exactly this reason.

        IT SKIPS A FILE THAT IS ALREADY THE RIGHT SIZE, and the resume is per file, so a transfer cut
        after two of three keeps the two.
        """
        dest_dir = pathlib.Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        m = self.manifest(tag)
        layers = m.get("layers") or []
        if not layers:
            raise RuntimeError("%s:%s has no layers" % (self.repository, tag))
        out = []
        for i, layer in enumerate(layers, 1):
            title = (layer.get("annotations") or {}).get(
                "org.opencontainers.image.title") or ("layer-%d" % i)
            step("%s: %d/%d" % (tag, i), title)
            target = dest_dir / title
            got = self._pull_blob(layer, target, attempts=attempts)
            # THE SAME `+zstd` RULE AS `pull`: a compressed layer must be unpacked, and its name
            # ends in `.zst`, so the unpacked file takes the name without it. See `pull`.
            compressed = ("+zstd" in str(m.get("artifactType", ""))
                          or "+zstd" in str(layer.get("mediaType", ""))
                          or title.endswith(".zst"))
            if compressed:
                plain = dest_dir / title[:-len(".zst")]
                got = _unzstd(got, plain)
            out.append(got)
        return out

    def pull(self, tag: str, dest: str | pathlib.Path, *, attempts: int = 8,
             verify: str | None = None) -> pathlib.Path:
        """Fetch the ONE file of `tag` into `dest`, resuming across resets.

        A FILE THAT ARRIVED IS SKIPPED BY SIZE, NOT BY EXISTENCE: a truncated transfer from an
        earlier run would otherwise look complete forever, and the failure would surface later as a
        corrupt disk. `verify` is a sha256 the finished file must have - the answer to "the registry
        served the wrong bytes", and a mismatch DELETES the file so the next run fetches it again.
        """
        m = self.manifest(tag)
        layers = m.get("layers") or []
        if len(layers) != 1:
            raise RuntimeError("%s:%s has %d files; use pull_all() or name one"
                               % (self.repository, tag, len(layers)))
        dest = pathlib.Path(dest)
        layer = layers[0]

        # = A COMPRESSED DISK IS UNPACKED HERE, BECAUSE THE NAME DOES NOT SAY SO ===========
        #
        # MEASURED on ubuntu-smoke run 46593140918: `oci-push` compressed the disk with `zstd -3`
        # and its layer is `title: linux-ubuntu.raw.zst`, `artifactType: ...qcow2+zstd`, size
        # 4.9 GiB - the COMPRESSED size. `assets: {"disk.raw": "linux-ubuntu"}` asked for the file
        # under the name `disk.raw`, and this method wrote the 4.9 GiB of zstd BYTES to that name.
        # The firmware then printed
        #
        #     BdsDxe: failed to load Boot0002 "UEFI Misc Device" ... : Not Found
        #
        # because it was handed a zstd stream where a disk should be - and the download log said
        # `4.9 GiB` the whole way, which is exactly the compressed size, so nothing looked wrong.
        #
        # THE FLAG IS `+zstd` ON THE MANIFEST OR THE LAYER, the same signal the shell `oci-pull`
        # reads. Both are checked: a publisher may set either, and the shell tool has always read
        # it from the manifest text.
        compressed = ("+zstd" in str(m.get("artifactType", ""))
                      or "+zstd" in str(layer.get("mediaType", ""))
                      or str((layer.get("annotations") or {}).get(
                          "org.opencontainers.image.title", "")).endswith(".zst"))

        got = self._pull_blob(layer, dest, attempts=attempts)
        if not compressed:
            # = THE BYTES THEMSELVES ARE THE LAST WORD ==============================
            #
            # MEASURED in CI (anduinos/cachyos/manjaro, run at 93cca19): `pull` reported
            # `disk.raw complete (2.7 GiB)` and NO unpack, and the file's first four bytes were
            # `28 b5 2f fd` - zstd's magic. The SAME tag and the SAME client image unpack to
            # 137438953472 bytes in the sandbox pod, so the manifest this job received did not
            # carry the `+zstd` marker even though the tag does.
            #
            # A MANIFEST IS AN OPINION; THE MAGIC NUMBER IS A FACT. Four bytes decide it, and a
            # caller that asked for a disk must never be handed a compressed stream because a
            # metadata field was absent.
            with open(got, "rb") as f:
                magic = f.read(4)
            if magic == b"\x28\xb5\x2f\xfd":
                say("%s is a zstd stream by its magic; unpacking it" % got.name)
                compressed = True
        if compressed:
            got = _unzstd(got, dest)
        return _verified(got, verify)

    def _pull_blob(self, layer: dict, dest: pathlib.Path, *, attempts: int) -> pathlib.Path:
        """One blob into `dest`, resuming from `dest.part` across resets."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")
        digest = layer["digest"]
        size = int(layer["size"])

        if dest.exists() and dest.stat().st_size == size:
            say("%s already complete (%s)" % (dest.name, human_bytes(size)))
            return dest

        url = "https://%s/v2/%s/blobs/%s" % (self.host, self.repository, digest)
        headers = self._auth_header("pull")

        for attempt in range(1, attempts + 1):
            have = part.stat().st_size if part.exists() else 0
            if have == size:
                part.replace(dest)
                return dest
            if have > size:
                # A part larger than the blob wrote past the end (a redirect to an error page, say)
                # and cannot be resumed from.
                say("discarding an oversized part (%s > %s)" % (human_bytes(have), human_bytes(size)))
                part.unlink()
                have = 0

            step("download %s" % dest.name, "attempt %d/%d, %s of %s"
                 % (attempt, attempts, human_bytes(have), human_bytes(size)))
            req = urllib.request.Request(url, headers=headers)
            # `Range` IS WHAT MAKES THIS A RESUME. A registry that ignores it answers 200 with the
            # whole blob, which is also correct - the file is rewritten from zero.
            req.add_header("Range", "bytes=%d-" % have if have else "bytes=0-")
            started = time.monotonic()
            throttled = Every(percent=1.0, seconds=10.0)
            # THE PROGRESS IS REPORTED FROM INSIDE THE READ LOOP, not once per attempt. A 6 GiB
            # transfer that printed only "attempt 1/8" is a log that says nothing for six minutes,
            # and a person watching cannot tell it from a hang.
            good = False
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r, \
                        open(part, "ab" if r.status == 206 else "wb") as f:
                    got = have
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        progress(dest.name, got, size, started=started, it=throttled)
                good = True
            except (urllib.error.URLError, OSError) as e:
                # THE PARTIAL FILE KEEPS WHAT ARRIVED, which is the whole point of resuming.
                say("the transfer was cut (%s); the partial file keeps %s"
                    % (e, human_bytes(part.stat().st_size if part.exists() else 0)))
                time.sleep(min(2 * attempt, 10))
                continue

            got = part.stat().st_size if part.exists() else 0
            if got == size:
                part.replace(dest)
                say("%s complete (%s)" % (dest.name, human_bytes(size)))
                return dest
            if good:
                say("got %s of %s; resuming" % (human_bytes(got), human_bytes(size)))

        raise RuntimeError("%s:%s: %s attempts and the blob is %d of %d bytes"
                           % (self.repository, digest, attempts,
                              part.stat().st_size if part.exists() else 0, size))

    # ------------------------------------------------------------------ push

    def _upload_blob(self, path: pathlib.Path, auth: dict[str, str],
                     media_type: str) -> dict:
        """Upload one file as one blob, and return the layer entry that names it.

        TWO CALLS OR ONE, DEPENDING ON WHAT THE REGISTRY ANSWERS: a POST that returns a `Location`,
        then a PUT of the bytes to it. That is the OCI distribution "monolithic upload" and it is
        what a single file needs - no chunking, because a registry that cannot take 6 GiB in one PUT
        is not one this repository publishes to.

        THE DIGEST IS COMPUTED WHILE READING, so a 6 GiB ISO is hashed once and not twice.
        """
        # THE SIZE IS KNOWN FROM THE FILE, so the hash can say how far it is - a 6 GiB ISO takes
        # seconds to hash and a log that says nothing for those seconds is a log that looks hung.
        total = path.stat().st_size
        h = hashlib.sha256()
        size = 0
        started = time.monotonic()
        throttled = Every(percent=5.0, seconds=15.0)
        with path.open("rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                size += len(chunk)
                progress("hashing " + path.name, size, total, started=started, it=throttled)
        digest = "sha256:" + h.hexdigest()
        say("%s is %s, %s" % (path.name, human_bytes(size), digest))

        # ASK WHERE TO PUT IT. A registry that already has the blob answers 201 here, and the
        # Location is then not needed - so a re-push of identical bytes costs no transfer.
        start = "https://%s/v2/%s/blobs/uploads/" % (self.host, self.repository)
        req = urllib.request.Request(start, data=b"", method="POST", headers=auth)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                location = r.headers.get("Location", "")
                already = r.status == 201
        except urllib.error.HTTPError as e:
            raise RuntimeError("starting an upload of %s: HTTP %d %s"
                               % (path.name, e.code,
                                  e.read()[:300].decode(errors="replace"))) from e

        if not already:
            if not location.startswith("http"):
                location = "https://%s%s" % (self.host, location)
            sep = "&" if "?" in location else "?"
            put_url = "%s%sdigest=%s" % (location, sep, urllib.parse.quote(digest, safe=":"))
            req = urllib.request.Request(put_url, data=path.read_bytes(), method="PUT",
                                         headers={**auth,
                                                  "Content-Type": "application/octet-stream"})
            try:
                # A `PUT` OF THE WHOLE BODY HAS NO PROGRESS CALLBACK in `urllib`, so the line before
                # it carries the size and the line after it says it landed. A 6 GiB upload is
                # minutes of silence either way, and `Time` on the next line is what shows it moved.
                step("upload %s" % path.name, human_bytes(size))
                with urllib.request.urlopen(req, timeout=self.timeout):
                    pass
                say("%s uploaded" % path.name)
            except urllib.error.HTTPError as e:
                raise RuntimeError("uploading %s: HTTP %d %s"
                                   % (path.name, e.code,
                                      e.read()[:300].decode(errors="replace"))) from e

        return {
            "mediaType": media_type,
            "digest": digest,
            "size": size,
            # THE TITLE IS THE FILENAME, and it is what makes `pull` able to put the file back under
            # the name it had. Without it a multi-file artifact would arrive as digests.
            "annotations": {"org.opencontainers.image.title": path.name},
        }

    def push(self, tag: str, paths, *,
             media_type: str = OCIMediaType.LAYER) -> str:
        """Publish ONE OR MANY files as `tag`, and return the manifest digest.

        A TAG IS A SET OF FILES, NOT NECESSARILY ONE. The container registry's manifest is a LIST OF
        LAYERS, so "an artifact" and "a bundle of files" are the same thing:

            push("rootfs-alpine-minimal", [vmlinuz, initramfs, disk])     three layers, one tag

        THAT IS WHY THE TAR IS GONE FROM THE DESIGN. The microvm's three files used to travel as one
        `.tar` because `oras` was invoked per file and a tar made the many-one; the manifest already
        is that shape, so a caller names the files and the pull puts each back under its own name.

        `paths` is one path or a list. Each file is uploaded as its own blob (so a re-push of an
        unchanged file transfers nothing, because the registry already has that digest) and the
        manifest is written once at the end.
        """
        if isinstance(paths, (str, pathlib.Path)):
            paths = [paths]
        files = [pathlib.Path(p) for p in paths]
        if not files:
            raise RuntimeError("push needs at least one file")
        names = [f.name for f in files]
        if len(set(names)) != len(names):
            # THE PULL RESOLVES A FILE BY ITS TITLE, so two files with one name would overwrite each
            # other on the way back in, and the caller would never see the loss.
            raise RuntimeError("push got two files named %r; the pull names each by its own title"
                               % sorted({n for n in names if names.count(n) > 1}))
        for f in files:
            if not f.exists():
                raise RuntimeError("no file at %s to push" % f)

        auth = self._auth_header("pull,push")
        layers = [self._upload_blob(f, auth, media_type) for f in files]

        # ONE MANIFEST, WHICH IS THE TAG. No config, because a blob is not a container image.
        manifest = {
            "schemaVersion": 2,
            "mediaType": OCIMediaType.ARTIFACT,
            "layers": layers,
        }
        body = json.dumps(manifest).encode()
        url = "https://%s/v2/%s/manifests/%s" % (self.host, self.repository, tag)
        req = urllib.request.Request(url, data=body, method="PUT",
                                     headers={**auth, "Content-Type": OCIMediaType.ARTIFACT})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                digest = r.headers.get("Docker-Content-Digest", "")
        except urllib.error.HTTPError as e:
            raise RuntimeError("tagging %s: HTTP %d %s"
                               % (tag, e.code, e.read()[:300].decode(errors="replace"))) from e
        step("%s published" % tag, "%d file(s), %s" % (len(layers), digest))
        return digest


def _unzstd(blob: pathlib.Path, dest: pathlib.Path) -> pathlib.Path:
    """Decompress a `+zstd` blob into `dest`, keeping the sparseness a disk needs.

    `--sparse` IS NOT AN OPTIMISATION HERE, IT IS THE DIFFERENCE BETWEEN 5 GiB AND 128 GiB of
    allocated blocks: a raw disk is mostly zeros, and a plain `zstd -d` writes every one of them.
    """
    import shutil
    import subprocess
    zstd = shutil.which("zstd")
    if zstd is None:
        raise RuntimeError("%s is zstd-compressed and `zstd` is not installed to unpack it. The "
                           "downloaded bytes are a compressed stream, NOT a disk: booting them is "
                           "the `BdsDxe: ... Not Found` failure this check exists to prevent"
                           % blob.name)
    tmp = dest.with_suffix(dest.suffix + ".unzstd")
    say("unpacking %s -> %s (zstd -d --sparse)" % (blob.name, dest.name))
    proc = subprocess.run([zstd, "-d", "-q", "-f", "--sparse", str(blob), "-o", str(tmp)])
    if proc.returncode != 0:
        raise RuntimeError("zstd could not unpack %s (exit %d)" % (blob.name, proc.returncode))
    # THE COMPRESSED BLOB IS REMOVED: the caller asked for `dest`, and a 4.9 GiB stream named after
    # the disk is the file that gets booted by mistake.
    if blob != dest:
        blob.unlink(missing_ok=True)
    tmp.replace(dest)
    return dest


def _verified(path: pathlib.Path, sha256: str | None) -> pathlib.Path:
    """Check a finished file against a known sha256, and DELETE it when it does not match.

    DELETING IS THE POINT: a file that failed its digest and stays on disk would be "already
    complete" by size on the next run, and the corrupt bytes would be used.
    """
    if not sha256:
        return path
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    got = h.hexdigest()
    if got != sha256.lower():
        path.unlink(missing_ok=True)
        raise RuntimeError("%s: sha256 is %s, the pin is %s" % (path.name, got, sha256))
    say("%s sha256 matches" % path.name)
    return path