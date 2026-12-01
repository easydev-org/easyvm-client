"""A fake daemon, so the client can be tested without qemu.

IT SPEAKS THE SAME SHAPE as the real one for the endpoints easyvm-client uses, and it records what
it was asked, so a test can assert the REQUEST as well as the reply. A client tested only against
its own mocks of itself proves nothing.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# A 2x2 PNG, so `screenshot` has real bytes to hand back.
PNG_2x2 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000002000000020806000000"
    "7ba7b6dd0000001649444154789c63f8cfc0f01f841998610c006b7c05"
    "fd2b3b6e1a0000000049454e44ae426082")


class FakeDaemon:
    def __init__(self):
        self.calls: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {"status": "idle", "ssh_ready": False,
                                      "qemu": {"running": False}}
        self.recording: dict[str, Any] = {}
        self.fail_next: str | None = None
        # WHAT A `POST /shared/<name>` BODY WAS, keyed by name. A fake that discarded the body would
        # let a client that POSTed an empty script pass a test that reads the bytes back.
        self.shared: dict[str, bytes] = {}
        self._srv: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> "FakeDaemon":
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence the default per-request line
                pass

            def _json(self, code: int, doc: dict[str, Any]) -> None:
                body = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/screen.png"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(PNG_2x2)))
                    self.end_headers()
                    self.wfile.write(PNG_2x2)
                    return
                if self.path == "/screen.png":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(PNG_2x2)))
                    self.end_headers()
                    self.wfile.write(PNG_2x2)
                    return
                self._json(404, {"ok": False, "error": "no such path"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                # THE SHARE IS WRITTEN WITH A RAW BODY, NOT A JSON COMMAND, so it is answered
                # before the command decoder ever sees it - the same order the daemon uses.
                if self.path.startswith("/shared/"):
                    name = self.path[len("/shared/"):]
                    outer.shared[name] = raw
                    self._json(200, {"ok": True, "name": name, "bytes": len(raw),
                                     "url": "http://172.30.0.1:8080/shared/" + name})
                    return
                req = json.loads(raw or b"{}")
                outer.calls.append(req)
                self._json(200, outer.answer(req))

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    # ---------------------------------------------------------------- answers
    def answer(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = req.get("command")
        if self.fail_next and cmd == self.fail_next:
            self.fail_next = None
            return {"ok": False, "error": "the fake was told to fail %r" % cmd}

        if cmd == "launch":
            if not req.get("args"):
                return {"ok": False, "error": "launch needs `args`"}
            self.state = {"status": "booting", "ssh_ready": False,
                          "qemu": {"running": True, "pid": 4242}}
            return {"ok": True, "state": self.state}

        if cmd == "state":
            return {"ok": True, "state": self.state}

        if cmd == "screenshot":
            # THE FRAME TRAVELS IN THE RESPONSE, base64. A fake that answered without one would let
            # a client that still fetched /screen.png pass a test it should fail.
            import base64
            return {"ok": True, "screen": {"path": req.get("path", "/work/f.png"),
                                           "width": 2, "height": 2,
                                           "png": base64.b64encode(PNG_2x2).decode()}}

        if cmd == "startrecording":
            self.recording = {"path": req.get("path", ""), "frames": 0, "seconds": 0.0}
            self.state["recording"] = True
            return {"ok": True}

        if cmd == "stoprecording":
            self.recording["frames"] = 42
            self.recording["seconds"] = 42.0
            self.state["recording"] = False
            return {"ok": True, "recording": self.recording}

        if cmd == "ssh":
            if not (req.get("ssh") or {}).get("user") or not (req.get("ssh") or {}).get("password"):
                return {"ok": False, "error": "`ssh` needs ssh.user and ssh.password on every call"}
            text = req.get("text") or ""
            if text.startswith("uname"):
                return {"ok": True, "status": 0, "output": "Linux fake 6.0.0-fake x86_64 GNU/Linux\n"}
            if text.startswith("id -un"):
                return {"ok": True, "status": 0, "output": "vmuser\n"}
            if text.startswith("hostname"):
                return {"ok": True, "status": 0, "output": "easyvm-ubuntu\n"}
            if "poweroff" in text:
                self.state = {"status": "stopped", "ssh_ready": False,
                              "qemu": {"running": False}}
                return {"ok": True, "status": 0, "output": ""}
            return {"ok": True, "status": 0, "output": ""}

        if cmd == "qga":
            return {"ok": True, "status": 0, "output": "qga-ok\n"}

        if cmd == "click" or cmd == "double":
            return {"ok": True}

        if cmd == "key" or cmd == "type":
            return {"ok": True}

        if cmd == "stop":
            self.state = {"status": "stopped", "ssh_ready": False,
                          "qemu": {"running": False}}
            return {"ok": True, "state": self.state}

        return {"ok": False, "error": "the fake does not know %r" % cmd}
