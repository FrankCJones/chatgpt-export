#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "curl_cffi>=0.7",
# ]
# ///
"""
ChatGPT Export Tool

Exports all conversations from a ChatGPT Team workspace by calling the same
backend-api endpoints the web UI uses, authenticated via the user's browser
session cookies. Produces both raw JSON (full fidelity) and rendered Markdown
(linear active thread) per conversation. Resumable.

The official Settings -> Data Controls -> Export does not work for Team plans;
this is the workaround.

Architecture in three sentences:
  1. Auth: load all chatgpt.com cookies from the browser, exchange them for a
     short-lived access token via /api/auth/session, then send Bearer + cookies
     on every subsequent backend-api call.
  2. List once, fetch many: paginate /backend-api/conversations to build a
     full index on disk, then fetch each conversation tree in parallel.
  3. Resume: every successful fetch is committed to the index atomically before
     the next request, so a kill-9 mid-run leaves a consistent state file and
     a re-run skips work already done.

Two non-obvious dependencies you should know about before changing anything:
  - curl_cffi (not requests/httpx): Cloudflare in front of chatgpt.com
    fingerprints the TLS handshake itself. Stock Python TLS gets a 403
    challenge page even with perfect headers and cookies. curl_cffi
    impersonates real Chrome's TLS handshake, which gets us through.
  - The full cookie jar (not just the session token): Cloudflare also requires
    the cf_clearance cookie (proves the browser solved its bot challenge), so
    the user pastes their entire `cookie:` request header rather than only
    __Secure-next-auth.session-token.

Usage:
    OPENAI_SESSION_TOKEN='...' python chatgpt_export.py --limit 3 --verbose

See README.md for the full spec and the cookie-grab walkthrough.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import re
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    # Forward reference for Auth.cookie_source. Imported only during static
    # type checking; at runtime `from __future__ import annotations` makes
    # all class annotations strings, so no real import cycle is realized.
    from cookie_sources import CookieSource

# curl_cffi gives us a requests-like async client that impersonates Chrome's
# TLS fingerprint. This is mandatory for chatgpt.com - see module docstring.
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError

# CookieSource abstraction (Phase 2). The export script no longer reads
# cookies directly from a file or env var - it asks a CookieSource. The
# default source tries the chrome-cookie-bridge extension first, then falls
# back to the existing .session-token.txt file. See cookie_sources.py.
from cookie_sources import (
    CookieSource,
    add_cli_args as add_cookie_source_args,
    create_from_args as create_cookie_source,
)

SCRIPT_VERSION = "0.1.0"
BASE_URL = "https://chatgpt.com"
# UA must match the browser the cookies came from closely enough that
# Cloudflare/OpenAI don't flag it. Chrome on Windows/macOS works either way;
# this string is desktop Chrome 128.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

LIST_PAGE_SIZE = 100  # API cap; setting higher is silently truncated.

# Refresh the access token a minute before it actually expires, so a
# long-running concurrent batch doesn't all fail-then-refresh at the boundary.
SESSION_REFRESH_BUFFER_SEC = 60

# Retry budget per request. Tuned against observed 429 patterns on Team
# workspaces: bursts of 5 quick failures then a long cooldown is typical, so
# 5s -> 10 -> 20 -> 40 -> 60 -> 60 (capped) gives ~3 minutes total before we
# give up on a single conversation.
MAX_RETRIES = 6
BACKOFF_START_SEC = 5
BACKOFF_MAX_SEC = 60

log = logging.getLogger("chatgpt_export")


# Logging convention: when emitting structural events (state transitions,
# rate-controller transitions, errors, end-of-run summary), pass extra={
# "structural": True} on the log call. The console handler under --quiet
# uses StructuralFilter to surface only those records, hiding routine
# per-fetch chatter while keeping the full trail in state/run.log.

class StructuralFilter(logging.Filter):
    """Allow only log records that represent structural events.

    Three ways to qualify:
      1. Level >= WARNING (always show errors and warnings)
      2. Message starts with a known structural prefix (RateController,
         Runner, Auto-retry, etc.) - identifies state transitions and
         counts without needing to tag every call site
      3. Explicit `extra={"structural": True}` on the log record (escape
         hatch for log calls that need to be shown but don't match a prefix)

    Per-fetch chatter ("Fetched <id> (title)") and listing-page progress
    ("Listed N conversations so far") stay hidden under --quiet.
    """

    _PREFIXES = (
        "RateController:",
        "Runner:",
        "Auto-retry:",
        "Reconciled ",
        "Adopted ",
        "Re-list delta:",
        "ChatGPT Export v",
        "Authenticated as ",
        "Auto-selected workspace:",
        "Using workspace:",
        "To fetch:",
        "Found ",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        if getattr(record, "structural", False):
            return True
        msg = record.getMessage()
        return any(msg.startswith(p) for p in self._PREFIXES)


# ---------------------------------------------------------------------------
# Rate controller
# ---------------------------------------------------------------------------
#
# Discrete-level rate controller. Replaces the previous RateGovernor +
# Runner.COOLING/SLEEPING state pair. Full design rationale and empirical
# justification for the level table is in SPEC_RATE_CONTROLLER.md.
#
# Three rules govern all behaviour:
#   1. 429 escalates the level by one (and honors Retry-After if present).
#   2. N consecutive successes decays the level by one.
#   3. Cool levels (L4+) fire a multi-minute pause, then transition to a
#      fixed return level (L2 for shallow cools, L3 for deep ones).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RateLevel:
    """One row of the rate controller's level table.

    A "drip" level paces between requests (drip_seconds, jittered).
    A "cool" level fires a single multi-minute pause on entry, then
    transitions to return_level_idx. Drip vs cool is decided by `is_cool`;
    the unused field for that level type is conventionally 0.
    """

    name: str
    drip_seconds: float
    cool_seconds: float
    return_level_idx: int
    is_cool: bool


RATE_LADDER_VERSION = 2  # bumped when the level table grows or shifts


def default_rate_levels() -> list[RateLevel]:
    """The default ladder. Numbers are tuned against the 2026-05-08 logs:

    - L_BURST (0.5s): exploits the empirical observation that a fresh-bucket
      workspace can absorb ~150 fast fetches before any throttling. First
      429 escalates to L0; success-decay walks back from L0 to L_BURST.
    - L0-L3 are drip levels: 5/10/30/60s. L2 (30s) matches the observed
      bucket-refill rate of ~1 token / 39 sec in throttled mode.
    - L4-L9 are cool levels: multi-minute pauses. Shallow cools (L4-L6)
      return to L2; deep cools (L7-L9) return to L3.

    Returned indices are LADDER_VERSION 2. Increment RATE_LADDER_VERSION and
    update _migrate_rate_state if you change the table.
    """
    return [
        RateLevel("L_BURST", drip_seconds=0.5,  cool_seconds=0,     return_level_idx=0, is_cool=False),
        RateLevel("L0",      drip_seconds=5,    cool_seconds=0,     return_level_idx=0, is_cool=False),
        RateLevel("L1",      drip_seconds=10,   cool_seconds=0,     return_level_idx=0, is_cool=False),
        RateLevel("L2",      drip_seconds=30,   cool_seconds=0,     return_level_idx=0, is_cool=False),
        RateLevel("L3",      drip_seconds=60,   cool_seconds=0,     return_level_idx=0, is_cool=False),
        RateLevel("L4",      drip_seconds=0,    cool_seconds=300,   return_level_idx=3, is_cool=True),
        RateLevel("L5",      drip_seconds=0,    cool_seconds=900,   return_level_idx=3, is_cool=True),
        RateLevel("L6",      drip_seconds=0,    cool_seconds=1800,  return_level_idx=3, is_cool=True),
        RateLevel("L7",      drip_seconds=0,    cool_seconds=3600,  return_level_idx=4, is_cool=True),
        RateLevel("L8",      drip_seconds=0,    cool_seconds=7200,  return_level_idx=4, is_cool=True),
        RateLevel("L9",      drip_seconds=0,    cool_seconds=14400, return_level_idx=4, is_cool=True),
    ]


def _migrate_rate_state(
    state: "RateControllerState", current_ladder_len: int
) -> "RateControllerState":
    """Bring a persisted RateControllerState forward to RATE_LADDER_VERSION.

    Migrations are conservative: we never make pacing more aggressive than
    the user's last observed reality. If a level was added at the bottom of
    the ladder (v1 -> v2), persisted indices shift up by 1 so they keep
    pointing at "the same effective pacing." Indices that don't have a
    sensible mapping (e.g. impossible from a future version) are clamped.
    """
    if state.ladder_version == RATE_LADDER_VERSION:
        return state
    log.info(
        "RateController: migrating state from ladder v%d -> v%d.",
        state.ladder_version,
        RATE_LADDER_VERSION,
    )
    if state.ladder_version == 1 and RATE_LADDER_VERSION == 2:
        # v1 = [L0..L9] (10 entries). v2 = [L_BURST, L0..L9] (11 entries).
        # Bump every level_idx by 1 so what was "L0" stays at the L0
        # position rather than landing on L_BURST.
        state.level_idx = min(state.level_idx + 1, current_ladder_len - 1)
    state.ladder_version = RATE_LADDER_VERSION
    return state


@dataclass
class RateControllerState:
    """Persisted state for the controller. Lives in `state/rate_controller.json`.

    Restart semantics: on startup, if `last_429_iso` is older than the
    configured recency window, we cold-start at L_BURST (the bucket has
    presumably fully recovered). Otherwise we resume at the persisted level.
    If `cool_until_iso` is in the future, we honor the remaining cool time
    instead of restarting it from zero.

    `ladder_version` records which level table this state was written for.
    On load, if the file's version is older than RATE_LADDER_VERSION, we
    run a migration (see _migrate_rate_state) to keep the level_idx pointing
    at a sensible position in the new ladder. Otherwise reading old state
    after a ladder change would silently land at the wrong level.
    """

    level_idx: int = 0
    consecutive_successes: int = 0
    consecutive_max_cool_failures: int = 0
    total_429s: int = 0
    total_successes: int = 0
    last_429_iso: str | None = None
    last_transition_iso: str = ""
    cool_until_iso: str | None = None
    ladder_version: int = RATE_LADDER_VERSION


class RateController:
    """Discrete-level rate controller. See module-level comment and SPEC.

    Public interface (intentionally narrow, drop-in for the old governor):
      - await wait_before_request(): sleep the right amount before HTTP fires.
      - await on_429(retry_after_sec): record a 429 and escalate the level.
      - await on_success(): record a success; possibly decay.
      - should_stop_for_human() -> bool: terminal-state predicate (always False
        from the controller; the runner has its own NEED_HUMAN trigger).

    The controller owns its own persistence and history files. The runner
    doesn't need to know which level we're at; it just runs through pending
    entries, calling the three hooks above. All pacing happens inside
    wait_before_request, including multi-minute cool sleeps.
    """

    def __init__(
        self,
        levels: list[RateLevel],
        decay_after_successes: int,
        recency_window_min: int,
        state_path: Path,
        history_path: Path,
        stuck_after_max_cools: int,
    ) -> None:
        self.levels = levels
        self.decay_after_successes = decay_after_successes
        self.recency_window_sec = recency_window_min * 60
        self.state_path = state_path
        self.history_path = history_path
        self.stuck_after_max_cools = stuck_after_max_cools
        self.state = self._load_or_init_state()
        self._lock = asyncio.Lock()
        # Runner uses this to detect "STUCK" (too many cool failures at max).
        self._stuck = False

    # ---------------------------------------------------------- persistence

    def _load_or_init_state(self) -> RateControllerState:
        starting_name = self.levels[0].name
        if not self.state_path.exists():
            log.info("RateController: no prior state, starting at %s.", starting_name)
            return RateControllerState(
                last_transition_iso=datetime.now(tz=timezone.utc).isoformat(),
            )
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            # Forward-compat: tolerate fields we don't know about.
            allowed = {f.name for f in fields(RateControllerState)}
            cleaned = {k: v for k, v in raw.items() if k in allowed}
            state = RateControllerState(**cleaned)
        except (ValueError, TypeError) as e:
            log.warning(
                "RateController: state file unreadable (%s); starting fresh.", e
            )
            return RateControllerState()

        # Migrate older ladder versions. A bump from v1 (10 levels: L0..L9) to
        # v2 (11 levels: L_BURST + L0..L9) means a persisted level_idx of N
        # under v1 should become N+1 under v2 to preserve the same effective
        # level. Future bumps add more cases here.
        state = _migrate_rate_state(state, len(self.levels))

        # Recency check: if the last 429 was long enough ago, cold-start at
        # the bottom of the ladder. This makes "stop for the day, resume
        # tomorrow" automatically land at the burst-friendly level rather
        # than resuming throttled.
        if state.last_429_iso:
            try:
                last_429 = datetime.fromisoformat(
                    state.last_429_iso.replace("Z", "+00:00")
                )
                age_sec = (
                    datetime.now(tz=timezone.utc) - last_429
                ).total_seconds()
                if age_sec > self.recency_window_sec:
                    log.info(
                        "RateController: last 429 was %.1f hours ago "
                        "(> %.1f hr window); resetting to %s.",
                        age_sec / 3600,
                        self.recency_window_sec / 3600,
                        starting_name,
                    )
                    return RateControllerState(
                        last_transition_iso=datetime.now(
                            tz=timezone.utc
                        ).isoformat(),
                    )
                log.info(
                    "RateController: resuming at %s (last 429 was %.0f min ago).",
                    self.levels[state.level_idx].name,
                    age_sec / 60,
                )
            except (TypeError, ValueError):
                pass
        else:
            log.info(
                "RateController: resuming at %s (no recorded 429s yet).",
                self.levels[state.level_idx].name,
            )
        return state

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.state_path, asdict(self.state))

    def _append_history(self, event: dict[str, Any]) -> None:
        event = {**event, "ts": datetime.now(tz=timezone.utc).isoformat()}
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        with self.history_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    # ---------------------------------------------------------- hot path

    async def wait_before_request(self) -> None:
        """Sleep the right amount of time before the next HTTP request fires.

        Three branches:

        1. We were mid-cool when the previous process died. Honor the
           remaining cool time, then transition to the return level.
        2. We're at a cool level (entered a cool naturally). Sleep the cool,
           transition to return level.
        3. We're at a drip level. Sleep drip_seconds (jittered).
        """
        # Branch 1: resume an unfinished cool.
        if self.state.cool_until_iso:
            remaining = _seconds_until_iso(self.state.cool_until_iso)
            if remaining > 0:
                log.info(
                    "RateController: resuming interrupted cool, %.0f sec "
                    "remaining.",
                    remaining,
                )
                await asyncio.sleep(remaining)
            level = self.levels[self.state.level_idx]
            await self._transition_to(level.return_level_idx, "cool_resumed")
            self.state.cool_until_iso = None
            self._save()
            return

        level = self.levels[self.state.level_idx]

        # Branch 2: cool level entered fresh.
        if level.is_cool:
            target_iso = _iso_after_seconds(level.cool_seconds)
            log.info(
                "RateController: entering %s cool (%d min). Wake at %s.",
                level.name,
                int(level.cool_seconds // 60),
                target_iso,
            )
            self._append_history(
                {"event": "cool_enter", "level": level.name,
                 "cool_seconds": level.cool_seconds}
            )
            async with self._lock:
                self.state.cool_until_iso = target_iso
                self._save()
            await asyncio.sleep(level.cool_seconds)
            async with self._lock:
                self.state.cool_until_iso = None
            await self._transition_to(level.return_level_idx, "cool_complete")
            return

        # Branch 3: drip level. Truncated-normal jitter for tighter rhythm.
        if level.drip_seconds > 0:
            await asyncio.sleep(_jittered_drip(level.drip_seconds))

    async def on_429(self, retry_after_sec: float | None) -> None:
        async with self._lock:
            self.state.total_429s += 1
            self.state.last_429_iso = datetime.now(tz=timezone.utc).isoformat()
            self.state.consecutive_successes = 0
            new_idx = min(self.state.level_idx + 1, len(self.levels) - 1)
            # Track repeat failures at the deepest cool level so the runner
            # can transition to STUCK rather than spin forever.
            if (
                self.state.level_idx == len(self.levels) - 1
                and new_idx == self.state.level_idx
            ):
                self.state.consecutive_max_cool_failures += 1
                if (
                    self.state.consecutive_max_cool_failures
                    >= self.stuck_after_max_cools
                ):
                    self._stuck = True
            await self._transition_to(new_idx, "429_escalate")
        if retry_after_sec and retry_after_sec > 0:
            # Honor the server's hint as a hard floor independent of our
            # level. Spec section 13.3: max of the two waits.
            log.info(
                "RateController: honoring Retry-After: %.0f sec.",
                retry_after_sec,
            )
            await asyncio.sleep(retry_after_sec)

    async def on_success(self) -> None:
        async with self._lock:
            self.state.total_successes += 1
            self.state.consecutive_successes += 1
            self.state.consecutive_max_cool_failures = 0
            if (
                self.state.consecutive_successes >= self.decay_after_successes
                and self.state.level_idx > 0
            ):
                new_idx = self.state.level_idx - 1
                self.state.consecutive_successes = 0
                await self._transition_to(new_idx, "success_decay")

    def should_stop_for_human(self) -> bool:
        return self._stuck

    # ---------------------------------------------------------- transitions

    async def _transition_to(self, new_idx: int, reason: str) -> None:
        old_idx = self.state.level_idx
        if new_idx == old_idx:
            self._save()
            return
        old = self.levels[old_idx]
        new = self.levels[new_idx]
        self.state.level_idx = new_idx
        self.state.last_transition_iso = datetime.now(tz=timezone.utc).isoformat()
        self._save()
        self._append_history(
            {"event": "transition", "from": old.name, "to": new.name,
             "reason": reason}
        )
        log.info(
            "RateController: %s -> %s (%s)",
            old.name,
            new.name,
            reason,
        )

    def summary(self) -> str:
        lvl = self.levels[self.state.level_idx]
        return (
            f"level={lvl.name} 429s={self.state.total_429s} "
            f"successes={self.state.total_successes} "
            f"max_cool_failures={self.state.consecutive_max_cool_failures}"
        )


def _jittered_drip(drip_seconds: float) -> float:
    """Sample a wait time clustered near `drip_seconds` with mild jitter.

    Truncated normal: centered on `drip_seconds`, sigma = drip/6 so the
    3-sigma range is roughly (drip/2, 3*drip/2). Resamples up to 10 times
    to land in (drip/2, drip), falling back to `drip_seconds` if the loop
    exhausts (vanishingly rare given the parameter choice).

    Compared to uniform [drip/2, drip], the truncated normal clusters more
    tightly around the target, giving the controller a more predictable
    steady-state rhythm without losing all jitter (which is needed to avoid
    accidental synchronization with server-side bucket refresh windows).
    """
    if drip_seconds <= 0:
        return 0.0
    sigma = drip_seconds / 6
    lo = drip_seconds / 2
    hi = drip_seconds
    for _ in range(10):
        sample = random.normalvariate(drip_seconds, sigma)
        if lo <= sample <= hi:
            return sample
    return drip_seconds


def _seconds_until_iso(iso: str | None) -> float:
    """Seconds remaining until the given ISO timestamp, clamped to >= 0.

    Returns 0.0 for None, an unparseable string, or a timestamp already
    in the past. Used by `wait_before_request` to honor a partially
    elapsed cool from a previous process.
    """
    if not iso:
        return 0.0
    try:
        target = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        delta = (target - datetime.now(tz=timezone.utc)).total_seconds()
        return max(delta, 0.0)
    except (TypeError, ValueError):
        return 0.0


def _iso_after_seconds(seconds: float) -> str:
    """Return an ISO 8601 UTC timestamp `seconds` from now."""
    target = datetime.now(tz=timezone.utc).timestamp() + seconds
    return datetime.fromtimestamp(target, tz=timezone.utc).isoformat()


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header into seconds.

    Spec allows two forms: an integer number of seconds, or an HTTP-date.
    Cloudflare and OpenAI both use the integer form in practice; we still
    handle the date form for safety, falling back to None on anything weird.
    """
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(value)
        if dt is None:
            return None
        delta = (dt - datetime.now(tz=dt.tzinfo or timezone.utc)).total_seconds()
        return max(delta, 0.0)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Auth / session
# ---------------------------------------------------------------------------


class AuthError(RuntimeError):
    """Raised when cookies/access token are invalid and a fresh paste is needed.

    The runner state machine catches this and transitions to NEED_HUMAN
    rather than dying with a stack trace. The message is user-facing -
    keep it actionable.
    """


@dataclass
class Auth:
    """Mutable authentication state for the run.

    Holds the long-lived browser cookie jar (typically 25-30 cookies including
    cf_clearance, oai-did, _puid, and the next-auth session token) plus the
    short-lived bearer access token we mint from /api/auth/session.

    The session_cookies dict is sent on every request. The access_token is
    rotated automatically when it nears expiry. account_id is filled in once
    after workspace selection and then sent as the ChatGPT-Account-ID header
    on backend-api calls so we don't accidentally hit the user's personal
    account if they're a member of multiple workspaces.

    Note on chunked cookies: when the session JWT exceeds ~4KB, next-auth
    splits it into __Secure-next-auth.session-token.0 / .1 / etc. The server
    expects all chunks back as separate cookies (not concatenated), so we
    keep them as distinct entries in this dict.
    """

    session_cookies: dict[str, str] = field(default_factory=dict)
    access_token: str = ""
    expires_at_epoch: float = 0.0
    account_id: str | None = None
    user_id: str | None = None
    user_email: str | None = None
    # Set by amain after CookieSource is constructed. The 403 retry path
    # in backend_get consults this to ask for fresh cookies before giving up.
    # Untyped here to avoid an import cycle; cookie_sources imports from
    # bridge_server which imports from this module is the wrong direction
    # for a stdlib-only abstraction.
    cookie_source: "CookieSource | None" = None

    def needs_refresh(self) -> bool:
        return (
            not self.access_token
            or time.time() >= self.expires_at_epoch - SESSION_REFRESH_BUFFER_SEC
        )


def _parse_iso(ts: str) -> float:
    """Parse an ISO 8601 timestamp (with optional Z suffix) into epoch seconds.

    Used to convert /api/auth/session's `expires` field into a numeric
    expiry the auth refresh logic can compare against time.time().
    """
    # /api/auth/session returns ISO 8601, e.g. "2026-06-01T12:34:56.000Z"
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return datetime.fromisoformat(ts).timestamp()


async def _try_refresh_cookies_via_source(auth: Auth) -> bool:
    """If a cookie_source is attached to auth, ask it for fresh cookies and
    update auth.session_cookies in place. Returns True if cookies were
    refreshed; False if no source is attached or the source returned None.

    The Phase 2 path: when /api/auth/session 4xxs (cookies expired), instead
    of raising AuthError immediately we ask the source to deliver fresh
    cookies (extension push, or whatever the source happens to be). If we
    get something, retry refresh_access_token; if not, fall through to
    AuthError as before.
    """
    if auth.cookie_source is None:
        return False
    log.info(
        "Cookies appear to be expired; asking the cookie source for a refresh..."
    )
    try:
        raw = await auth.cookie_source.get_cookies(force_refresh=True)
    except Exception as e:  # source can fail in many ways; we don't crash
        log.warning("Cookie source raised during refresh: %s", e)
        return False
    if not raw:
        return False
    new_cookies = _parse_token_text(raw)
    if not new_cookies:
        return False
    auth.session_cookies = new_cookies
    log.info(
        "Cookie source delivered %d fresh cookies; retrying auth.",
        len(new_cookies),
    )
    return True


async def refresh_access_token(client: AsyncSession, auth: Auth) -> None:
    """Mint a fresh access token from /api/auth/session.

    On a 4xx that indicates expired cookies, give the CookieSource one
    chance to deliver fresh cookies before raising AuthError. This is the
    Phase 2 hook that turns "401 -> NEED_HUMAN" into "401 -> bridge fetch
    -> retry -> succeed silently" when the extension is installed.
    """
    refreshed_via_source = False
    for attempt in range(2):  # at most: try, refresh cookies, try once more
        log.debug("Refreshing access token via /api/auth/session")
        resp = await client.get(
            f"{BASE_URL}/api/auth/session",
            cookies=auth.session_cookies,
            headers=_browser_headers(),
            timeout=30.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            if data and "accessToken" in data:
                # Success path. Populate auth and return.
                auth.access_token = data["accessToken"]
                expires = data.get("expires")
                auth.expires_at_epoch = (
                    _parse_iso(expires) if expires else time.time() + 3600
                )
                user = data.get("user") or {}
                auth.user_id = user.get("id")
                auth.user_email = user.get("email")
                log.info(
                    "Authenticated as %s (id=%s); access token expires %s",
                    auth.user_email,
                    auth.user_id,
                    datetime.fromtimestamp(
                        auth.expires_at_epoch, tz=timezone.utc
                    ).isoformat(),
                )
                return
            # 200 but no accessToken: server returned an empty session.
            # Treat as expired cookies; try the source if we haven't yet.

        # Failure path. If we have a cookie source and haven't tried yet,
        # ask it for a fresh delivery and loop. Otherwise raise.
        if not refreshed_via_source and await _try_refresh_cookies_via_source(auth):
            refreshed_via_source = True
            continue
        body_snippet = resp.text[:300] if resp.status_code != 200 else ""
        cf_challenge = (
            "Just a moment" in (resp.text or "")
            or "challenge-platform" in (resp.text or "")
        )
        reason = (
            "Cloudflare clearance expired" if cf_challenge else "session expired"
        )
        if resp.status_code == 200:
            raise AuthError(
                "Session response had no accessToken. Token is invalid or "
                "expired; refresh cookies via the bridge or paste a fresh "
                "header into .session-token.txt."
            )
        raise AuthError(
            f"/api/auth/session returned {resp.status_code} ({reason}). "
            f"Refresh cookies via the bridge or paste a fresh header into "
            f".session-token.txt. Body: {body_snippet}"
        )

    # Shouldn't reach here. Both attempts above either return or raise.
    raise AuthError("refresh_access_token: exhausted attempts unexpectedly")


def _browser_headers() -> dict[str, str]:
    """Headers that mimic a real Chrome XHR.

    The sec-ch-ua-* and Sec-Fetch-* values are lifted from real DevTools
    requests. Cloudflare's bot scoring weights these alongside the TLS
    fingerprint; missing or inconsistent values raise the score even when
    the cookie jar is correct.
    """
    return {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"{BASE_URL}/",
        "Origin": BASE_URL,
        "sec-ch-ua": '"Chromium";v="128", "Not;A=Brand";v="24", "Google Chrome";v="128"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }


def _backend_headers(auth: Auth) -> dict[str, str]:
    """Build the headers for a /backend-api request.

    Same as `_browser_headers`, plus the bearer access token and (when a
    workspace has been selected) the `ChatGPT-Account-ID` header. The
    account header is what tells the server to read from the workspace's
    namespace rather than the user's personal account.
    """
    h = _browser_headers()
    h["Authorization"] = f"Bearer {auth.access_token}"
    if auth.account_id:
        h["ChatGPT-Account-ID"] = auth.account_id
    return h


async def backend_get(
    client: AsyncSession,
    auth: Auth,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    allow_404: bool = False,
    controller: RateController | None = None,
) -> dict[str, Any] | None:
    """GET a backend-api path with retry/backoff and auth refresh on 401.

    Retry policy by status code:
      200          -> return parsed JSON; notify controller of clean success
      404 (allowed)-> return None (used for memories endpoint and deleted convos)
      401          -> refresh access token once and retry; fail loudly thereafter
      429 / 5xx    -> per-request exponential backoff (5,10,20,40,60,60s) AND
                      notify the controller. The controller is the source of
                      truth for inter-request pacing; per-request retry sleeps
                      below are just a fallback for the in-progress request.
      everything else -> raise immediately (4xx other than 401/404 are usually
                         shape mismatches, not transient, so retrying just
                         masks bugs)

    The `controller` is optional so early-startup calls (auth/session,
    accounts/check, conversation list) can bypass pacing. Once the runner
    starts processing pending entries, every fetch passes the controller.
    """
    if auth.needs_refresh():
        await refresh_access_token(client, auth)

    url = f"{BASE_URL}{path}"
    backoff = BACKOFF_START_SEC
    refreshed_once = False

    for attempt in range(1, MAX_RETRIES + 1):
        if controller is not None:
            # The controller decides what to do here: a sub-second drip on
            # L0/L1, a 30-60s drip on L2/L3, or a multi-minute cool on L4+.
            # All pacing happens inside this call.
            await controller.wait_before_request()

        try:
            resp = await client.get(
                url,
                params=params,
                headers=_backend_headers(auth),
                cookies=auth.session_cookies,
                timeout=60.0,
            )
        except RequestsError as e:
            log.warning("Network error on %s (attempt %d): %s", path, attempt, e)
            if attempt == MAX_RETRIES:
                raise
            await asyncio.sleep(min(backoff, BACKOFF_MAX_SEC))
            backoff *= 2
            continue

        if resp.status_code == 200:
            if controller is not None:
                await controller.on_success()
            return resp.json()
        if resp.status_code == 404 and allow_404:
            return None
        if resp.status_code == 401 and not refreshed_once:
            log.warning("401 on %s; refreshing access token and retrying", path)
            await refresh_access_token(client, auth)
            refreshed_once = True
            continue
        if resp.status_code == 401 and refreshed_once:
            # We refreshed once and still get 401: the cookies themselves
            # are dead, not just the access token. Escalate to AuthError
            # so the runner can transition to NEED_HUMAN.
            raise AuthError(
                f"Persistent 401 on {path} after token refresh. "
                f"Cookies are no longer valid; refresh .session-token.txt."
            )
        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            if controller is not None and resp.status_code == 429:
                # Notify before sleeping so the next request's wait reflects
                # the new level immediately.
                await controller.on_429(retry_after)
            sleep_for = retry_after if retry_after else min(backoff, BACKOFF_MAX_SEC)
            log.warning(
                "HTTP %d on %s (attempt %d/%d); sleeping %.1fs%s",
                resp.status_code,
                path,
                attempt,
                MAX_RETRIES,
                sleep_for,
                " (Retry-After)" if retry_after else "",
            )
            if attempt == MAX_RETRIES:
                raise RuntimeError(
                    f"GET {path} failed after {MAX_RETRIES} retries: "
                    f"HTTP {resp.status_code}"
                )
            await asyncio.sleep(sleep_for)
            backoff = min(backoff * 2, BACKOFF_MAX_SEC)
            continue

        # Other errors: fail loudly
        raise RuntimeError(
            f"GET {path} returned HTTP {resp.status_code}: {resp.text[:300]}"
        )

    raise RuntimeError(f"GET {path} exhausted retries")


# ---------------------------------------------------------------------------
# Workspace detection
# ---------------------------------------------------------------------------


async def fetch_accounts(
    client: AsyncSession, auth: Auth
) -> list[dict[str, Any]]:
    """Return every account (personal and workspace) the user can access.

    Calls `/backend-api/accounts/check/v4-2023-04-27` and flattens the
    keyed response into a list of account dicts. Used by `pick_workspace`
    and the `--list-workspaces` flow.
    """
    data = await backend_get(
        client, auth, "/backend-api/accounts/check/v4-2023-04-27"
    )
    accounts = []
    accounts_obj = (data or {}).get("accounts") or {}
    for key, val in accounts_obj.items():
        acct = val.get("account") if isinstance(val, dict) else None
        if acct:
            accounts.append(acct)
    return accounts


def pick_workspace(
    accounts: list[dict[str, Any]], explicit_id: str | None
) -> dict[str, Any]:
    """Choose which account to export from.

    If `explicit_id` is given, return the matching account or raise. Else
    prefer the first account that looks like a business or team workspace
    (by `plan_type`, `account_type`, or `is_eligible_for_workspace`).
    Falls back to the first account with a warning if no workspace marker
    is found.
    """
    if not accounts:
        raise RuntimeError("No accounts returned from /accounts/check")

    def acct_id(a: dict[str, Any]) -> str:
        return a.get("account_id") or a.get("id") or ""

    if explicit_id:
        for a in accounts:
            if acct_id(a) == explicit_id:
                return a
        raise RuntimeError(
            f"Workspace ID {explicit_id} not found. "
            f"Use --list-workspaces to see options."
        )

    # Prefer non-personal (business / chatgpt-team-plan) accounts
    def is_workspace(a: dict[str, Any]) -> bool:
        plan = (a.get("plan_type") or "").lower()
        acct_type = (a.get("account_type") or "").lower()
        return (
            "business" in plan
            or "team" in plan
            or "business" in acct_type
            or "team" in acct_type
            or a.get("is_eligible_for_workspace") is True
        )

    workspaces = [a for a in accounts if is_workspace(a)]
    if workspaces:
        chosen = workspaces[0]
        log.info(
            "Auto-selected workspace: %s (id=%s, plan=%s)",
            chosen.get("name"),
            acct_id(chosen),
            chosen.get("plan_type"),
        )
        return chosen
    log.warning(
        "No business/team workspace detected; falling back to first account: %s",
        acct_id(accounts[0]),
    )
    return accounts[0]


def print_workspaces(accounts: list[dict[str, Any]]) -> None:
    """Pretty-print the account list for --list-workspaces."""
    print(f"\nFound {len(accounts)} account(s):\n")
    for a in accounts:
        aid = a.get("account_id") or a.get("id") or "?"
        name = a.get("name") or "(unnamed)"
        plan = a.get("plan_type") or "?"
        atype = a.get("account_type") or "?"
        print(f"  - {aid}")
        print(f"    name: {name}")
        print(f"    plan: {plan}    type: {atype}")
        print()


# ---------------------------------------------------------------------------
# Asset (image / file) downloads
# ---------------------------------------------------------------------------
#
# Sequencing rule (per user direction): text first. The main runner finishes
# its conversation queue before harvest_assets runs. The exception is
# --asset-test-limit N, a dev/validation mode that downloads a small handful
# of assets even on a partial export, so the asset code path can be exercised
# while the long text fetch is still in flight.
#
# Asset download is two HTTP calls:
#   1. GET /backend-api/files/{file_id}/download
#      -> returns JSON with a short-lived presigned URL
#   2. GET <presigned URL>
#      -> returns the binary content
#
# Both calls share the conversation rate-limit bucket, so they go through
# the same RateController. A failed presign is transient (retry next run);
# a 404 on presign is terminal (asset deleted server-side).


@dataclass
class AssetIndexEntry:
    """One row of state/assets_index.json.

    `file_id` is the server-side identifier (the part after `file-service://`).
    `referenced_by` lists conversation IDs whose raw JSON contains this
    pointer; an asset can appear in many conversations, but we only want
    to download it once.

    `fetched=True` means bytes are on disk in `assets/{file_id}.{ext}`.
    `error` records the last failure reason; `last_error_iso` enables stale
    auto-retry with the same threshold as conversation fetches.
    """

    file_id: str
    referenced_by: list[str] = field(default_factory=list)
    fetched: bool = False
    error: str | None = None
    last_error_iso: str | None = None
    mime_type: str | None = None
    extension: str | None = None
    size_bytes: int | None = None
    fetch_iso: str | None = None


# Regex for finding asset pointers in conversation JSON. Matches the standard
# `file-service://file-XXX` form. We use a regex rather than walking the JSON
# tree manually because pointers can appear in places we haven't catalogued
# (tool call arguments, generated-image responses, etc.). Belt-and-suspenders.
_ASSET_POINTER_RE = re.compile(r"file-service://(file-[A-Za-z0-9]+)")


def collect_asset_pointers(
    plan: "FetchPlan", index: list[IndexEntry]
) -> dict[str, list[str]]:
    """Walk every fetched conversation's raw JSON and collect unique asset IDs.

    Returns a dict of `{file_id: [conversation_id, ...]}`. The list value
    captures referenced_by so we can record where an asset appears (handy
    for "where did this image come from?" lookups later).

    Pure function over disk; no network.
    """
    refs: dict[str, list[str]] = {}
    for entry in index:
        if not entry.fetched:
            continue
        raw_path = plan.raw_dir / f"{entry.id}.json"
        if not raw_path.exists():
            continue
        try:
            text = raw_path.read_text(encoding="utf-8")
        except OSError:
            continue
        for match in _ASSET_POINTER_RE.finditer(text):
            file_id = match.group(1)
            refs.setdefault(file_id, [])
            if entry.id not in refs[file_id]:
                refs[file_id].append(entry.id)
    return refs


def load_or_init_assets_index(
    path: Path, refs: dict[str, list[str]]
) -> list[AssetIndexEntry]:
    """Load assets_index.json if it exists, then merge in any newly-discovered
    references. Existing entries keep their `fetched` / `error` state; new
    file_ids get a fresh entry. Pure function modulo file I/O.
    """
    existing: dict[str, AssetIndexEntry] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            allowed = {f.name for f in fields(AssetIndexEntry)}
            for row in raw:
                cleaned = {k: v for k, v in row.items() if k in allowed}
                entry = AssetIndexEntry(**cleaned)
                existing[entry.file_id] = entry
        except (ValueError, TypeError) as e:
            log.warning(
                "assets_index.json was unreadable (%s); rebuilding.", e
            )
            existing = {}

    for file_id, ref_list in refs.items():
        if file_id in existing:
            # Merge new reference IDs into the existing list.
            for cid in ref_list:
                if cid not in existing[file_id].referenced_by:
                    existing[file_id].referenced_by.append(cid)
        else:
            existing[file_id] = AssetIndexEntry(
                file_id=file_id,
                referenced_by=list(ref_list),
            )
    return list(existing.values())


def save_assets_index(path: Path, entries: list[AssetIndexEntry]) -> None:
    """Atomically persist the asset index to `state/assets_index.json`."""
    atomic_write_json(path, [asdict(e) for e in entries])


# Extension inference is now centralized in mime_detection.py so the same
# table and magic-byte fallback are used by the production downloader, the
# diagnostic tools, and the maintenance utility. See that module for the
# rationale and the format-by-format magic-byte tables.
from mime_detection import detect_extension as _detect_extension


def _ext_from_mime_or_bytes(mime: str | None, body: bytes | None = None) -> str:
    """Production-side extension inference: MIME first, magic bytes second,
    'bin' as last resort. Wraps the shared `mime_detection.detect_extension`
    helper so call sites in this file stay short.

    `body` should be the downloaded asset's bytes (or at least the first
    ~16). When None, the function falls through to MIME-only and may
    return 'bin' for application/octet-stream responses.
    """
    return _detect_extension(mime, body)


async def download_one_asset(
    client: AsyncSession,
    auth: Auth,
    plan: "FetchPlan",
    entry: AssetIndexEntry,
) -> None:
    """Mint a presigned URL, fetch the bytes, write to disk.

    Failure modes:
      404 on /files/{id}/download -> terminal (asset deleted server-side);
        marks fetched=True so we don't loop, with error="HTTP 404"
      non-200 elsewhere -> records error + last_error_iso, leaves
        fetched=False so the next run (or auto-retry) tries again
      disk write failure -> records error, fetched=False
    """
    presign_path = f"/backend-api/files/{entry.file_id}/download"
    try:
        presign = await backend_get(
            client, auth, presign_path,
            allow_404=True, controller=plan.controller,
        )
    except AuthError:
        raise
    except Exception as e:
        entry.error = f"presign: {e}"
        entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
        return

    if presign is None:
        # 404 on presign -> the asset is gone. Record terminally so we
        # don't keep trying.
        entry.fetched = True
        entry.error = "HTTP 404 (presign)"
        entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
        log.warning("Asset %s: presign returned 404 (deleted?)", entry.file_id)
        return

    # Phase 3 fix: ChatGPT returns HTTP 200 with this body when the file
    # has been deleted server-side (typically DALL-E generations aged out
    # of storage retention). Treat exactly like an HTTP 404: terminal,
    # fetched=True, don't waste future runs retrying. Diagnosed
    # 2026-05-09 via tools/diag_failed_assets.py against 5 of 317 failures.
    if (
        isinstance(presign, dict)
        and presign.get("status") == "error"
        and presign.get("error_code") == "file_not_found"
    ):
        entry.fetched = True
        entry.error = "file_not_found (deleted server-side)"
        entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
        log.warning(
            "Asset %s: server reports file_not_found "
            "(DALL-E aged out, etc.); marking terminal.",
            entry.file_id,
        )
        return

    download_url = presign.get("download_url") or presign.get("url")
    if not download_url:
        entry.error = "presign: no download_url in response"
        entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
        return

    # Pace the binary download too. Even though it goes to a CDN (not the
    # backend-api host), we keep the inter-request floor so we don't fire
    # back-to-back without a beat. Don't notify the controller of binary
    # 429s though - the CDN's rate limits are independent of OpenAI's.
    if plan.controller is not None:
        await plan.controller.wait_before_request()

    try:
        resp = await client.get(download_url, timeout=120.0)
    except RequestsError as e:
        entry.error = f"binary: {e}"
        entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
        return

    if resp.status_code != 200:
        entry.error = f"binary HTTP {resp.status_code}"
        entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
        return

    content = resp.content
    mime = (resp.headers.get("Content-Type") or "").strip() or None
    # Pass the bytes; magic-byte fallback handles application/octet-stream
    # responses where the server didn't tell us what we got. See
    # mime_detection.detect_extension and Phase 3 spec item 1.2.
    ext = _ext_from_mime_or_bytes(mime, content)

    asset_path = plan.assets_dir / f"{entry.file_id}.{ext}"
    meta_path = plan.assets_dir / f"{entry.file_id}.meta.json"
    try:
        plan.assets_dir.mkdir(parents=True, exist_ok=True)
        asset_path.write_bytes(content)
        meta_path.write_text(
            json.dumps(
                {
                    "file_id": entry.file_id,
                    "mime_type": mime,
                    "extension": ext,
                    "size_bytes": len(content),
                    "fetched_at": datetime.now(tz=timezone.utc).isoformat(),
                    "referenced_by": entry.referenced_by,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError as e:
        entry.error = f"disk: {e}"
        entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
        return

    # Success. Clear error, record metadata.
    entry.fetched = True
    entry.error = None
    entry.last_error_iso = None
    entry.mime_type = mime
    entry.extension = ext
    entry.size_bytes = len(content)
    entry.fetch_iso = datetime.now(tz=timezone.utc).isoformat()


# Marker comment we write into rewritten markdown so the rewrite is
# idempotent across runs. If the marker is already present for a given
# pointer, we skip rewriting that line again.
_REWRITE_MARKER = "<!-- asset-rewritten:"


def rewrite_markdown_for_assets(
    plan: "FetchPlan", assets: list[AssetIndexEntry]
) -> int:
    """Replace `[Image: file-service://X]` placeholders in markdown files
    with `![Image](../assets/X.ext)` references for assets we now have on
    disk. Idempotent: a rewrite-marker comment lets us detect already-done
    files and skip them.

    Returns the number of files modified. Pure function over disk; no
    network.
    """
    if not plan.md_dir.exists():
        return 0

    # Two views of the index: assets we have on disk (fetched without
    # error), and assets the server told us are gone (fetched=True with
    # a file_not_found error). The deleted set drives the Phase 3 (2.12)
    # explicit-gap rewrite so the markdown shows "deleted server-side"
    # instead of leaving an opaque placeholder.
    by_id_fetched: dict[str, AssetIndexEntry] = {
        a.file_id: a for a in assets if a.fetched and not a.error
    }
    by_id_deleted: dict[str, AssetIndexEntry] = {
        a.file_id: a for a in assets
        if a.fetched and a.error and "file_not_found" in (a.error or "")
    }
    if not by_id_fetched and not by_id_deleted:
        return 0

    modified = 0
    for md_path in plan.md_dir.glob("*.md"):
        try:
            text = md_path.read_text(encoding="utf-8")
        except OSError:
            continue

        new_text = text
        # Replace each `[Image: file-service://X]` (and audio / file
        # variants) according to what we know about that asset:
        #   - downloaded successfully -> local link
        #   - server returned file_not_found -> explicit "deleted" placeholder
        #   - unknown -> leave the placeholder untouched (next harvest may fix)
        # The replacement embeds an HTML comment marker so subsequent runs
        # recognise the rewrite as already-done (idempotency).
        def _replace(m: re.Match) -> str:
            file_id = m.group(2)
            kind = m.group(1).lower()  # "image", "audio", "file"
            tag = "Image" if "image" in kind else kind.title()
            asset = by_id_fetched.get(file_id)
            if asset and asset.extension:
                local = f"../assets/{file_id}.{asset.extension}"
                return f"{_REWRITE_MARKER}{file_id} -->\n![{tag}]({local})"
            if file_id in by_id_deleted:
                # Phase 3 (2.12): explicit "deleted" placeholder so the
                # archive's gaps don't read as rendering bugs. Italics in
                # markdown signal "this is metadata, not content".
                return (
                    f"{_REWRITE_MARKER}{file_id} -->\n"
                    f"_[{tag} deleted server-side: {file_id}]_"
                )
            return m.group(0)  # leave untouched

        # Match either the original placeholder OR an already-rewritten one,
        # but only the original triggers actual rewriting; the marker check
        # below handles idempotency.
        pattern = re.compile(
            r"\[(Image|Audio|File): file-service://(file-[A-Za-z0-9]+)\]"
        )
        new_text = pattern.sub(_replace, new_text)

        if new_text != text:
            md_path.write_text(new_text, encoding="utf-8")
            modified += 1
    return modified


async def harvest_assets(
    client: AsyncSession,
    auth: Auth,
    plan: "FetchPlan",
    index: list[IndexEntry],
    *,
    limit: int | None = None,
) -> dict[str, int]:
    """Top-level asset harvest. Returns a counts summary suitable for the manifest.

    Steps:
      1. Walk raw/ and collect unique asset pointers (de-duped by file_id).
      2. Load or initialise assets_index.json.
      3. Download each not-yet-fetched asset (up to `limit` if given,
         which is the test-mode escape hatch from --asset-test-limit).
      4. Rewrite markdown to use local paths for newly-fetched assets.
      5. Save the updated assets_index.json.

    `limit` exists exclusively for development validation - it lets us
    exercise the asset code path on a small handful of assets while a
    long text fetch is still in progress, without committing to a full
    asset harvest. In production, leave `limit=None` and only call this
    after the runner reaches COMPLETE.
    """
    log.info(
        "Asset harvest: scanning raw/ for asset pointers...",
        extra={"structural": True},
    )
    refs = collect_asset_pointers(plan, index)
    log.info(
        "Asset harvest: %d unique asset reference(s) found across raw JSON.",
        len(refs),
        extra={"structural": True},
    )

    assets_path = plan.state_dir / "assets_index.json"
    assets = load_or_init_assets_index(assets_path, refs)
    save_assets_index(assets_path, assets)

    pending = [a for a in assets if not a.fetched]
    if limit is not None:
        pending = pending[:limit]
        log.info(
            "Asset harvest: --asset-test-limit caps this run at %d asset(s).",
            limit,
            extra={"structural": True},
        )

    log.info(
        "Asset harvest: %d asset(s) pending download.",
        len(pending),
        extra={"structural": True},
    )

    # Phase 3 (2.14): periodic checkpoint analogous to the text fetch's
    # state/progress.jsonl. One JSON line per ASSET_PROGRESS_EVERY_N
    # successful downloads. Lets the operator observe pace and recover
    # accurate counts without grepping run.log.
    asset_progress_path = plan.state_dir / "asset_progress.jsonl"

    def _write_asset_checkpoint() -> None:
        fetched = sum(1 for a in assets if a.fetched and not a.error)
        failed = sum(1 for a in assets if a.error)
        pending_count = sum(1 for a in assets if not a.fetched)
        bytes_so_far = sum(a.size_bytes or 0 for a in assets if a.fetched)
        record = {
            "ts": datetime.now(tz=timezone.utc).isoformat(),
            "fetched": fetched,
            "failed": failed,
            "pending": pending_count,
            "bytes": bytes_so_far,
        }
        asset_progress_path.parent.mkdir(parents=True, exist_ok=True)
        with asset_progress_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    ASSET_PROGRESS_EVERY_N = 50
    succeeded_in_session = 0

    for i, asset in enumerate(pending, 1):
        try:
            await download_one_asset(client, auth, plan, asset)
        except AuthError:
            save_assets_index(assets_path, assets)
            _write_asset_checkpoint()
            raise
        save_assets_index(assets_path, assets)
        if asset.fetched and not asset.error:
            succeeded_in_session += 1
            log.info(
                "Asset %d/%d: %s -> %s.%s (%d bytes)",
                i, len(pending), asset.file_id, asset.file_id,
                asset.extension or "?", asset.size_bytes or 0,
            )
            if succeeded_in_session % ASSET_PROGRESS_EVERY_N == 0:
                _write_asset_checkpoint()
        else:
            log.warning(
                "Asset %d/%d: %s failed (%s)",
                i, len(pending), asset.file_id, asset.error,
            )

    # Final checkpoint regardless of counter, so the JSONL trail always
    # ends at terminal state.
    _write_asset_checkpoint()

    modified = rewrite_markdown_for_assets(plan, assets)
    if modified:
        log.info(
            "Asset harvest: rewrote %d markdown file(s) with local asset refs.",
            modified,
            extra={"structural": True},
        )

    fetched_count = sum(1 for a in assets if a.fetched and not a.error)
    failed_count = sum(1 for a in assets if a.error)
    bytes_total = sum(a.size_bytes or 0 for a in assets if a.fetched)
    return {
        "total": len(assets),
        "fetched": fetched_count,
        "failed": failed_count,
        "bytes": bytes_total,
        "markdown_files_rewritten": modified,
    }


# ---------------------------------------------------------------------------
# Project / folder metadata
# ---------------------------------------------------------------------------


async def fetch_projects(
    client: AsyncSession, auth: Auth, *, controller: "RateController | None" = None
) -> dict[str, Any]:
    """Fetch the user's Projects sidebar and return a structured summary.

    The /backend-api/gizmos/snorlax/sidebar endpoint returns the user's full
    Custom GPT and Project layout in one call. We pluck out projects (folders
    with custom instructions) and build:

      - `projects`: dict keyed by project id, each value carrying name,
        instructions, model, gizmo_id
      - `_index_by_gizmo_id`: reverse-lookup so the markdown renderer can
        translate a conversation's `gizmo_id` into a project name

    Best-effort: 404 / non-200 / shape-mismatch all degrade to an empty dict.
    The export still works without project metadata; this is enrichment.

    Cheap (single call), so we always run it. No flag. Goes through the
    rate controller because the /backend-api/* path counts against the same
    bucket as conversation fetches.
    """
    try:
        data = await backend_get(
            client,
            auth,
            "/backend-api/gizmos/snorlax/sidebar",
            allow_404=True,
            controller=controller,
        )
    except Exception as e:
        log.warning("Project metadata fetch failed (%s); continuing without.", e)
        return {"projects": {}, "_index_by_gizmo_id": {}}

    if not data:
        return {"projects": {}, "_index_by_gizmo_id": {}}

    projects: dict[str, dict[str, Any]] = {}
    by_gizmo: dict[str, str] = {}

    # The endpoint's exact shape isn't documented; iterate defensively over
    # whatever list-like structure we find. Real-world responses have either
    # a top-level `items` array or category-keyed sub-arrays. We accept both.
    candidates: list[dict[str, Any]] = []
    items = data.get("items")
    if isinstance(items, list):
        candidates.extend(i for i in items if isinstance(i, dict))
    for key, val in data.items():
        if isinstance(val, list):
            candidates.extend(i for i in val if isinstance(i, dict))

    for item in candidates:
        # Treat anything that has both an id and a 'project'-shaped marker as
        # a project. The marker can be `type=="project"` OR a non-empty
        # `instructions` field; ChatGPT's payload is inconsistent here.
        item_type = (item.get("type") or "").lower()
        is_project = (
            item_type == "project"
            or (item.get("instructions") and item.get("id"))
        )
        if not is_project:
            continue
        pid = item.get("id")
        if not pid or pid in projects:
            continue
        gizmo_id = (
            item.get("associated_gizmo_id")
            or item.get("gizmo_id")
            or item.get("default_gizmo_id")
        )
        projects[pid] = {
            "id": pid,
            "name": item.get("name") or item.get("title") or "(unnamed project)",
            "instructions": item.get("instructions"),
            "model": item.get("model") or item.get("default_model_slug"),
            "gizmo_id": gizmo_id,
        }
        if gizmo_id:
            by_gizmo[gizmo_id] = pid

    log.info(
        "Fetched %d project(s) from sidebar (%d gizmo references).",
        len(projects),
        len(by_gizmo),
    )
    return {"projects": projects, "_index_by_gizmo_id": by_gizmo}


# ---------------------------------------------------------------------------
# Conversation list + fetch
# ---------------------------------------------------------------------------


async def fetch_conversation_list(
    client: AsyncSession,
    auth: Auth,
    *,
    is_archived: bool = False,
    limit_total: int | None = None,
    controller: RateController | None = None,
) -> list[dict[str, Any]]:
    """Page through /backend-api/conversations until empty or limit_total hit.

    Gotcha (observed against a 2180-conversation Team workspace): the `total`
    field in the first page's response can lie. It returned 101 on a workspace
    that actually had >2000 conversations - apparently a server-side estimate
    or per-section count, not a global. We therefore stop only on an empty
    page or a short page, never on `offset >= total`.

    Pacing: list pages share the rate-limit bucket with conversation fetches,
    so we route them through the same controller. A burst of 22 unpaced list
    pages (the typical re-list size) was empirically draining the bucket
    before the fetch phase even started.
    """
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        params: dict[str, Any] = {
            "offset": offset,
            "limit": LIST_PAGE_SIZE,
            "order": "updated",
        }
        if is_archived:
            params["is_archived"] = "true"
        data = await backend_get(
            client,
            auth,
            "/backend-api/conversations",
            params=params,
            controller=controller,
        )
        page = (data or {}).get("items") or []
        if not page:
            break
        items.extend(page)
        log.info(
            "Listed %d conversations so far (archived=%s, total reported=%s)",
            len(items),
            is_archived,
            (data or {}).get("total"),
        )
        if limit_total is not None and len(items) >= limit_total:
            return items[:limit_total]
        # Only stop on an empty or short page. Don't trust `total` (see docstring).
        if len(page) < LIST_PAGE_SIZE:
            break
        offset += LIST_PAGE_SIZE
    return items


async def fetch_one_conversation(
    client: AsyncSession,
    auth: Auth,
    conv_id: str,
    *,
    controller: RateController | None = None,
) -> dict[str, Any] | None:
    """Fetch a single conversation tree. Returns None on 404 (deleted)."""
    return await backend_get(
        client,
        auth,
        f"/backend-api/conversation/{conv_id}",
        allow_404=True,
        controller=controller,
    )


# ---------------------------------------------------------------------------
# Index / state persistence
# ---------------------------------------------------------------------------


@dataclass
class IndexEntry:
    """One row of state/conversations_index.json.

    `fetched=True` means raw JSON (and Markdown if enabled) is on disk.
    `error` carries the last failure reason for --retry-failed; it's cleared
    on a successful fetch.

    `listed=True` means this entry came from the workspace listing endpoint.
    `listed=False` means we discovered it on disk via the orphan-reconciliation
    pass (we have its data but the workspace listing no longer returns it -
    archived, deleted-but-recoverable, or moved out of the default scope).
    Defaulting to True preserves backwards-compat with index files written
    before this field existed.

    `last_error_iso` records when the entry last failed. Used by the
    auto-retry-stale-errors pass at startup: if a transient error happened
    long enough ago that the underlying cause is plausibly gone (network,
    transient 5xx), we clear the error and let the entry try again next
    time without requiring --retry-failed.
    """

    id: str
    title: str | None
    create_time: float | None
    update_time: float | None
    fetched: bool = False
    error: str | None = None
    listed: bool = True
    last_error_iso: str | None = None


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON via temp + rename so a kill-9 mid-write never corrupts state.

    On all major filesystems (NTFS, ext4, APFS) replace() is atomic at the
    directory-entry level: a concurrent reader sees either the old file or
    the new file, never a half-written one. This is what makes resume safe.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_index(path: Path) -> list[IndexEntry]:
    """Load the conversation index, tolerating older schemas.

    Older index files were written before fields like `listed` existed.
    Filter incoming dicts to only the fields the dataclass currently knows
    about so adding a new field doesn't blow up loads of pre-existing data.
    """
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    allowed = {f.name for f in fields(IndexEntry)}
    return [IndexEntry(**{k: v for k, v in e.items() if k in allowed}) for e in raw]


def save_index(path: Path, entries: list[IndexEntry]) -> None:
    """Atomically persist the conversation index to disk."""
    atomic_write_json(path, [e.__dict__ for e in entries])


def write_progress_checkpoint(
    plan: "FetchPlan", index: list[IndexEntry]
) -> None:
    """Append one JSON line to state/progress.jsonl summarising current progress.

    Pure function (modulo I/O); the call site (process_one) handles cadence
    via the FetchPlan counter and the 30-second floor. Always safe to call
    directly at end-of-run for a final terminal-state checkpoint.
    """
    fetched = sum(1 for e in index if e.fetched)
    pending = sum(1 for e in index if not e.fetched)
    disk_only = sum(1 for e in index if e.fetched and not e.listed)
    record: dict[str, Any] = {
        "ts": datetime.now(tz=timezone.utc).isoformat(),
        "fetched": fetched,
        "pending": pending,
        "disk_only": disk_only,
    }
    if plan.controller is not None:
        record["level"] = plan.controller.levels[
            plan.controller.state.level_idx
        ].name
        record["total_429s"] = plan.controller.state.total_429s
        record["total_successes"] = plan.controller.state.total_successes
    progress_path = plan.state_dir / "progress.jsonl"
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    with progress_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


# Floor between checkpoints, in seconds. Without this, a fast burst at L_BURST
# (0.5s drip * 50 fetches = 25s) would write multiple progress lines per
# minute, defeating the purpose of "summary" telemetry.
PROGRESS_CHECKPOINT_FLOOR_SEC = 30


def maybe_write_progress(plan: "FetchPlan", index: list[IndexEntry]) -> None:
    """Bump the progress counter and emit a checkpoint when both:
    (a) at least progress_every_n successful fetches since the last checkpoint
    (b) at least PROGRESS_CHECKPOINT_FLOOR_SEC since the last checkpoint
    are satisfied. The floor exists so burst phases don't generate noise.
    """
    plan.progress_counter += 1
    now = time.time()
    if plan.progress_counter < plan.progress_every_n:
        return
    if now - plan.last_checkpoint_ts < PROGRESS_CHECKPOINT_FLOOR_SEC:
        return
    write_progress_checkpoint(plan, index)
    plan.progress_counter = 0
    plan.last_checkpoint_ts = now


def apply_auto_retry(
    index: list[IndexEntry], stale_error_age_sec: int
) -> int:
    """Clear `error` on entries whose last failure is older than the threshold.

    Returns the number of entries cleared. The entry is moved back into the
    pending queue (still `fetched=False`) so the next run picks it up
    naturally without `--retry-failed`. Pure function for testability.

    HTTP 404s are deliberately not cleared: we mark those `fetched=True` so
    they don't loop, and their stored error is a record, not a retry target.
    `--retry-failed` is the explicit escape hatch for that case.

    `stale_error_age_sec=0` disables the behaviour entirely.
    """
    if stale_error_age_sec <= 0:
        return 0
    now = datetime.now(tz=timezone.utc)
    cleared = 0
    for entry in index:
        if not entry.error or entry.fetched:
            continue
        if not entry.last_error_iso:
            continue
        try:
            last = datetime.fromisoformat(
                entry.last_error_iso.replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            continue
        if (now - last).total_seconds() > stale_error_age_sec:
            entry.error = None
            cleared += 1
    return cleared


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(title: str | None) -> str:
    """Slugify a conversation title for use in filenames.

    Lowercase, alphanumeric and hyphens only, trimmed to 60 chars,
    stripped of leading and trailing hyphens. Returns 'untitled' for
    None, empty, or all-non-alphanumeric input.
    """
    if not title:
        return "untitled"
    s = _SLUG_RE.sub("-", title.lower()).strip("-")
    if not s:
        return "untitled"
    return s[:60].strip("-") or "untitled"


def linear_thread(
    mapping: dict[str, Any], current_node: str | None
) -> list[dict[str, Any]]:
    """Walk from current_node back to root and reverse to get the active thread.

    ChatGPT stores conversations as a tree, not a list: every edit or
    regeneration forks a new branch. The UI shows only one path at a time -
    the path ending at `current_node`. To reproduce what the user actually
    saw, we walk parent pointers from current_node up to the root, then
    reverse. Other branches are reachable in the raw mapping if the caller
    wants them (see --include-branches).

    The `seen` set guards against pathological self-referential mappings;
    in practice ChatGPT data is well-formed but this is cheap insurance.
    """
    if not current_node or current_node not in mapping:
        # No current_node hint - pick any leaf as a best effort.
        for nid, node in mapping.items():
            if not node.get("children"):
                current_node = nid
                break
        if not current_node:
            return []
    chain: list[dict[str, Any]] = []
    nid: str | None = current_node
    seen: set[str] = set()
    while nid and nid in mapping and nid not in seen:
        seen.add(nid)
        node = mapping[nid]
        chain.append(node)
        nid = node.get("parent")
    chain.reverse()
    return chain


def render_message_content(message: dict[str, Any]) -> str:
    """Best-effort Markdown rendering of one ChatGPT message body.

    Known content_type values handled explicitly: text, code, multimodal_text
    (images/audio rendered as `[Image: ref]` placeholders since assets are
    not downloaded in v1), and a few tool-output shapes that carry plain text.

    Anything unrecognised falls through to a JSON dump - we'd rather show the
    user something ugly than silently drop content. The raw/ JSON files
    preserve full fidelity if they need to re-render.
    """
    content = message.get("content") or {}
    ctype = content.get("content_type")
    if ctype == "text":
        parts = content.get("parts") or []
        return "\n\n".join(p for p in parts if isinstance(p, str))
    if ctype == "code":
        lang = content.get("language") or ""
        text = content.get("text") or ""
        return f"```{lang}\n{text}\n```"
    if ctype == "multimodal_text":
        out: list[str] = []
        for p in content.get("parts") or []:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict):
                if p.get("content_type") == "image_asset_pointer":
                    out.append(f"[Image: {p.get('asset_pointer')}]")
                elif p.get("content_type") == "audio_asset_pointer":
                    out.append(f"[Audio: {p.get('asset_pointer')}]")
                else:
                    out.append(f"[{p.get('content_type')}]")
        return "\n\n".join(out)
    if ctype in ("tether_quote", "tether_browsing_display", "execution_output"):
        return content.get("text") or json.dumps(content, indent=2)
    # Fallback: dump
    parts = content.get("parts")
    if isinstance(parts, list):
        return "\n\n".join(
            p if isinstance(p, str) else json.dumps(p, indent=2) for p in parts
        )
    return json.dumps(content, indent=2)


def render_node_block(
    node: dict[str, Any], *, include_system: bool
) -> str | None:
    """Render a single mapping node into a Markdown block.

    Returns None for nodes that should be skipped (no message, empty
    content, or system role when `include_system` is False). Tool nodes
    render as collapsible details blocks; user / assistant / system
    render with role headers.
    """
    msg = node.get("message")
    if not msg:
        return None
    author = msg.get("author") or {}
    role = author.get("role") or "unknown"
    if role == "system" and not include_system:
        return None

    metadata = msg.get("metadata") or {}
    model = metadata.get("model_slug") or ""
    body = render_message_content(msg).strip()
    if not body:
        # Skip empty content blocks (e.g. placeholder tool messages)
        return None

    if role == "tool":
        name = author.get("name") or "tool"
        return (
            f"<details>\n<summary>Tool: {name}</summary>\n\n{body}\n\n</details>"
        )
    if role == "assistant":
        suffix = f" ({model})" if model else ""
        return f"## Assistant{suffix}\n{body}"
    if role == "user":
        return f"## User\n{body}"
    if role == "system":
        return f"## System\n{body}"
    return f"## {role.title()}\n{body}"


def conversation_to_markdown(
    conv: dict[str, Any],
    *,
    include_system: bool,
    include_branches: bool,
    workspace_name: str | None,
    project_name: str | None = None,
) -> str:
    """Render a conversation JSON into a Markdown document.

    Header carries title, IDs, timestamps, model, optional workspace
    and project names. Body is the linear active thread (root to
    `current_node`); other branches go into a collapsible details
    section if `include_branches` is True.
    """
    title = conv.get("title") or "Untitled"
    conv_id = conv.get("conversation_id") or conv.get("id") or "?"
    create_time = conv.get("create_time")
    update_time = conv.get("update_time")
    model = conv.get("default_model_slug") or ""
    mapping = conv.get("mapping") or {}
    current_node = conv.get("current_node")

    def fmt_ts(t: float | None) -> str:
        if not t:
            return ""
        try:
            return datetime.fromtimestamp(float(t), tz=timezone.utc).isoformat()
        except (TypeError, ValueError):
            return str(t)

    lines: list[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(f"- Conversation ID: {conv_id}")
    lines.append(f"- Created: {fmt_ts(create_time)}")
    lines.append(f"- Updated: {fmt_ts(update_time)}")
    if model:
        lines.append(f"- Model: {model}")
    if workspace_name:
        lines.append(f"- Workspace: {workspace_name}")
    if project_name:
        lines.append(f"- Project: {project_name}")
    lines.append("")
    lines.append("---")
    lines.append("")

    chain = linear_thread(mapping, current_node)
    rendered_ids: set[str] = set()
    for node in chain:
        block = render_node_block(node, include_system=include_system)
        if block:
            lines.append(block)
            lines.append("")
        if node.get("id"):
            rendered_ids.add(node["id"])

    if include_branches:
        branch_blocks: list[str] = []
        for nid, node in mapping.items():
            if nid in rendered_ids:
                continue
            block = render_node_block(node, include_system=include_system)
            if block:
                branch_blocks.append(block)
        if branch_blocks:
            lines.append("---")
            lines.append("")
            lines.append("<details>")
            lines.append("<summary>Branches (edits / regenerations)</summary>")
            lines.append("")
            lines.extend(branch_blocks)
            lines.append("")
            lines.append("</details>")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def markdown_filename(conv: dict[str, Any]) -> str:
    """Return `{date}_{slug}_{shortid}.md` for the given conversation.

    `date` is the create or update time as YYYY-MM-DD. `slug` is the
    title slugified. `shortid` is the last 8 chars of the conversation
    ID with hyphens removed. Collisions across two conversations sharing
    a date and title are extremely rare in practice.
    """
    title = conv.get("title")
    conv_id = conv.get("conversation_id") or conv.get("id") or "unknown"
    short = conv_id.replace("-", "")[-8:]
    create_time = conv.get("create_time") or conv.get("update_time")
    try:
        date = datetime.fromtimestamp(float(create_time), tz=timezone.utc).strftime(
            "%Y-%m-%d"
        )
    except (TypeError, ValueError):
        date = "0000-00-00"
    return f"{date}_{slugify(title)}_{short}.md"


# ---------------------------------------------------------------------------
# Worker pipeline
# ---------------------------------------------------------------------------


@dataclass
class FetchPlan:
    output_dir: Path
    raw_dir: Path
    md_dir: Path
    state_dir: Path
    # assets_dir is created lazily by the asset harvester, so it's safe to
    # leave the directory absent on runs that don't download assets. The
    # FetchPlan still carries the path for harvest_assets to use.
    assets_dir: Path
    write_json: bool
    write_md: bool
    include_system: bool
    include_branches: bool
    workspace_name: str | None
    delay_ms: int
    concurrency: int
    controller: RateController | None = None
    failed: list[dict[str, str]] = field(default_factory=list)
    # Progress-checkpoint bookkeeping. Reset to 0 on each checkpoint.
    progress_counter: int = 0
    progress_every_n: int = 50
    last_checkpoint_ts: float = 0.0  # epoch seconds; floor-of-30s gate
    # Projects metadata (Phase C). Empty dict if the workspace has no
    # Projects or the /sidebar endpoint failed. The markdown renderer
    # consults `projects_by_gizmo_id` to translate a conversation's
    # gizmo_id into a project name for the "- Project: X" header line.
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)
    projects_by_gizmo_id: dict[str, str] = field(default_factory=dict)


async def process_one(
    client: AsyncSession,
    auth: Auth,
    sem: asyncio.Semaphore,
    plan: FetchPlan,
    entry: IndexEntry,
    index: list[IndexEntry],
    index_path: Path,
    index_lock: asyncio.Lock,
) -> None:
    """Fetch one conversation, write outputs, commit progress to the index.

    Concurrency model:
      - The semaphore caps how many of these run at once (CLI: --concurrency).
      - The shared RateController (plan.controller) decides how long to wait
        before each request based on observed 429s / successes. All multi-
        minute pauses are inside the controller's wait_before_request - the
        runner doesn't manage a separate sleep state.
      - The index file is shared mutable state; all writes go through
        index_lock to keep the JSON valid and ordering deterministic.

    On failure we record the error on the entry but DO NOT mark it fetched,
    so a future run with --retry-failed picks it up.
    """
    async with sem:
        try:
            conv = await fetch_one_conversation(
                client, auth, entry.id, controller=plan.controller
            )
        except AuthError:
            # Don't swallow auth failures - the runner needs to see them
            # to transition to NEED_HUMAN. The entry stays unfetched so
            # it gets retried after the user refreshes cookies.
            raise
        except Exception as e:  # other network/HTTP error after retries
            log.error("Failed to fetch %s: %s", entry.id, e)
            entry.error = str(e)
            entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
            plan.failed.append({"id": entry.id, "error": str(e)})
            async with index_lock:
                save_index(index_path, index)
            return

        if conv is None:
            # 404: the conversation no longer exists on the server. This is
            # terminal - retrying won't help. Mark fetched=True so the runner
            # stops retrying it and can reach COMPLETE; the error field
            # distinguishes "fetched cleanly" from "fetched as 404." If the
            # user wants to force a retry, --retry-failed clears both.
            # We don't set last_error_iso for 404s because they're terminal,
            # not stale-retryable.
            log.warning("Conversation %s returned 404 (deleted?)", entry.id)
            entry.fetched = True
            entry.error = "HTTP 404"
            plan.failed.append({"id": entry.id, "error": "HTTP 404"})
            async with index_lock:
                save_index(index_path, index)
            return

        if plan.write_json:
            (plan.raw_dir / f"{entry.id}.json").write_text(
                json.dumps(conv, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        if plan.write_md:
            # Translate the conversation's gizmo_id (if any) to a project
            # name via the projects index. Falls through to None when the
            # workspace doesn't use Projects or this conversation isn't
            # in one - exactly what the renderer expects.
            gizmo_id = conv.get("gizmo_id")
            project_name: str | None = None
            if gizmo_id and plan.projects_by_gizmo_id:
                project_id = plan.projects_by_gizmo_id.get(gizmo_id)
                if project_id and project_id in plan.projects:
                    project_name = plan.projects[project_id].get("name")
            md = conversation_to_markdown(
                conv,
                include_system=plan.include_system,
                include_branches=plan.include_branches,
                workspace_name=plan.workspace_name,
                project_name=project_name,
            )
            fname = markdown_filename({**conv, "id": entry.id})
            (plan.md_dir / fname).write_text(md, encoding="utf-8")

        entry.fetched = True
        entry.error = None
        entry.last_error_iso = None
        if conv.get("title") and not entry.title:
            entry.title = conv.get("title")
        async with index_lock:
            save_index(index_path, index)
            maybe_write_progress(plan, index)
        log.info("Fetched %s (%s)", entry.id, entry.title or "untitled")


# ---------------------------------------------------------------------------
# Autonomous runner state machine
# ---------------------------------------------------------------------------


class RunnerState(str, Enum):
    """Simplified runner state set.

    The pre-v2 runner had COOLING / SLEEPING / PROBING; those are gone.
    All pacing decisions (drip delays, multi-minute cools, recovery probes)
    now live inside RateController, which the runner consults via its
    wait_before_request hook on every request. The runner itself only
    cares about the four terminal-ish states below.
    """

    ACTIVE = "ACTIVE"
    NEED_HUMAN = "NEED_HUMAN"
    STUCK = "STUCK"
    COMPLETE = "COMPLETE"


@dataclass
class RunnerStateData:
    """Persisted state for the runner. Survives kill -9 and process restart.

    Smaller than the pre-v2 version because the runner no longer manages
    its own sleep timing - that's the controller's job, persisted separately
    in `state/rate_controller.json`. We keep around `notes` and the state
    name for human-readable post-mortem; the actual recovery on restart
    just picks up wherever the controller left off.
    """

    state: str = RunnerState.ACTIVE.value
    last_transition_iso: str = ""
    stuck_reason: str | None = None
    notes: str = ""


class Runner:
    """Drives the export through ACTIVE -> COMPLETE / NEED_HUMAN / STUCK.

    The runner used to manage its own COOLING / SLEEPING / PROBING states.
    All of that pacing logic now lives inside RateController. The runner
    became a thin loop:

      while pending entries:
        process_one(entry)        # controller paces internally
        if controller.should_stop_for_human(): -> STUCK
        if AuthError raised:      -> NEED_HUMAN
      -> COMPLETE

    Resumability: the runner persists its terminal state to runner.json so
    `--retry-failed` and similar flows can read it. Mid-run state lives in
    the controller's persistence (rate_controller.json), which carries the
    long-running pacing state across restarts.
    """

    def __init__(
        self,
        client: AsyncSession,
        auth: Auth,
        plan: FetchPlan,
        index: list[IndexEntry],
        index_path: Path,
        index_lock: asyncio.Lock,
        state_dir: Path,
    ) -> None:
        self.client = client
        self.auth = auth
        self.plan = plan
        self.index = index
        self.index_path = index_path
        self.index_lock = index_lock
        self.state_path = state_dir / "runner.json"
        self.history_path = state_dir / "runner.history.jsonl"
        self.data = self._load_or_init_state()

    # ------------------------------------------------------------------ state I/O

    def _load_or_init_state(self) -> RunnerStateData:
        if self.state_path.exists():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                # Forward-compat: pre-v2 runner state files had extra fields
                # (sleep_interval_idx etc). Keep only the fields we still use.
                allowed = {f.name for f in fields(RunnerStateData)}
                cleaned = {k: v for k, v in raw.items() if k in allowed}
                state = RunnerStateData(**cleaned)
                # Pre-v2 might have left state at COOLING/SLEEPING/PROBING.
                # Normalize anything other than our four current states to
                # ACTIVE - the controller handles the actual pacing now.
                valid = {s.value for s in RunnerState}
                if state.state not in valid:
                    log.info(
                        "Runner: normalizing pre-v2 state %r -> ACTIVE",
                        state.state,
                    )
                    state.state = RunnerState.ACTIVE.value
                    # Phase 3 fix: persist the normalization immediately
                    # so a crash before the next transition doesn't leave
                    # the legacy name on disk. See SPEC_PHASE_3_POLISH 1.4.
                    atomic_write_json(self.state_path, asdict(state))
                return state
            except (ValueError, TypeError) as e:
                log.warning(
                    "runner.json was unreadable (%s); starting fresh.", e
                )
        return RunnerStateData(
            last_transition_iso=datetime.now(tz=timezone.utc).isoformat(),
        )

    def _save_state(self) -> None:
        atomic_write_json(self.state_path, asdict(self.data))

    def _append_history(self, event: dict[str, Any]) -> None:
        event = {**event, "ts": datetime.now(tz=timezone.utc).isoformat()}
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        with self.history_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def _transition(self, new_state: RunnerState, **fields: Any) -> None:
        old = self.data.state
        self.data.state = new_state.value
        self.data.last_transition_iso = datetime.now(tz=timezone.utc).isoformat()
        for k, v in fields.items():
            setattr(self.data, k, v)
        self._save_state()
        self._append_history(
            {"event": "transition", "from": old, "to": new_state.value, **fields}
        )
        log.info("Runner: %s -> %s", old, new_state.value)

    # ------------------------------------------------------------------ main loop

    async def run(self) -> None:
        # On startup, normalize state to ACTIVE if not terminal. The
        # controller's wait_before_request will sleep us appropriately
        # before the first request fires, including resuming any unfinished
        # cool from a previous process.
        if self.data.state not in (
            RunnerState.NEED_HUMAN.value,
            RunnerState.STUCK.value,
            RunnerState.COMPLETE.value,
        ):
            if self.data.state != RunnerState.ACTIVE.value:
                self._transition(RunnerState.ACTIVE)

        while True:
            state = self.data.state
            if state in (
                RunnerState.COMPLETE.value,
                RunnerState.NEED_HUMAN.value,
                RunnerState.STUCK.value,
            ):
                return

            pending = [e for e in self.index if not e.fetched]
            if not pending:
                self._transition(RunnerState.COMPLETE)
                return

            # Fetch one entry. The controller's wait_before_request inside
            # backend_get handles any necessary pacing or cool sleeps. We
            # just loop.
            entry = pending[0]
            try:
                sem = asyncio.Semaphore(1)
                await process_one(
                    self.client,
                    self.auth,
                    sem,
                    self.plan,
                    entry,
                    self.index,
                    self.index_path,
                    self.index_lock,
                )
            except AuthError as e:
                log.error("Auth failure during fetch: %s", e)
                self._transition(
                    RunnerState.NEED_HUMAN, stuck_reason=str(e)
                )
                return

            # The controller signals STUCK when it can't make progress even
            # at its deepest cool level. Honor that.
            if (
                self.plan.controller is not None
                and self.plan.controller.should_stop_for_human()
            ):
                self._transition(
                    RunnerState.STUCK,
                    stuck_reason=(
                        "RateController exhausted max-cool retries; rate "
                        "limits not recovering."
                    ),
                )
                return


# ---------------------------------------------------------------------------
# Manifest + auto-readme
# ---------------------------------------------------------------------------


def enrich_manifest(
    plan: FetchPlan, index: list[IndexEntry]
) -> dict[str, Any]:
    """Compute end-of-run statistics from raw JSON files on disk.

    Single pass over `raw/`. No API calls. Reads each fetched conversation
    once and accumulates: model histogram, character-length percentiles,
    branch counts, total disk bytes. Designed to be cheap (sub-30s for a
    2000-conversation export on SSD) and to fail-soft on individual file
    errors so a corrupt JSON file doesn't tank the whole enrichment.

    Returns a dict that gets merged into manifest.json under known keys.
    """
    from collections import Counter

    model_counts: Counter[str] = Counter()
    length_chars: list[int] = []
    branch_counts: list[int] = []
    raw_total = 0

    for entry in index:
        if not entry.fetched:
            continue
        raw_path = plan.raw_dir / f"{entry.id}.json"
        if not raw_path.exists():
            continue
        try:
            stat = raw_path.stat()
        except OSError:
            continue
        raw_total += stat.st_size
        try:
            data = json.loads(raw_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        model_counts[data.get("default_model_slug") or "(unknown)"] += 1
        mapping = data.get("mapping") or {}
        char_count = 0
        branch_count = 0
        for node in mapping.values():
            msg = node.get("message")
            if msg:
                content = msg.get("content") or {}
                for part in content.get("parts") or []:
                    if isinstance(part, str):
                        char_count += len(part)
            if len(node.get("children") or []) > 1:
                branch_count += 1
        length_chars.append(char_count)
        branch_counts.append(branch_count)

    md_total = 0
    if plan.md_dir.exists():
        try:
            md_total = sum(p.stat().st_size for p in plan.md_dir.glob("*.md"))
        except OSError:
            pass

    def _percentile(values: list[int], p: float) -> int | None:
        if not values:
            return None
        s = sorted(values)
        idx = min(int(len(s) * p / 100), len(s) - 1)
        return s[idx]

    return {
        "model_histogram": dict(model_counts.most_common()),
        "length_percentiles_chars": {
            "p50": _percentile(length_chars, 50),
            "p75": _percentile(length_chars, 75),
            "p90": _percentile(length_chars, 90),
            "p99": _percentile(length_chars, 99),
        },
        "branch_stats": {
            "conversations_with_branches": sum(1 for b in branch_counts if b > 0),
            "max_branches_in_conversation": max(branch_counts, default=0),
        },
        "size_bytes": {
            "raw_total": raw_total,
            "markdown_total": md_total,
        },
    }


def write_manifest(
    plan: FetchPlan,
    workspace: dict[str, Any] | None,
    auth: Auth,
    index: list[IndexEntry],
    memories: Any,
    started_at: str,
    finished_at: str,
    runner_state: str | None = None,
    asset_summary: dict[str, int] | None = None,
) -> None:
    fetched = [e for e in index if e.fetched]
    times = [e.update_time for e in index if e.update_time]
    manifest = {
        "script_version": SCRIPT_VERSION,
        "started_at": started_at,
        "finished_at": finished_at,
        "user": {"id": auth.user_id, "email": auth.user_email},
        "workspace": {
            "account_id": (workspace or {}).get("account_id")
            or (workspace or {}).get("id"),
            "name": (workspace or {}).get("name"),
            "plan_type": (workspace or {}).get("plan_type"),
            "account_type": (workspace or {}).get("account_type"),
        }
        if workspace
        else None,
        "counts": {
            "indexed": len(index),
            "fetched": len(fetched),
            "failed": len([e for e in index if e.error]),
            # Disk-only: data on disk, but the conversation no longer
            # appears in the live workspace listing. See orphan-citizenship
            # reconciliation in amain.
            "disk_only": len([e for e in fetched if not e.listed]),
            "currently_listed": len([e for e in index if e.listed]),
        },
        "date_range": {
            "min_update_time": min(times) if times else None,
            "max_update_time": max(times) if times else None,
        },
        "memories": memories,
        # Project / folder metadata, fetched once at startup. Empty dict if
        # the workspace has no Projects or the /sidebar endpoint failed.
        # The reverse-lookup index lets downstream tools (e.g., the search
        # tool) translate a conversation's gizmo_id to a project name
        # without re-walking projects.
        "projects": plan.projects,
        "_index_by_gizmo_id": plan.projects_by_gizmo_id,
        # Partial = True if the runner did not reach COMPLETE this run.
        # Downstream consumers can use this to know the manifest's stats
        # represent a snapshot in progress, not a final archive.
        "partial": runner_state != RunnerState.COMPLETE.value
        if runner_state else None,
        # Asset harvest summary, populated only when --download-assets or
        # --asset-test-limit ran. Absent (None) means assets weren't touched
        # this run.
        "assets": asset_summary,
    }
    # End-of-run enrichment: model histogram, length percentiles, branch
    # stats, total disk bytes. One pass over raw/. Failure-isolated so a
    # corrupt JSON doesn't tank the whole manifest.
    try:
        manifest.update(enrich_manifest(plan, index))
    except Exception as e:
        log.warning("Manifest enrichment failed (%s); writing core manifest only.", e)
    atomic_write_json(plan.output_dir / "manifest.json", manifest)


def write_output_readme(plan: FetchPlan) -> None:
    txt = f"""# ChatGPT Export

Generated by `chatgpt_export.py` v{SCRIPT_VERSION}.

## Folders

- `raw/` -- one JSON file per conversation, exactly as returned by the backend API.
  Full fidelity: includes full mapping tree, all branches, metadata, model info.
- `markdown/` -- one Markdown file per conversation, linear active thread only
  (unless --include-branches was used). Filenames: `{{date}}_{{slug}}_{{shortid}}.md`.
- `state/` -- run state.
  - `conversations_index.json`: list of all known conversation IDs and fetch status.
  - `failed.json`: any conversation IDs that failed to fetch.
  - `run.log`: structured log of the run.
- `manifest.json` -- summary (counts, date range, workspace, run timestamp).

## Re-running

Run the script again with `--output-dir` pointing at this folder to resume.
Already-fetched IDs will be skipped. Use `--force-refresh` to re-fetch all,
or `--retry-failed` to retry only the failed ones.
"""
    (plan.output_dir / "README.md").write_text(txt, encoding="utf-8")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def setup_logging(
    state_dir: Path,
    *,
    verbose: bool = False,
    quiet: bool = False,
    progress_mode: bool = False,
) -> None:
    """Configure stderr console + state/run.log file handlers.

    The file handler always writes at DEBUG so the full archive is preserved
    no matter what the user passed for verbosity. Console behaviour:

      default:  INFO and above (per-fetch lines visible)
      --verbose: DEBUG (everything)
      --quiet:  INFO+structural-filter (transitions and counts only)
      --progress: WARNING (per-fetch hidden; ProgressPrinter handles updates)
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

    # Root logger captures everything; handlers filter.
    log.setLevel(logging.DEBUG)
    log.handlers.clear()

    # File handler: full DEBUG always, regardless of console mode.
    fh = logging.FileHandler(state_dir / "run.log", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    log.addHandler(fh)

    # Console handler: mode-driven.
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    if verbose:
        sh.setLevel(logging.DEBUG)
    elif quiet:
        sh.setLevel(logging.INFO)
        sh.addFilter(StructuralFilter())
    elif progress_mode:
        # Per-fetch lines suppressed; ProgressPrinter writes the live status.
        sh.setLevel(logging.WARNING)
    else:
        sh.setLevel(logging.INFO)
    log.addHandler(sh)


class ProgressPrinter:
    """Async helper: rewrite a single status line on stderr every `interval`.

    Started from runner.run() in --progress mode and cancelled at end-of-run.
    Writes via carriage-return so the line updates in place; emits a final
    newline on stop() so the user's prompt comes back clean.

    Format: `[fetched/total] level=Lx 429s/successes (rate)  ELAPSED`. Kept
    short on purpose - terminals are 80 columns by default.
    """

    def __init__(self, plan: "FetchPlan", index: list[IndexEntry], interval_sec: float = 2.0):
        self.plan = plan
        self.index = index
        self.interval = interval_sec
        self._task: asyncio.Task[None] | None = None
        self._started = time.time()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        # Newline so subsequent prompt isn't on top of the status line.
        sys.stderr.write("\n")
        sys.stderr.flush()

    async def _loop(self) -> None:
        try:
            while True:
                self._render()
                await asyncio.sleep(self.interval)
        except asyncio.CancelledError:
            self._render()
            raise

    def _render(self) -> None:
        fetched = sum(1 for e in self.index if e.fetched)
        total = len(self.index)
        if self.plan.controller is not None:
            level_name = self.plan.controller.levels[
                self.plan.controller.state.level_idx
            ].name
            n429 = self.plan.controller.state.total_429s
            ok = self.plan.controller.state.total_successes
            rate = (n429 / ok) if ok else 0.0
            ctrl = f"level={level_name} 429s={n429}/{ok}={rate:.2f}"
        else:
            ctrl = ""
        elapsed = int(time.time() - self._started)
        h, rem = divmod(elapsed, 3600)
        m, s = divmod(rem, 60)
        elapsed_str = f"{h:d}h{m:02d}m{s:02d}s"
        line = f"\r[{fetched}/{total}] {ctrl} elapsed={elapsed_str}"
        # Pad to clear leftover characters from a previous longer line.
        sys.stderr.write(line.ljust(120))
        sys.stderr.flush()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Export all ChatGPT Team conversations via the backend API.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
HOW TO GET YOUR COOKIES (the recommended way)

  Cloudflare in front of chatgpt.com requires more than just the session
  token cookie - notably cf_clearance, plus a handful of others. The easiest
  way to grab everything in one shot is to copy the entire `cookie:` request
  header from any real backend-api request:

    1. Sign in to ChatGPT Team in Chrome at https://chatgpt.com
    2. Open DevTools (F12 on Windows, Cmd+Option+I on macOS) -> Network tab
    3. Reload the page or click any conversation in the sidebar
    4. Click any request to chatgpt.com/backend-api/... in the Network list
    5. In Request Headers, find the line starting with `cookie:` and copy
       its full value (one long line, many `name=value;` pairs)
    6. Save that line to a file (e.g. .session-token.txt) and pass
       --session-token-file path/to/file

  The script auto-detects cookie-header format. It also accepts:
    - A single bare token value (one line) -> sent as the session-token cookie
    - Multiple bare lines               -> sent as chunked .0/.1 cookies
    - A JSON object {name: value, ...}  -> used verbatim

  WARNING: these cookies are equivalent to a login. Do not paste them into
  shell history (use the env var or --session-token-file). They rotate when
  you sign out or after a long idle period; on 401, get a fresh paste.
""",
    )
    # Cookie source flags (Phase 2). Adds: --cookie-source, --no-bridge,
    # --bridge-only, --bridge-port. The script automatically prefers the
    # bridge extension when reachable; --no-bridge forces the legacy
    # file-based path.
    add_cookie_source_args(p)

    p.add_argument(
        "--session-token",
        help="Cookie payload (token, cookie header, or JSON). See --help epilog.",
    )
    p.add_argument(
        "--session-token-file",
        help="Path to a file containing the cookie payload (any supported form).",
    )
    p.add_argument(
        "--output-dir",
        help="Output directory (default: ./chatgpt-export/).",
    )
    # Empirically: concurrency 4 hits sustained 429s on Team workspaces;
    # concurrency 1 with delay 800ms is the slow-but-steady sweet spot.
    p.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Parallel fetches (default 4; drop to 1 if you see lots of 429s).",
    )
    p.add_argument(
        "--delay-ms",
        type=int,
        default=200,
        help="Per-request jitter ceiling in ms (default 200; raise to 800+ on 429s).",
    )
    p.add_argument("--workspace-id", help="Explicit workspace/account ID.")
    p.add_argument(
        "--list-workspaces", action="store_true", help="List workspaces and exit."
    )
    p.add_argument(
        "--resume",
        dest="resume",
        action="store_true",
        default=True,
        help="Skip already-fetched IDs (default).",
    )
    p.add_argument(
        "--no-resume", dest="resume", action="store_false", help="Disable resume."
    )
    p.add_argument(
        "--force-refresh",
        action="store_true",
        help="Re-fetch everything, ignoring fetched flag in the index.",
    )
    p.add_argument(
        "--retry-failed",
        action="store_true",
        help="Re-fetch only IDs marked with an error in the index.",
    )
    p.add_argument(
        "--include-branches",
        action="store_true",
        help="Include edited/regenerated branches in Markdown output.",
    )
    p.add_argument(
        "--include-system",
        action="store_true",
        help="Include role:system messages in Markdown output.",
    )
    p.add_argument(
        "--include-archived",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Enumerate archived conversations alongside active ones "
            "(default: yes). Use --no-include-archived to skip them. "
            "Without archived inclusion, conversations that were once "
            "active but moved to the archive disappear from the listing "
            "and would be re-fetched as orphans on every run."
        ),
    )
    fmtgrp = p.add_mutually_exclusive_group()
    fmtgrp.add_argument(
        "--markdown-only", action="store_true", help="Skip raw JSON output."
    )
    fmtgrp.add_argument(
        "--json-only", action="store_true", help="Skip Markdown output."
    )
    p.add_argument(
        "--limit", type=int, help="Only process the first N conversations (for testing)."
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="List conversations, don't fetch each one.",
    )
    verbosity = p.add_mutually_exclusive_group()
    verbosity.add_argument(
        "--verbose", action="store_true", help="Debug-level console logging."
    )
    verbosity.add_argument(
        "--quiet",
        action="store_true",
        help=(
            "Suppress per-fetch console lines; show only state transitions, "
            "counts, errors, and the run-end summary. state/run.log keeps "
            "the full DEBUG trail."
        ),
    )
    verbosity.add_argument(
        "--progress",
        action="store_true",
        help=(
            "Single-line updating progress on stderr; suppress per-fetch logs. "
            "state/run.log keeps the full DEBUG trail."
        ),
    )
    p.add_argument(
        "--download-assets",
        action="store_true",
        help=(
            "After the runner reaches COMPLETE, download images and files "
            "referenced in conversations into ./assets/, then rewrite "
            "markdown to reference local paths. Default off; opt in when "
            "you want a complete archive."
        ),
    )
    # Hidden from --help: development-only escape hatch for exercising
    # the asset path on a partial run. Documented in
    # specs/SPEC_PHASE_C.md for anyone who needs it.
    p.add_argument(
        "--asset-test-limit",
        type=int,
        default=0,
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--progress-every-n",
        type=int,
        default=50,
        help=(
            "Write a state/progress.jsonl checkpoint every N successful fetches "
            "(subject to a 30-second floor). Default 50."
        ),
    )
    p.add_argument(
        "--auto-retry-after-hours",
        type=int,
        default=24,
        help=(
            "On startup, clear `error` on entries whose last failure was older "
            "than this many hours so they retry naturally next run. Default 24. "
            "Set 0 to disable. Does not affect HTTP 404s, which stay terminal."
        ),
    )
    p.add_argument(
        "--decay-after-successes",
        type=int,
        default=30,
        help=(
            "RateController: number of consecutive successful fetches before "
            "the level steps back by one. Default 30."
        ),
    )
    p.add_argument(
        "--rate-recency-window-min",
        type=int,
        default=360,
        help=(
            "RateController: if more than this many minutes have passed since "
            "the last 429, cold-start at L0 on next run (default 360 = 6 hours). "
            "Set 1 to force L0 reset on every run."
        ),
    )
    p.add_argument(
        "--force-rate-reset",
        action="store_true",
        help="Delete rate_controller.json before starting; cold start at L0.",
    )
    p.add_argument(
        "--stuck-after-max-sleeps",
        type=int,
        default=3,
        help=(
            "Number of consecutive 429s at the deepest cool level before the "
            "runner exits STUCK. Default 3."
        ),
    )
    return p.parse_args()


SESSION_COOKIE_NAME = "__Secure-next-auth.session-token"


_COOKIE_HEADER_RE = re.compile(r"\s*([^=;\s]+)\s*=\s*([^;]*)")


def _parse_cookie_header(text: str) -> dict[str, str]:
    """Parse a `name1=val1; name2=val2; ...` cookie header into a dict."""
    # Strip an optional leading "cookie:" / "Cookie:" prefix
    text = re.sub(r"^\s*cookie\s*:\s*", "", text, flags=re.IGNORECASE)
    cookies: dict[str, str] = {}
    for m in _COOKIE_HEADER_RE.finditer(text):
        name, val = m.group(1), m.group(2).strip()
        cookies[name] = val
    return cookies


def _parse_token_text(text: str) -> dict[str, str]:
    """Convert raw token text into a cookies dict.

    Supports these input forms:
      1. JSON object mapping cookie name -> value      -> used as-is
      2. A full `cookie:` header line (recommended)    -> all cookies parsed out
      3. A single token string (one line, no `;` `=`)  -> {NAME: value}
      4. Multiple bare-value lines (chunked token)     -> {NAME.0, NAME.1, ...}
    """
    text = text.strip()
    if not text:
        return {}

    # 1. JSON
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except json.JSONDecodeError:
            pass

    # 2. Cookie header line: contains both "=" and ";" (or starts with "cookie:")
    if re.match(r"^\s*cookie\s*:", text, flags=re.IGNORECASE) or (
        ";" in text and "=" in text
    ):
        # Collapse all whitespace/newlines so a wrapped paste still parses
        joined = re.sub(r"\s+", " ", text)
        parsed = _parse_cookie_header(joined)
        if parsed:
            return parsed

    # 3 / 4: bare token values, one per line
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) == 1:
        return {SESSION_COOKIE_NAME: lines[0]}
    return {f"{SESSION_COOKIE_NAME}.{i}": v for i, v in enumerate(lines)}


def resolve_file_path(args: argparse.Namespace) -> Path | None:
    """Determine which file the FileSource (and BridgeSource mirror) should
    use, based on --session-token-file or the conventional default.

    Returns None if no file is configured AND nothing is on the env. The
    factory in cookie_sources handles the None case (auto degrades to
    bridge-only; explicit file mode raises).
    """
    if args.session_token_file:
        return Path(args.session_token_file)
    # Conventional default the project's docs have always referred to.
    default_path = Path(".session-token.txt")
    if default_path.exists():
        return default_path
    # If the user passed --session-token inline OR set OPENAI_SESSION_TOKEN,
    # we'll handle them as separate "inline cookies" code path inside amain
    # (they pre-empt the source). The factory still gets None here.
    return None


async def load_initial_cookies(
    args: argparse.Namespace, source: CookieSource
) -> dict[str, str]:
    """Resolve the initial set of cookies for the run, in priority order:

      1. --session-token CLI inline  (highest precedence; explicit user input)
      2. OPENAI_SESSION_TOKEN env var
      3. The configured CookieSource (which already knows about both the
         bridge and the file fallback)

    The first two are kept for backwards-compat with users who scripted
    the tool before Phase 2. The CookieSource is the new path everything
    else flows through.
    """
    if args.session_token:
        cookies = _parse_token_text(args.session_token)
        log.info("Loaded cookies from --session-token (inline).")
        if not cookies:
            sys.exit("ERROR: --session-token was empty after parsing.")
        return cookies

    env = os.environ.get("OPENAI_SESSION_TOKEN")
    if env:
        cookies = _parse_token_text(env)
        log.info("Loaded cookies from OPENAI_SESSION_TOKEN env var.")
        if not cookies:
            sys.exit("ERROR: OPENAI_SESSION_TOKEN was empty after parsing.")
        return cookies

    log.info("Loading cookies via %s", source.describe())
    raw = await source.get_cookies(force_refresh=False)
    if raw is None:
        sys.exit(
            "ERROR: no cookies available from any source.\n"
            "  Either install the Cookie Bridge extension and have ChatGPT\n"
            "  open in Chrome, OR paste a fresh cookie header into\n"
            "  .session-token.txt.\n"
            "  Run `python chatgpt_export.py setup` for guided setup,\n"
            "  or `python chatgpt_export.py doctor` to diagnose."
        )
    cookies = _parse_token_text(raw)
    if not cookies:
        sys.exit("ERROR: cookies returned by source were empty after parsing.")
    return cookies


async def amain() -> int:
    args = parse_args()

    output_dir = Path(args.output_dir or "./chatgpt-export").resolve()
    state_dir = output_dir / "state"
    raw_dir = output_dir / "raw"
    md_dir = output_dir / "markdown"
    # assets_dir is materialised lazily by harvest_assets so the directory
    # is absent on runs that didn't download assets.
    assets_dir = output_dir / "assets"

    output_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    md_dir.mkdir(parents=True, exist_ok=True)

    setup_logging(
        state_dir,
        verbose=args.verbose,
        quiet=args.quiet,
        progress_mode=args.progress,
    )
    log.info("ChatGPT Export v%s starting", SCRIPT_VERSION)
    log.info("Output dir: %s", output_dir)

    # Build the cookie source (bridge + file fallback by default). The
    # source's lifecycle ties to this run; .aclose() in the finally block
    # at the bottom of amain ensures the bridge listener stops cleanly
    # whether the run ends normally, with NEED_HUMAN, or with a crash.
    file_path = resolve_file_path(args)
    cookie_source = create_cookie_source(args, file_path=file_path)
    log.info("Cookie source: %s", cookie_source.describe())

    session_cookies = await load_initial_cookies(args, cookie_source)
    log.info(
        "Loaded %d session cookie(s): %s",
        len(session_cookies),
        ", ".join(sorted(session_cookies.keys())),
    )
    auth = Auth(session_cookies=session_cookies)
    # Stash the source on auth so backend_get's 403 retry path can ask for
    # a fresh delivery without threading another argument through every
    # call site.
    auth.cookie_source = cookie_source

    started_at = datetime.now(tz=timezone.utc).isoformat()

    async with AsyncSession(impersonate="chrome124") as client:
        await refresh_access_token(client, auth)

        accounts = await fetch_accounts(client, auth)

        if args.list_workspaces:
            print_workspaces(accounts)
            return 0

        workspace = pick_workspace(accounts, args.workspace_id)
        auth.account_id = workspace.get("account_id") or workspace.get("id")
        workspace_name = workspace.get("name")
        log.info(
            "Using workspace: %s (id=%s)", workspace_name, auth.account_id
        )

        # Memories (best effort)
        memories: Any = None
        try:
            memories = await backend_get(
                client, auth, "/backend-api/memories", allow_404=True
            )
        except Exception as e:
            log.warning("Could not fetch memories: %s", e)

        # Project metadata (best effort, always fetched). One cheap call;
        # populates manifest['projects'] and the gizmo-id reverse index used
        # by the markdown renderer to surface "- Project: X" in headers.
        # Construction of the controller hasn't happened yet at this point;
        # pass None and accept that this single call doesn't show up in the
        # rate stats. It's one request - if it 429s, we'll just degrade to
        # empty projects, which is the same as a workspace without Projects.
        projects_data = await fetch_projects(client, auth, controller=None)

        # Build / load index
        index_path = state_dir / "conversations_index.json"
        existing = load_index(index_path)
        existing_by_id = {e.id: e for e in existing}

        # Construct the rate controller BEFORE listing so list pages share
        # the controller's pacing. Without this the list endpoint silently
        # drained the bucket: ~22 list pages firing in 5-10 seconds left the
        # fetch phase already throttled by request 1. See SPEC_PHASE_A.md
        # item 4. Stuck-detection is intentionally enabled for list 429s
        # too; the bucket is shared, the level should reflect that.
        if args.force_rate_reset:
            (state_dir / "rate_controller.json").unlink(missing_ok=True)
            log.info("RateController: --force-rate-reset cleared persisted state.")
        controller = RateController(
            levels=default_rate_levels(),
            decay_after_successes=args.decay_after_successes,
            recency_window_min=args.rate_recency_window_min,
            state_path=state_dir / "rate_controller.json",
            history_path=state_dir / "rate_controller.history.jsonl",
            stuck_after_max_cools=args.stuck_after_max_sleeps,
        )

        if args.retry_failed:
            if not existing:
                sys.exit("ERROR: --retry-failed requires an existing index")
            # Pick up anything with a recorded error, including terminal 404s
            # that we marked fetched=True. The user is explicitly asking us
            # to retry; honor that even if the conversation looks deleted.
            target_ids = {e.id for e in existing if e.error}
            if not target_ids:
                log.info("No failed entries to retry. Nothing to do.")
                return 0
            for e in existing:
                if e.id in target_ids:
                    e.fetched = False
                    e.error = None
            index = existing
            log.info("Retrying %d failed conversations", len(target_ids))
        else:
            log.info("Fetching conversation list...")
            list_items = await fetch_conversation_list(
                client, auth, limit_total=args.limit, controller=controller
            )
            if args.include_archived:
                archived = await fetch_conversation_list(
                    client, auth, is_archived=True, limit_total=args.limit,
                    controller=controller,
                )
                # de-dupe
                seen = {i.get("id") for i in list_items}
                for a in archived:
                    if a.get("id") not in seen:
                        list_items.append(a)
                        seen.add(a.get("id"))

            log.info("Found %d conversations in workspace", len(list_items))

            if args.limit is not None:
                list_items = list_items[: args.limit]

            new_index: list[IndexEntry] = []
            for item in list_items:
                cid = item.get("id")
                if not cid:
                    continue
                prior = existing_by_id.get(cid)
                if prior and args.resume and not args.force_refresh:
                    # carry over fetched status
                    prior.title = item.get("title") or prior.title
                    prior.update_time = item.get("update_time") or prior.update_time
                    # Phase 3 fix: a prior orphan (listed=False) that
                    # reappears in the listing is no longer an orphan.
                    # Without this reset, listed=False persisted forever
                    # and progress checkpoints' disk_only count grew
                    # monotonically, misleading the operator. See the
                    # spec for SPEC_PHASE_3_POLISH item 1.3.
                    prior.listed = True
                    new_index.append(prior)
                else:
                    new_index.append(
                        IndexEntry(
                            id=cid,
                            title=item.get("title"),
                            create_time=item.get("create_time"),
                            update_time=item.get("update_time"),
                            fetched=False,
                        )
                    )
            index = new_index

            # Re-list delta logging: the workspace listing isn't stable across
            # runs (conversations get archived, restored, deleted, created).
            # Recording the deltas makes it possible to answer "where did 400
            # conversations go?" after the fact without combing through the
            # raw JSON.
            new_ids = {e.id for e in new_index}
            old_ids = set(existing_by_id.keys())
            added = new_ids - old_ids
            removed = old_ids - new_ids
            if existing and (added or removed):
                log.info(
                    "Re-list delta: %d total (was %d); +%d added, -%d removed.",
                    len(new_ids),
                    len(old_ids),
                    len(added),
                    len(removed),
                )
                delta_path = state_dir / "list_deltas.jsonl"
                delta_path.parent.mkdir(parents=True, exist_ok=True)
                with delta_path.open("a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "ts": datetime.now(tz=timezone.utc).isoformat(),
                                "total": len(new_ids),
                                "prior_total": len(old_ids),
                                "added_count": len(added),
                                "removed_count": len(removed),
                                "removed_ids": sorted(removed),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )

        # Pass 1: Disk-vs-index reconciliation. The index is just a control
        # plane; raw/{id}.json on disk is the actual data. If a conversation
        # was fetched in a previous run but its index entry now says
        # fetched=False, trust the disk: mark it fetched, don't re-download.
        if not args.force_refresh:
            reconciled = 0
            for entry in index:
                if entry.fetched:
                    continue
                if (raw_dir / f"{entry.id}.json").exists():
                    entry.fetched = True
                    reconciled += 1
            if reconciled:
                log.info(
                    "Reconciled %d entries from raw/ on disk (no fetch needed).",
                    reconciled,
                )

            # Pass 2: orphan citizenship. Raw files whose ID is not in the
            # current listing represent real conversations that fell out of
            # the workspace listing (archived / deleted / moved out of scope)
            # but whose data we still have. Create index entries for them
            # so the manifest, search, and any future analysis includes them.
            # Mark listed=False so they're distinguishable from "currently in
            # workspace" entries and so --retry-failed doesn't churn them.
            known_ids = {e.id for e in index}
            adopted = 0
            adopt_errors = 0
            for raw_path in raw_dir.glob("*.json"):
                cid = raw_path.stem
                if cid in known_ids:
                    continue
                try:
                    data = json.loads(raw_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as e:
                    log.warning(
                        "Could not parse orphan raw/%s: %s; skipping.",
                        raw_path.name,
                        e,
                    )
                    adopt_errors += 1
                    continue
                index.append(
                    IndexEntry(
                        id=cid,
                        title=data.get("title"),
                        create_time=data.get("create_time"),
                        update_time=data.get("update_time"),
                        fetched=True,
                        listed=False,
                    )
                )
                adopted += 1
            if adopted:
                log.info(
                    "Adopted %d orphan disk file(s) into the index "
                    "(listed=False).",
                    adopted,
                )
            if adopt_errors:
                log.warning(
                    "%d orphan disk file(s) could not be parsed; left as ghosts.",
                    adopt_errors,
                )

        # Auto-retry pass: stale transient errors get a chance again next run.
        # Runs after orphan reconciliation (Pass 2) so we don't re-add cleared
        # entries to disk-only.
        cleared = apply_auto_retry(
            index, stale_error_age_sec=args.auto_retry_after_hours * 3600
        )
        if cleared:
            log.info(
                "Auto-retry: cleared `error` on %d entries last failed >%dh ago.",
                cleared,
                args.auto_retry_after_hours,
            )

        save_index(index_path, index)

        if args.dry_run:
            log.info("--dry-run: %d conversations would be fetched", len(index))
            for e in index[:20]:
                log.info("  %s  %s", e.id, e.title)
            if len(index) > 20:
                log.info("  ...and %d more", len(index) - 20)
            return 0

        write_json = not args.markdown_only
        write_md = not args.json_only

        # Controller was already constructed before listing (see comment up there).

        if args.concurrency > 1:
            log.warning(
                "--concurrency=%d ignored: runner is single-worker. "
                "Multi-worker mode is unimplemented; throttled servers "
                "didn't benefit from parallelism in earlier tests.",
                args.concurrency,
            )

        plan = FetchPlan(
            output_dir=output_dir,
            raw_dir=raw_dir,
            md_dir=md_dir,
            state_dir=state_dir,
            assets_dir=assets_dir,
            write_json=write_json,
            write_md=write_md,
            include_system=args.include_system,
            include_branches=args.include_branches,
            workspace_name=workspace_name,
            delay_ms=args.delay_ms,
            concurrency=args.concurrency,
            controller=controller,
            progress_every_n=args.progress_every_n,
            projects=projects_data.get("projects", {}),
            projects_by_gizmo_id=projects_data.get("_index_by_gizmo_id", {}),
        )

        todo_count = sum(1 for e in index if not e.fetched)
        skipped = len(index) - todo_count
        log.info(
            "To fetch: %d (skipping %d already fetched)", todo_count, skipped
        )

        index_lock = asyncio.Lock()

        # The Runner is now a thin loop: keep fetching until done or
        # terminal. All pacing is delegated to the controller.
        runner = Runner(
            client=client,
            auth=auth,
            plan=plan,
            index=index,
            index_path=index_path,
            index_lock=index_lock,
            state_dir=state_dir,
        )
        # In --progress mode, spawn a status-line printer that overwrites a
        # single stderr line every 2s. The runner's per-fetch logs are
        # suppressed by setup_logging; this fills the gap.
        progress_printer = (
            ProgressPrinter(plan, index) if args.progress else None
        )
        if progress_printer is not None:
            progress_printer.start()
        try:
            await runner.run()
        finally:
            if progress_printer is not None:
                await progress_printer.stop()

        # Asset harvest sequencing rule: text-first, assets-second.
        #
        # The default behaviour (--download-assets) is to harvest assets ONLY
        # after the runner reaches COMPLETE. This honours the user's stated
        # priority - finish the conversation text before spending time and
        # rate-limit budget on images.
        #
        # The exception is --asset-test-limit N, a development-mode escape
        # hatch that downloads at most N assets even on a partial run. This
        # exists so the asset code path can be exercised and refined during
        # a long text fetch, without committing to a full asset harvest.
        # Reach for it during validation; never use it for production runs.
        asset_summary: dict[str, int] | None = None
        runner_state = runner.data.state
        if args.asset_test_limit and args.asset_test_limit > 0:
            log.info(
                "Asset harvest: --asset-test-limit=%d engaged (validation mode).",
                args.asset_test_limit,
                extra={"structural": True},
            )
            try:
                asset_summary = await harvest_assets(
                    client, auth, plan, index, limit=args.asset_test_limit
                )
            except AuthError:
                raise
            except Exception as e:
                log.warning("Asset test harvest failed (%s); continuing.", e)
        elif args.download_assets and runner_state == RunnerState.COMPLETE.value:
            log.info(
                "Asset harvest: runner is COMPLETE, downloading assets...",
                extra={"structural": True},
            )
            try:
                asset_summary = await harvest_assets(client, auth, plan, index)
            except AuthError:
                raise
            except Exception as e:
                log.warning("Asset harvest failed (%s); continuing.", e)
        elif args.download_assets:
            log.info(
                "Asset harvest skipped: runner state is %s (not COMPLETE). "
                "Re-run after text completes to download assets.",
                runner_state,
                extra={"structural": True},
            )

        finished_at = datetime.now(tz=timezone.utc).isoformat()
        atomic_write_json(state_dir / "failed.json", plan.failed)
        # Final progress checkpoint regardless of counter, so the JSONL trail
        # ends at terminal state.
        write_progress_checkpoint(plan, index)
        write_manifest(
            plan, workspace, auth, index, memories,
            started_at, finished_at,
            runner_state=runner.data.state,
            asset_summary=asset_summary,
        )
        write_output_readme(plan)

        log.info("RateController final state: %s", controller.summary())
        log.info(
            "Runner final state: %s (stuck_reason=%s)",
            runner.data.state,
            runner.data.stuck_reason,
        )

    # Release the cookie source's resources (bridge listener, etc.). Done
    # outside the AsyncSession context so the listener stops cleanly even
    # if the runner exited early.
    try:
        await cookie_source.aclose()
    except Exception as e:
        log.warning("CookieSource.aclose raised: %s", e)

    fetched_count = sum(1 for e in index if e.fetched)
    failed_count = sum(1 for e in index if e.error)
    disk_only_count = sum(1 for e in index if e.fetched and not e.listed)
    runner_state = runner.data.state

    print()
    print(f"Runner final state: {runner_state}")
    if disk_only_count:
        print(
            f"Fetched: {fetched_count} / {len(index)} conversations "
            f"(+ {disk_only_count} disk-only, no longer in workspace listing)"
        )
    else:
        print(f"Fetched: {fetched_count} / {len(index)} conversations")
    print(f"Skipped (already fetched): {skipped}")
    print(f"Failed: {failed_count}")
    if failed_count:
        # Show only the first 5 to keep stdout sane on big runs.
        for e in [e for e in index if e.error][:5]:
            print(f"  - {e.id}: {e.error}")
        if failed_count > 5:
            print(f"  ... and {failed_count - 5} more (see state/failed.json)")
    print(f"Output: {output_dir}")

    if runner_state == RunnerState.NEED_HUMAN.value:
        print()
        print("ACTION REQUIRED: refresh .session-token.txt with a current "
              "cookie header (see README), then re-run the same command.")
        print(f"Reason: {runner.data.stuck_reason}")
        return 2
    if runner_state == RunnerState.STUCK.value:
        print()
        print("STUCK: server is sustaining heavy throttling and probes "
              "haven't recovered. Try again later, or check OpenAI status.")
        print(f"Reason: {runner.data.stuck_reason}")
        return 3
    if runner_state == RunnerState.COMPLETE.value:
        return 0
    # Any other state (e.g. someone Ctrl+C'd mid-sleep): leave as success-ish
    # if we have no fetch failures. Resume picks up cleanly.
    return 1 if failed_count else 0


async def _run_setup() -> int:
    """Interactive first-run walkthrough.

    Three steps:
      1. Choose a cookie method (extension or manual paste).
      2. Walk the user through installation.
      3. Verify the choice with a real auth attempt.

    Returns 0 on success, 2 if the user aborted, 1 on verification failure.
    """
    print()
    print("=" * 64)
    print(" ChatGPT Export -- setup")
    print("=" * 64)
    print()
    print("This walkthrough configures cookie acquisition. ~5 minutes.")
    print()
    print("Step 1 of 3 -- choose a cookie method")
    print()
    print("  [1] Browser extension (recommended)")
    print("       Install once, never paste cookies again.")
    print("       Reads cookies automatically from your normal Chrome.")
    print("       Requires enabling Chrome's Developer mode (one toggle).")
    print()
    print("  [2] Manual paste")
    print("       No extension to install.")
    print("       You paste a cookie header into a file every 15-60 min.")
    print("       Best for one-off small exports or locked-down Chromes.")
    print()
    while True:
        choice = input("Pick 1 or 2 (or 'q' to quit): ").strip().lower()
        if choice in {"q", "quit", "exit"}:
            print("Setup cancelled.")
            return 2
        if choice in {"1", "2"}:
            break
        print("Please enter 1, 2, or q.")

    if choice == "1":
        return await _setup_extension()
    return await _setup_manual()


async def _setup_extension() -> int:
    """Walk through Cookie Bridge extension install + verify."""
    here = Path(__file__).resolve().parent
    ext_path = here / "chrome-cookie-bridge"
    print()
    print("Step 2 of 3 -- install the extension")
    print()
    print("  1. Open chrome://extensions/ in Chrome")
    print("  2. Toggle 'Developer mode' on (top-right)")
    print("  3. Click 'Load unpacked'")
    print("  4. Select this folder:")
    print(f"       {ext_path}")
    print("  5. The extension appears with a green icon. Pin it for easy access.")
    print("  6. Make sure ChatGPT is open in a Chrome tab and you're signed in.")
    print()
    input("Press Enter when done...")

    print()
    print("Step 3 of 3 -- verify")
    print()

    # Set up a transient BridgeSource and ask for cookies.
    from cookie_sources import BridgeSource
    src = BridgeSource(first_delivery_timeout_sec=60)
    try:
        await src.start()
        print("  Bridge listener started on 127.0.0.1:47821.")
        print("  Asking the extension for cookies (up to 60 seconds)...")
        cookies = await src.get_cookies()
        if cookies is None:
            print()
            print("  [FAIL]No cookies received within 60 seconds.")
            print()
            print("  Things to check:")
            print("    - Is the extension enabled in chrome://extensions/?")
            print("    - Is chatgpt.com open in Chrome?")
            print("    - Are you signed in to ChatGPT?")
            print("    - Click the extension's popup -- does it say 'reachable'?")
            print()
            print("  You can re-run `python chatgpt_export.py setup` after fixing.")
            return 1
        cookie_count = cookies.count("=")
        print(f"  [OK]  Extension delivered {cookie_count} cookies, {len(cookies)} bytes.")
    finally:
        await src.aclose()

    # Quick auth check.
    parsed = _parse_token_text(cookies)
    if not parsed:
        print("  [FAIL]Cookies returned by extension were empty after parsing.")
        return 1
    auth = Auth(session_cookies=parsed)
    async with AsyncSession(impersonate="chrome124") as client:
        try:
            await refresh_access_token(client, auth)
        except AuthError as e:
            print(f"  [FAIL]Authentication failed: {e}")
            return 1
        print(f"  [OK]  Authenticated as {auth.user_email}")
    print()
    print("Setup complete. You can now run an export:")
    print("  python chatgpt_export.py")
    print()
    print("If cookies expire mid-run, the extension delivers fresh ones")
    print("automatically. No paste required.")
    return 0


async def _setup_manual() -> int:
    """Walk through manual-paste setup + verify .session-token.txt."""
    print()
    print("Step 2 of 3 -- paste your cookie header")
    print()
    print("  1. Open chatgpt.com in Chrome (signed in)")
    print("  2. F12 -> Network tab")
    print("  3. Reload the page (Ctrl+R)")
    print("  4. Click any row whose URL contains 'backend-api'")
    print("  5. Right-click the row -> Copy -> Copy as cURL (bash)")
    print("     OR: Headers tab -> right-click 'cookie:' value -> Copy value")
    print("  6. Save the value (just the cookie header line) into:")
    print(f"       {Path('.session-token.txt').resolve()}")
    print()
    input("Press Enter when the file is saved...")

    path = Path(".session-token.txt")
    if not path.exists():
        print(f"  [FAIL]{path} not found. Save the file and re-run setup.")
        return 1

    text = path.read_text(encoding="utf-8").strip()
    if not text:
        print(f"  [FAIL]{path} is empty.")
        return 1

    parsed = _parse_token_text(text)
    if not parsed:
        print(f"  [FAIL]{path} doesn't look like a valid cookie header.")
        return 1

    print()
    print("Step 3 of 3 -- verify")
    print()
    auth = Auth(session_cookies=parsed)
    async with AsyncSession(impersonate="chrome124") as client:
        try:
            await refresh_access_token(client, auth)
        except AuthError as e:
            print(f"  [FAIL]Authentication failed: {e}")
            print()
            print("  Likely causes: cookies are stale or incomplete.")
            print("  Re-grab the full cookie header from a FRESH backend-api request.")
            return 1
        print(f"  [OK]  Authenticated as {auth.user_email}")
    print()
    print(f"Setup complete. You can now run an export:")
    print(f"  python chatgpt_export.py")
    print()
    print(f"When cookies expire (every 15-60 min), the script will exit")
    print(f"with code 2 and ask you to refresh {path}. To skip the paste")
    print(f"loop entirely, install the bridge extension via")
    print(f"  python chatgpt_export.py setup")
    print(f"and pick option 1.")
    return 0


async def _run_doctor() -> int:
    """Diagnostic: report cookie sources, auth, and recent activity."""
    from bridge_server import is_port_free, DEFAULT_BRIDGE_PORT
    from cookie_sources import BridgeSource

    print()
    print("ChatGPT Export doctor")
    print("=" * 64)
    print()
    print("Environment")
    print(f"  [OK]   Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    try:
        import curl_cffi
        print(f"  [OK]   curl_cffi {curl_cffi.__version__}")
    except ImportError:
        print(f"  [FAIL] curl_cffi not installed (required)")
        return 1
    print()

    print("Cookie sources")
    # Check bridge port availability.
    if is_port_free(DEFAULT_BRIDGE_PORT):
        print(f"  [OK]   Bridge port {DEFAULT_BRIDGE_PORT}: free (would bind on next run)")
    else:
        print(
            f"  [WARN] Bridge port {DEFAULT_BRIDGE_PORT}: in use "
            f"(another process bound it; --bridge-port to override)"
        )

    # Probe the extension by starting a transient bridge and asking once.
    print(f"     Probing extension (10 second timeout)...")
    src = BridgeSource(first_delivery_timeout_sec=10)
    try:
        await src.start()
        cookies = await src.get_cookies()
        if cookies:
            count = cookies.count("=")
            print(f"  [OK]   Extension delivered {count} cookies via bridge")
            ext_ok = True
            ext_cookies = cookies
        else:
            print(f"  [WARN] Extension did not respond. Either not installed,")
            print(f"     not enabled, or Chrome has no chatgpt.com session.")
            ext_ok = False
            ext_cookies = None
    except OSError as e:
        print(f"  [WARN] Could not start bridge: {e}")
        ext_ok = False
        ext_cookies = None
    finally:
        await src.aclose()

    # Check .session-token.txt
    file_path = Path(".session-token.txt")
    if file_path.exists():
        text = file_path.read_text(encoding="utf-8").strip()
        if text:
            parsed = _parse_token_text(text)
            if parsed:
                # Try to extract cf_clearance age
                cf_age_min = None
                cf = parsed.get("cf_clearance", "")
                m = re.search(r"-(\d{10})-", cf)
                if m:
                    cf_age_min = (time.time() - int(m.group(1))) / 60.0
                if cf_age_min is None:
                    print(f"  [OK]   {file_path}: present, {len(parsed)} cookies")
                elif cf_age_min < 30:
                    print(f"  [OK]   {file_path}: present, cf_clearance is {cf_age_min:.1f} min old")
                else:
                    print(f"  [WARN] {file_path}: present, cf_clearance is {cf_age_min:.1f} min old (likely expired)")
            else:
                print(f"  [FAIL] {file_path}: present but unparseable")
        else:
            print(f"  [FAIL] {file_path}: empty")
    else:
        print(f"  [   ]  {file_path}: not present")
    print()

    # Auth check using whichever source has cookies.
    print("Authentication")
    cookie_text = ext_cookies or (file_path.read_text(encoding="utf-8") if file_path.exists() else None)
    if not cookie_text:
        print("  [FAIL] No cookies available from any source. Run `setup` to configure.")
        return 1
    parsed = _parse_token_text(cookie_text)
    auth = Auth(session_cookies=parsed)
    async with AsyncSession(impersonate="chrome124") as client:
        try:
            await refresh_access_token(client, auth)
            print(f"  [OK]   /api/auth/session: authenticated as {auth.user_email}")
        except AuthError as e:
            print(f"  [FAIL] Authentication failed: {e}")
            return 1
    print()
    print("Recommendation:")
    if ext_ok:
        print("  Extension is working. Run an export with no flags:")
        print("    python chatgpt_export.py")
    else:
        print("  Extension not reachable, but file fallback works.")
        print("  To stop pasting, install the extension via `setup`.")
    return 0


def main() -> None:
    # Subcommand routing happens BEFORE argparse so setup/doctor don't
    # require --session-token-file or other flags. argparse subparsers
    # would also work but require restructuring the existing flat parser.
    if len(sys.argv) >= 2 and sys.argv[1] == "setup":
        try:
            rc = asyncio.run(_run_setup())
        except KeyboardInterrupt:
            print()
            rc = 130
        sys.exit(rc)
    if len(sys.argv) >= 2 and sys.argv[1] == "doctor":
        try:
            rc = asyncio.run(_run_doctor())
        except KeyboardInterrupt:
            print()
            rc = 130
        sys.exit(rc)

    # Normal export flow.
    try:
        rc = asyncio.run(amain())
    except KeyboardInterrupt:
        log.warning("Interrupted by user")
        rc = 130
    except AuthError as e:
        # Auth failures during early startup (before the runner exists)
        # land here. Tell the user the cheapest diagnosis first (doctor),
        # then the reconfiguration path (setup), then the fallback paste.
        print()
        print(f"ACTION REQUIRED: {e}")
        print()
        print("Diagnose:")
        print("  python chatgpt_export.py doctor")
        print()
        print("Reconfigure cookies (interactive walkthrough):")
        print("  python chatgpt_export.py setup")
        print()
        print(
            "If you already use manual paste, refresh .session-token.txt "
            "with a current cookie header and re-run."
        )
        rc = 2
    sys.exit(rc)


if __name__ == "__main__":
    main()
