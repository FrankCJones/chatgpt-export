"""Tests for bridge_server.py.

Strategy: real loopback HTTP, no mocks. A 'fake extension' is just another
thread that does the GET/POST sequence the real Chrome extension does, so
we exercise the protocol end-to-end without needing Chrome.

Picks an unused port per test (PORT_BASE + offset) to allow parallel runs.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import urllib.request

import pytest

from bridge_server import BridgeServer, is_port_free


# Use a port range that's unlikely to clash with anything else. Each test
# gets its own port via the _free_port fixture so they can run in parallel.
def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# is_port_free helper
# ---------------------------------------------------------------------------


def test_is_port_free_reports_true_for_unused_port():
    port = _free_port()
    assert is_port_free(port) is True


def test_is_port_free_reports_false_when_taken(monkeypatch):
    port = _free_port()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        assert is_port_free(port) is False
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# BridgeServer.start failure modes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_fails_fast_on_port_in_use():
    port = _free_port()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        srv = BridgeServer(port=port)
        with pytest.raises(OSError) as exc:
            await srv.start()
        # The error message should mention the port AND --bridge-port hint.
        assert str(port) in str(exc.value)
        assert "--bridge-port" in str(exc.value)
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# Protocol smoke
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_need_cookies_returns_false_initially():
    port = _free_port()
    async with BridgeServer(port=port) as srv:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/need-cookies"
        ) as r:
            body = json.loads(r.read())
        assert body["need"] is False


@pytest.mark.asyncio
async def test_request_cookies_sees_extension_delivery():
    """The asyncio side calls request_cookies; a 'fake extension' thread
    polls /need-cookies then POSTs /cookies. The asyncio side wakes up
    with the delivered header.
    """
    port = _free_port()

    def fake_extension():
        # Poll up to 5 seconds for need=true; matches real extension shape.
        for _ in range(50):
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/need-cookies", timeout=0.5
                ) as r:
                    if json.loads(r.read())["need"]:
                        # Deliver.
                        payload = json.dumps({
                            "cookie_header": "cf_clearance=abc; foo=bar",
                            "cookie_count": 2,
                            "ts": "2026-05-09T12:00:00Z",
                        }).encode("utf-8")
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/cookies",
                            data=payload,
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        urllib.request.urlopen(req).read()
                        return
            except Exception:
                pass
            time.sleep(0.1)

    async with BridgeServer(port=port) as srv:
        threading.Thread(target=fake_extension, daemon=True).start()
        cookies = await srv.request_cookies(timeout_sec=10)

    assert cookies == "cf_clearance=abc; foo=bar"


@pytest.mark.asyncio
async def test_request_cookies_times_out_when_no_delivery():
    port = _free_port()
    async with BridgeServer(port=port) as srv:
        cookies = await srv.request_cookies(timeout_sec=0.5)
    assert cookies is None


@pytest.mark.asyncio
async def test_unknown_path_returns_404():
    port = _free_port()
    async with BridgeServer(port=port) as srv:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/something-else")
            raised = False
        except urllib.error.HTTPError as e:
            raised = e.code == 404
    assert raised


@pytest.mark.asyncio
async def test_status_reports_running_state():
    port = _free_port()
    srv = BridgeServer(port=port)
    assert srv.status()["running"] is False
    await srv.start()
    try:
        assert srv.status()["running"] is True
        assert srv.status()["port"] == port
    finally:
        await srv.stop()
    assert srv.status()["running"] is False
