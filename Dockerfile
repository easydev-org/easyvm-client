# THE WALKTHROUGH CONTAINER: python, OCR, and qemu-img. No KVM, no easyvm daemon.
#
# WHY THIS IMAGE EXISTS AND WHAT IT IS NOT
#
# The .walk language is gone; a walkthrough is a Python script now, and it needs a real interpreter,
# a real OCR library and the freedom to `if` and `for`. The easyvm daemon does not: it drives a
# machine and encodes a video, and every line of measurement logic moved out of it.
#
# So there are two images. This one holds the control layer. The daemon image holds qemu.
#
#   easyvm-client   python3.13, tesseract, Pillow, numpy, qemu-img    <- this file
#   easyvm          qemu-system-x86_64, qemu-img, ffmpeg              <- unchanged
#
# `qemu-img` IS HERE, AND IT IS THE ONE OVERLAP. The daemon uses it to build an overlay in front of
# a disk; this image uses it to COMPRESS the finished disk, which the daemon deliberately does not
# do - a finished disk is the pipeline's, not the engine's.
FROM python:3.13-slim

# `tesseract-ocr` is a system package; `pytesseract` is only the wrapper and cannot work without
# it. `qemu-utils` carries qemu-img. Installed here so that a run installs nothing.
#
# `git` IS HERE FOR THE SAME REASON AS CURL, and it is now only belt: `actions/checkout` WAS
# MEASURED to run in this image (run 46155895842, job step 3), because GitHub runs the action's
# entrypoint itself rather than from the container. It stays because a runner in the field may not.
#
# = THE SEED TOOLCHAIN, AND THIS IS A MEASURED FAILURE, NOT A GUESS =====================
#
# `scripts/seed-ssh.sh` puts an ssh server into a pulled disk BEFORE it boots, and it does that by
# slicing the root partition out with `debugfs rdump`, chrooting into the tree and installing
# openssh. MEASURED on the first python stage leg (run 46165621684, step 6):
#
#	[seed-ssh] extracting the root filesystem with debugfs rdump (read-only)
#	    scripts/seed-ssh.sh: 248: debugfs: not found
#	    scripts/seed-ssh.sh: 270: e2fsck: not found
#
# THAT IS THE ONLY REASON THAT LEG FAILED - the two containers, the shared directory, the pull and
# the checkout had all passed. So the image carries what the script calls:
#
#	e2fsprogs   debugfs, e2fsck, mke2fs, dumpe2fs - the whole ext4 dance
#	qemu-utils  qemu-img AND qemu-io (qemu-io reads blocks without mounting)
#	util-linux  mount, umount, nsenter - the chroot's mounting half
#	gzip/xz/zstd  the archives a guest's packages arrive in
#
# `qemu-utils` is already above; the rest is the seed's own dependency list, and shipping it is
# cheaper than shipping a reason for the next leg to fail.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr \
      tesseract-ocr-eng \
      qemu-utils \
      e2fsprogs \
      util-linux \
      curl \
      git \
      ca-certificates \
      xz-utils \
      zstd \
 && rm -rf /var/lib/apt/lists/*

# = libguestfs, FOR `virt-customize`, AND THE KERNEL IT BOOTS ITS APPLIANCE WITH ==========
#
# THE BOOT ONESHOT IS INSTALLED HERE, BEFORE THE DISK EVER BOOTS. `tools/disk-config.py` uses
# `virt-customize` to mount the pulled disk in a tiny QEMU appliance and write ONE systemd/OpenRC
# oneshot into it - in place, no rdump, no mkfs, ZERO expansion (MEASURED: 9.6 GiB in, 9.6 GiB out on
# the real ubuntu disk). That oneshot then fetches the leg's bootstrap.sh and runs it as root AT BOOT,
# which removes the console/tty/OCR/keystroke path from the configure stage entirely.
#
# `virt-customize` IS A MICRO-QEMU, SO IT NEEDS TWO THINGS THIS IMAGE DID NOT HAVE:
#   * libguestfs-tools        virt-customize, virt-filesystems, virt-sparsify, guestfish;
#   * a KERNEL for its appliance (supermin builds an initramfs around /boot/vmlinuz-*). WITHOUT
#     a kernel supermin fails with "failed to find a suitable kernel" - MEASURED in the pod. This base
#     is Debian (bookworm), so the SMALL kernel is `linux-image-cloud-amd64` (no firmware blobs, ~30 MB);
#     `linux-image-amd64` drags the firmware set in for a kernel that only ever runs guestfsd.
#   * btrfs-progs / xfsprogs so the appliance can mount EVERY filesystem the disks use, not only ext4.
#
# The appliance runs with /dev/kvm when the container is given it (stage-python passes --device
# /dev/kvm) and falls back to TCG otherwise - either way the disk is edited IN PLACE.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libguestfs-tools \
      linux-image-cloud-amd64 \
      btrfs-progs \
      xfsprogs \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/easyvm-client
COPY pyproject.toml ./
COPY easyvm ./easyvm
RUN pip install --no-cache-dir .

# = easyfsmod: THE DISK EDITOR THAT REPLACES THE HAND-WRITTEN guestfish CALLS ============
#
# `tools/disk-config.py` now writes the boot oneshot with `easyfsmod.Editor` instead of guestfish. That
# library launches a qemu appliance DIRECTLY (like libguestfs depends on the system qemu), so this image
# needs THREE things beyond what it had:
#   * qemu-system-x86    the real machine binary (qemu-utils alone only has qemu-img);
#   * easyfsmod          the thin driver library (no Python deps; from git, no wheel is published);
#   * the debian appliance disk + kernel, at $EASYFSMOD_APPLIANCE_DIR/debian/{easyfsmod-debian.raw,vmlinuz}.
#                        easyfsmod only reads a LOCAL appliance (it never pulls), so CI stages them into
#                        the build context (appliance/debian/) from ghcr before `docker build`.
# btrfs-progs/xfsprogs are already installed above for libguestfs, and the appliance's own guest installs
# them on first use - so the disk edit works for ext4/xfs/btrfs, our only Linux filesystems.
RUN apt-get update \
 && apt-get install -y --no-install-recommends qemu-system-x86 \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "git+https://github.com/easydev-org/easyeditfs.git@main"
ENV EASYFSMOD_APPLIANCE_DIR=/opt/easyfsmod
# CI fills appliance/debian/ (easyfsmod-debian.raw + vmlinuz); an empty dir keeps a plain build working
# (a leg then falls back to guestfish if the appliance is absent - see tools/disk-config.py).
COPY appliance/ /opt/easyfsmod/

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

# The scripts are mounted at /work by the CI; this is only where a baked example would sit.
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
