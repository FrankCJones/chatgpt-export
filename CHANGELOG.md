# Changelog

All notable changes to this project. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) where
practical. SCRIPT_VERSION at the top of `chatgpt_export.py` is the
authoritative version string.

## [Unreleased]

### Added

- `CONTRIBUTING.md` covering issue and PR workflow, code style, scope.
- `examples/sample-conversation.md` showing the rendered Markdown shape
  the exporter produces, plus `examples/README.md`.
- `.github/workflows/test.yml` running `pytest` on push and PR across
  Python 3.10, 3.11, 3.12.
- `tests/test_chatgpt_search.py` (15 tests). Pure-function coverage of
  `build_index` plus CLI smoke tests that drive the script via
  `subprocess.run` so the argparse wiring itself is exercised. Closes
  the gap that allowed the historical build-subparser collision to
  ship.
- README sections: "Status" with the last-verified-working date,
  "Example output" linking the sample, and an expanded FTS5 query
  syntax gotchas list (AND vs phrase, underscore tokenization,
  column-scoped syntax, prefix, proximity, boolean).
- Stronger Disclaimer section calling out the unofficial-API risk
  explicitly.
- ARCHITECTURE.md, CHANGELOG.md, RUNBOOK.md.

### Changed

- `requirements.txt` pins `curl_cffi>=0.7,<1.0` (was unpinned upper
  bound). curl_cffi ships frequent breaking changes; this keeps
  installs reproducible across the verified 0.x line.
- Operator-facing documentation pass: README normalised, single-source-
  of-truth for run progress.
- README "Searching the archive" section with FTS5 query syntax
  cheatsheet (phrase, boolean, prefix, proximity, column-scoped),
  filter reference, and the underscore-tokenization gotcha.
- Documentation voice: removed em-dashes and prose double-dashes from all
  doc files. CLI flag forms (`--no-bridge`, etc.) are unchanged.
- `chatgpt_search.py` documentation pass: module docstring now
  covers design rationale (per-conversation row choice, tokenizer
  selection, manifest dependency), function docstrings explain WHY
  each decision was made (failure isolation, drop-and-recreate
  semantics, snippet column index choice, BM25 rank ordering),
  inline comments cover the non-obvious bits (LIMIT injection
  defence, ISO-8601 lexicographic ordering, content-type variants).
  Behaviour unchanged.

### Fixed

- `chatgpt_search.py build EXPORT_DIR` crashed with
  `TypeError: unsupported operand type(s) for /: 'NoneType' and 'str'`.
  Root cause: the build subparser and the top-level `nargs="?"`
  positional both wrote to `args.export_dir`, and the top-level's
  default of None overwrote the subparser's value after parsing
  (CPython issue 9351). Fixed by pre-routing on `sys.argv[1] == "build"`
  with a dedicated parser that has no overlapping positionals.

## [Phase 3] - 2026-05-09 - Polish and hardening

Bundle of correctness fixes, UX touches, test coverage gaps, and code
hygiene items surfaced after the first complete production run. Spec:
[specs/SPEC_PHASE_3_POLISH.md](specs/SPEC_PHASE_3_POLISH.md).

### Added

- `mime_detection.py`: shared MIME and magic-byte extension inference,
  used by the production downloader and the maintenance tools so the
  three call sites no longer duplicate the magic-byte table.
- `--no-mirror-cookies` flag on the main script. Disables the
  `BridgeSource` side-effect that writes fresh cookies to
  `.session-token.txt`. For shared / multi-user machines.
- `state/asset_progress.jsonl`: periodic checkpoints during asset
  harvest, analogous to the text fetch's `progress.jsonl`. One record
  per 50 successful asset downloads, plus a final record on exit.
- `requirements-dev.txt`: pytest + pytest-asyncio for test runs.
- `tools/` directory: production-quality maintenance scripts moved out
  of `exploration/`, with a README describing each one.
- `tests/test_runner.py`, `tests/test_setup_doctor.py`,
  `tests/test_tools_fix_bin_assets.py`: new coverage targets for the
  runner state machine, the setup/doctor helpers, and the maintenance
  utility.
- `BridgeSource` mirror-write `asyncio.Lock` for concurrent
  `get_cookies(force_refresh=True)` safety.

### Changed

- `download_one_asset` treats ChatGPT's
  `{"status":"error","error_code":"file_not_found"}` envelope as
  terminal (was: indefinite retry). 317 of 1,111 failed assets in the
  first complete run match this pattern.
- `_ext_from_mime` replaced by `_ext_from_mime_or_bytes`, which adds a
  magic-byte fallback for `application/octet-stream` responses that
  used to land as `.bin`. Existing exports can be retroactively fixed
  via `tools/fix_bin_assets.py`.
- The index-build loop resets `prior.listed = True` when a previous
  orphan reappears in the listing. Without this, `disk_only` counts in
  progress checkpoints grew monotonically and misled the operator.
- Pre-v2 runner state names (`SLEEPING`, `COOLING`, `PROBING`) are now
  normalised to `ACTIVE` AND persisted to disk immediately on load.
  Previously the rewrite happened only at the next state transition.
- `Auth.cookie_source` typed via `TYPE_CHECKING` instead of `Any`.
- `--asset-test-limit` hidden from `--help` (still functional;
  documented in `specs/SPEC_PHASE_C.md`).
- `--include-archived` help text more explicit about the default state.
- Top-level `AuthError` message now points at `doctor` first, then
  `setup`, then manual paste.
- Markdown rewrite explicitly marks server-deleted assets with
  `_[Image deleted server-side: file-XXX]_` instead of leaving them as
  unhelpful raw placeholders. Driven by the `file_not_found` error
  marker from the first change above.
- `.gitignore` adds `pw-test-profile/`, `.pytest_cache/`,
  `.mypy_cache/`, and per-test cookie files.

### Removed

- `_MIME_TO_EXT` table and `_ext_from_mime` function in
  `chatgpt_export.py` (moved to `mime_detection.py`).

## [0.1.0] - 2026-05-09 - Phase 2 (Cookie Bridge integration)

### Added

- `cookie_sources.py`: `CookieSource` Protocol with `BridgeSource`,
  `FileSource`, `TieredSource` implementations. Auto-detection picks the
  bridge first, falls back to the file.
- `bridge_server.py`: in-process localhost listener (`http.server` based,
  zero new dependencies). Lifecycle ties to the export run; no orphan
  daemons.
- `chrome-cookie-bridge/`: MV3 Chrome extension with popup, background
  service worker, manifest, icons. Reads chatgpt.com cookies and POSTs
  them to localhost when the script signals a need.
- `setup` subcommand: interactive walkthrough that picks a cookie method,
  walks the user through installation, and verifies with a real auth
  attempt.
- `doctor` subcommand: one-command diagnostic that reports environment,
  cookie sources, and authentication.
- `--cookie-source [auto|bridge|file]`, `--no-bridge`, `--bridge-only`,
  `--bridge-port` flags.
- `refresh_access_token` consults the cookie source on auth failure and
  retries once before raising `AuthError`. The 403 storm becomes silent
  when the extension is reachable.
- 26 new tests across `test_bridge_server.py` and `test_cookie_sources.py`.

### Changed

- README rewritten operator-first.
- Docs reorganised: specs archived into `specs/`, exploration artifacts
  moved to `exploration/` with explanatory README.
- The script no longer reads cookies directly from a file or env var; it
  asks a `CookieSource`. Backwards compatibility is preserved via
  `--session-token` and `OPENAI_SESSION_TOKEN`.

## [Phase C] - 2026-05-09 - Asset harvest, search, project metadata

### Added

- `--download-assets`: post-COMPLETE asset harvest. Two-call flow per
  asset (presigned URL, then binary). Idempotent markdown rewrite via
  HTML comment markers. `assets/{file_id}.{ext}` and
  `assets/{file_id}.meta.json`.
- `--asset-test-limit N`: dev-only escape hatch for asset code path
  validation during a long text fetch.
- `chatgpt_search.py`: standalone SQLite FTS5 search index.
  `build` subcommand. Filters: `--project`, `--model`, `--since`,
  `--until`. `--list-projects`, `--list-models`, `--stats`.
- Project metadata: single call to `/backend-api/gizmos/snorlax/sidebar`
  at startup. `manifest.json` gains `projects` and `_index_by_gizmo_id`.
  Markdown headers gain `- Project: X` line for tagged conversations.
- 22 new tests across `test_phase_c.py`.

### Sequencing rule

Text first, assets second. `--download-assets` triggers asset harvest
only when the runner reaches COMPLETE. The flag logs a "skipped" line
and exits without touching assets if the runner stopped at NEED_HUMAN
or STUCK.

## [Phase B] - 2026-05-09 - Operability

### Added

- `state/progress.jsonl`: one record every 50 successful fetches
  (subject to a 30-second floor) plus a final record at end of run.
  Configurable via `--progress-every-n`.
- `--quiet` and `--progress` console modes. Mutually exclusive with
  `--verbose`. `state/run.log` keeps the full DEBUG trail regardless.
- `IndexEntry.last_error_iso` field. Stale errors auto-clear on startup
  if older than `--auto-retry-after-hours` (default 24). 404s stay
  terminal.
- Manifest enrichment: `model_histogram`, `length_percentiles_chars`
  (p50, p75, p90, p99), `branch_stats`, `size_bytes`, `partial` flag.
- 16 new tests across `test_phase_b.py`.

### Changed

- `--include-archived` is now default (was opt-in). Phase A established
  archived conversations explain the disk-orphan phenomenon.
- Drip waits use truncated normal jitter centered on the drip duration
  instead of uniform between drip/2 and drip. Cleaner steady-state
  rhythm.
- `StructuralFilter` for `--quiet` console output: surfaces transitions,
  counts, errors, end-of-run summary; hides per-fetch chatter.

## [Phase A] - 2026-05-09 - Burst exploitation, list pacing, orphans

### Added

- `L_BURST` level (0.5s drip) prepended to the rate ladder.
  `RATE_LADDER_VERSION` bumped to 2 with a migration that bumps every
  persisted `level_idx` by one to preserve effective pacing.
- Orphan citizenship: `raw/{id}.json` files whose ID is not in the
  current listing are adopted into the index with `listed=False`.
  Manifest, search, and any future analysis include them.
- List pagination is now paced through the rate controller. The
  ~22-page burst at startup no longer drains the bucket before the
  fetch phase begins.

### Changed

- `IndexEntry.listed: bool` field added (default True for back-compat).
- Cold start exploits the burst budget: a fresh-bucket workspace
  absorbs ~150 fast fetches before throttling.

## [RateController v2] - 2026-05-09 - Discrete-level pacing

### Added

- `RateController` with eleven-level ladder (L_BURST through L9), three
  rules (escalate, decay, cool), persistence to
  `state/rate_controller.json`, transition log to
  `state/rate_controller.history.jsonl`.
- `--rate-recency-window-min` flag (default 360). Long idle resets to
  the bottom of the ladder.
- `--force-rate-reset` flag for explicit cold-start.
- `--decay-after-successes` flag (default 30).
- `--stuck-after-max-sleeps` flag (default 3). Consecutive 429s pinned
  at the deepest cool level transition the runner to STUCK.
- `RateLevel` dataclass with `drip_seconds`, `cool_seconds`,
  `return_level_idx`, `is_cool`. The level table is `default_rate_levels()`.

### Changed

- `RateGovernor` (v1) and `Runner.COOLING/SLEEPING/PROBING` states
  removed. All pacing collapses into `RateController.wait_before_request`.
- Runner shrunk from ~400 lines to ~80 lines.
- Empirical: 429-per-fetch ratio dropped from 0.82 to 0.16 against the
  same workspace.

## [Runner v1.1] - 2026-05-08 - Robustness fixes (eleven items)

### Added

- Disk-vs-index reconciliation. Found 446 orphan files in production
  data on first run.
- `PROBING` state. Every wake from SLEEPING or COOLING runs a single
  probe fetch first. Clean probe to ACTIVE; throttled probe back to
  SLEEPING.
- Ladder decay after a successful ACTIVE window.
- `STUCK` state on three consecutive failed probes at the 240-min
  interval.
- `state/list_deltas.jsonl` for re-list delta forensics.
- Top-level `AuthError` handler with friendly cookie-refresh message.
- Concurrency-greater-than-one warning (it was silently ignored).

### Fixed

- 404s and exhausted retries now mark `fetched=True` so the runner can
  reach COMPLETE on workspaces with deleted conversations.
- First cool was incorrectly starting at 15 minutes; now starts at 5.
- Governor delay was carrying a 15s pace across sleeps; now resets on
  every active-window entry.
- `amain` no longer overrides the new 5s class default for the
  governor ceiling.

## [Autonomous runner] - 2026-05-08 - Five-state machine

### Added

- `Runner` with `ACTIVE`, `COOLING`, `SLEEPING`, `NEED_HUMAN`, `COMPLETE`.
  Wraps the existing fetch loop.
- Sliding-window degradation detector in `RateGovernor`: 30%+ of last 20
  outcomes returning 429 triggers a cool.
- `COOLING` 90s pause then ACTIVE.
- `SLEEPING` exponential ladder (5, 15, 30, 60, 120, 240 min).
- `NEED_HUMAN` terminal state, exit code 2, cookie-refresh message.
  Triggered by `AuthError` from `/api/auth/session` 4xx,
  401-after-refresh, or Cloudflare challenge body.
- `state/runner.json` and `state/runner.history.jsonl` persistence.
  Restart honors a remaining sleep window.

### Changed

- Governor ceiling lowered to 5s (was 15s).

## [Adaptive rate governor] - 2026-05-08 - Process-wide pacing

### Added

- `RateGovernor` (v1). Adapts inter-request delay based on observed
  429s. Honors `Retry-After`. On 429, raises the global delay floor by
  1.6x (capped at 15s). On 15 consecutive successes, eases by 0.85x.
- Run-end log line reports final delay and total 429s.

### Removed

- Per-task jitter sleep.

## [Initial spike] - 2026-05-08

### Added

- Single-file exporter with auth, list, fetch, render, manifest.
- `curl_cffi` TLS impersonation for Cloudflare passthrough.
- Full cookie-jar support (chunked next-auth tokens, cf_clearance,
  oai-did, etc.).
- Cookie-header parser (`_parse_token_text`) accepting cURL paste, raw
  cookie header, JSON, or chunked tokens.
- `--retry-failed`, `--force-refresh`, `--include-archived`,
  `--include-branches`, `--include-system`, `--markdown-only`,
  `--json-only`, `--limit`, `--dry-run`, `--list-workspaces`,
  `--workspace-id`, `--concurrency`, `--delay-ms`.
- Atomic index writes (tmp + rename).
- `manifest.json` with workspace info, counts, date range, run timestamp.
- Per-conversation Markdown rendering (linear active thread by default,
  branches optional).
- Memory fetch from `/backend-api/memories` (best effort, 404-tolerant).

### Lessons learned

- `httpx` does not work; use `curl_cffi`.
- The cookie jar needs `cf_clearance` plus the next-auth session token.
- The next-auth JWT can be chunked (`*.0`, `*.1`, ...).
- The list endpoint's `total` field can lie. Stop only on empty or
  short page.

[Unreleased]: https://example.invalid/CHANGELOG#unreleased
[0.1.0]: https://example.invalid/CHANGELOG#010
