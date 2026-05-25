"""In-process localhost listener for the chrome-cookie-bridge extension.

Why this module exists
----------------------
The Cookie Bridge Chrome extension polls a localhost endpoint to find out
whether the export script wants fresh cookies; when it does, the extension
POSTs them back. This module is the Python side of that handshake.

The listener lives *inside* the export script's process (not as a separate
daemon) for two reasons:

  1. One process, one source of truth for what cookies are current. There's
     no "did I remember to start the bridge?" friction; if the export is
     running, the listener is up.
  2. Lifecycle ties cleanly to the script. When the export ends or crashes,
     the listener dies with it. No orphan ports.

Why http.server (stdlib), not aiohttp / FastAPI / Flask
-------------------------------------------------------
Two endpoints, four lines of logic per endpoint, on a fixed local port.
A new dependency would be far more weight than the code it replaces.
http.server is mature, audited, and good enough.

Threading model
---------------
http.server's ThreadingHTTPServer dispatches each request on its own
thread. We share three pieces of state with the asyncio main loop that
calls request_cookies():

  - need_cookies:           bool, read by GET /need-cookies
  - last_cookie_header:     str | None, written by POST /cookies
  - delivery_event:         threading.Event, set by POST /cookies

A single threading.Lock guards need_cookies and last_cookie_header. The
Event itself is thread-safe by construction. asyncio code awaits
delivery_event.wait via run_in_executor, so we never block the loop.

Test coverage
-------------
tests/test_bridge_server.py exercises the listener via real loopback HTTP
and a fake "extension" thread. No mocks for network behaviour.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger("chatgpt_export")

# The fixed port both ends of the bridge agree on. Documented in
# chrome-cookie-bridge/manifest.json's host_permissions and in the
# extension's background.js. Override at the CLI with --bridge-port if
# something else on the machine claims this port.
DEFAULT_BRIDGE_PORT = 47821


# ---------------------------------------------------------------------------
# Internal: shared state shared between asyncio side and HTTP threads
# ---------------------------------------------------------------------------


class _BridgeState:
    """Mutable state shared across the HTTP handler threads and the asyncio
    side. All access must hold `lock`. The `event` is a separate primitive
    that the HTTP side .set()s on a successful POST and the asyncio side
    .wait()s on (via run_in_executor) for the delivery."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.need_cookies: bool = False
        self.last_cookie_header: str | None = None
        self.last_cookie_count: int = 0
        self.last_delivery_iso: str | None = None
        # Created fresh per request_cookies() call so a stale POST from
        # before the request started doesn't satisfy the new wait.
        self.event: threading.Event = threading.Event()


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class _BridgeHandler(BaseHTTPRequestHandler):
    """Two endpoints; nothing else.

    Logging convention: BaseHTTPRequestHandler's per-request stderr line is
    silenced (log.info would be at INFO level and we don't want to spam the
    user's run.log every 30s). Errors and unusual states still surface via
    the Python logger.
    """

    # Set by start() before the server accepts requests.
    state: _BridgeState  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Silence default access log; the bridge runs continuously.
        return

    # GET /need-cookies. ASCII-only path; no auth required (loopback only).
    def do_GET(self) -> None:  # noqa: N802, BaseHTTPRequestHandler API
        if self.path != "/need-cookies":
            self._send_json(404, {"error": "unknown path"})
            return
        with self.state.lock:
            need = self.state.need_cookies
        self._send_json(200, {"need": need, "ts": _now_iso()})

    # POST /cookies. Payload {cookie_header: str, cookie_count: int, ts: str}.
    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/cookies":
            self._send_json(404, {"error": "unknown path"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        # Sanity bound: cookies are typically <10 KB; 1 MB cap is generous.
        if length <= 0 or length > 1_000_000:
            self._send_json(400, {"error": "missing or oversized body"})
            return

        try:
            body = self.rfile.read(length)
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            self._send_json(400, {"error": f"bad json: {e}"})
            return

        cookie_header = str(payload.get("cookie_header") or "")
        cookie_count = int(payload.get("cookie_count") or 0)

        with self.state.lock:
            self.state.last_cookie_header = cookie_header
            self.state.last_cookie_count = cookie_count
            self.state.last_delivery_iso = _now_iso()
            # Flip need_cookies off so the next /need-cookies poll returns
            # False until the asyncio side asks again.
            self.state.need_cookies = False
        # Wake the awaiting request_cookies() call. Set is idempotent;
        # safe even if no one is currently awaiting.
        self.state.event.set()

        self._send_json(
            200,
            {
                "ok": True,
                "received_count": cookie_count,
                "received_bytes": len(cookie_header),
            },
        )

    # CORS preflight. Extensions don't strictly need CORS for fetches from
    # background.js, but the popup uses fetch() and benefits from explicit
    # headers. * is fine on a loopback-only server with non-sensitive payloads
    # (the only data we expose is a yes/no flag and a delivery ack).
    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_json(200, {"ok": True})

    # ------------------------------------------------------------- helpers

    def _send_json(self, code: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(data)


# ---------------------------------------------------------------------------
# Public API: BridgeServer
# ---------------------------------------------------------------------------


class BridgeServer:
    """Starts an HTTP listener on 127.0.0.1 and exposes one method to wait
    for an extension delivery.

    Lifecycle:

        srv = BridgeServer(port=47821)
        await srv.start()
        try:
            cookies = await srv.request_cookies(timeout_sec=35)
            ...
        finally:
            await srv.stop()

    Or as an async context manager (preferred):

        async with BridgeServer() as srv:
            cookies = await srv.request_cookies(timeout_sec=35)

    Invariants:
      - Bound only to 127.0.0.1; never to a public interface.
      - At most one concurrent request_cookies() call per BridgeServer.
      - request_cookies() never raises on a normal timeout; returns None.
        It does raise OSError if the socket bind fails (caught by start()).
    """

    def __init__(self, port: int = DEFAULT_BRIDGE_PORT) -> None:
        self.port = port
        self._state = _BridgeState()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        # Per-instance handler class so we can attach the shared state via
        # a class attribute without polluting the global handler.
        self._handler_cls = type(
            "_BridgeHandlerWithState",
            (_BridgeHandler,),
            {"state": self._state},
        )

    # ----------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Bind the listener. Fails fast on port-in-use with a clear error.

        Raises OSError with a hint about --bridge-port if the port is busy.
        """
        # Pre-flight bind check separate from the actual server start so we
        # can produce a friendlier error than the default OSError text.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        try:
            probe.bind(("127.0.0.1", self.port))
        except OSError as e:
            probe.close()
            raise OSError(
                f"BridgeServer cannot bind 127.0.0.1:{self.port} ({e}). "
                f"Another bridge instance may be running, or another "
                f"local tool is using this port. Use --bridge-port N "
                f"to choose a different one."
            ) from e
        probe.close()

        self._server = ThreadingHTTPServer(
            ("127.0.0.1", self.port), self._handler_cls
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="bridge-server",
            daemon=True,
        )
        self._thread.start()
        log.info("BridgeServer: listening on http://127.0.0.1:%d", self.port)

    async def stop(self) -> None:
        """Idempotent shutdown."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    async def __aenter__(self) -> "BridgeServer":
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    # ----------------------------------------------------- public API

    async def request_cookies(self, *, timeout_sec: float = 35.0) -> str | None:
        """Set need_cookies=True and wait up to timeout_sec for an extension
        delivery. Returns the cookie header on success, None on timeout.

        On timeout, need_cookies is reset to False so the extension's next
        poll doesn't see a stale request.
        """
        # Reset event for THIS request so a delivery from a previous call
        # doesn't satisfy us instantly.
        with self._state.lock:
            self._state.need_cookies = True
            self._state.event = threading.Event()
            event = self._state.event

        # event.wait() blocks; offload to the default executor so we don't
        # block the asyncio loop.
        loop = asyncio.get_running_loop()
        delivered = await loop.run_in_executor(
            None, lambda: event.wait(timeout=timeout_sec)
        )

        if not delivered:
            with self._state.lock:
                self._state.need_cookies = False
            return None

        with self._state.lock:
            return self._state.last_cookie_header

    def status(self) -> dict[str, Any]:
        """Snapshot of internal state for the doctor command."""
        with self._state.lock:
            return {
                "port": self.port,
                "running": self._thread is not None and self._thread.is_alive(),
                "need_cookies": self._state.need_cookies,
                "last_delivery_iso": self._state.last_delivery_iso,
                "last_cookie_count": self._state.last_cookie_count,
            }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """Current UTC time as an ISO 8601 string."""
    return datetime.now(tz=timezone.utc).isoformat()


def is_port_free(port: int = DEFAULT_BRIDGE_PORT) -> bool:
    """Returns True iff binding 127.0.0.1:port would succeed right now.

    Used by the doctor command to report whether the bridge could start
    without actually starting it. Note this is racy by nature: another
    process could grab the port between the check and a real bind. The
    BridgeServer.start() method does its own check and reports clearly.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        s.close()
        return True
    except OSError:
        s.close()
        return False
