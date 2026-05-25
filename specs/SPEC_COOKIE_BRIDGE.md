# Cookie Bridge. Design Spec

**Status:** Proposed, **PHASE 1 ONLY: standalone build and test.**
**Scope:** A tiny Chrome MV3 extension that reads chatgpt.com cookies (including HttpOnly) from the user's normal browser session and hands them to a standalone Python test harness. **No changes to `chatgpt_export.py`. No stop of the running export.** Integration with the production script is a separate Phase 2 spec, written and shipped only after Phase 1 passes its acceptance tests.
**Predecessors:** [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md), the Playwright test (passed, but UX-rejected because of relogin), the Chrome MCP overlay (works, but DevTools still required)

---

## Two-phase plan, read this first

This spec covers Phase 1 only.

| Phase | What gets built | Touches the running export? | Production script needs to stop? |
|---|---|---|---|
| **1 (this spec)** | Chrome extension + `test_bridge.py` standalone harness | **No** | **No** |
| 2 (future spec) | `chatgpt_export.py` integration: bridge listener inside the export, replace cookie-load path, retry on 403 | Yes | Yes, normal stop-build-restart cycle |

**Operating premise:** while we build and validate Phase 1, the long-running export keeps fetching uninterrupted. The extension and harness live in their own files at their own paths and use their own port. Nothing the production script reads, writes, opens, or imports is touched.

If Phase 1 fails its acceptance criteria, Phase 2 doesn't happen and we revisit the architecture. If Phase 1 passes, we write Phase 2 with confidence and only then schedule the export downtime.

## TL;DR

A 50-line Chrome extension uses the `chrome.cookies` API (which legitimately sees HttpOnly cookies) and a tiny outbound `fetch` to deliver them to a Python localhost server when the Python side asks. No DevTools clicking, no relogin, no special browser launch flags, no copy-paste. **Phase 1 builds the extension and a standalone `test_bridge.py`; the production export script is not touched.**

## Why this design over the alternatives we considered

| Alternative | Why rejected for the primary path |
|---|---|
| Manual paste | 7 user-steps per cookie expiration |
| Overlay + localhost | Still requires the user to open DevTools and find the cookie |
| Playwright + own profile | Forces re-login (password manager + 2FA) |
| Playwright + existing Chrome via debug port | Forces user to relaunch Chrome with a special flag |
| **Local extension** | Only path that uses the user's already-logged-in, already-CF-cleared Chrome session with no per-day setup |

The extension wins on UX. The cost is a one-time install (~90 seconds) and the existence of a small JS codebase to maintain.

## Goals (Phase 1)

In priority order:

1. **Don't touch the running export.** The currently-fetching export script and its files (`chatgpt_export.py`, `chatgpt-export/`, `.session-token.txt`) are off-limits this build. The harness writes to a separate file (`test-bridge-cookies.txt`) and runs on a separate port.
2. **Standalone validation.** Prove the extension can read all the cookies we need, including HttpOnly, from the user's normal Chrome session, and deliver them to a localhost listener. End-to-end round-trip on real data, not stubs.
3. **Senior-dev-quality codebase.** Small, commented, MV3-correct, justifiable permissions, no eval, no `<all_urls>`, no surprising network surface. Ships in this project's repo.
4. **Reusable in Phase 2.** The extension's protocol (`GET /need-cookies`, `POST /cookies`) and code are stable; Phase 2 reuses both unchanged. The only thing Phase 2 changes is who is on the Python side answering those endpoints.

## Non-goals (Phase 1)

- **Any integration with `chatgpt_export.py`.** Explicitly deferred to Phase 2. No imports, no shared files, no shared port, no cross-process signalling.
- **Automatic install of the extension.** Manual "Load unpacked" in chrome://extensions/ is acceptable for Phase 1.
- **Chrome Web Store distribution.** Stays local.
- **Cross-browser support** (Firefox, Edge). Edge happens to share the extension API, so it might Just Work, but we don't claim it.
- **Self-update mechanism.** Re-load unpacked when the code changes.

## Files this build touches (and doesn't)

**Touches (creates new files only):**

```
projects/ChatGPT Export/
├── chrome-cookie-bridge/        # NEW directory; entire extension lives here
│   ├── manifest.json
│   ├── background.js
│   ├── popup.html
│   ├── popup.js
│   ├── icon-16.png
│   ├── icon-48.png
│   ├── icon-128.png
│   └── README.md
└── test_bridge.py               # NEW standalone harness; not imported by anything else
```

**Does not touch:**

```
chatgpt_export.py           # production export, currently running
chatgpt_search.py
chatgpt-export/                   # the in-flight export's data and state
.session-token.txt               # production cookies; left alone
tests/                           # production test suite; not modified
```

This is auditable: a `git diff` after Phase 1 lands shows only additions inside `chrome-cookie-bridge/` and a new `test_bridge.py`. Nothing else.

## Architecture

Two processes, three files, one HTTP protocol on localhost.

```
                     Chrome (your normal browser, logged in)
                +---------------------------------------------+
                |  ChatGPT tab     [chrome.cookies API]       |
                |       |                  ^                  |
                |       v                  |                   |
                |   Extension's service worker (background.js)|
                +-----------+---------------------------------+
                            |
                            | HTTP POST cookies
                            | HTTP GET need-cookies?
                            v
            +----------------------------------------+
            |  test_bridge.py (or, later, the main   |
            |  export script's bridge listener)      |
            |  Listens on 127.0.0.1:47821            |
            +----------------------------------------+
```

Chrome cannot listen on TCP ports from MV3 service workers (the `chrome.sockets.*` APIs have been deprecated and aren't usable from extensions; native messaging is the only escape, and it's a bigger build). So the **Python side hosts the server**; the **extension side polls outbound**. This is the supported direction.

## File layout

Inside `projects/ChatGPT Export/`:

```
chrome-cookie-bridge/
├── manifest.json          # MV3 manifest, narrow permissions
├── background.js          # Service worker; polls localhost, reads cookies
├── popup.html             # Toolbar popup UI (status + manual sync)
├── popup.js               # Popup behavior
├── icon-16.png            # 16x16 toolbar icon
├── icon-48.png            # 48x48 management page icon
├── icon-128.png           # 128x128 store icon (we don't use the store, but MV3 wants it)
└── README.md              # 90-second install instructions for the operator

test_bridge.py             # Standalone listener for testing -- not the production integration
```

The extension folder is self-contained. To install: `chrome://extensions/` → toggle Developer mode → "Load unpacked" → pick `chrome-cookie-bridge/`. ~90 seconds.

## Manifest (the contract with Chrome)

```json
{
  "manifest_version": 3,
  "name": "ChatGPT Export -- Cookie Bridge",
  "version": "0.1.0",
  "description": "Reads chatgpt.com cookies on demand for the local chatgpt_export.py script.",
  "permissions": ["cookies", "alarms", "storage"],
  "host_permissions": [
    "https://chatgpt.com/*",
    "http://127.0.0.1:47821/*"
  ],
  "background": { "service_worker": "background.js" },
  "action": {
    "default_popup": "popup.html",
    "default_title": "ChatGPT Cookie Bridge",
    "default_icon": { "16": "icon-16.png", "48": "icon-48.png" }
  },
  "icons": { "16": "icon-16.png", "48": "icon-48.png", "128": "icon-128.png" }
}
```

Permission justification (each one auditable):

- **`cookies`**, this is the whole point. Required to read HttpOnly cookies via `chrome.cookies.getAll`.
- **`alarms`**, service workers in MV3 can't run a `setInterval` reliably (they get terminated when idle). `chrome.alarms` is the supported way to wake up periodically.
- **`storage`**, to remember last-sync time and stats for the popup UI.
- **host_permissions** scoped to:
  - `https://chatgpt.com/*` only (NOT `<all_urls>`). The extension only sees ChatGPT.
  - `http://127.0.0.1:47821/*` only. The extension only talks to one local port.

No `tabs`, no `webNavigation`, no `<all_urls>`, no `scripting`. Minimal footprint a senior dev would sign off on.

## Background worker behavior (`background.js`)

Pseudocode:

```js
const PORT = 47821;                     // documented in README, hardcoded
const DOMAIN_FILTER = ".chatgpt.com";   // chrome.cookies wants the dot
const POLL_PERIOD_MIN = 0.5;            // 30 sec in chrome.alarms units

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("poll", { periodInMinutes: POLL_PERIOD_MIN });
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "poll") await pollAndMaybeDeliver();
});

async function pollAndMaybeDeliver() {
  // Step 1: ask Python whether it wants cookies. Bail silently if Python isn't running.
  let need;
  try {
    const r = await fetch(`http://127.0.0.1:${PORT}/need-cookies`,
                         { method: "GET", cache: "no-store" });
    if (!r.ok) return;
    need = (await r.json()).need;
  } catch (e) { return; }                // Python not listening -> no-op

  if (!need) return;

  // Step 2: read cookies.
  const cookies = await chrome.cookies.getAll({ domain: DOMAIN_FILTER });
  const header = cookies.map(c => `${c.name}=${c.value}`).join("; ");

  // Step 3: deliver.
  await fetch(`http://127.0.0.1:${PORT}/cookies`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      cookie_header: header,
      cookie_count: cookies.length,
      ts: new Date().toISOString(),
    }),
  });

  // Step 4: stash for the popup to display.
  await chrome.storage.local.set({
    last_sync_iso: new Date().toISOString(),
    last_sync_count: cookies.length,
  });
}

// "Sync now" button in the popup talks to us via runtime messaging.
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg.kind === "sync-now") {
    pollAndMaybeDeliver().then(() => sendResponse({ ok: true }));
    return true;                         // async response
  }
});
```

Total: ~50 lines including blanks. The whole file fits on a screen.

Notes a senior dev would scrutinize:

- **No JSON-eval pitfalls.** All payloads are structured; we never parse anything from a remote server back into code.
- **Failure-silent.** If the Python listener isn't up, we swallow the error and try again next tick. This is correct behavior: the user might not be running the export at the moment.
- **`cache: "no-store"`** to avoid the alarm picking up a cached "need=false" response.
- **No long-lived connections.** Service workers in MV3 can be terminated; everything is idempotent and stateless across firings.

## Popup UI (`popup.html` + `popup.js`)

Minimal status panel:

```
┌──────────────────────────────────────┐
│  ChatGPT Cookie Bridge               │
│                                      │
│  Last sync: 2 minutes ago            │
│  Cookies sent: 26                    │
│  Listener: http://127.0.0.1:47821    │
│   ✓ reachable                        │
│                                      │
│  [ Sync now ]                        │
└──────────────────────────────────────┘
```

Status comes from `chrome.storage.local`. "Sync now" sends `{kind: "sync-now"}` to the background worker. The reachability check is a one-shot fetch on popup open.

Useful for: confirming the bridge is connected when something feels off, manual nudge if the user just refreshed cookies via CF and wants the script to pick them up immediately.

## Test harness (`test_bridge.py`)

A standalone Python script that:

1. Listens on `127.0.0.1:47821` (or random port if 47821 is busy, with the user told which)
2. Implements two endpoints:
   - `GET /need-cookies` returns `{"need": true}` if we're "asking" for cookies, else `{"need": false}`. State is just an in-memory boolean toggled by a CLI input or auto-toggled on a timer.
   - `POST /cookies` accepts `{cookie_header, cookie_count, ts}`, prints a summary, writes the cookie header to `./test-bridge-cookies.txt`.
3. Pretty-prints when cookies arrive: count, byte length, presence of `cf_clearance` and `__Secure-next-auth.session-token.0`, age of cf_clearance.

Operator workflow:

```bash
python test_bridge.py
# server listening on 127.0.0.1:47821
# press Enter to set need-cookies = true...
# (presses Enter)
# need-cookies = true; waiting for extension push...
# [+3.1s] received 26 cookies (8204 chars). cf_clearance present (httpOnly assumed). 
#         __Secure-next-auth.session-token.0 present.
#         saved to ./test-bridge-cookies.txt
```

The point of the harness is to validate the extension end-to-end before touching the production export script. It's deliberately separate from `chatgpt_export.py`; deleting it after we integrate has no effect on production.

## Acceptance criteria for Phase 1

All criteria must be satisfied without touching the production export script or its `.session-token.txt`. The harness writes its output to `./test-bridge-cookies.txt` (a separate file).

After install + `test_bridge.py` running, on a Chrome with chatgpt.com logged in:

- **A.** Pressing Enter in the test harness causes the extension to deliver cookies within 30 seconds (one alarm tick) without any operator click.
- **B.** Clicking "Sync now" in the extension popup delivers cookies within 1 second.
- **C.** The delivered payload contains `cf_clearance` and both `__Secure-next-auth.session-token.0` and `.1`.
- **D.** The cookie header that ended up in `./test-bridge-cookies.txt` authenticates a `--list-workspaces` invocation **made against a separate test command** (e.g., `python chatgpt_export.py --session-token-file ./test-bridge-cookies.txt --list-workspaces`). This proves end-to-end functionality on real data without overwriting the production cookie file or restarting the running export.
- **E.** Closing the test harness gracefully stops the extension's outbound calls (it sees the connect error and silently continues).
- **F.** The extension's popup correctly shows last-sync time and reachability status.
- **G.** A `git diff` (or equivalent file-tree review) shows that only files under `chrome-cookie-bridge/` and `test_bridge.py` were added; no production files were modified.

If A through G all pass, Phase 1 is complete and we write Phase 2.

If any of A through G fails, we diagnose, fix in this same scope, and re-test. Phase 2 does not start until Phase 1 passes.

## Failure modes and what they look like

| Failure | Symptom | Diagnosis |
|---|---|---|
| User not signed into ChatGPT | `chrome.cookies.getAll` returns 0 cookies for `.chatgpt.com` | Sign in. Bridge will deliver an empty header, harness reports "0 cookies"; clearly broken. |
| Port 47821 already used by another tool | Python harness can't bind | Harness errors with bind failure; user sees it immediately. (For v1, just pick a different port and update the manifest.) |
| Extension disabled / removed | Polls stop | Harness's "need-cookies" flag stays "yes" forever; user sees no delivery. Reload extension. |
| Cloudflare clearance expired | `chrome.cookies.getAll` returns cookies, but `cf_clearance` is stale | Bridge faithfully delivers what's there. The export script's existing cf_clearance freshness check (Phase D Item 1) catches this. |
| Service worker terminated mid-poll | One alarm cycle missed | Next alarm fires 30 sec later; effectively invisible. |
| User changes ChatGPT account | New cookies for the new account | Bridge delivers them; the export script's auth flow either accepts or surfaces a workspace mismatch. Out of scope for this build. |

## Security considerations

- **Anyone on this machine that can connect to localhost:47821 can read your cookies.** Same threat surface as a Chrome with `--remote-debugging-port=9222`. For a single-user dev machine: acceptable. For shared / multi-user machines: do not run.
- **The extension only sees chatgpt.com cookies.** `chrome.cookies.getAll({ domain: ".chatgpt.com" })` does not return cookies for other sites. The host_permission of `https://chatgpt.com/*` reinforces this scope.
- **The extension only talks to localhost.** `host_permissions` excludes any other origin. There's no exfiltration path even if the code were compromised.
- **No content scripts.** Extensions with content scripts run code in every page context they're scoped to; this extension has none, so even a chatgpt.com page-level XSS can't reach into the extension's storage or cookies API.
- **Optional shared-secret upgrade for v2.** A 32-byte token generated on first run, stored in both `chrome.storage.local` and a file the export script reads. Endpoints reject requests without it. Mitigates the "anyone on localhost can call it" issue. Skip for v1; add if shared-machine use becomes relevant.

## Implementation order

Each step independently shippable. ~1.5 hours total for the build, ~10 minutes for the validation. **The running export keeps fetching throughout. None of these steps stop it.**

1. **`test_bridge.py`** first. ~30 min. Pure stdlib (`http.server`); no external deps. Runs on port 47821, prints what it would have delivered. Exists before the extension can even talk to it, so the extension has something to call.
2. **`manifest.json` + icon PNGs.** ~10 min. Generate a single-color square PNG for the icons (or use a stock chat-bubble glyph). Static; nothing to debug.
3. **`background.js`.** ~30 min including walking through the polling cycle once with the test harness running.
4. **`popup.html` + `popup.js`.** ~20 min.
5. **`chrome-cookie-bridge/README.md`.** ~10 min. Walk-through of "Load unpacked" with a screenshot.
6. **End-to-end test against acceptance criteria A through G.** ~10 min.

After step 6 passes, this Phase 1 spec is done. We then write a separate Phase 2 spec for the integration. **The production export remains running and untouched throughout the entire Phase 1 work.**

## What this spec deliberately doesn't cover (deferred to Phase 2)

These are the things Phase 2 will spec separately. None of them are in scope for Phase 1.

- **Integration with `chatgpt_export.py`.** Phase 2 spec will cover: spawning the bridge listener inside the export script, replacing or augmenting `resolve_session_cookies` with a "try the bridge first" path, handling the 403 retry loop, and updating `STATUS.md` / `README.md` for the new operator flow. None of that touches the extension code we build in Phase 1.
- **Stopping the running export to wire it in.** Phase 2 is when the production process stops. Phase 1 it does not.
- **Auto-launching the bridge listener.** Phase 1 has the user start `test_bridge.py` manually. Phase 2 has the export script host the listener as part of its own startup.
- **Multi-account support.** Extension reads cookies for the current Chrome profile's chatgpt.com login. Switching ChatGPT accounts means the next sync delivers the new account's cookies; we don't try to be clever about routing.

## Open questions (for the committer to decide before coding)

1. **Default port.** 47821 is unlikely to clash but we should pick deliberately. Port forwarding tools, dev servers, and OS reserved ports cluster in known ranges. Recommendation: **47821** stays. If clashes happen, `--bridge-port` flag in v2.
2. **Polling interval.** 30 seconds chosen to balance "extension wakes infrequently" with "operator gets quick response after enabling sync." `chrome.alarms` minimum is 30 seconds in production builds. Recommendation: stays at 30s.
3. **Cookie filter scope.** We pass `{ domain: ".chatgpt.com" }`, this returns cookies for chatgpt.com plus any subdomain. Some ChatGPT auth cookies might be set on `.openai.com`. **Pre-build verification:** during the build, log the full cookie set returned by `getAll({ url: "https://chatgpt.com/" })` (the URL form respects the `Domain` attribute correctly) and confirm completeness. Switch to URL-form if domain-form misses any.
4. **Should the popup show the actual cookie values?** No. They're sensitive and the popup is visible to anyone screen-sharing. Counts and timestamps only.
5. **Manifest version 3 vs 2.** MV2 is being deprecated; new local extensions should use MV3. We use MV3.

## Sources

- [Chrome Extensions: chrome.cookies API reference](https://developer.chrome.com/docs/extensions/reference/api/cookies)
- [Manifest V3 migration guide](https://developer.chrome.com/docs/extensions/develop/migrate)
- [chrome.alarms reliability notes](https://developer.chrome.com/docs/extensions/reference/api/alarms)
- [SPEC_PHASE_D / IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md), this build is "Path 5" from the cookie-refresh discussion
