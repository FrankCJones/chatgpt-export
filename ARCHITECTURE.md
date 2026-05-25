# Architecture

A description of how the ChatGPT Export tool is organised. Intended
for a developer reading the code for the first time, or for a future
maintainer who needs to change something without breaking the rest.

## Modules and responsibilities

The project is intentionally small. Five Python files do the work.

| File | Responsibility |
|---|---|
| `chatgpt_export.py` | Single-file production exporter. Auth, list, fetch, render, runner, manifest. |
| `chatgpt_search.py` | Companion tool. Builds a SQLite FTS5 index over an existing export. Stdlib only. |
| `cookie_sources.py` | `CookieSource` Protocol with three implementations: `BridgeSource`, `FileSource`, `TieredSource`. |
| `bridge_server.py` | In-process localhost listener that the Chrome extension talks to. |
| `test_bridge.py` | Standalone Phase 1 harness. Validates the extension end-to-end without touching the production script. |

Plus the Chrome extension at `chrome-cookie-bridge/` (MV3, ~50 lines of
JS) and a test suite at `tests/` (pytest, ~1,400 LOC).

## Entry points

The main script has three subcommand-style modes routed before argparse
runs (the parser is flat for backwards compatibility):

- `python chatgpt_export.py setup` runs the interactive walkthrough.
- `python chatgpt_export.py doctor` runs diagnostics.
- `python chatgpt_export.py [flags]` runs an export.

The search tool has its own subcommand:

- `python chatgpt_search.py build EXPORT_DIR` builds the index.
- `python chatgpt_search.py EXPORT_DIR "query" [filters]` queries.

## Data flow

A single export run looks like this end to end:

```
1. parse_args + setup_logging
2. CookieSource constructed (BridgeSource | FileSource | TieredSource)
3. load_initial_cookies    --> Auth.session_cookies populated
4. refresh_access_token    --> Auth.access_token + expires_at
5. fetch_accounts          --> select workspace
6. (best effort) fetch memories, fetch_projects
7. RateController constructed
8. fetch_conversation_list (active + archived if --include-archived)
9. Pass 1: disk-vs-index reconciliation
10. Pass 2: orphan citizenship (raw/{id}.json without index entry adopted)
11. apply_auto_retry  (clear stale errors)
12. Runner.run()
    while pending entries:
      controller.wait_before_request()  (drip or cool)
      backend_get(/backend-api/conversation/{id})
      on success: write raw + markdown, mark fetched, save index
      on 429: controller.on_429, retry
      on 401: refresh_access_token, retry once
      on AuthError: transition NEED_HUMAN, exit code 2
    -> COMPLETE | NEED_HUMAN | STUCK
13. (if --download-assets and COMPLETE) harvest_assets
14. write_manifest, write_output_readme, final summary
```

Every step that mutates state on disk uses an atomic write (tmp + rename).

## Rate control state machine

The discrete-level rate controller owns all pacing. The runner is a thin
loop on top.

### Levels

```
L_BURST    drip 0.5s    fast probing for fresh-bucket workspaces
L0         drip 5s      steady-state baseline
L1         drip 10s     first throttle response
L2         drip 30s     observed bucket-refill rate
L3         drip 60s     deep drip
L4         cool 5 min   shallow cool, returns to L3
L5         cool 15 min  shallow cool, returns to L3
L6         cool 30 min  shallow cool, returns to L3
L7         cool 1 hour  deep cool, returns to L4
L8         cool 2 hour  deep cool, returns to L4
L9         cool 4 hour  deep cool, returns to L4
```

A "drip" level paces between requests with truncated-normal jitter
centered on `drip_seconds`. A "cool" level fires a single multi-minute
pause on entry, then transitions to its `return_level_idx` on the next
call.

### Transition rules

1. `on_429(retry_after)` escalates the level by one (capped at the top).
   If the server sent `Retry-After`, we additionally sleep that long.
2. After `decay_after_successes` consecutive successes (default 30),
   `on_success` decays the level by one.
3. On entering a cool level, `wait_before_request` sleeps the cool
   duration, then transitions to `return_level_idx`.
4. If the persisted state was mid-cool when the previous process died,
   the next `wait_before_request` honors only the remaining time, then
   transitions.
5. On startup, if `last_429_iso` is older than the recency window
   (default 6 hours), the controller cold-starts at the bottom level
   (L_BURST in v2).
6. After `stuck_after_max_cools` consecutive 429s pinned at the deepest
   cool level, `should_stop_for_human()` returns True and the runner
   transitions to STUCK.

### State machine diagram

```mermaid
stateDiagram-v2
    [*] --> L_BURST: cold start (recency window expired)
    [*] --> L_persist: resume (recency window not expired)
    L_persist --> L_resume: any drip or cool

    L_BURST --> L0: 429
    L0 --> L1: 429
    L1 --> L2: 429
    L2 --> L3: 429
    L3 --> L4_cool: 429

    L4_cool --> L3: cool_complete
    L4_cool --> L5_cool: 429
    L5_cool --> L3: cool_complete
    L5_cool --> L6_cool: 429
    L6_cool --> L3: cool_complete
    L6_cool --> L7_cool: 429

    L7_cool --> L4_cool: cool_complete
    L7_cool --> L8_cool: 429
    L8_cool --> L4_cool: cool_complete
    L8_cool --> L9_cool: 429
    L9_cool --> L4_cool: cool_complete
    L9_cool --> STUCK: 3rd 429 pinned at L9

    L0 --> L_BURST: 30 successes
    L1 --> L0: 30 successes
    L2 --> L1: 30 successes
    L3 --> L2: 30 successes
```

The success-decay edges from levels above L0 are abbreviated for
readability; every drip level decays one step on the success threshold.
Cool levels do not decay; they exit only via `cool_complete`.

### Persistence

| File | Purpose |
|---|---|
| `state/rate_controller.json` | Current state. Latest level, counters, `cool_until_iso` if mid-cool. |
| `state/rate_controller.history.jsonl` | Append-only transition log. One line per transition or cool entry. |

State is written via tmp + rename after every transition. A `kill -9`
mid-write cannot corrupt it.

## Runner state machine

The runner used to manage `COOLING`, `SLEEPING`, and `PROBING` states.
After RateController v2, all of that lives inside the controller. The
runner shrank to four states.

```mermaid
stateDiagram-v2
    [*] --> ACTIVE
    ACTIVE --> ACTIVE: process_one (controller paces)
    ACTIVE --> COMPLETE: pending == 0
    ACTIVE --> NEED_HUMAN: AuthError
    ACTIVE --> STUCK: controller.should_stop_for_human()
    NEED_HUMAN --> [*]: exit 2
    STUCK --> [*]: exit 3
    COMPLETE --> [*]: exit 0
```

The runner does NOT manage its own sleep timing. Every multi-minute pause
happens inside `controller.wait_before_request` during the request that
needed pacing.

### Runner persistence

| File | Purpose |
|---|---|
| `state/runner.json` | Runner's terminal-ish state. Survives restarts. |
| `state/runner.history.jsonl` | Append-only transition log. |

Pre-v2 runner state files (with `sleep_interval_idx`,
`last_active_window_fetched`, etc.) are tolerated: unknown fields are
filtered, and any state name not in the current enum is normalised to
ACTIVE on startup.

## Resume logic

Resume is on by default. Three passes happen during index build:

### Pass 0: Listing

`fetch_conversation_list` pages through `/backend-api/conversations`. The
script does NOT trust the `total` field (it has been observed to lie:
returned 101 on a workspace of 2,180). It stops only on an empty or short
page. Archived conversations are listed in a second pass when
`--include-archived` is on (default).

### Pass 1: Disk reconciliation

For every entry in the index marked `fetched=False`, if
`raw/{id}.json` exists on disk, mark it fetched. The disk is the
source of truth. This catches the case where a run committed the file
but the kill arrived before the index was saved (rare but possible
under aggressive process termination).

### Pass 2: Orphan citizenship

For every `raw/{id}.json` whose ID is not in the index, create a new
`IndexEntry` with `listed=False` and read title/timestamps from the
file. The conversation has fallen out of the workspace listing
(archived, deleted-but-recoverable, moved out of scope) but its data
is still on disk and we do not lose it.

### Pass 3: Auto-retry

For every entry with `error` set and `last_error_iso` older than the
threshold (`--auto-retry-after-hours`, default 24), clear the error so
the entry re-enters the pending queue. HTTP 404s are deliberately
preserved (they have `fetched=True`), since 404 is terminal.

## Cookie refresh story

The export runs for hours. Cookies rotate every 15 to 60 minutes. There
are three places the system asks for fresh cookies:

1. **Startup.** `load_initial_cookies` calls
   `cookie_source.get_cookies()` once. If the source is a
   `TieredSource`, the bridge is tried first; if it returns None, the
   file is tried.
2. **Token expiry.** `refresh_access_token` runs preemptively when the
   short-lived bearer token is within 60 seconds of expiry.
3. **Auth failure.** When `/api/auth/session` returns a 4xx,
   `_try_refresh_cookies_via_source` asks the source for fresh cookies
   and retries once before raising `AuthError`. With the bridge
   installed, the user never notices.

The `BridgeSource` mirrors every successful delivery to disk
(typically `.session-token.txt`) so a future run without the extension
still has a recent fallback.

## Failure modes the system handles

| Failure | Detection | Recovery |
|---|---|---|
| Single 429 | HTTP status code | Per-request backoff + `controller.on_429` escalation |
| 429 storm | Successive escalations to L4+ | Multi-minute cool, automatic resume |
| 401 (token expired) | HTTP status code | `refresh_access_token`, retry once |
| 401 after refresh (cookies dead) | Second 401 | `AuthError` -> NEED_HUMAN, exit 2 |
| Cloudflare challenge body | Body contains "Just a moment" or "challenge-platform" | `AuthError` with cf-clearance message |
| 404 on conversation | HTTP status code | Mark `fetched=True`, record terminal error |
| Network error | `RequestsError` | Per-request backoff, up to MAX_RETRIES |
| Process kill | `kill -9` mid-anything | tmp+rename atomicity, runner picks up at next start |
| Cool interrupted | `cool_until_iso` in future at startup | Honor remaining cool time, then transition |
| Workspace re-listing churn | Re-list delta detected | `state/list_deltas.jsonl` records the delta |
| Orphan disk files | Files exist with no index entry | Pass 2 adopts them with `listed=False` |
| Stale error | `last_error_iso` older than `auto_retry_after_hours` | Pass 3 clears the error |
| Bridge port collision | `OSError` on bind | Friendly error suggesting `--bridge-port N` |

## What is intentionally NOT here

These were considered and skipped. Each has a one-line justification.

- **Distributed scaling.** Single-worker is fast enough for the workload.
- **GUI.** Out of scope per HANDOFF.md.
- **Real-time sync.** Not the operator's stated goal.
- **Custom GPT definitions.** Out of scope for v1; gizmo IDs are referenced but not expanded.
- **AIMD or Vegas adaptive concurrency.** These target latency-based signals; our signal is 429, not latency.
- **Concurrent ChatGPT use detection.** Hard to implement reliably; documented in IMPROVEMENT_PLAN.md as deferred.

## Key invariants

If you find yourself changing one of these, stop and read the relevant
spec first.

1. **`raw/{id}.json` on disk implies the conversation is fetched.** The
   index is a control plane; disk is truth.
2. **Atomic writes everywhere.** Index, runner state, controller state,
   manifest. tmp + rename, no partial files.
3. **All pacing inside `controller.wait_before_request`.** The runner
   loop must remain dumb.
4. **`ladder_version` is bumped when the level table changes.**
   `_migrate_rate_state` must add a case for the new version.
5. **Cookies are the only secret.** They live in `.session-token.txt`
   (gitignored) or in memory. Never in the manifest, never in
   committed test fixtures.

## See also

- [README.md](README.md) for the operator-facing overview.
- [STATUS.md](STATUS.md) for the current run state.
- [RUNBOOK.md](RUNBOOK.md) for recovery procedures.
- [CHANGELOG.md](CHANGELOG.md) for version history.
- [specs/SPEC_RATE_CONTROLLER.md](specs/SPEC_RATE_CONTROLLER.md) for the
  full controller design.
- [specs/SPEC_AUTONOMOUS_RUNNER.md](specs/SPEC_AUTONOMOUS_RUNNER.md) for
  the runner's pre-v2 design.
- [specs/SPEC_PHASE_2_INTEGRATION.md](specs/SPEC_PHASE_2_INTEGRATION.md)
  for the cookie source integration.
