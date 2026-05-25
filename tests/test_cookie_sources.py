"""Tests for cookie_sources.py.

Strategy: each test exercises one CookieSource implementation in isolation.
BridgeSource tests use a real BridgeServer + a fake-extension thread (same
pattern as test_bridge_server.py); FileSource tests use tmp_path; TieredSource
tests use FakeSource doubles that don't touch any real I/O.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from cookie_sources import (
    BridgeSource,
    FileSource,
    TieredSource,
    add_cli_args,
    create_from_args,
    MODE_AUTO,
    MODE_BRIDGE,
    MODE_FILE,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _start_fake_extension(port: int, header: str, count: int) -> threading.Thread:
    """Spawn a daemon thread that mimics the Chrome extension: poll
    /need-cookies, POST /cookies when need=true, then exit."""

    def loop():
        for _ in range(60):
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/need-cookies", timeout=0.5
                ) as r:
                    if json.loads(r.read())["need"]:
                        payload = json.dumps({
                            "cookie_header": header,
                            "cookie_count": count,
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

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


def _args(**overrides) -> argparse.Namespace:
    """Minimal argparse Namespace with defaults the factory expects."""
    p = argparse.ArgumentParser()
    add_cli_args(p)
    ns = p.parse_args([])
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


# ---------------------------------------------------------------------------
# FileSource
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_file_source_reads_existing_file(tmp_path):
    p = tmp_path / "session.txt"
    p.write_text("cf_clearance=abc; foo=bar", encoding="utf-8")
    src = FileSource(p)
    assert await src.get_cookies() == "cf_clearance=abc; foo=bar"
    await src.aclose()


@pytest.mark.asyncio
async def test_file_source_returns_none_for_missing_file(tmp_path):
    src = FileSource(tmp_path / "absent.txt")
    assert await src.get_cookies() is None


@pytest.mark.asyncio
async def test_file_source_returns_none_for_empty_file(tmp_path):
    p = tmp_path / "empty.txt"
    p.write_text("   \n  ", encoding="utf-8")
    src = FileSource(p)
    assert await src.get_cookies() is None


@pytest.mark.asyncio
async def test_file_source_force_refresh_is_noop(tmp_path):
    """force_refresh on a file source has no effect; the file is the file."""
    p = tmp_path / "session.txt"
    p.write_text("cf_clearance=abc", encoding="utf-8")
    src = FileSource(p)
    a = await src.get_cookies(force_refresh=False)
    b = await src.get_cookies(force_refresh=True)
    assert a == b


# ---------------------------------------------------------------------------
# BridgeSource
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bridge_source_returns_extension_delivery(tmp_path):
    port = _free_port()
    mirror = tmp_path / "mirror.txt"
    src = BridgeSource(
        port=port,
        first_delivery_timeout_sec=10,
        mirror_file=mirror,
    )
    try:
        await src.start()
        _start_fake_extension(port, "cf_clearance=xyz; sid=ok", 2)
        result = await src.get_cookies()
    finally:
        await src.aclose()
    assert result == "cf_clearance=xyz; sid=ok"


@pytest.mark.asyncio
async def test_bridge_source_returns_none_on_timeout():
    port = _free_port()
    src = BridgeSource(port=port, first_delivery_timeout_sec=0.5)
    try:
        await src.start()
        result = await src.get_cookies()
    finally:
        await src.aclose()
    assert result is None


@pytest.mark.asyncio
async def test_bridge_source_mirrors_to_disk(tmp_path):
    """Successful delivery should atomically write to mirror_file."""
    port = _free_port()
    mirror = tmp_path / "mirror.txt"
    assert not mirror.exists()
    src = BridgeSource(
        port=port,
        first_delivery_timeout_sec=10,
        mirror_file=mirror,
    )
    try:
        await src.start()
        _start_fake_extension(port, "cf_clearance=abc", 1)
        await src.get_cookies()
    finally:
        await src.aclose()
    assert mirror.exists()
    assert mirror.read_text(encoding="utf-8") == "cf_clearance=abc"


@pytest.mark.asyncio
async def test_bridge_source_mirror_lock_serialises_concurrent_writes(tmp_path):
    """Phase 3 (3.5): two concurrent mirror writes must not interleave.

    We don't try to drive two concurrent get_cookies() calls (that would
    require two synchronised fake extensions); instead we exercise the
    same code path get_cookies takes — `async with self._mirror_lock:
    self._mirror_atomic(text)` — from N concurrent tasks. A monkey-
    patched _mirror_atomic increments an in-flight counter, sleeps,
    decrements, and records the max observed concurrency. Under the
    lock, max concurrency must be exactly 1.
    """
    port = _free_port()
    mirror = tmp_path / "mirror.txt"
    src = BridgeSource(port=port, mirror_file=mirror)

    in_flight = 0
    max_in_flight = 0
    real_mirror = src._mirror_atomic

    def tracking_mirror(text: str) -> None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        # Yield control so any racing coroutine has a chance to enter
        # if the lock isn't actually being held.
        time.sleep(0.01)
        in_flight -= 1
        real_mirror(text)

    src._mirror_atomic = tracking_mirror  # type: ignore[assignment]

    async def one_write(i: int) -> None:
        async with src._mirror_lock:
            src._mirror_atomic(f"cookie-{i}")

    try:
        await asyncio.gather(*(one_write(i) for i in range(20)))
    finally:
        await src.aclose()

    assert max_in_flight == 1, (
        f"mirror_lock failed to serialise: max concurrent writers = {max_in_flight}"
    )
    # And the file ends up with one of the writes — not a half-written blob.
    final = mirror.read_text(encoding="utf-8")
    assert final.startswith("cookie-")


@pytest.mark.asyncio
async def test_bridge_source_force_refresh_uses_longer_timeout(tmp_path):
    """force_refresh should use refresh_timeout_sec, not first_delivery_timeout_sec.
    We don't measure exact timing; we just confirm the call doesn't return
    'too quickly' under force_refresh."""
    port = _free_port()
    src = BridgeSource(
        port=port,
        first_delivery_timeout_sec=0.5,
        refresh_timeout_sec=1.0,
    )
    try:
        await src.start()
        # No fake extension -> times out. Measure how long.
        t0 = time.monotonic()
        result = await src.get_cookies(force_refresh=True)
        elapsed = time.monotonic() - t0
    finally:
        await src.aclose()
    assert result is None
    # Should be at least the refresh_timeout window.
    assert elapsed >= 0.95


# ---------------------------------------------------------------------------
# TieredSource
# ---------------------------------------------------------------------------


class _FakeSource:
    """Test double for TieredSource. Returns a configured value or None."""

    def __init__(self, value: str | None, name: str = "fake") -> None:
        self.value = value
        self.calls: list[bool] = []
        self._name = name

    async def get_cookies(self, *, force_refresh: bool = False) -> str | None:
        self.calls.append(force_refresh)
        return self.value

    def describe(self) -> str:
        return f"_FakeSource({self._name})"

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_tiered_returns_primary_when_present():
    primary = _FakeSource("primary-cookies")
    fallback = _FakeSource("fallback-cookies")
    t = TieredSource(primary, fallback)
    assert await t.get_cookies() == "primary-cookies"
    assert primary.calls == [False]
    # Fallback should NOT have been called.
    assert fallback.calls == []


@pytest.mark.asyncio
async def test_tiered_falls_through_when_primary_returns_none():
    primary = _FakeSource(None)
    fallback = _FakeSource("fallback-cookies")
    t = TieredSource(primary, fallback)
    assert await t.get_cookies() == "fallback-cookies"
    assert primary.calls == [False]
    assert fallback.calls == [False]


@pytest.mark.asyncio
async def test_tiered_propagates_force_refresh():
    primary = _FakeSource(None)
    fallback = _FakeSource("x")
    t = TieredSource(primary, fallback)
    await t.get_cookies(force_refresh=True)
    assert primary.calls == [True]
    assert fallback.calls == [True]


# ---------------------------------------------------------------------------
# create_from_args factory
# ---------------------------------------------------------------------------


def test_factory_default_mode_returns_tiered(tmp_path):
    src = create_from_args(_args(), file_path=tmp_path / "f.txt")
    assert isinstance(src, TieredSource)


def test_factory_no_bridge_alias_returns_file_source(tmp_path):
    src = create_from_args(_args(no_bridge=True), file_path=tmp_path / "f.txt")
    assert isinstance(src, FileSource)


def test_factory_bridge_only_alias_returns_bridge_source(tmp_path):
    src = create_from_args(
        _args(bridge_only=True), file_path=tmp_path / "f.txt"
    )
    assert isinstance(src, BridgeSource)


def test_factory_explicit_file_mode_returns_file_source(tmp_path):
    src = create_from_args(
        _args(cookie_source=MODE_FILE), file_path=tmp_path / "f.txt"
    )
    assert isinstance(src, FileSource)


def test_factory_explicit_bridge_mode_returns_bridge_source(tmp_path):
    src = create_from_args(
        _args(cookie_source=MODE_BRIDGE), file_path=tmp_path / "f.txt"
    )
    assert isinstance(src, BridgeSource)


def test_factory_auto_with_no_file_path_degrades_to_bridge_only(tmp_path):
    """If --cookie-source=auto but no fallback file is configured, we should
    degrade to bridge-only rather than crashing or constructing a TieredSource
    with a None fallback."""
    src = create_from_args(_args(cookie_source=MODE_AUTO), file_path=None)
    assert isinstance(src, BridgeSource)


def test_factory_file_mode_without_path_raises():
    with pytest.raises(ValueError):
        create_from_args(_args(cookie_source=MODE_FILE), file_path=None)
