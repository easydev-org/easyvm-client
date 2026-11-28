# easyvm-client

Python bindings for an [easyvm](https://github.com/easydev-org/easyvm) daemon, and the container
that runs a walkthrough.

```python
from easyvm import EasyVM

vm = EasyVM("http://127.0.0.1:8080")
vm.launch(disk="/work/disk.qcow2", args=[...], overlay=False)
vm.wait_ssh()

assert "Linux" in vm.ssh("uname -a").output
frame = vm.screenshot()
assert frame.has_words(["vm", "user"], rect=(800, 445, 1120, 528))

vm.stop()
```

## Why this exists

A walkthrough used to be a `.walk` file - a YAML language with its own verbs, its own gates
(`when:`, `unless:`, `until:`), its own image comparison and its own OCR. Every one of those was a
small interpreter to learn, and the control flow a real test needs (`if`, `for`, `try`, a retry with
a deadline) had to be invented again in YAML each time.

It is Python now. An `if` is an `if`. A retry is a `for`. The screen reading is `pytesseract`. The
disk compression is `qemu-img`, called from here.

## The split

| who | does |
| --- | --- |
| **easyvm daemon** | launch a machine, screenshot to PNG, record frames and encode mp4, click, type, key, ssh, qga, stop |
| **this package** | every decision, every wait, every comparison, OCR, and compressing the finished disk |

The daemon does not know what a step is. It has no OCR. It does not compress a disk. What it has is
a machine and a QMP connection, and this package talks to both over HTTP.

## The container

```sh
docker run --rm \
  --device /dev/kvm \
  -v "$PWD/work:/work" \
  -p 8080:8080 \
  ghcr.io/easydev-org/easyvm-client:v0.0.5 \
  ubuntu_ssh.py --work /work
```

The image carries `python3.13`, `tesseract-ocr`, `Pillow`, `numpy` and `qemu-img` - so a run
installs nothing. `qemu-img` is here and not in the daemon on purpose: the daemon starts a machine,
and what happens to the disk afterwards is the pipeline's.

It does NOT carry the daemon. In CI the daemon is started by the job (`easyvm serve ... &`) and this
container is given `EASYVM_SKIP_DAEMON=1`; run standalone, `entrypoint.sh` starts the daemon when an
`easyvm` binary is on `PATH`.

## Writing a walkthrough

A file defines `run(vm, work)`:

```python
def run(vm, work):
    vm.launch(disk=str(work / "disk.qcow2"), args=MY_ARGS, overlay=False)
    vm.start_recording(str(work / "run.mp4"))
    try:
        vm.wait_ssh(timeout=1500)
        assert vm.ssh("id -un").output.strip() == "vmuser"
    finally:
        print(vm.stop_recording())
    vm.compress(str(work / "disk.qcow2"), str(work / "out.qcow2"))
```

`easyvm-run` waits for the daemon, imports the file, calls `run`, and **stops the machine even when
the script raised** - a machine left running holds `/dev/kvm` for the next leg.

## What the API gives you

| method | does |
| --- | --- |
| `launch(disk, args, overlay=True, timeout_sec=900)` | start a machine; `args` is the whole qemu argv, flat |
| `state()` / `ssh_ready()` | the daemon's own view |
| `wait_ssh(timeout)` / `wait_stopped(timeout)` | poll to a deadline, then raise saying what was last seen |
| `screenshot()` | a `Frame` with `.image`, `.read_text()`, `.has_words()`, `.similar_to()` |
| `click(x, y)` / `double(x, y)` / `key(k)` / `type(text, gap_ms=200)` | input |
| `ssh(cmd)` / `qga(cmd)` | a `CommandResult` with `.status` and `.output` |
| `start_recording(path)` / `stop_recording()` | the daemon samples a frame a second and encodes mp4 |
| `compress(src, dst)` | `qemu-img convert -c`, **here**, on a finished disk |

## Measured defaults, not preferences

- `type(..., gap_ms=200)` - at 20 ms the guest's keyboard path re-consumed and dropped events:
  `suddo`, `systeeemctl`, and a doubled `;` that became a shell syntax error discarding the rest of
  the line.
- `wait_ssh(timeout=1500)` for a freshly seeded image - one was measured answering on 22 only after
  the ten minutes the old walk allowed.
- `launch(overlay=False)` writes straight to the disk. It is what a stage whose writes *are* the
  product uses, and it removes one layer of copy-on-write in front of a CoW filesystem.
