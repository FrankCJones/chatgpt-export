# Exploration, not the production path

These artifacts represent design directions we tested but did not ship. They're preserved here to make future investigations cheaper, not because they're recommended.

## test_playwright_cookies.py

**Outcome:** technically working, UX rejected.

A standalone test that proved Playwright + Chrome's CDP can read HttpOnly cookies (including `cf_clearance`) from a logged-in chatgpt.com session. Confirmed working on 2026-05-09 with `channel="chrome"` (Playwright's bundled Chromium had a VC++ Redistributable issue on the test machine; falling back to the system Chrome installation worked).

**Why we didn't ship it:**
- Forces a separate browser profile, which means re-login including 2FA and password manager population. The user identified this as significant friction.
- Alternative: launch the user's regular Chrome with `--remote-debugging-port=9222`. But that requires a daily ritual of starting Chrome via a special shortcut, plus profile-conflict avoidance with any normal Chrome instance.
- Adds a ~150 MB Chromium download and a `pip install playwright` step.

The Cookie Bridge extension (`chrome-cookie-bridge/`) dominates this path on UX: it lives in the user's existing Chrome, no relogin, no special launch.

**If you want to try it:**

```
pip install playwright
playwright install chromium
python exploration/test_playwright_cookies.py
```

A Playwright-controlled Chromium opens; sign in once; the script polls for the session cookie and prints what it sees with HttpOnly status per cookie.

**`pw-test-profile/`** is the persistent browser profile this test created. Safe to delete; the test will recreate it on next run.

## Chrome MCP overlay (not committed as a file, documented here)

We also explored injecting an in-page paste overlay onto chatgpt.com via the Claude in Chrome MCP. The overlay validates a pasted cookie header in real time and shows cf_clearance age. It works.

**Why we didn't ship it as the primary path:**
- Still requires the user to navigate DevTools and copy the cookie. Extension eliminates that step entirely.
- The overlay is bound to me (Claude) being in the loop, OR a bookmarklet the user installs that achieves the same overlay injection.

**It's still useful as a future fallback** for users who can't enable Developer mode (corporate Chrome) but want a more guided paste experience than raw DevTools navigation.

If we revisit, the design is: a bookmarklet at `bookmarklet/cookie-paste-helper.js` that, when clicked, injects an overlay with a textarea, and POSTs the validated cookie header to the export script's bridge listener (the same `POST /cookies` endpoint the extension uses). No Claude in the loop.

## Future direction worth considering

If neither path works for a given environment, **a single-file Python helper** that uses Playwright + the user's Chrome via debug-port could fill the gap. Setup cost is real (the debug shortcut), but for users who can't install browser extensions, it's the cleanest fully-automated option.

If we ship it, it goes in `exploration/` until proven, then graduates to a top-level helper module like the bridge.

## Moved out of `exploration/`

A few scripts originally lived here during investigations and have since
been promoted to `tools/` because they proved useful as ongoing
maintenance / diagnostic utilities (not "tested but didn't ship"):

- `tools/diag_failed_assets.py` (was `exploration/diag_failed_assets.py`)
- `tools/diag_bin_assets.py` (was `exploration/diag_bin_assets.py`)
- `tools/fix_bin_assets.py` (originally at the project root, then
  promoted)

See `tools/README.md` for descriptions and usage.
