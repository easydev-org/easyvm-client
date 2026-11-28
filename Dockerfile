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

WORKDIR /opt/easyvm-client
COPY pyproject.toml ./
COPY easyvm ./easyvm
RUN pip install --no-cache-dir .

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

# The scripts are mounted at /work by the CI; this is only where a baked example would sit.
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
