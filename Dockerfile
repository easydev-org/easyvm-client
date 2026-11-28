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
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr \
      tesseract-ocr-eng \
      qemu-utils \
      ca-certificates \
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
