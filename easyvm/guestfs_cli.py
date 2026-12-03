"""easyvm-guestfs — the command-line front of `easyvm.guestfs.DiskEditor`.

    easyvm-guestfs \
        --appliance-disk /work/appl.raw --kernel /work/microvm-bzImage \
        --append 'console=ttyS0 root=/dev/vda rw' \
        --source /work/target.qcow2 --source-format qcow2 \
        --op 'mkfs.ext4 -F /dev/vdb' --op 'mount /dev/vdb /mnt' ... \
        --output /work/out.raw --output-format raw --size-gib 128

THE APPLIANCE IS THE CALLER'S. This CLI boots whatever disk and kernel it is given - it does not know
which distribution they are, or where they live. A project that builds appliances (Linux for
ext4/btrfs/xfs, FreeBSD for UFS2/ZFS) supplies their paths; this command only does the edit.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys

from .guestfs import DiskEditor, GuestfsError


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="easyvm-guestfs",
                                 description="edit a disk image inside a QEMU guest (libguestfs-style)")
    ap.add_argument("--daemon", default=os.environ.get("EASYVM_HTTP", "http://daemon:8080"))
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--appliance-disk", required=True, help="the appliance's boot disk (attached /dev/vda)")
    ap.add_argument("--kernel", required=True, help="the kernel binary the appliance boots")
    ap.add_argument("--append", default="console=ttyS0 root=/dev/vda rw")
    ap.add_argument("--machine", default=None)
    ap.add_argument("--source", required=True, help="the disk to edit (attached /dev/vdb)")
    ap.add_argument("--source-format", default="qcow2", choices=["qcow2", "raw", "vmdk", "vdi"])
    ap.add_argument("--op", action="append", default=[], help="a shell line to run in the guest (repeatable)")
    ap.add_argument("--op-file", default=None, help="a file of shell lines, run in order")
    ap.add_argument("--output", required=True)
    ap.add_argument("--output-format", default="raw", choices=["raw", "qcow2"])
    ap.add_argument("--size-gib", type=int, default=None)
    ap.add_argument("--zstd", action="store_true")
    a = ap.parse_args(argv)

    ops = list(a.op)
    if a.op_file:
        ops += [ln for ln in pathlib.Path(a.op_file).read_text().splitlines() if ln.strip()]

    kw = {}
    if a.machine:
        kw["machine"] = a.machine
    try:
        with DiskEditor(a.work, daemon=a.daemon, appliance_disk=a.appliance_disk,
                        kernel=a.kernel, append=a.append, **kw) as ed:
            ed.open(a.source, format=a.source_format)
            for line in ops:
                status, out = ed.run(line)
                if status != 0:
                    sys.stderr.write("op failed (%d): %s\n%s\n" % (status, line, out[-2000:]))
                    return 1
            result = ed.close(a.output, format=a.output_format, size_gib=a.size_gib, zstd=a.zstd)
    except GuestfsError as e:
        sys.stderr.write("easyvm-guestfs: %s\n" % e)
        return 1
    # NOT `print`: this package forbids a bare print because it BLOCK-BUFFERS under a pipe, and a
    # caller that reads the result while the process is still running then sees nothing. A
    # `sys.stdout.write` with an explicit flush is the same output without that trap.
    sys.stdout.write(str(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())