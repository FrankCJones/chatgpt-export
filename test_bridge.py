#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""
Cookie Bridge: standalone test harness (Phase 1).

Operator-side counterpart to the chrome-cookie-bridge extension. Implements
the two-endpoint protocol the extension's service worker calls:

    GET  /need-cookies   -> {"need": bool, "ts": "..."}
    POST /cookies        -> {"ok": true,  "received_count": N}

Default port: 127.0.0.1:47821 (matches the extension's manifest).

Why this script is separate from chatgpt_export.py
------------------------------------------------------
By design. Phase 1's goal is to validate the extension end-to-end without
touching the production export script or its files. This harness writes
its output to ./test-bridge-cookies.txt, a separate file from the
production .session-token.txt.

After Phase 1 passes, a Phase 2 spec will be written to wire the same
protocol into the export script. The extension code does not change
between phases; only what's on the Python side answering the calls.

How to run
----------
  python test_bridge.py

The script:
  1. Binds 127.0.0.1:47821 (or fails fast if something else has it).
  2. Sets `need_cookies = False` to start (extension polls but gets "no").
  3. Prompts you to press Enter, which flips `need_cookies = True`.
  4. Waits up to one alarm cycle (~30s) for the extension to push cookies.
  5. Validates the payload, writes the cookie header to disk, prints a
     status report, and resets `need_cookies = False`.
  6. Loop until you Ctrl+C or type 'q'.

Validation checks
-----------------
  - cf_clearance present, with embedded issuance timestamp parsed
  - both __Secure-next-auth.session-token chunks present
  - byte length and cookie count
  - end-to-end test command suggested at the end so you can verify the
    cookies authenticate against the live API without overwriting the
    production .session-token.txt
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

HOST = "127.0.0.1"
PORT = 47821
OUT_FILE = Path("./test-bridge-cookies.txt").resolve()


# ---------------------------------------------------------------------------
# Shared state (process-wide). The HTTP handler reads `need_cookies`; the
# main loop and the handler both update `last_delivery`. Guarded by a single
# lock since access is rare and the protected critical sections are tiny.
# ---------------------------------------------------------------------------


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.need_cookies: bool = False
        self.last_delivery_iso: str | None = None
        self.last_cookie_count: int = 0
        self.last_byte_length: int = 0


STATE = State()


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class BridgeHandler(BaseHTTPRequestHandler):
    """Minimal two-endpoint server.

    Logging convention: we suppress BaseHTTPRequestHandler's default
    per-request stderr line (too noisy at 30s polling) and emit our own
    structured one-liners only on state transitions and on cookie delivery.
    """

    def log_message(self, fmt: str, *args: Any) -> None:
        # Silence the default access log; use _say from the main loop instead.
        pass

    def do_GET(self) -> None:  # noqa: N802, BaseHTTPRequestHandler API
        if self.path != "/need-cookies":
            self._send_json(404, {"error": "unknown path"})
            return
        with STATE.lock:
            need = STATE.need_cookies
        self._send_json(200, {"need": need, "ts": _now_iso()})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/cookies":
            self._send_json(404, {"error": "unknown path"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:  # sanity bound
            self._send_json(400, {"error": "missing or oversized body"})
            return
        try:
            body = self.rfile.read(length)
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            self._send_json(400, {"error": f"bad json: {e}"})
            return

        cookie_header = payload.get("cookie_header") or ""
        cookie_count = int(payload.get("cookie_count") or 0)

        # Persist + update shared state. The main loop will print a report
        # next tick. We don't print here to avoid interleaving with prompt.
        OUT_FILE.write_text(cookie_header, encoding="utf-8")
        with STATE.lock:
            STATE.last_delivery_iso = _now_iso()
            STATE.last_cookie_count = cookie_count
            STATE.last_byte_length = len(cookie_header)
            # Flip the flag back off; we got our delivery.
            STATE.need_cookies = False

        self._send_json(
            200,
            {
                "ok": True,
                "received_count": cookie_count,
                "received_bytes": len(cookie_header),
            },
        )

    # ------------------------------------------------------------- helpers

    def _send_json(self, code: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        # CORS: allow the extension's chrome-extension:// origin. Extensions
        # don't strictly need this for fetches initiated from background.js,
        # but the popup's reachability check uses fetch() and benefits from
        # explicit headers. * is fine here. The bridge only listens on
        # localhost and the data is non-sensitive (a yes/no flag and an ack).
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # noqa: N802, CORS preflight
        self._send_json(200, {"ok": True})


# ---------------------------------------------------------------------------
# Cookie validation: a senior-dev pre-flight check before we celebrate
# ---------------------------------------------------------------------------


CRITICAL_COOKIES = (
    "cf_clearance",
    "__Secure-next-auth.session-token.0",
    "__Secure-next-auth.session-token.1",
)


def _validate(cookie_header: str) -> dict[str, Any]:
    """Parse the header and report what's there + cf_clearance age."""
    pairs = [p.strip() for p in cookie_header.split(";") if p.strip()]
    by_name: dict[str, str] = {}
    for p in pairs:
        if "=" in p:
            k, v = p.split("=", 1)
            by_name[k.strip()] = v.strip()

    presence = {name: name in by_name for name in CRITICAL_COOKIES}

    # cf_clearance value embeds an issuance unix timestamp:
    #   <random>-<unix-epoch>-<flags>...
    cf_age_min: float | None = None
    cf = by_name.get("cf_clearance", "")
    m = re.search(r"-(\d{10})-", cf)
    if m:
        try:
            issued = int(m.group(1))
            cf_age_min = (time.time() - issued) / 60.0
        except ValueError:
            pass

    return {
        "cookie_count": len(by_name),
        "byte_length": len(cookie_header),
        "presence": presence,
        "cf_clearance_age_minutes": cf_age_min,
    }


# ---------------------------------------------------------------------------
# Operator UI
# ---------------------------------------------------------------------------


def _say(msg: str) -> None:
    """One-line status emitter. Times in HH:MM:SS local for ergonomics."""
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _check_port_free() -> None:
    """Fail fast if 47821 is already taken."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.bind((HOST, PORT))
    except OSError as e:
        s.close()
        raise SystemExit(
            f"ERROR: cannot bind {HOST}:{PORT} ({e}). "
            "Is another bridge instance running? Stop it and re-run."
        ) from e
    s.close()


def _wait_for_delivery(timeout_sec: int) -> bool:
    """Block until a fresh delivery lands, or return False on timeout."""
    deadline = time.time() + timeout_sec
    last_seen = None
    with STATE.lock:
        last_seen = STATE.last_delivery_iso
    while time.time() < deadline:
        with STATE.lock:
            cur = STATE.last_delivery_iso
        if cur and cur != last_seen:
            return True
        time.sleep(0.5)
    return False


def _print_delivery_report() -> None:
    """Pretty-print the most recent delivery's contents and validation."""
    with STATE.lock:
        count = STATE.last_cookie_count
        size = STATE.last_byte_length
    cookie_header = OUT_FILE.read_text(encoding="utf-8")
    report = _validate(cookie_header)
    print()
    _say(f"DELIVERY: {count} cookies, {size} bytes")
    for name in CRITICAL_COOKIES:
        marker = "OK " if report["presence"][name] else "MISSING"
        print(f"           {marker}  {name}")
    cf_age = report["cf_clearance_age_minutes"]
    if cf_age is not None:
        print(f"           cf_clearance issued {cf_age:.1f} minutes ago")
    print(f"           saved to {OUT_FILE}")
    print()
    print("End-to-end check (does NOT touch the production export):")
    print(
        f"  python chatgpt_export.py "
        f"--session-token-file {OUT_FILE} --list-workspaces"
    )
    print()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Cookie Bridge test harness (Phase 1 of SPEC_COOKIE_BRIDGE.md).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help=(
            "Non-interactive: set need_cookies=True immediately, wait up to "
            "--timeout seconds for the extension to push, print the report, "
            "and exit. Use for automated tests / acceptance runs."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=90,
        help="Seconds to wait for delivery in --once mode (default 90).",
    )
    args = parser.parse_args()

    _check_port_free()

    # Start the HTTP server on a daemon thread so Ctrl+C exits cleanly.
    server = HTTPServer((HOST, PORT), BridgeHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    print()
    print("=" * 64)
    print(f" Cookie Bridge test harness")
    print(f" Listening on http://{HOST}:{PORT}")
    print(f" Output file:  {OUT_FILE}")
    print(f" Mode:         {'ONCE (non-interactive)' if args.once else 'interactive'}")
    print("=" * 64)
    print()

    if args.once:
        # Non-interactive path: flip the flag and wait for one delivery.
        with STATE.lock:
            STATE.need_cookies = True
        _say(
            f"need_cookies = True; waiting up to {args.timeout}s for "
            f"extension push..."
        )
        delivered = _wait_for_delivery(args.timeout)
        if not delivered:
            _say(f"TIMEOUT: no delivery within {args.timeout}s.")
            _say("  Is the extension installed, enabled, and pinned?")
            _say("  Open chrome://extensions, click the extension's popup,")
            _say("  and confirm 'Listener: reachable'.")
            server.shutdown()
            sys.exit(2)
        _print_delivery_report()
        server.shutdown()
        return

    # Interactive path. Same UX as before.
    print("Operator controls:")
    print("  press Enter ........... ask the extension to push cookies")
    print("  type 'q' + Enter ...... quit")
    print()
    print("Waiting for the extension's first poll. The popup should show")
    print("  'Listener: reachable' within ~30 seconds of installation.")
    print()
    try:
        while True:
            cmd = input("> ").strip().lower()
            if cmd in {"q", "quit", "exit"}:
                break
            with STATE.lock:
                STATE.need_cookies = True
            _say("need_cookies = True; waiting up to 60s for extension push...")
            if not _wait_for_delivery(60):
                _say("TIMEOUT: no delivery within 60s.")
                _say("  Is the extension installed and enabled?")
                _say("  Open chrome://extensions and check the popup.")
                with STATE.lock:
                    STATE.need_cookies = False
                continue
            _print_delivery_report()
    except KeyboardInterrupt:
        print()
    finally:
        server.shutdown()
        _say("server stopped, exiting.")


if __name__ == "__main__":
    main()
