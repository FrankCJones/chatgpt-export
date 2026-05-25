"""Pluggable cookie sources for chatgpt_export.py.

Why this module exists
----------------------
The export script needs chatgpt.com cookies. It used to fetch them from
exactly one place: a hand-pasted .session-token.txt. As of Phase 2 it has
two real options (Cookie Bridge extension, manual paste) and may have more
later (e.g. Playwright-CDP, a future Web Store extension push channel).

Rather than hard-code "try the bridge, then try the file" everywhere, we
abstract behind a single CookieSource interface. The auth flow asks one
object for cookies; that object knows whether to talk to the bridge, read
the file, or compose multiple sources in a fallback chain.

Design constraints baked into this interface
--------------------------------------------
1. Must support `force_refresh=True` so the 403 retry path can ask for
   a fresh delivery instead of using cached state.
2. Must return None (not raise) on routine "no cookies available". This
   makes TieredSource's fallback logic clean.
3. Must be async because BridgeSource awaits an HTTP delivery; sync would
   block the asyncio event loop.
4. Must be testable without real network or browser. Each implementation
   has a unit test that runs in <100ms.

What you do NOT find here
-------------------------
- HTTP request mechanics for the bridge: see bridge_server.py
- Cookie parsing into the auth's cookie jar: see _parse_token_text in
  chatgpt_export.py (kept there for tight coupling with Auth)
- The decision to write fresh cookies to disk: handled by BridgeSource
  as a side-effect, so that subsequent runs without the extension still
  have a recent fallback to use
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path
from typing import Any, Protocol

from bridge_server import BridgeServer, DEFAULT_BRIDGE_PORT, is_port_free

log = logging.getLogger("chatgpt_export")


# ---------------------------------------------------------------------------
# Interface
# ---------------------------------------------------------------------------


class CookieSource(Protocol):
    """A source of chatgpt.com session cookies.

    Implementations may block during get_cookies (waiting for an extension
    delivery is normal), but must respect the wall-clock budget and return
    None on timeout rather than raising.
    """

    async def get_cookies(
        self, *, force_refresh: bool = False
    ) -> str | None:
        """Return a cookie header string ('name=value; name=value; ...') or
        None if cookies are not currently available.

        force_refresh=True asks the source to fetch new cookies even if it
        could return cached ones. Implementations that have no concept of
        caching may treat this as a no-op.
        """
        ...

    def describe(self) -> str:
        """Human-readable identifier for logs and the doctor command."""
        ...

    async def aclose(self) -> None:
        """Release any resources (server sockets, threads). Idempotent."""
        ...


# ---------------------------------------------------------------------------
# Implementation: FileSource (the pre-Phase-2 path)
# ---------------------------------------------------------------------------


class FileSource:
    """Reads cookies from a .session-token.txt file (or any file path).

    This is the pre-Phase-2 production behavior, preserved as a fallback.
    Single-shot; force_refresh is a no-op (the file is the file).
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    async def get_cookies(
        self, *, force_refresh: bool = False
    ) -> str | None:
        if not self.path.exists():
            return None
        try:
            text = self.path.read_text(encoding="utf-8").strip()
        except OSError as e:
            log.warning("FileSource: could not read %s: %s", self.path, e)
            return None
        if not text:
            return None
        # The file may contain a raw cookie header, a cURL paste, or a JSON
        # cookies dict. The export script's _parse_token_text handles all
        # three; here we just return the raw bytes and let the parser sort
        # them. This keeps FileSource trivial and the parsing logic in one
        # place.
        return text

    def describe(self) -> str:
        return f"FileSource({self.path})"

    async def aclose(self) -> None:
        # Nothing to clean up.
        pass


# ---------------------------------------------------------------------------
# Implementation: BridgeSource (the new path)
# ---------------------------------------------------------------------------


class BridgeSource:
    """A CookieSource backed by the chrome-cookie-bridge extension.

    Owns a BridgeServer instance for the lifetime of this object: starts
    the listener on construction (via start()), stops it on aclose().
    Calls request_cookies() to ask the extension to push fresh values.

    Side-effect: every successful delivery is mirrored to a file path,
    typically .session-token.txt. This means a future run that doesn't
    have the extension installed still has a recent paste to fall back to.
    Atomicity is provided by writing to a temp + rename.

    Invariants:
      - Exactly one BridgeSource per process (the bridge port is fixed).
      - get_cookies() is the only method that flips need_cookies on the
        underlying server; nothing else writes that flag.
      - get_cookies(force_refresh=False) does NOT cache; this layer is
        unconditional. The caller (auth flow) decides whether to ask.
    """

    def __init__(
        self,
        *,
        port: int = DEFAULT_BRIDGE_PORT,
        first_delivery_timeout_sec: float = 35.0,
        refresh_timeout_sec: float = 90.0,
        mirror_file: Path | None = None,
    ) -> None:
        self._server = BridgeServer(port=port)
        self._first_timeout = first_delivery_timeout_sec
        self._refresh_timeout = refresh_timeout_sec
        self._mirror_file = mirror_file
        self._started = False
        # Phase 3 (3.5): mirror writes are serialised. Two concurrent
        # get_cookies(force_refresh=True) calls (rare but possible during
        # a 401 storm) would otherwise race on the .session-token.txt
        # write. The atomic-rename below is filesystem-safe but the
        # last-writer-wins outcome could be the older cookie set,
        # depending on scheduling.
        self._mirror_lock = asyncio.Lock()

    async def start(self) -> None:
        """Bind the listener. Idempotent."""
        if self._started:
            return
        await self._server.start()
        self._started = True

    async def get_cookies(
        self, *, force_refresh: bool = False
    ) -> str | None:
        if not self._started:
            await self.start()
        # Different timeout budgets for first delivery vs mid-run refresh.
        # Mid-run, the user probably needs to click a Cloudflare checkbox,
        # which takes longer than the typical 30s alarm cycle.
        timeout = self._refresh_timeout if force_refresh else self._first_timeout
        log.info(
            "BridgeSource: asking extension for cookies "
            "(timeout %.0fs, force_refresh=%s)",
            timeout, force_refresh,
        )
        cookie_header = await self._server.request_cookies(timeout_sec=timeout)
        if cookie_header is None:
            log.warning(
                "BridgeSource: no delivery within %.0f seconds. "
                "Is the extension installed and Chrome open?",
                timeout,
            )
            return None
        log.info(
            "BridgeSource: delivered %d bytes / %d cookies",
            len(cookie_header),
            cookie_header.count("=") if cookie_header else 0,
        )
        # Mirror to disk so a future run without the extension still has a
        # recent fallback. Atomic write under a lock: never leave a half-
        # written file, never lose a write to a concurrent caller.
        if self._mirror_file is not None:
            async with self._mirror_lock:
                self._mirror_atomic(cookie_header)
        return cookie_header

    def _mirror_atomic(self, text: str) -> None:
        # Caller holds self._mirror_lock. The lock + atomic rename means
        # callers see either the old file or the new file, never a
        # half-written one, even under concurrent get_cookies invocations.
        try:
            tmp = self._mirror_file.with_suffix(self._mirror_file.suffix + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(self._mirror_file)
            log.debug("BridgeSource: mirrored %d bytes to %s", len(text), self._mirror_file)
        except OSError as e:
            log.warning("BridgeSource: could not mirror to %s: %s", self._mirror_file, e)

    def describe(self) -> str:
        return f"BridgeSource(port={self._server.port})"

    async def aclose(self) -> None:
        if self._started:
            await self._server.stop()
            self._started = False

    def status(self) -> dict[str, Any]:
        """Diagnostic snapshot used by the doctor command."""
        return self._server.status()


# ---------------------------------------------------------------------------
# Implementation: TieredSource (composition)
# ---------------------------------------------------------------------------


class TieredSource:
    """Tries `primary` first; falls through to `fallback` if primary returns
    None. Forwards force_refresh to whichever is asked.

    Used to express "prefer the extension; fall back to the file" without
    putting that logic into the export script's auth flow.
    """

    def __init__(self, primary: CookieSource, fallback: CookieSource) -> None:
        self.primary = primary
        self.fallback = fallback

    async def get_cookies(
        self, *, force_refresh: bool = False
    ) -> str | None:
        primary_result = await self.primary.get_cookies(
            force_refresh=force_refresh
        )
        if primary_result is not None:
            return primary_result
        log.info(
            "TieredSource: primary (%s) returned None, trying fallback (%s)",
            self.primary.describe(),
            self.fallback.describe(),
        )
        return await self.fallback.get_cookies(force_refresh=force_refresh)

    def describe(self) -> str:
        return (
            f"TieredSource(primary={self.primary.describe()}, "
            f"fallback={self.fallback.describe()})"
        )

    async def aclose(self) -> None:
        # Close in construction order so the primary's resources release
        # first (matters mostly for the bridge listener).
        await self.primary.aclose()
        await self.fallback.aclose()


# ---------------------------------------------------------------------------
# Factory: turn CLI args into a working CookieSource
# ---------------------------------------------------------------------------


# Symbolic mode names; --cookie-source values.
MODE_AUTO = "auto"      # bridge first, file fallback (default)
MODE_BRIDGE = "bridge"  # bridge only; no fallback
MODE_FILE = "file"      # file only; no bridge listener


def create_from_args(
    args: argparse.Namespace,
    *,
    file_path: Path | None,
) -> CookieSource:
    """Build the right CookieSource based on CLI arguments.

    `file_path` is the path the FileSource and the BridgeSource's mirror
    write should use. None disables both. Typically the same .session-token.txt
    the user has been pasting into.

    The returned source has been *constructed* but not necessarily started;
    callers should be prepared to await its first get_cookies (which starts
    the listener as needed) or call .start() / .aclose() explicitly via the
    helper context-manager wrappers.
    """
    mode = (getattr(args, "cookie_source", MODE_AUTO) or MODE_AUTO).lower()

    # Aliases: --no-bridge / --bridge-only override --cookie-source for the
    # common cases. The flag form is kept for users who want explicit control;
    # the aliases are for muscle memory.
    if getattr(args, "no_bridge", False):
        mode = MODE_FILE
    if getattr(args, "bridge_only", False):
        mode = MODE_BRIDGE

    bridge_port = getattr(args, "bridge_port", DEFAULT_BRIDGE_PORT)
    # --no-mirror-cookies (Phase 3): disable the BridgeSource's "write
    # fresh cookies to .session-token.txt" side-effect. For users on
    # shared / multi-user machines who don't want cookies in a plaintext
    # file. Cookies still flow in-memory; only the mirror is suppressed.
    no_mirror = getattr(args, "no_mirror_cookies", False)
    bridge_mirror_path = None if no_mirror else file_path

    if mode == MODE_FILE:
        if file_path is None:
            raise ValueError(
                "--cookie-source=file but no file path resolved. "
                "Pass --session-token-file PATH or set OPENAI_SESSION_TOKEN."
            )
        return FileSource(file_path)

    if mode == MODE_BRIDGE:
        return BridgeSource(port=bridge_port, mirror_file=bridge_mirror_path)

    # MODE_AUTO: bridge primary, file fallback.
    primary = BridgeSource(port=bridge_port, mirror_file=bridge_mirror_path)
    if file_path is None:
        # No fallback configured; auto degrades to bridge-only.
        return primary
    return TieredSource(primary=primary, fallback=FileSource(file_path))


def add_cli_args(parser: argparse.ArgumentParser) -> None:
    """Register the cookie-source CLI flags on the given parser. Single
    place to keep flag names and help text in sync between the main parser
    and the subcommand parsers."""
    parser.add_argument(
        "--cookie-source",
        choices=(MODE_AUTO, MODE_BRIDGE, MODE_FILE),
        default=MODE_AUTO,
        help=(
            "Where to read cookies from. 'auto' (default): try the bridge "
            "extension first, fall back to --session-token-file. "
            "'bridge': require the extension; no file fallback. "
            "'file': skip the bridge entirely."
        ),
    )
    parser.add_argument(
        "--no-bridge",
        action="store_true",
        help="Alias for --cookie-source=file. Skip the bridge listener.",
    )
    parser.add_argument(
        "--bridge-only",
        action="store_true",
        help=(
            "Alias for --cookie-source=bridge. Refuse to fall back to a "
            "(possibly stale) cookie file."
        ),
    )
    parser.add_argument(
        "--bridge-port",
        type=int,
        default=DEFAULT_BRIDGE_PORT,
        help=(
            f"Port the bridge listener binds on 127.0.0.1. Default "
            f"{DEFAULT_BRIDGE_PORT}. Override if another local tool uses it."
        ),
    )
    parser.add_argument(
        "--no-mirror-cookies",
        action="store_true",
        help=(
            "Don't write bridge-delivered cookies to .session-token.txt. "
            "Cookies are still used in-memory for the run; they just "
            "aren't persisted as a fallback for future runs without the "
            "extension. Use on shared / multi-user machines where "
            "cookies in a plaintext file would be a concern."
        ),
    )
