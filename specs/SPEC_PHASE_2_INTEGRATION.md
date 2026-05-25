# Phase 2 Integration. Cookie Acquisition & User Setup

**Status:** Proposed
**Scope:** Wire the Cookie Bridge extension (Phase 1, validated) into `chatgpt_export.py`. Replace the current single-source cookie loader with a tiered `CookieSource` abstraction that prefers the extension and falls through to manual paste. Add an interactive `setup` walkthrough and a `doctor` diagnostic. Rewrite operator-facing documentation. Decommission paths we explored but won't ship (Playwright, Chrome MCP overlay, debug-port CDP).
**Predecessors:** [SPEC_COOKIE_BRIDGE.md](SPEC_COOKIE_BRIDGE.md), [SPEC_PHASE_C.md](SPEC_PHASE_C.md), [SPEC_PHASE_B.md](SPEC_PHASE_B.md), [SPEC_PHASE_A.md](SPEC_PHASE_A.md)
**Stops production?** Yes. This is a code change to the production export script and requires a stop-build-restart cycle.

---

## TL;DR

The extension works (Phase 1 proved it). This phase makes the production export script use it: an in-process localhost listener accepts cookie deliveries from the extension, the script's auth flow asks the listener for fresh cookies on startup and on every 403, and falls back to `.session-token.txt` only if the extension isn't available. New `setup` and `doctor` subcommands give operators a guided first-time experience and a single command to diagnose problems. README and a new QUICK_START.md are written so a fresh user can get to a working export in under five minutes.

After Phase 2 lands, the *existing* manual-paste path keeps working unchanged; users who install the extension get auto-refresh; nobody has to choose anything until they decide they want to.

---

## Goals (Phase 2)

In priority order:

1. **The extension becomes the default cookie path.** When installed, cookies arrive automatically; the operator never pastes mid-run.
2. **Backwards compat with manual paste.** Users without the extension keep working exactly as today.
3. **Clear, opinionated documentation.** A fresh reader picks the right cookie method in under 60 seconds via the README's new "Choose a cookie method" section.
4. **First-run guided setup.** The `setup` subcommand walks new operators through their first run end-to-end, validates their choice, and tells them what to do next.
5. **One-command diagnosis.** `doctor` reports the state of every cookie source and authentication step in plain language.
6. **Senior-dev maintainability.** Module-level docstrings explain *why*, public APIs typed and documented, abstractions tested at their boundaries, decommissioned exploration code marked as such with rationale.

## Non-goals

- Web Store distribution of the extension. Stays local; install via "Load unpacked".
- A GUI installer. Setup is a CLI walkthrough.
- Multi-workspace support beyond what already exists.
- Removing the manual-paste fallback. It's the floor; non-negotiable.
- Removing exploration code (Playwright test, MCP overlay JS). They stay as artifacts but get archived out of the operator path.

## What this spec is NOT

It is not a Phase 1 redo. The extension code in `chrome-cookie-bridge/` is already validated end-to-end and remains unchanged this phase except for one possible host_permissions tweak if testing surfaces missing cookies. The HTTP protocol between extension and Python (`/need-cookies`, `/cookies`) is locked.

---

## Architecture

### Component layout after Phase 2

```
projects/ChatGPT Export/
├── chatgpt_export.py          # production script -- gets a CookieSource refactor
├── chatgpt_search.py          # unchanged
├── cookie_sources.py               # NEW -- CookieSource abstraction
├── bridge_server.py                # NEW -- localhost listener inside the export process
├── chrome-cookie-bridge/           # unchanged from Phase 1
├── tests/
│   ├── test_phase_a.py             # unchanged
│   ├── test_phase_b.py             # unchanged
│   ├── test_phase_c.py             # unchanged
│   ├── test_rate_controller.py     # unchanged
│   ├── test_cookie_sources.py      # NEW -- ~12 tests
│   └── test_bridge_server.py       # NEW -- ~6 tests
├── specs/                           # NEW -- archive operator-irrelevant specs
│   ├── SPEC_AUTONOMOUS_RUNNER.md
│   ├── SPEC_RUNNER_FIXES.md
│   ├── SPEC_RATE_CONTROLLER.md
│   ├── SPEC_PHASE_A.md
│   ├── SPEC_PHASE_B.md
│   ├── SPEC_PHASE_C.md
│   ├── SPEC_COOKIE_BRIDGE.md
│   └── SPEC_PHASE_2_INTEGRATION.md  # this file moves here after acceptance
├── exploration/                     # NEW -- artifacts we explored but didn't ship
│   ├── README.md                    # explains why these are here, not the path
│   ├── test_playwright_cookies.py   # moved from project root
│   └── chrome-mcp-overlay-snippet.js # extracted from the chat history; kept for reference
├── README.md                        # rewritten -- operator-onboarding-first
├── QUICK_START.md                   # NEW -- linear path from zero to first export
├── STATUS.md                        # updated with the new resume command
├── HANDOFF.md                       # unchanged
├── IMPROVEMENT_PLAN.md              # updated to reflect what's shipped
├── pytest.ini                       # unchanged
├── requirements.txt                 # unchanged (no new runtime deps)
└── ...
```

Three principles in the layout:

- **Operator path is at the top.** README, QUICK_START, STATUS. Anything an operator needs is easy to find.
- **Architecture artifacts are archived in `specs/`.** Out of the way, but auditable.
- **Exploration is preserved in `exploration/`.** With a `README.md` that explains "we tried these; here's why we didn't ship them; the production path is the extension."

### Runtime data flow at startup

```
chatgpt_export.py starts
        │
        v
  argparse / setup_logging / output dirs
        │
        v
  CookieSource.create_from_args(args)
        │
        ├── default: TieredSource(
        │     primary = BridgeSource(port=47821),
        │     fallback = FileSource(".session-token.txt"),
        │   )
        ├── --no-bridge: FileSource only
        └── --bridge-only: BridgeSource only
        │
        v
  source.get_cookies(force_refresh=False)
        │
        ├── BridgeSource tries:
        │     - if bridge listener is up and need=true: wait up to 35s for delivery
        │     - if extension delivers: parse, return cookies, write to disk as side-effect
        │     - if no delivery in window: return None
        ├── FileSource tries:
        │     - read .session-token.txt
        │     - parse, return cookies (or None if absent)
        └── TieredSource: primary's None → try fallback
        │
        v
  if no source returned cookies:
      raise NEED_HUMAN with method-specific guidance
```

### Runtime data flow on 403 mid-run

The same `CookieSource` instance handles refresh:

```
backend_get sees 403 with Cloudflare body
        │
        v
  source.get_cookies(force_refresh=True)
        │
        v
  BridgeSource:
        ├── set need_cookies = true on the listener
        ├── wait up to 90s for the extension to push
        ├── on push: validate, return new cookies
        └── on timeout: return None
        │
        v
  if got cookies:
      Auth.session_cookies = new cookies; backend_get retries
  else:
      AuthError → NEED_HUMAN with method-specific message
```

The runner state machine is unchanged; only the cookie-fetch step inside `backend_get` and `refresh_access_token` consults the source.

### The localhost listener (`bridge_server.py`)

Lives inside the export script's process. Two HTTP endpoints, same protocol the extension already speaks:

- `GET /need-cookies`, returns `{"need": bool, "ts": "..."}`. Toggled to true when the script needs cookies.
- `POST /cookies`, accepts `{cookie_header, cookie_count, ts}`. Triggers an asyncio.Event that wakes the waiting `BridgeSource.get_cookies` call.

Constraints:

- **Bound to 127.0.0.1 only.** Never on 0.0.0.0.
- **Lifecycle tied to the export process.** Starts when the script starts, stops when it exits. No orphan listener.
- **Port collision detection.** If 47821 is taken, refuse to start with a clear message and a `--bridge-port` override.
- **Thread-safe state.** All mutations under one lock; the asyncio side and the http.server side both touch shared `need_cookies` and `last_delivery`.

### The `CookieSource` abstraction (`cookie_sources.py`)

A small, testable interface:

```python
class CookieSource(Protocol):
    """A source of chatgpt.com session cookies.

    Implementations may block during get_cookies (waiting for an external
    delivery is normal), but should respect a wall-clock budget and return
    None on timeout rather than raising.
    """

    async def get_cookies(self, *, force_refresh: bool = False) -> dict[str, str] | None:
        """Return a {name: value} cookie dict, or None if unavailable.
        force_refresh=True asks the source to fetch new cookies even if
        it has cached ones."""
        ...

    def describe(self) -> str:
        """Human-readable identifier for logs and the doctor command."""
        ...

    async def aclose(self) -> None:
        """Release any resources (server sockets, threads). Idempotent."""
        ...
```

Three concrete implementations:

- **`BridgeSource`**: owns the bridge_server lifecycle, manages the wait-and-deliver pattern, persists fresh cookies to `.session-token.txt` as a side-effect (so a future run without the extension still has a recent paste).
- **`FileSource`**: reads `.session-token.txt`. Single-shot; force_refresh is a no-op (the file is the file).
- **`TieredSource`**: composes a primary and a fallback. Primary first; on None, fallback. force_refresh is forwarded to whichever sources can act on it.

This is the only contract the export script depends on. Adding new cookie sources later (e.g., if Web Store distribution unlocks `chrome.cookies.onChanged` push semantics) means writing a new class; the script doesn't change.

---

## Code commenting standards

A senior-dev review should pass on first read. Standards we'll hold to:

### Module-level docstrings explain *why*

Every new `.py` file opens with a docstring of the form:

```python
"""<one-line summary>

<paragraph: why this module exists, what problem it solves, what it deliberately
does not solve>

<paragraph: key design decisions a reader needs to know to navigate the file>
"""
```

Examples for this phase:

- `cookie_sources.py`: explains why we abstract sources at all (testability, future Playwright path, opt-out for security audits).
- `bridge_server.py`: explains why the listener lives inside the export process and not as a separate daemon, and notes the lock discipline because http.server runs requests on its own thread.

### Class docstrings document invariants

```python
class BridgeSource:
    """A CookieSource backed by the chrome-cookie-bridge extension.

    Owns a bridge_server.BridgeServer instance for the lifetime of this
    object. Exactly one BridgeSource per process; the bridge_server's
    fixed port enforces this implicitly.

    Invariants:
      - need_cookies is False when no get_cookies call is in flight.
      - When get_cookies is awaiting, need_cookies is True until either
        the extension delivers or the timeout expires.
      - .session-token.txt is updated atomically when a fresh delivery
        arrives, providing a fallback for future runs without the extension.
    """
```

### Comments explain decisions, not behavior

```python
# Don't:
# Increment the counter
counter += 1

# Do:
# Bump the counter; doctor uses it to detect 'extension polling but
# never delivering' (a sign that need-cookies is stuck somehow).
counter += 1
```

### Public API: full type hints, docstrings on every parameter

Internal helpers can be terse, but anything imported by another module gets full annotation.

### TODOs are dated and named

```python
# TODO(2026-Q3, frank): consider exposing partitioned-cookie filter once
# Chrome's CHIPS rollout stabilizes for chatgpt.com.
```

Not "TODO: maybe later". Always identifies *who* would do it and *when* it becomes relevant.

### Decommissioned code documented as such

In `exploration/README.md`:

```markdown
# Exploration -- not the production path

These artifacts represent design directions we tested but did not ship.
They're preserved to make future investigations cheaper, not because
they're recommended.

## test_playwright_cookies.py

Tests Playwright's ability to read HttpOnly cookies. Confirmed working
(2026-05-09) with channel="chrome". Not shipped because it requires
either a separate browser profile (forces re-login including 2FA) or
a `--remote-debugging-port` flag on the user's normal Chrome (forces
a special daily launch ritual). The Cookie Bridge extension dominates
this path on UX. See chrome-cookie-bridge/README.md.
...
```

Anyone walking into this codebase should see what was tried, what won, and why, without having to read commit history.

---

## Documentation deliverables

Documentation is a Phase 2 deliverable, equal weight with code.

### `README.md`, rewritten top-down for operator onboarding

New structure:

```
# ChatGPT Export

<one-paragraph: what it does, why it exists>

## Quick start

See [QUICK_START.md](QUICK_START.md). Five minutes from zero to first export.

## Choose a cookie method

<the comparison table from this spec, lifted verbatim>

## Common operations

- "I want to start an export":           QUICK_START.md
- "Cookies expired mid-run":             "Refresh cookies" section below
- "I want to search my export":          chatgpt_search.py --help
- "Something feels broken":              python chatgpt_export.py doctor

## Refresh cookies

<one section per cookie method, with steps>

## How it works (architecture)

<existing internals content, moved down -- governor, controller, runner,
asset harvest, etc. -- written for someone diving into the code, not
the operator>

## Files in this folder

<the existing file inventory, updated for Phase 2 layout>

## Disclaimer

<unchanged>
```

The operator-facing third of the doc (Quick start through Refresh cookies) is the new content. The internals discussion stays but moves below the fold.

### `QUICK_START.md`, new, ~150 lines

A linear path from a clean clone to a finished export, with two branches based on the cookie method choice:

```
1. Install Python (link)
2. Clone the repo (link)
3. pip install -r requirements.txt
4. Run setup:
     python chatgpt_export.py setup
   (it will ask which cookie method you want and walk you through it)
5. Run the export:
     python chatgpt_export.py
   walk away.
6. View results:
     python chatgpt_search.py build ./chatgpt-export
     python chatgpt_search.py ./chatgpt-export "your query"
```

Each step is one or two paragraphs of plain English with example output. No spec references, no architectural background. The reader should be able to follow it without ever clicking elsewhere.

### `chrome-cookie-bridge/README.md`, updated

Add a "Used by chatgpt_export.py" section linking to QUICK_START. Otherwise unchanged.

### `STATUS.md`, updated

The resume command becomes generic: `python chatgpt_export.py --output-dir ./chatgpt-export`. Both cookie methods work; the script picks. STATUS.md adds a "Cookie source on the last run was: bridge / file" line for diagnostic continuity.

### `IMPROVEMENT_PLAN.md`, updated

Mark Phase 2 items complete. Mark exploration items archived with reason.

### Archive `SPEC_*.md` files into `specs/`

Move all eight SPEC files into a `specs/` subdirectory. Update README's "Files" section accordingly. Reduces top-level clutter; specs remain accessible.

---

## Implementation, changes by file

### New: `bridge_server.py` (~80 lines)

Minimal asyncio-friendly HTTP listener. Wrapped over `http.server.ThreadingHTTPServer` for simplicity; uses `asyncio.Event` to wake the awaiting `BridgeSource.get_cookies`.

```python
class BridgeServer:
    def __init__(self, port: int = 47821):
        ...

    async def start(self) -> None:
        # bind, fail fast on port-in-use with a clear error message
        ...

    async def stop(self) -> None:
        ...

    async def request_cookies(self, *, timeout_sec: float = 35) -> str | None:
        """Set need_cookies=True. Wait up to timeout_sec for a delivery.
        Return the cookie header on success, None on timeout."""
        ...
```

### New: `cookie_sources.py` (~150 lines)

The `CookieSource` Protocol plus three implementations described above. Each implementation: ~30 lines plus docstrings.

### Edited: `chatgpt_export.py`

Touched in three regions:

1. **Replace `resolve_session_cookies(args)` with `await CookieSource.create_from_args(args).get_cookies()`.** Single point of entry; the rest of the script uses the returned dict unchanged.
2. **`backend_get` / `refresh_access_token` 403 path**: instead of raising AuthError directly, call `source.get_cookies(force_refresh=True)`. If that returns cookies, swap `auth.session_cookies` and retry. If None, raise AuthError as today.
3. **CLI subcommands**: add `setup` and `doctor`. Each routed via argparse subparsers; each ~80 lines.

Estimated diff: ~200 lines changed in `chatgpt_export.py`, mostly localized.

### New CLI flags

```
--bridge-port N           Override the listener port (default 47821).
--no-bridge               Skip the bridge entirely; force file-only mode.
--bridge-only             Skip the file fallback; force bridge-only.
--cookie-source SOURCE    Explicit override: auto | bridge | file. Default auto.
```

### New CLI subcommands

```
chatgpt_export.py setup     Interactive first-run walkthrough.
chatgpt_export.py doctor    Diagnose cookie sources and auth.
```

Both pre-empt the normal export flow when invoked.

### Tests

#### `tests/test_cookie_sources.py` (~12 tests)

- `FileSource` returns expected dict for a valid file
- `FileSource` returns None for a missing file
- `FileSource` returns None for a malformed file (logged warning)
- `BridgeSource.get_cookies` returns the delivered cookies when extension delivers within timeout (mock the listener with a deliverer thread)
- `BridgeSource.get_cookies` returns None on timeout
- `BridgeSource` writes `.session-token.txt` as a side-effect of successful delivery
- `BridgeSource.get_cookies(force_refresh=True)` ignores cached state and waits for a fresh delivery
- `TieredSource` returns primary's result if non-None
- `TieredSource` falls through to fallback if primary is None
- `TieredSource.describe()` includes both children
- `CookieSource.create_from_args` honors `--no-bridge`
- `CookieSource.create_from_args` honors `--bridge-only`

#### `tests/test_bridge_server.py` (~6 tests)

- `BridgeServer.start` binds 127.0.0.1:<port> and refuses non-loopback
- `BridgeServer.start` fails fast on port-in-use
- `GET /need-cookies` returns the right shape pre- and post-toggle
- `POST /cookies` populates state and unblocks `request_cookies`
- `request_cookies` times out cleanly when no POST arrives
- Concurrent multiple `request_cookies` calls are serialized correctly

All tests pure-Python, no real network beyond loopback, no real Chrome involved. They run in <1 second total.

---

## User-facing flows

### `setup` flow (verbatim, what the operator sees)

```
$ python chatgpt_export.py setup

Welcome to ChatGPT Export setup.
This walks you through your first run. Three short questions.

────────────────────────────────────────────────────────────────
Step 1 of 3 -- choose a cookie method

The script needs your ChatGPT cookies to fetch conversations.
You have two options:

  [1]  Browser extension (recommended)
       - Install once, never paste again.
       - Reads cookies automatically from your normal Chrome.
       - Requires you to enable Chrome's "Developer mode".

  [2]  Manual paste
       - No extension to install.
       - You'll paste the cookie header into a file every 15-60 minutes.
       - Best for one-off small exports or locked-down Chromes.

Which would you like? [1 / 2 / help]: 1

────────────────────────────────────────────────────────────────
Step 2 of 3 -- install the extension

  1. Open chrome://extensions/ in Chrome.
  2. Toggle "Developer mode" on (top-right corner of the page).
  3. Click "Load unpacked".
  4. Select this folder:
     C:\Users\fjone\Desktop\Shared with Claude\projects\ChatGPT Export\chrome-cookie-bridge\
  5. The extension appears in your toolbar with a green icon.

When done, press Enter to continue.

────────────────────────────────────────────────────────────────
Step 3 of 3 -- verify

  Starting bridge listener on 127.0.0.1:47821 ...
  Asking the extension for cookies (waiting up to 60 seconds) ...
  ✓ Extension delivered 11 cookies including cf_clearance and session-token.
  ✓ Authenticated as you@example.com (Your Workspace).

Setup complete. To run an export:
  python chatgpt_export.py

If cookies expire mid-run, the extension will deliver fresh ones
automatically. No paste required.
```

If they pick `[2]`, the verify step waits for a `.session-token.txt` to appear and validates it.

If verification fails, setup prints what went wrong and offers to retry.

### `doctor` flow (verbatim)

```
$ python chatgpt_export.py doctor

ChatGPT Export doctor (v0.1.0)
─────────────────────────────────────────────────────
Environment
  ✓  Python 3.13.0
  ✓  curl_cffi 0.15.0 installed
  ✓  Output dir ./chatgpt-export writable

Cookie sources
  ✓  Bridge listener port 47821:        free (would bind on next run)
  ✓  Cookie Bridge extension:           reachable, last sync 2 min ago
  ⚠  .session-token.txt:                present, cf_clearance is 47 min old
                                        (will be ignored if extension is reachable)

Authentication
  ✓  /api/auth/session:                 authenticated as you@example.com
  ✓  Workspace:                         Your Workspace (team)

Recent activity (state/runner.history.jsonl)
  - 2026-05-09 13:02:54  RateController: L2 -> L3 (429_escalate)
  - 2026-05-09 13:00:55  RateController: L4 -> L2 (cool_complete)

Recommended action: nothing. Both sources work; the bridge will be
preferred on next run.
```

If something is wrong, the recommended action is specific:

```
Recommended action: install the Cookie Bridge extension OR
                    refresh .session-token.txt.
                    Run `python chatgpt_export.py setup` for guidance.
```

### Error flows

NEED_HUMAN messages are method-aware, as drafted in the prior outline. Each flow:

- **Bridge configured but stopped delivering**: blame the extension, link to chrome://extensions
- **No bridge, stale .session-token.txt**: walk through the paste OR offer setup
- **Bridge unreachable, no .session-token.txt at all**: the most common new-user state; suggest `setup`

---

## Acceptance criteria

After Phase 2 lands:

- **A.** `setup` walkthrough produces a working configuration for both choices (extension and manual paste).
- **B.** `doctor` accurately reports the state of every cookie source and authentication step on five test scenarios:
  1. Extension installed + reachable + ChatGPT signed in
  2. Extension installed but Chrome closed
  3. Extension not installed, valid `.session-token.txt`
  4. Extension not installed, missing `.session-token.txt`
  5. Extension installed and a stale `.session-token.txt` present
- **C.** Fresh export with extension only: no paste, no `.session-token.txt`, run authenticates.
- **D.** Fresh export with file only: works exactly as today (no behavior change for existing manual-paste users).
- **E.** With both: bridge wins; `.session-token.txt` left alone except as a fallback (and refreshed as side-effect when the bridge delivers).
- **F.** Mid-run 403 with extension reachable: auto-recovered, no operator action.
- **G.** Mid-run 403 with extension unreachable: NEED_HUMAN with a method-aware message.
- **H.** All 57 existing tests pass; ~18 new tests pass.
- **I.** README review: a fresh reader finds the right cookie method in under 60 seconds via the "Choose a cookie method" section.
- **J.** Smoke test: `--limit 3` against a clean output directory completes in under 30 seconds via the bridge.
- **K.** Existing in-flight `chatgpt-export/` resumes correctly with the new code (state file format unchanged; runner.json + rate_controller.json + conversations_index.json all backwards-compatible).

If any of A through K fails, that's the diagnosis target before we declare done.

---

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Existing in-flight `chatgpt-export/` doesn't resume cleanly under new code | Acceptance K specifically tests this; if it fails, we'd add a one-shot migration path. State file schemas haven't changed since Phase A so risk is low. |
| Bridge listener port collision on user's machine | Detected at startup with a clear error and `--bridge-port` override. |
| Extension's `chrome.cookies.getAll` still misses cookies in some browser configs | Acceptance B scenarios catch this; `doctor` reports cookie counts; user can fall back to manual paste explicitly with `--no-bridge`. |
| User runs setup, picks extension, then later discovers their corp Chrome forbids Developer mode | `setup` lets them re-run and pick option 2. `doctor` shows them what's working. |
| Documentation rewrite introduces drift across files | One source of truth: this spec's prose maps directly into README sections. Editing one means updating the other. Caught by README review (criterion I). |
| Archiving SPEC files breaks links in older PRs / branches | Low impact (single-developer history). Add a stub `SPEC_PHASE_A.md` at the old location for a release that just says "moved to specs/". |
| `setup` walkthrough's verification step is flaky (extension not yet ready when we test) | 60-second window with explicit "press Enter when done" gate. If verification fails, we offer to retry without re-prompting earlier questions. |

---

## Implementation order

Each step independently shippable. Total ~5 hours of code + ~1.5 hours of doc.

1. **`bridge_server.py` + tests.** ~1 hour. Pure stdlib. Tests run via loopback. No production code touched yet.
2. **`cookie_sources.py` + tests.** ~1 hour. Mocks the listener; tests are fast.
3. **Edit `chatgpt_export.py` to use `CookieSource`.** ~1 hour. Replace one function, add the 403-retry hook, no other changes.
4. **`setup` and `doctor` subcommands.** ~1 hour total. Self-contained code paths in argparse subparsers.
5. **Documentation rewrite.** ~1.5 hour.
6. **End-to-end smoke + acceptance.** ~30 min.
7. **Decommission tidy: move specs into `specs/`, exploration into `exploration/`, write the exploration README.** ~30 min.

Steps 1, 2 don't touch production. Step 3 is the moment the production export needs to stop. Steps 4-7 follow on the new code.

### Stop-build-restart sequence

1. Snapshot the running export's state (counts + last 429).
2. Update STATUS.md noting the stop and the Phase 2 build.
3. Stop the export gracefully.
4. Build steps 1-3 of the implementation order. Run unit tests; should be 75 passing.
5. Build steps 4-5 (setup, doctor, docs).
6. Smoke test with `--limit 3`. Must complete via the bridge.
7. Build step 7 (decommission tidy).
8. Restart the production run with the new code. Verify it resumes from the snapshot count.
9. Mark this spec complete; move it into `specs/`.

---

## Distribution & maintenance

A senior dev reviewing the post-Phase-2 repo should see:

- **A README that's onboarding-first.** No specs, no architecture above the operator-facing content.
- **A QUICK_START.md** that gets a new user to a finished export without ever reading a spec.
- **A doctor command** that turns "something is wrong" into a clear diagnosis.
- **An exploration/ directory** that explains what didn't ship and why, so future investigators don't repeat the work.
- **A specs/ directory** that documents every architectural decision in chronological order.
- **A test suite** that runs in under 2 seconds, covers the 75 most important behaviours, and uses real-shaped data not toy fixtures.
- **No magic.** Every non-obvious choice has a comment explaining the why. Every public API is typed and documented. Every TODO has an owner and a trigger.

The repo should be a credible reference implementation of "single-purpose Python tool with a small browser extension companion." If someone forks it for their own data export needs against a different service, they should be able to swap the URLs and rate-limit table and have it work.

---

## Open questions for you to decide before I write code

1. **Should `setup` ever modify `.session-token.txt`?**
   - My recommendation: **no**. It guides the user to the file but never writes it for them in manual-paste mode. Setup writes only when a successful bridge delivery happens (as a fallback artifact). This keeps user secrets in the user's control.

2. **Config file?**
   - My recommendation: **no config file** for cookie source selection. Auto-detection at startup is simpler, has fewer failure modes, and means there's nothing to "fix" later if the user's environment changes. A `--cookie-source` flag exists for explicit override.

3. **Auto-start the bridge listener vs separate daemon?**
   - My recommendation: **auto-start, in-process**. Lifecycle = export script. No orphan listeners, no separate "did I remember to start the daemon?" friction.

4. **Archive specs into `specs/` subfolder?**
   - My recommendation: **yes**. Top-level docs reserved for operators; architecture in `specs/`. Easy to revert if it makes you uncomfortable.

5. **Move `test_playwright_cookies.py` into `exploration/`?**
   - My recommendation: **yes**. Add a `exploration/README.md` explaining we tested it and didn't ship it. The test stays runnable for future investigators.

6. **Build `doctor` now or defer?**
   - My recommendation: **now**. It's small (~80 lines), pays for itself the first time the user is confused, and makes Phase 2 acceptance testing easier (criterion B uses doctor).

7. **Should `--cookie-source bridge --bridge-only` mean something different from `--bridge-only`?**
   - My recommendation: **fold into one flag**. `--cookie-source [auto|bridge|file]` is the canonical form. `--no-bridge` and `--bridge-only` are kept as aliases for the common cases (familiar shape).

---

## Bottom line

After Phase 2:

- **The export script picks its own cookie source.** Whichever is configured/working, it uses. The user's only choice is which one they install.
- **The user has a guided first run.** `setup` is the rail.
- **The user has a diagnostic command.** `doctor` is the brake.
- **The user has clear documentation.** README and QUICK_START are the manual.
- **The codebase is auditable.** Module docstrings explain why; comments explain decisions; tests cover behaviors at boundaries; exploration is preserved with rationale.

This is the build that converts the export tool from "Frank's working solution" into "something a senior developer would ship to a small team."

Approve, push back, or amend before I write the code.

## Sources / predecessors

- [SPEC_COOKIE_BRIDGE.md](SPEC_COOKIE_BRIDGE.md). Phase 1, the extension itself
- [SPEC_PHASE_C.md](SPEC_PHASE_C.md), where the asset / project / search work came from
- [SPEC_PHASE_B.md](SPEC_PHASE_B.md), progress checkpoints, `--quiet`, manifest enrichment
- [SPEC_PHASE_A.md](SPEC_PHASE_A.md), orphan reconciliation, list pacing, L_BURST
- [SPEC_RATE_CONTROLLER.md](SPEC_RATE_CONTROLLER.md), the controller this script lives on
- [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md), the broader roadmap
