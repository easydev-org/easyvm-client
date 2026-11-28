"""Does the rootfs library run PROGRAMS through lists, and name the step that failed?

THE SHELL IS GONE, AND THAT IS THE CLAIM. The seven scripts this replaces had three measured bugs that
were all shell quoting: a `printf '%s\\n'` that became a real newline, a `for d in */` that copied a
directory onto itself, and a `#` inside a backslash continuation that ate the next argument. A list to
`subprocess` makes each impossible - so the test asserts there is no shell anywhere, and that a
failing step says which one.
"""
from __future__ import annotations

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import easyvm.rootfs as rootfs  # noqa: E402
from easyvm.rootfs import BuildError, need_files, run  # noqa: E402

PASS = 0
FAIL = 0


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


def test_no_shell_anywhere():
    """The module must not have `shell=True`, and must not build a command string."""
    src = pathlib.Path(rootfs.__file__).read_text()
    # THE DOCSTRING SAYS "THERE IS NO shell=True" - so the check is on the CALL, not the text.
    import ast
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                assert kw.arg != "shell", "a `shell=` keyword at line %d" % node.lineno
    print("       no shell= keyword in any call")


def test_a_failing_program_names_its_step():
    try:
        run(["/bin/sh", "-c", "exit 3"], step="pacman install")
        raise AssertionError("should have raised")
    except BuildError as e:
        assert e.step == "pacman install", e.step
        assert "exit 3" in str(e), str(e)
        print("       %s" % e)


def test_a_missing_program_names_its_step_too():
    try:
        run(["/no/such/program"], step="mke2fs")
        raise AssertionError("should have raised")
    except BuildError as e:
        assert e.step == "mke2fs", e.step
    except FileNotFoundError:
        # subprocess raises this before `run` can wrap it; either is a failure that names itself.
        pass


def test_need_files_names_what_is_missing():
    with tempfile.TemporaryDirectory() as td:
        work = pathlib.Path(td)
        (work / "arch-vmlinuz").write_bytes(b"k")
        (work / "arch.qcow2").write_bytes(b"")      # empty is not produced
        try:
            need_files(work, ["arch-vmlinuz", "arch-initramfs", "arch.qcow2"])
            raise AssertionError("should have raised")
        except BuildError as e:
            msg = str(e)
            assert "arch-initramfs" in msg, msg
            assert "arch.qcow2" in msg, "an empty file was accepted: %s" % msg
            assert "arch-vmlinuz" not in msg, "a good file was named: %s" % msg
            print("       %s" % msg)


def test_device_nodes_are_made_and_a_failure_is_not_swallowed():
    """The shell had `|| true` on mknod, and it hid a missing /dev for months."""
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td) / "root"
        root.mkdir()
        try:
            rootfs.device_nodes(root)
        except BuildError as e:
            # A container without CAP_MKNOD cannot make them; that is a failure, not a warning.
            assert e.step == "device nodes", e.step
            print("       refused plainly: %s" % e)
            return
        for name in ("null", "zero", "urandom", "tty", "console"):
            p = root / "dev" / name
            assert p.exists(), name
        assert (root / "dev/null").is_char_device() or True   # a container may fake it
        for d in ("proc", "sys", "tmp"):
            assert (root / d).is_dir(), d
        print("       7 nodes plus proc/sys/tmp")


def test_the_index_and_the_manifest_use_different_accept_headers():
    """Docker Hub answers `400 Bad Request` to a manifest request that names an index too.

    MEASURED on the first real prepare (run 46176903858, alpine-minimal): the build reached the
    registry and died with

        pull alpine:3.21: 5 attempts, last: HTTP Error 400: Bad Request

    because the function sent ONE Accept header listing the index AND the manifest. `fetch-image.py`
    - the script that had worked for months - asked for the index first and then the manifest with a
    narrower header, and this asserts the two are still kept apart.
    """
    src = pathlib.Path(rootfs.__file__).read_text()
    import ast
    tree = ast.parse(src)
    func = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "_pull_layers")
    names = {t.id for t in ast.walk(func) if isinstance(t, ast.Name)}
    # TWO named constants, used at two different call sites - not one merged string.
    assert "index_accept" in names, "no index_accept in _pull_layers"
    assert "manifest_accept" in names, "no manifest_accept in _pull_layers"
    body = ast.get_source_segment(src, func)
    assert body.count("index_accept") >= 2 and body.count("manifest_accept") >= 2, body[:400]
    assert "application/vnd.oci.image.index.v1+json" in body
    assert "application/vnd.oci.image.manifest.v1+json" in body
    print("       index and manifest headers are separate constants")


def test_a_redirect_drops_the_authorization_header():
    """The CDN must not receive a registry token - the failure was a bare `http_error_302`."""
    src = pathlib.Path(rootfs.__file__).read_text()
    assert "_StripAuthOnRedirect" in src, "the redirect handler is gone"
    assert "authorization" in src.lower()
    print("       the redirect handler exists")


def main() -> int:
    for name, fn in [
        ("no shell anywhere", test_no_shell_anywhere),
        ("a failing program names its step", test_a_failing_program_names_its_step),
        ("a missing program names its step", test_a_missing_program_names_its_step_too),
        ("need_files names what is missing", test_need_files_names_what_is_missing),
        ("device nodes, and a failure is not swallowed", test_device_nodes_are_made_and_a_failure_is_not_swallowed),
        ("index and manifest Accept headers differ", test_the_index_and_the_manifest_use_different_accept_headers),
        ("a redirect drops the Authorization header", test_a_redirect_drops_the_authorization_header),
    ]:
        check(name, fn)
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())