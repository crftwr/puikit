"""Local HTTP + WebSocket server for the web backend.

The web backend talks to a browser tab over one WebSocket connection: the
Python side pushes a serialized display list per frame, and the browser pushes
back input events. This module owns the transport and nothing else — it knows
how to serve the client page, upgrade a request to a WebSocket, frame text
messages both ways, and hand decoded client messages to a callback. It has no
idea what a "frame" or an "event" is; that lives in ``web_backend``.

It is hand-rolled (``socket`` + ``http.server`` + ``hashlib``) to keep PuiKit
dependency-free, the same choice the Windows backend makes with raw ctypes. Only
the RFC 6455 subset a single trusted localhost client needs is implemented:
unfragmented text frames, ping/pong, and close. There is exactly one client (the
launched browser tab); a later connection replaces an earlier one.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import socket
import struct
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# RFC 6455 handshake magic: appended to the client key before SHA-1 so both ends
# prove they speak WebSocket rather than echoing an arbitrary HTTP response.
_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

#: The page's word that it has drawn a frame (client.js), answered by sending
#: the newest frame waiting (WebServer.send_frame).
_DRAWN = b'{"type":"drawn"}'
#: How long a frame waits for the page to say it drew the one before.
_DRAWN_TIMEOUT = 1.0
#: Frames on their way at once: the next goes while the page's word on the
#: last is still coming back, and no more pile up in the socket.
_FRAMES_IN_FLIGHT = 2

_OP_TEXT = 0x1
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".ttf": "font/ttf",
    ".otf": "font/otf",  # bundled CJK faces are CFF/OpenType (.otf)
}


class WebServer:
    """Serves the client page and bridges one WebSocket to Python callbacks."""

    def __init__(
        self,
        asset_dir: str,
        font_dir: str,
        on_message: Callable[[str], None],
        on_connect: Callable[[], None],
        image: Callable[[str], tuple[bytes | str, str] | None] | None = None,
    ):
        self._asset_dir = asset_dir
        self._font_dir = font_dir
        # ``image(token)`` answers GET /image/<token>: ``(body, content_type)``,
        # where a str body is a file path to stream, or None for 404. It runs on
        # the request's own thread, never the UI thread, so whatever it costs -
        # reading a photo, encoding a raster - does not hold up a frame.
        self._image = image
        self._on_message = on_message
        self._on_connect = on_connect
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        # The single live client socket and a lock guarding writes to it (the
        # sender thread writes while the reader thread may answer a ping).
        self._conn = None
        self._send_lock = threading.Lock()
        # What waits to go out, written by the sender thread (_send_loop), so
        # no caller - the UI thread above all - waits on the socket. Messages
        # go in order; a frame waits in a slot of its own, where a newer frame
        # replaces it, and goes while few enough frames are on their way that
        # the page has not said it drew ("drawn") - a slow page or link skips
        # frames rather than queueing them.
        self._out_lock = threading.Condition()
        self._outbox: list = []
        self._frame: "bytes | None" = None
        self._in_flight: list = []      # when each frame not drawn yet went
        self._sender: "threading.Thread | None" = None
        self._closing = False

    # --- lifecycle ---------------------------------------------------------

    def start(self) -> int:
        """Bind an ephemeral localhost port, serve in a daemon thread, return it."""
        server = self  # closure handle for the handler

        class Handler(BaseHTTPRequestHandler):
            # Silence the default per-request stderr logging.
            def log_message(self, *args):  # noqa: D401 - stdlib signature
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/ws":
                    server._handle_ws(self)
                    return
                if path.startswith("/image/"):
                    server._serve_image(self, path[len("/image/"):])
                    return
                server._serve_asset(self)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        self._thread.start()
        return httpd.server_address[1]

    def close(self) -> None:
        # What was sent before close goes out first (a "shutdown" message).
        with self._out_lock:
            self._closing = True
            self._out_lock.notify_all()
        sender = self._sender
        if sender is not None and sender is not threading.current_thread():
            sender.join(timeout=1.0)
        self._sender = None
        conn = self._conn
        if conn is not None:
            try:
                self._send_frame(conn, _OP_CLOSE, b"")
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            self._conn = None
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    # --- static assets -----------------------------------------------------

    def _serve_asset(self, handler: BaseHTTPRequestHandler) -> None:
        path = handler.path.split("?")[0]
        if path == "/":
            path = "/index.html"
        if path.startswith("/fonts/"):
            root, rel = self._font_dir, path[len("/fonts/") :]
        else:
            root, rel = self._asset_dir, path.lstrip("/")
        # Contain the served file to the asset/font roots — a client cannot walk
        # out with "..", even though only our own launched page requests here.
        full = os.path.normpath(os.path.join(root, rel))
        if not full.startswith(os.path.normpath(root) + os.sep):
            handler.send_error(403)
            return
        if not os.path.isfile(full):
            handler.send_error(404)
            return
        with open(full, "rb") as fh:
            body = fh.read()
        ctype = _CONTENT_TYPES.get(os.path.splitext(full)[1], "application/octet-stream")
        handler.send_response(200)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)

    # --- images ------------------------------------------------------------

    def _serve_image(self, handler: BaseHTTPRequestHandler, token: str) -> None:
        """An image the backend registered under ``token``, fetched by the page
        like any other resource rather than pushed down the WebSocket: a photo
        of many megabytes then travels on a connection of its own, and the
        frames and input behind it are not kept waiting - which matters most
        when the browser is on another machine, at the end of a forwarded port.

        The token is random and only registered images have one, so nothing
        else on disk can be named here. The response may be cached for good:
        the backend gives different pixels a different token."""
        found = self._image(token) if self._image is not None else None
        if found is None:
            handler.send_error(404)
            return
        body, ctype = found
        fh = None
        if isinstance(body, str):
            try:
                fh = open(body, "rb")
                size = os.fstat(fh.fileno()).st_size
            except OSError:
                if fh is not None:
                    fh.close()
                handler.send_error(404)
                return
        else:
            size = len(body)
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", ctype)
            handler.send_header("Content-Length", str(size))
            handler.send_header("Cache-Control", "private, max-age=31536000, immutable")
            handler.end_headers()
            if fh is not None:
                shutil.copyfileobj(fh, handler.wfile)
            else:
                handler.wfile.write(body)
        except OSError:
            pass   # the page went away mid-transfer
        finally:
            if fh is not None:
                fh.close()

    # --- websocket ---------------------------------------------------------

    def _handle_ws(self, handler: BaseHTTPRequestHandler) -> None:
        key = handler.headers.get("Sec-WebSocket-Key")
        if not key:
            handler.send_error(400)
            return
        accept = base64.b64encode(
            hashlib.sha1((key + _WS_MAGIC).encode()).digest()
        ).decode()
        handler.wfile.write(
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n"
        )
        handler.wfile.flush()

        conn = handler.connection
        # Every message goes at once: Nagle's algorithm held a small one (a
        # frame of a few pieces, xefm#1034) until the last was acknowledged -
        # 25 ms with the peer's delayed ACK.
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        with self._out_lock:
            # A new page: what waited for the old one is not for it.
            self._outbox.clear()
            self._frame = None
            self._in_flight = []
            with self._send_lock:
                self._conn = conn
            if self._sender is None:
                self._sender = threading.Thread(target=self._send_loop, name="puikit-web-send", daemon=True)
                self._sender.start()
        self._on_connect()
        # This request's thread becomes the reader loop for the connection's life.
        # All reads go through the handler's buffered rfile so no bytes are lost
        # to a raw-recv / buffer split; writes go straight to the socket.
        try:
            self._read_loop(handler)
        except OSError:
            pass
        finally:
            self._forget(conn)

    def _read_loop(self, handler: BaseHTTPRequestHandler) -> None:
        rfile = handler.rfile
        conn = handler.connection
        while True:
            header = rfile.read(2)
            if len(header) < 2:
                return
            b1, b2 = header[0], header[1]
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", rfile.read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", rfile.read(8))[0]
            mask = rfile.read(4) if masked else b""
            payload = rfile.read(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

            if opcode == _OP_TEXT:
                if payload == _DRAWN:
                    self._frame_drawn()
                    continue
                try:
                    self._on_message(payload.decode("utf-8"))
                except Exception:  # noqa: BLE001 - a bad client message must not kill the reader
                    pass
            elif opcode == _OP_CLOSE:
                return
            elif opcode == _OP_PING:
                self._send_frame(conn, _OP_PONG, payload)
            # _OP_PONG and continuation frames are ignored (our client sends
            # small unfragmented text messages only).

    def send(self, text: str) -> bool:
        """Queue one text message for the client, after those queued before
        it; returns at once. False if no client is connected."""
        if self._conn is None:
            return False
        with self._out_lock:
            self._outbox.append(text.encode("utf-8"))
            self._out_lock.notify_all()
        return True

    def send_frame(self, text: str) -> bool:
        """Queue a frame, replacing one not sent yet; returns at once. It goes
        while fewer than _FRAMES_IN_FLIGHT frames are on their way undrawn, so
        a page or a link slower than the frames skips to the newest instead of
        falling behind. False if no client is connected."""
        if self._conn is None:
            return False
        with self._out_lock:
            self._frame = text.encode("utf-8")
            self._out_lock.notify_all()
        return True

    def _frame_drawn(self) -> None:
        with self._out_lock:
            if self._in_flight:
                self._in_flight.pop(0)
            self._out_lock.notify_all()

    def _send_loop(self) -> None:
        """The sender thread: messages in order, then the newest frame while
        fewer than _FRAMES_IN_FLIGHT are undrawn (or the page has not said so
        for _DRAWN_TIMEOUT)."""
        while True:
            with self._out_lock:
                while True:
                    if self._outbox:
                        payload = self._outbox.pop(0)
                        break
                    flight = self._in_flight
                    if flight and time.monotonic() - flight[0] > _DRAWN_TIMEOUT:
                        flight.clear()          # the page never said: go on
                    if self._frame is not None and len(flight) < _FRAMES_IN_FLIGHT:
                        payload, self._frame = self._frame, None
                        flight.append(time.monotonic())
                        break
                    if self._closing:
                        return
                    timeout = None
                    if self._frame is not None:
                        timeout = max(0.0, _DRAWN_TIMEOUT - (time.monotonic() - flight[0]))
                    self._out_lock.wait(timeout)
                conn = self._conn
            if conn is None:
                continue
            try:
                self._send_frame(conn, _OP_TEXT, payload)
            except OSError:
                self._forget(conn)

    def _forget(self, conn) -> None:
        """Drop ``conn`` if it is still the live connection. A send that
        fails on the old socket of a reloaded page must not drop the new
        one, which its handler set meanwhile."""
        with self._send_lock:
            if self._conn is conn:
                self._conn = None

    def _send_frame(self, conn, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])  # FIN set, server frames are unmasked
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header += struct.pack(">H", n)
        else:
            header.append(127)
            header += struct.pack(">Q", n)
        with self._send_lock:
            conn.sendall(bytes(header) + payload)
