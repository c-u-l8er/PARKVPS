#!/usr/bin/env python3
"""PARKVPS HTTP API + serial console broker.

Serves three things:

  * a JSON view of the fleet, for RAVIO's PARK rail to render a tab strip from
  * lifecycle actions (create/start/stop/reimage/destroy)
  * a live serial console per instance, as SSE out and POST in, with a terminal
    page that can be dropped straight into an iframe

Stdlib only, same as vps.py. Bound to 127.0.0.1.

  python3 vpsd/api.py --port 8905
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import mimetypes
import os
import queue
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import vps

WEB = Path(__file__).resolve().parent / "web"

# Origins allowed to call the JSON API from their own page. RAVIO's bridge
# serves the world from 8890; both spellings are listed because localhost and
# 127.0.0.1 are different origins to a browser, and RAVIO has been bitten by
# exactly that distinction before (its localStorage lives in separate buckets).
ALLOWED_ORIGINS = {
    "http://127.0.0.1:8890", "http://localhost:8890",   # RAVIO's bridge
    "http://127.0.0.1:8905", "http://localhost:8905",   # this server's own pages
}

# Anything that changes state must carry this header. It cannot be sent by a
# plain HTML form, so a hostile page the operator happens to be browsing cannot
# drive this server with a cross-origin form POST -- a custom header forces a
# CORS preflight, which the origin check above then refuses. Binding to
# localhost alone would NOT be enough: localhost is reachable from any page.
GUARD_HEADER = "x-parkvps"

RING_BYTES = 128 * 1024

# CSI ... n  (device status report) and CSI ... c  (device attributes) are
# QUESTIONS: a terminal that receives one is required to write an answer back.
# OSC ... ? ... is the same for colour queries.
_TERM_QUERY = re.compile(rb"\x1b\[[0-9;?>=]*[nc]|\x1b\][0-9]+;\?[^\x07\x1b]*(?:\x07|\x1b\\)")


def strip_queries(buf: bytes) -> bytes:
    """Remove terminal queries from REPLAYED scrollback.

    Replaying a recording into a live terminal is not display-only. xterm.js
    answers any query it is fed, and the answer goes to the guest as input --
    so a `ESC[6n` recorded during boot gets answered minutes later, arrives at
    a shell prompt that never asked, and is executed:

        root@park1:~ # 4;80R
        -sh: 80R: not found

    The guest asked the question in the past and has already stopped listening;
    nothing can make that answer useful. Only the backlog is filtered -- live
    output must pass through untouched, or a guest that legitimately asks
    something now would never get a reply.
    """
    return _TERM_QUERY.sub(b"", buf)


WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def ws_frame(payload: bytes, opcode: int = 0x2) -> bytes:
    """One server->client WebSocket frame. Server frames are never masked."""
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += b"\x7e" + n.to_bytes(2, "big")
    else:
        head += b"\x7f" + n.to_bytes(8, "big")
    return head + payload


def ws_read(rf) -> tuple[int, bytes] | None:
    """Read one client->server frame. Returns (opcode, payload) or None at EOF.

    Client frames are ALWAYS masked -- an unmasked one is a protocol error, but
    unmasking unconditionally is wrong too, so the mask bit is honoured rather
    than assumed.
    """
    hdr = rf.read(2)
    if len(hdr) < 2:
        return None
    opcode = hdr[0] & 0x0F
    masked = hdr[1] & 0x80
    n = hdr[1] & 0x7F
    if n == 126:
        n = int.from_bytes(rf.read(2), "big")
    elif n == 127:
        n = int.from_bytes(rf.read(8), "big")
    mask = rf.read(4) if masked else b""
    data = rf.read(n) if n else b""
    if len(data) < n:
        return None
    if masked:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return opcode, data


class Console:
    """Sole client of one instance's QEMU serial socket, fanning out to viewers.

    A QEMU `-chardev socket` accepts ONE connection, so this cannot be a
    per-viewer connection -- the second viewer would simply hang. The broker
    holds the socket and every viewer subscribes to it.

    It connects lazily and drops the socket when the last viewer leaves, which
    is what keeps `vps.py console` (socat, direct to the same socket) working
    whenever the web console is not open. Two things cannot hold it at once.
    """

    def __init__(self, name: str):
        self.name = name
        self.lock = threading.Lock()
        self.subs: set[queue.Queue] = set()
        self.ring = bytearray()
        self.sock: socket.socket | None = None
        self.thread: threading.Thread | None = None

    # -- plumbing ---------------------------------------------------------
    def _sock_path(self) -> Path:
        return vps.RUN / self.name / "serial.sock"

    def _seed_ring(self) -> None:
        """Prime the scrollback from QEMU's own console log.

        QEMU writes that log itself, independently of this broker, so it holds
        the boot output from before anyone was watching -- which is exactly the
        part a viewer most wants and the part a live-only stream can never
        show. Seeding happens once, immediately before the socket is read, so
        the overlap between file and live stream is a single instant.
        """
        log = vps.LOG / f"{self.name}-console.log"
        try:
            with open(log, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - RING_BYTES))
                self.ring = bytearray(f.read())
        except OSError:
            self.ring = bytearray()

    def _reader(self, sock: socket.socket) -> None:
        while True:
            try:
                data = sock.recv(4096)
            except OSError:
                break
            if not data:
                break
            with self.lock:
                self.ring.extend(data)
                if len(self.ring) > RING_BYTES:
                    del self.ring[:-RING_BYTES]
                subs = list(self.subs)
            for q in subs:
                # A viewer whose browser has stopped reading must not be
                # allowed to stall every other viewer, so a full queue is
                # dropped on the floor rather than waited on.
                with contextlib.suppress(queue.Full):
                    q.put_nowait(data)

        # The guest went away -- stopped, reimaged, or crashed. Drop the socket
        # so the next subscriber reconnects to the NEW qemu instead of writing
        # into a dead fd. Leaving it set is not a leak, it is a crash: the next
        # keystroke raises inside the request handler and the client sees the
        # connection close with no response at all.
        #
        # The identity check matters. A stop/start pair can have the new socket
        # already installed by the time this thread notices the old one ended,
        # and clearing unconditionally would tear down a live console.
        with self.lock:
            if self.sock is sock:
                self.sock = None
        with contextlib.suppress(OSError):
            sock.close()

    def _ensure_open(self) -> None:
        if self.sock is not None:
            return
        path = self._sock_path()
        if not path.exists():
            raise vps.VpsError(f"{self.name}: no serial socket (not running?)")
        self._seed_ring()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(path))
        self.sock = s
        self.thread = threading.Thread(target=self._reader, args=(s,), daemon=True)
        self.thread.start()

    def _close(self) -> None:
        s, self.sock = self.sock, None
        if s is not None:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                s.close()

    # -- viewers ----------------------------------------------------------
    def subscribe(self) -> tuple[queue.Queue, bytes]:
        with self.lock:
            self._ensure_open()
            q: queue.Queue = queue.Queue(maxsize=256)
            self.subs.add(q)
            return q, strip_queries(bytes(self.ring))

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            self.subs.discard(q)
            if not self.subs:
                self._close()

    def write(self, data: bytes) -> None:
        with self.lock:
            self._ensure_open()
            try:
                if self.sock is not None:
                    self.sock.sendall(data)
            except OSError as e:
                # Racing the reader thread: the guest can go away between
                # _ensure_open and the send. Turn it into the error the caller
                # already handles rather than a 500 with no body.
                self._close()
                raise vps.VpsError(f"{self.name}: console write failed: {e}") from e


_consoles: dict[str, Console] = {}
_consoles_lock = threading.Lock()


def console_for(name: str) -> Console:
    with _consoles_lock:
        if name not in _consoles:
            _consoles[name] = Console(name)
        return _consoles[name]


# --------------------------------------------------------------------------


def fleet() -> list[dict]:
    out = []
    for n in vps.all_names():
        try:
            out.append(vps.status(n))
        except vps.VpsError:
            continue
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "parkvps"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # the access log is noise; failures are raised, not printed

    # -- helpers ----------------------------------------------------------
    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", f"content-type,{GUARD_HEADER}")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")

    def _send(self, code: int, body: bytes, ctype: str, extra=()) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self._cors()
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, indent=2).encode() + b"\n", "application/json")

    def _err(self, msg: str, code: int = 400) -> None:
        self._json({"error": msg}, code)

    def _guarded(self) -> bool:
        """Mutations need the custom header AND, if cross-origin, a known origin."""
        if self.headers.get(GUARD_HEADER) is None:
            self._err(f"missing {GUARD_HEADER} header", 403)
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            self._err(f"origin not allowed: {origin}", 403)
            return False
        return True

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        with contextlib.suppress(Exception):
            return json.loads(self.rfile.read(n))
        return {}

    # -- static -----------------------------------------------------------
    def _static(self, rel: str) -> None:
        # Resolve and confirm containment: without this, "/static/../../.." walks
        # straight out of the web root and serves the fleet's private ssh key.
        target = (WEB / rel).resolve()
        if not str(target).startswith(str(WEB.resolve()) + os.sep) or not target.is_file():
            self._err("not found", 404)
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._send(200, target.read_bytes(), ctype)

    # -- SSE --------------------------------------------------------------
    def _stream(self, name: str) -> None:
        try:
            con = console_for(name)
            q, backlog = con.subscribe()
        except vps.VpsError as e:
            self._err(str(e), 409)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self._cors()
        self.end_headers()
        self.close_connection = True

        def emit(chunk: bytes) -> None:
            # base64, because serial output is arbitrary bytes: a half-written
            # UTF-8 sequence at a chunk boundary would raise, and an SSE frame
            # containing a raw newline would be read as a frame terminator.
            self.wfile.write(b"data: " + base64.b64encode(chunk) + b"\n\n")
            self.wfile.flush()

        try:
            if backlog:
                emit(backlog)
            while True:
                try:
                    emit(q.get(timeout=15))
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")   # keeps proxies and
                    self.wfile.flush()                      # the browser honest
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            con.unsubscribe(q)

    # -- VNC over WebSocket ------------------------------------------------
    def _vnc(self, name: str) -> None:
        """Bridge a WebSocket to the instance's VNC port.

        noVNC speaks RFB inside binary WebSocket frames, and websockify is not
        installed on this host -- so the framing is done here rather than adding
        a system dependency for ~80 lines of protocol.

        The HTTP connection is hijacked: after the 101 there is no more HTTP on
        this socket, so nothing below may touch send_response/end_headers again.
        """
        try:
            rec = vps.load(name)
        except vps.VpsError as e:
            self._err(str(e), 404)
            return
        if not vps.is_running(rec):
            self._err(f"{name}: not running", 409)
            return
        if rec.get("graphics", "none") == "none":
            # A VNC port with no VGA device behind it accepts the connection and
            # then shows nothing forever, which reads as a broken viewer. Say
            # what is actually wrong.
            self._err(f"{name}: has no display adapter (created with "
                      f"graphics=none); recreate it with --graphics std", 409)
            return

        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._err("not a websocket request", 400)
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            # The browser does NOT apply CORS to WebSockets, so this check is
            # the only thing standing between a hostile page and the framebuffer
            # of every guest on this box.
            self._err(f"origin not allowed: {origin}", 403)
            return

        try:
            vnc = socket.create_connection(("127.0.0.1", 5900 + rec["vnc_display"]), 5)
        except OSError as e:
            self._err(f"{name}: cannot reach VNC: {e}", 502)
            return
        # create_connection's timeout applies to the RESULTING SOCKET, not just
        # to connecting -- so leaving it at 5s made recv() raise after five
        # seconds of the silence that is completely normal on an idle VNC
        # session, and the pump below tore down a perfectly healthy connection.
        # It presented as a viewer that connected, drew nothing, and reported a
        # CLEAN disconnect, which reads like the guest hung up rather than like
        # a timeout of ours. Blocking is what a proxy pump wants.
        vnc.settimeout(None)

        accept = base64.b64encode(
            hashlib.sha1(key.encode() + WS_GUID).digest()).decode()
        self.close_connection = True
        self.wfile.write(
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n")
        self.wfile.flush()

        def down():
            """VNC -> browser."""
            try:
                while True:
                    data = vnc.recv(65536)
                    if not data:
                        break
                    self.wfile.write(ws_frame(data))
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)

        t = threading.Thread(target=down, daemon=True)
        t.start()
        try:
            while True:
                got = ws_read(self.rfile)
                if got is None:
                    break
                opcode, data = got
                if opcode == 0x8:                       # close
                    break
                if opcode == 0x9:                       # ping -> pong
                    self.wfile.write(ws_frame(data, 0xA))
                    self.wfile.flush()
                    continue
                if opcode in (0x1, 0x2, 0x0) and data:
                    vnc.sendall(data)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                vnc.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                vnc.close()

    # -- routing ----------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]

        if path == "/":
            self._static("fleet.html")
        elif parts[:1] == ["console"] and len(parts) == 2:
            self._static("console.html")
        elif parts[:1] == ["desktop"] and len(parts) == 2:
            self._static("desktop.html")
        elif parts[:2] == ["api", "vnc"] and len(parts) == 3:
            self._vnc(parts[2])
        elif parts[:1] in (["vendor"], ["static"]):
            self._static("/".join(parts[1:]) if parts[0] == "static" else path.lstrip("/"))
        elif path == "/api/fleet":
            self._json({"instances": fleet(), "images": self._images()})
        elif parts[:2] == ["api", "instance"] and len(parts) == 3:
            try:
                self._json(vps.status(parts[2]))
            except vps.VpsError as e:
                self._err(str(e), 404)
        elif parts[:2] == ["api", "console"] and len(parts) == 4 and parts[3] == "stream":
            self._stream(parts[2])
        else:
            self._err("not found", 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        parts = [p for p in path.split("/") if p]
        if not self._guarded():
            return

        # console input is a mutation of the guest, but not of the fleet
        if parts[:2] == ["api", "console"] and len(parts) == 4 and parts[3] == "input":
            body = self._body()
            try:
                console_for(parts[2]).write(base64.b64decode(body.get("b64", "")))
                self._json({"ok": True})
            except (vps.VpsError, ValueError) as e:
                self._err(str(e), 409)
            return

        if path == "/api/create":
            b = self._body()
            name = (b.get("name") or "").strip()
            if not name.replace("-", "").replace("_", "").isalnum():
                self._err("name must be alphanumeric (- and _ allowed)")
                return
            try:
                gfx = b.get("graphics") or "none"
                if gfx not in ("none", "std", "virtio"):
                    self._err(f"unknown graphics mode: {gfx}")
                    return
                rec = vps.create(
                    name, b.get("golden") or self._default_golden(),
                    int(b.get("memory") or 1024), int(b.get("vcpus") or 1),
                    b.get("disk") or "10G", "park", gfx,
                )
                if b.get("start"):
                    vps.start(name)
                self._json(vps.status(rec["name"]))
            except (vps.VpsError, ValueError) as e:
                self._err(str(e), 409)
            return

        if parts[:2] == ["api", "instance"] and len(parts) == 4:
            name, action = parts[2], parts[3]
            try:
                if action == "start":
                    vps.start(name)
                elif action == "stop":
                    vps.stop(name)
                elif action == "reimage":
                    vps.reimage(name)
                    vps.start(name)
                elif action == "destroy":
                    vps.destroy(name)
                    self._json({"ok": True, "destroyed": name})
                    return
                else:
                    self._err(f"unknown action: {action}", 404)
                    return
                self._json(vps.status(name))
            except vps.VpsError as e:
                self._err(str(e), 409)
            return

        self._err("not found", 404)

    # -- misc -------------------------------------------------------------
    def _images(self) -> list[str]:
        if not vps.IMAGES.is_dir():
            return []
        return sorted(p.name for p in vps.IMAGES.glob("*.qcow2"))

    def _default_golden(self) -> str:
        imgs = self._images()
        # Prefer our own distro over the upstream base image when both exist.
        for i in imgs:
            if not i.startswith("FreeBSD-"):
                return i
        return imgs[0] if imgs else ""


def main() -> int:
    p = argparse.ArgumentParser(prog="parkvps-api")
    p.add_argument("--port", type=int, default=8905)
    a = p.parse_args()
    vps._ensure_dirs()
    httpd = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    httpd.daemon_threads = True
    print(f"parkvps api on http://127.0.0.1:{a.port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
