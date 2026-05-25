# ChatGPT Export

A resumable Python tool that exports every conversation from a ChatGPT
workspace by calling the same backend API the web UI uses, authenticated
with your existing browser session. Produces both raw JSON (full fidelity)
and human-readable Markdown. Optional FTS5 search index over the result.

The official Settings, Data Controls, Export option does not work for Team
or Business plans. This tool is the workaround.

## Status

Last verified working against ChatGPT's backend API: 2026-05-09 (verified
against the original operator's private workspace; the public release is a
clean derivative of that verified codebase, rename plus license only, no
logic changes).

## Target user

A single operator who wants a durable archive of their own ChatGPT
workspace. Not a team product, not a SaaS, not a browser extension you
click and forget. The script runs unattended for hours; you re-run it the
next day if the workspace is large; you keep the output on your machine.

## Prerequisites

- Python 3.10 or newer
- A Chromium-based browser (Chrome, Edge, Brave, Arc) with an active
  ChatGPT session signed in to chatgpt.com
- One Python dependency (`curl_cffi`) plus stdlib

## Quick start

See [QUICK_START.md](QUICK_START.md) for the five-minute version.

```
pip install -r requirements.txt
python chatgpt_export.py setup     # one-time interactive walkthrough
python chatgpt_export.py            # run the export
python chatgpt_search.py build ./chatgpt-export
python chatgpt_search.py ./chatgpt-export "your query"
```

## Example output

A short, fully-redacted sample of what a rendered Markdown conversation
looks like lives at [examples/sample-conversation.md](examples/sample-conversation.md).
The `examples/` folder is the cheapest way to answer "is this worth 20
minutes of setup" before installing anything.

## Configure cookies

The script needs your ChatGPT cookies, including HttpOnly ones like
`cf_clearance`. There are two real options.

| | Browser extension (recommended) | Manual paste |
|---|---|---|
| Setup | Enable Developer mode in chrome://extensions, "Load unpacked" the `chrome-cookie-bridge/` folder | None |
| Daily friction | Zero. Cookies arrive automatically. | Paste a cookie header into `.session-token.txt` every 15 to 60 min |
| Best for | Multi-hour exports, walk-away operation | One-off small exports, locked-down corporate Chromes |
| Privacy | Reads only chatgpt.com cookies, talks only to localhost, ~50 lines of JS, auditable | Cookies live in a plaintext file you control |

`python chatgpt_export.py setup` walks through either choice with
verification. The script auto-detects which method is available at runtime;
no flags are required to commit to one or the other.

CLI overrides if you need them:

- `--no-bridge` skips the extension and uses the file
- `--bridge-only` requires the extension and fails loudly if absent
- `--cookie-source [auto|bridge|file]` is the explicit form (default `auto`)

### Refresh cookies (manual paste)

1. Sign in to ChatGPT in Chrome at https://chatgpt.com
2. Open DevTools (F12), Network tab
3. Reload the page (Ctrl+R or Cmd+R)
4. Click any row whose URL contains `backend-api`
5. Right-click the row, Copy, "Copy as cURL (bash)"
6. Save the value (just the cookie line) into `.session-token.txt`

The script's `_parse_token_text` accepts a cURL paste, a raw cookie header,
a JSON dict, or chunked tokens. Whichever you paste, it figures it out.

### Refresh cookies (extension)

If you installed the Cookie Bridge extension via setup, you do not paste.
The script asks the extension for fresh cookies whenever it needs them.
The only thing you ever do is click Cloudflare's "verify human" box if it
appears in your browser tab.

If the extension stops responding mid-run, run `doctor` to diagnose. The
common causes are: ChatGPT signed out, Chrome closed, extension disabled.

## Run an export

```
python chatgpt_export.py
```

Defaults are set for unattended operation. The script:

- Lists every conversation in your workspace (active and archived)
- Fetches each one, paced to avoid rate limits
- Writes raw JSON to `chatgpt-export/raw/`
- Writes Markdown to `chatgpt-export/markdown/`
- Resumes automatically if interrupted

A 2,000-conversation workspace typically takes 6 to 12 hours of wall clock
time, mostly idle while the rate controller waits.

## Common operations

| You want to ... | Run |
|---|---|
| Configure cookies for the first time | `python chatgpt_export.py setup` |
| Diagnose a misbehaving run | `python chatgpt_export.py doctor` |
| Run an export | `python chatgpt_export.py` |
| Resume an interrupted export | Same command. Progress persists. |
| Re-fetch failed conversations | `python chatgpt_export.py --retry-failed` |
| Force cold-start at L_BURST | `python chatgpt_export.py --force-rate-reset` |
| Build the search index | `python chatgpt_search.py build ./chatgpt-export` |
| Search the archive | `python chatgpt_search.py ./chatgpt-export "your query"` |
| Repair `.bin` assets from a pre-Phase-3 run | `python tools/fix_bin_assets.py` |
| Investigate failed asset downloads | `python tools/diag_failed_assets.py` |

For recovery procedures, see [RUNBOOK.md](RUNBOOK.md).
For per-tool detail on the maintenance scripts, see [tools/README.md](tools/README.md).

## Output structure

```
chatgpt-export/
  raw/                       full JSON, exact server response
  markdown/                  per-conversation Markdown
  assets/                    images and files (only with --download-assets)
  manifest.json              workspace info, counts, model histogram
  search.db                  (after search build) SQLite FTS5 index
  state/
    conversations_index.json   queue and fetch status
    runner.json                runner state machine
    rate_controller.json       pacing state
    rate_controller.history.jsonl   transition log
    progress.jsonl             periodic checkpoints
    list_deltas.jsonl          re-list deltas for forensic analysis
    run.log                    full DEBUG trail
    failed.json                IDs that exhausted retries
```

The `raw/` JSONs are the durable archive. The `markdown/` files are for
reading. The manifest is for analysis. The state files exist so you can
stop and restart without losing progress.

## Key concepts

### TLS impersonation (`curl_cffi`)

Cloudflare in front of chatgpt.com fingerprints the TLS handshake itself.
Stock Python's `requests` or `httpx` get a 403 challenge page even with
perfect headers and cookies. We use `curl_cffi`, which impersonates real
Chrome's TLS handshake.

### Full cookie jar

Cloudflare requires `cf_clearance` (proves your browser passed the bot
challenge) plus a handful of others. The session token alone is not
enough. The script accepts the full `cookie:` header verbatim from a real
request.

### Resume safety

Every successful fetch commits an updated `state/conversations_index.json`
via tmp + rename before the next request fires. A `kill -9` mid-run leaves
a consistent state. Re-run with the same `--output-dir` to resume.

### Disk-vs-index reconciliation

The conversation list endpoint is not stable across runs (counts swing
widely). On startup, the script reconciles `raw/` against the index. Any
`raw/{id}.json` whose ID is in the new list is marked fetched. Any whose
ID has fallen out of the list is preserved as a "disk-only" entry, so the
data is not lost.

### Text first, assets second

`--download-assets` (opt-in) downloads referenced images and files into
`assets/` and rewrites markdown to use local paths. Asset harvest runs
only after the text fetch reaches COMPLETE. Assets never delay the
conversation text.

### Cookie Bridge

A small Chrome MV3 extension (`chrome-cookie-bridge/`) reads cookies from
your normal Chrome session and POSTs them to a localhost listener inside
the export script. Lifecycle ties to the export process. No orphan
daemons.

## How it handles rate limiting

The export uses a discrete-level rate controller (`RateController`) with
eleven levels arranged in a ladder. The level determines how long the
controller pauses before each request fires.

```
L_BURST    0.5s drip       fast probing for fresh-bucket workspaces
L0         5s drip         steady-state baseline
L1         10s drip        first throttle response
L2         30s drip        observed bucket-refill rate under throttling
L3         60s drip        deep drip
L4         5 min cool      shallow cool, returns to L3
L5         15 min cool     shallow cool, returns to L3
L6         30 min cool     shallow cool, returns to L3
L7         1 hour cool     deep cool, returns to L4
L8         2 hour cool     deep cool, returns to L4
L9         4 hour cool     deep cool, returns to L4
```

Three rules govern all behaviour:

1. Every HTTP 429 escalates the level by one (and honors `Retry-After` if
   the server sent one).
2. After N consecutive successes (default 30), the level decays by one.
3. A cool level (L4 and up) fires a single multi-minute pause on entry,
   then transitions to its configured return level.

The controller persists state to `state/rate_controller.json`. On startup,
if the last 429 was more than the recency window (default 6 hours) ago,
the controller cold-starts at L_BURST, since the bucket has presumably
recovered. Otherwise it resumes at the persisted level.

After the controller went live, the 429-per-fetch ratio dropped from 0.82
to 0.16 against the same workspace.

For the full design, see [specs/SPEC_RATE_CONTROLLER.md](specs/SPEC_RATE_CONTROLLER.md).
For the state machine diagram and transition rules, see
[ARCHITECTURE.md](ARCHITECTURE.md).

## Searching the archive

`chatgpt_search.py` builds a SQLite FTS5 index over the export
and lets you query it from the CLI. Build once after an export, then
query repeatedly:

```
python chatgpt_search.py build ./chatgpt-export
python chatgpt_search.py ./chatgpt-export "your query"
```

The index lives at `EXPORT_DIR/search.db`. Re-run `build` whenever
`raw/` has new data; it drops and recreates from scratch (~12 s per
2,000 conversations).

### Query syntax

The query string passes through to FTS5. Useful forms:

| Pattern | Example | Notes |
|---|---|---|
| Single token | `cloudflare` | Stemmed (matches `cloudflared`, etc.) |
| Phrase | `"rate controller"` | Use quotes. Unquoted multi-word = AND, not phrase. |
| Boolean | `cloudflare AND NOT DNS` | `AND` / `OR` / `NOT` |
| Prefix | `roof*` | Trailing `*` only |
| Proximity | `NEAR(roofing contractor, 5)` | Within 5 tokens |
| Column-scoped | `title:ENC` | Or `body:foo AND title:bar` |

Gotchas worth knowing before your first query:

1. Unquoted multi-word queries are AND-of-tokens, not phrase. `rate
   controller` matches any conversation containing both words anywhere.
   Use `"rate controller"` (with quotes) for the literal phrase.
2. The tokenizer (porter+unicode61) splits on underscore. The literal
   `cf_clearance` indexes as two tokens `cf` and `clearance`, so
   searching `cf_clearance` returns nothing. Use `cf clearance` (space
   becomes AND) or `clearance` alone.
3. Column-scoped syntax: `title:foo`, `body:bar`,
   `title:roofing AND body:SEO`. Useful for narrowing to title-only hits
   when the body text would otherwise dominate the result set.
4. Prefix matching uses a trailing `*` only: `roof*` matches `roof`,
   `roofing`, `rooftop`. Leading or infix wildcards are not supported.
5. Proximity: `NEAR(roofing contractor, 5)` matches when both terms
   appear within five tokens of each other.
6. Boolean: `AND`, `OR`, `NOT` are case-sensitive operators in FTS5.

### Filters

- `--project NAME` - exact match on project name
- `--model SLUG` - exact match on model slug (see `--list-models`)
- `--since YYYY-MM-DD` / `--until YYYY-MM-DD` - filter on
  `updated_iso` (conversation last-updated time, not message time)
- `--limit N` - max hits (default 20)
- `--show-snippets` - print FTS5 snippets under each hit with
  `<b>...</b>` match markers
- `--format json` - emit structured output for piping

### Inspecting the archive

- `--stats` - total count and index build time
- `--list-projects` - projects with conversation counts
- `--list-models` - model slugs with conversation counts

## Troubleshooting

| Symptom | First thing to try |
|---|---|
| `ACTION REQUIRED: ... cookies expired` | Run `setup` to refresh your cookie method |
| `doctor` shows extension not reachable | Open chatgpt.com in Chrome, sign in, click the extension's popup |
| `doctor` shows .session-token.txt cf_clearance > 30 min old | Re-paste from a fresh DevTools paste |
| Bridge port 47821 in use | Add `--bridge-port 47822` (or any free port) |
| Many 429s in the run log | Normal. The controller adapts. The run is slow but progressing. |
| Run got 1500/2180 then stopped | Re-run. Resume picks up automatically. |
| Output looks incomplete | Check `state/list_deltas.jsonl` and `manifest.json` `disk_only` count |

For detailed recovery, see [RUNBOOK.md](RUNBOOK.md).

## Files in this folder

```
chatgpt_export.py             main exporter
chatgpt_search.py             SQLite FTS5 search tool
cookie_sources.py             CookieSource abstraction (Phase 2)
bridge_server.py              localhost listener for the bridge extension
mime_detection.py             shared MIME / magic-byte detection
chrome-cookie-bridge/         MV3 Chrome extension
exploration/                  tested but not shipped (Playwright, MCP overlay)
specs/                        architecture and design rationale
tests/                        pytest suite (run with `pytest`)
tools/                        maintenance and diagnostic scripts
test_bridge.py                standalone bridge harness (Phase 1)
requirements.txt              one dependency: curl_cffi
requirements-dev.txt          test dependencies
README.md                     this file
QUICK_START.md                operator onboarding
ARCHITECTURE.md               modules, state machines, data flow
CHANGELOG.md                  version history (Keep a Changelog)
RUNBOOK.md                    operator recovery procedures
LICENSE                       MIT license
.session-token.txt            cookies (gitignored)
chatgpt-export/               the export's output (gitignored)
```

## Disclaimer

This tool accesses your own data via your authenticated session, but it
uses an unofficial API path: the same `backend-api` endpoints the chatgpt.com
web UI calls, authenticated with cookies pulled from a logged-in browser.

OpenAI may change that API at any time, may flag accounts that automate
against it, or may decide to enforce a stricter reading of their Terms of
Service. You take that risk by using this tool. The author of this tool
is not responsible for account flags, suspensions, or terminations that
result from its use.

Read OpenAI's Terms of Service and decide for yourself before running it.

## License

MIT. See [LICENSE](LICENSE).
