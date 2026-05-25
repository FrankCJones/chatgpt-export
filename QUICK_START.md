# Quick Start

A linear path from a clean clone to a finished export. Five minutes.

> The official ChatGPT Team data export doesn't work. This script does. It calls the same backend API your browser uses, authenticated with your existing session.

## Prerequisites

- Python 3.10 or newer
- Google Chrome (or any Chromium-based browser)
- An active ChatGPT Team account, signed in to chatgpt.com in your browser

That's it.

## Step 1, install the script's dependency

```
pip install -r requirements.txt
```

(One package: `curl_cffi`. Used to impersonate Chrome's TLS handshake so Cloudflare doesn't block us.)

## Step 2, run setup

```
python chatgpt_export.py setup
```

This walks you through choosing a cookie method. You'll pick between:

1. **Browser extension (recommended).** Install once, never paste cookies again.
2. **Manual paste.** No extension. You paste a cookie header into a file every 15-60 minutes.

Pick **1** unless your IT policy forbids enabling Chrome's Developer mode. The walkthrough installs the extension, verifies it can read your cookies, and confirms authentication. If anything fails, the script tells you exactly what to fix.

## Step 3, run the export

```
python chatgpt_export.py
```

Walk away. The script:

- Lists every conversation in your workspace (active + archived)
- Fetches each one, paced to avoid rate limits
- Saves raw JSON to `chatgpt-export/raw/`
- Renders Markdown to `chatgpt-export/markdown/`
- Resumes automatically if interrupted

**With the extension installed, you don't paste anything during the run.** Cookies refresh silently in the background. With manual paste, the script will exit (code 2) every 15-60 minutes asking for a fresh cookie header; re-run after pasting.

A 2000-conversation workspace typically takes 6-12 hours of wall clock, mostly idle.

## Step 4, search the result

```
python chatgpt_search.py build ./chatgpt-export
python chatgpt_search.py ./chatgpt-export "your search query"
```

Builds a SQLite FTS5 index, then queries it. Examples:

```
python chatgpt_search.py ./chatgpt-export "invoicing" --since 2026-01-01
python chatgpt_search.py ./chatgpt-export "agentic" --project Marketing
python chatgpt_search.py ./chatgpt-export --list-projects
python chatgpt_search.py ./chatgpt-export --stats
```

## When something feels wrong

```
python chatgpt_export.py doctor
```

Reports the state of your environment, both cookie sources, and authentication. Always your first stop when a run misbehaves.

## What you have on disk after a finished run

```
chatgpt-export/
├── raw/                       full JSON for every conversation, exact server response
├── markdown/                  human-readable per-conversation Markdown
├── manifest.json              workspace info, counts, model histogram, percentiles
├── search.db                  (after search build) SQLite FTS5 index
└── state/
    ├── conversations_index.json    queue + fetch status
    ├── runner.json                  state machine
    ├── rate_controller.json         pacing state
    └── progress.jsonl               periodic checkpoints
```

The raw/ JSONs are the durable archive. The markdown/ files are for reading. The manifest is for analysis. The state files exist so you can stop and restart without losing progress.

## Next steps after your first export

- **Re-run anytime.** The script picks up where it left off; conversations already fetched are skipped.
- **Need help?** Run `doctor`. It catches almost every misconfiguration.
- **Want the architecture?** See `README.md`'s "How it works" section, then dive into `specs/`.
- **Want to know what we tried but didn't ship?** See `exploration/`.

## Troubleshooting in 30 seconds

| Symptom | First thing to try |
|---|---|
| "ACTION REQUIRED: ... cookies expired" | Run `setup` to choose / refresh your cookie method |
| Doctor shows extension not reachable | Open chatgpt.com in Chrome, sign in, click the extension's popup |
| Doctor shows .session-token.txt cf_clearance > 30 min old | Refresh the file from a fresh DevTools paste |
| Bridge port 47821 in use | Add `--bridge-port 47822` (or any free port) |
| Many 429s in the run log | Normal. The rate controller adapts; runs slow but progresses |
| Run got 1500/2180 then stopped | Just re-run. Resume picks up automatically |
