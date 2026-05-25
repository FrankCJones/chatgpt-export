"""Tests for the testable bits of `setup` and `doctor`.

The two commands themselves are heavily I/O- and prompt-driven (they print
banners, ask questions, hit a real localhost bridge port, run an HTTP
auth probe). Mocking all of that yields a brittle test that checks our
mocks more than our code.

What we DO want to lock in:

  1. cf_clearance age extraction. The doctor's "is your cookie fresh?"
     advice depends on a 10-digit timestamp embedded in the cf_clearance
     value. If the regex drifts, the warning silently stops appearing.
  2. The bridge port-free probe — a thin wrapper around socket bind. We
     verify it returns the right shape on a known-free port and on a
     known-bound one.

Both checks are pure / nearly-pure functions; both protect operator UX
from regressions; neither requires mocking print().
"""

from __future__ import annotations

import re
import socket
import time

import pytest

import chatgpt_export as mod
from bridge_server import is_port_free


# ---------------------------------------------------------------------------
# cf_clearance age extraction
#
# The cookie value looks like:
#   <opaque>-1700000000-<more opaque>
# where 1700000000 is the issuance unix-second. The doctor extracts that
# integer with re.search(r"-(\d{10})-", cf) and turns it into "minutes old".
# ---------------------------------------------------------------------------


# This is the exact regex the doctor uses; if you edit either, edit both.
_CF_AGE_RE = re.compile(r"-(\d{10})-")


def _build_cf_clearance(issued_unix: int) -> str:
    """Build a cf_clearance-shaped string with the given timestamp."""
    return f"opaqueprefix-{issued_unix}-opaquesuffix.AAAA-1-1-1-1"


def test_cf_clearance_age_extracts_recent_timestamp():
    issued = int(time.time()) - 5 * 60  # 5 minutes ago
    cf = _build_cf_clearance(issued)
    m = _CF_AGE_RE.search(cf)
    assert m is not None
    age_min = (time.time() - int(m.group(1))) / 60.0
    # Within a reasonable jitter window of 5 min.
    assert 4.5 <= age_min <= 5.5


def test_cf_clearance_age_extracts_stale_timestamp():
    issued = int(time.time()) - 90 * 60  # 90 min ago — well past 30 min cutoff
    cf = _build_cf_clearance(issued)
    m = _CF_AGE_RE.search(cf)
    assert m is not None
    age_min = (time.time() - int(m.group(1))) / 60.0
    assert age_min > 30


def test_cf_clearance_age_no_timestamp_returns_none():
    """Some cookie values don't have the 10-digit pattern at all (e.g.
    truncated paste or different format). Doctor must tolerate this."""
    cf = "totally-malformed-cookie-value"
    assert _CF_AGE_RE.search(cf) is None


def test_cf_clearance_age_does_not_match_short_or_long_digit_runs():
    """Guardrail: the regex is anchored to exactly 10 digits. A 9-digit
    or 11-digit run inside the cookie should not match."""
    assert _CF_AGE_RE.search("abc-123456789-def") is None      # 9 digits
    assert _CF_AGE_RE.search("abc-123456789012-def") is None   # 12 digits


# ---------------------------------------------------------------------------
# is_port_free
#
# Doctor uses this to decide whether to print "bridge port: free" or
# "bridge port: in use". A regression here makes the doctor lie.
# ---------------------------------------------------------------------------


def _bind_a_port() -> tuple[socket.socket, int]:
    """Bind to an OS-assigned free port and return (sock, port)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    return s, s.getsockname()[1]


def test_is_port_free_true_for_unbound_port():
    # Bind, get the port, release it; that port is now (almost certainly)
    # free a moment later. Race-prone in principle, fine in practice for
    # a localhost test.
    sock, port = _bind_a_port()
    sock.close()
    assert is_port_free(port) is True


def test_is_port_free_false_for_bound_port():
    sock, port = _bind_a_port()
    try:
        assert is_port_free(port) is False
    finally:
        sock.close()
