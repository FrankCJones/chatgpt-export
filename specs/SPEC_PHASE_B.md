# Phase B Spec. Operability and DX

**Status:** Proposed
**Scope:** One Phase A follow-up + five Phase B items from [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md). Roughly two hours of focused work.
**Predecessors:** [SPEC_PHASE_A.md](SPEC_PHASE_A.md), [SPEC_RATE_CONTROLLER.md](SPEC_RATE_CONTROLLER.md), [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md)

---

## TL;DR

Six small changes that take the export from "works correctly when supervised" to "set it and walk away". Two of them (`--include-archived` default, auto-retry stale errors) eliminate manual flags the user is currently expected to remember. Two (progress checkpoints, quiet/progress log modes) make a 2000-conversation run readable. One (manifest enrichment) makes the export's metadata useful for downstream analysis without adding API calls. One (truncated normal jitter) is cosmetic polish that ships with whatever else is in flight.

After Phase B, the typical operator interaction is: `python chatgpt_export.py`, walk away, return to a complete archive with a one-line summary instead of grepping through 2000 log lines.

## What Phase A leaves on the table

Phase A added `--include-archived` to the CLI but kept it opt-in pending an investigation. The investigation came back conclusive: archived conversations are the cause of the disk-orphan phenomenon. Flipping the default is the natural follow-on.

Everything else in this spec is forward-looking improvement, not Phase A cleanup.

## Goals

In priority order:

1. **No flags should be required for the common case.** A user who just wants their archive exported should run the bare command and get the right thing.
2. **A long run is observable without log archaeology.** Current behaviour: stderr fills with 2000 "Fetched X" lines per run. That makes "how is it going?" expensive to answer.
3. **The exported manifest is useful for downstream analysis.** Counts and dates aren't enough; ship enough metadata that someone could plot model usage over time without re-parsing every JSON.
4. **No regressions to RateController behaviour or the resume contract.** Phase A's tests are the floor.

## Non-goals

- Notification backends (still deferred; user handles start/stop manually).
- Search index over markdown (deferred to Phase C).
- Asset/file downloads (deferred to Phase C).
- Multi-workspace support (deferred to Phase D).

---

## Item 1, `--include-archived` as default

### Problem

The `--include-archived` flag is opt-in. The investigation in Phase A showed that archived conversations explain the disk-orphan phenomenon: 446 raw files we'd fetched but lost from the index were all archived. Without the flag, every re-list silently drops them, and the export's "live workspace listing" is incomplete by hundreds of conversations.

### Design

```python
p.add_argument(
    "--include-archived",
    action=argparse.BooleanOptionalAction,
    default=True,
    help=(
        "Enumerate archived conversations alongside active ones (default: yes). "
        "Use --no-include-archived to skip them."
    ),
)
```

`argparse.BooleanOptionalAction` (Python 3.9+) gives us `--include-archived` and `--no-include-archived` automatically. Existing scripted users get the new behaviour silently; explicit opt-out remains available.

### Acceptance

- A bare run lists active + archived conversations.
- `--no-include-archived` produces a smaller listing.
- Existing behaviour for `--include-archived` (explicit on) is unchanged.

---

## Item 2. Auto-retry stale transient errors

### Problem

Entries that errored out (network blip, transient 5xx after retry exhaustion) sit in the index with `error="..."` and `fetched=False` until the user passes `--retry-failed`. For a script designed to run autonomously, that's friction. A failure today should be a candidate for retry tomorrow without thinking about flags.

### Design

Add `last_error_iso: str | None = None` to `IndexEntry`. Whenever `process_one` records an error, set `last_error_iso` to now. On startup, before any fetching:

```python
STALE_ERROR_AGE_SEC = 24 * 3600  # default; override with --auto-retry-after-hours

stale_count = 0
for entry in index:
    if not entry.error or not entry.last_error_iso:
        continue
    age = _seconds_since_iso(entry.last_error_iso)
    if age > stale_error_age_sec:
        entry.error = None
        # Leave fetched=False; this entry now goes back into pending.
        stale_count += 1
if stale_count:
    log.info(
        "Auto-retry: cleared error on %d entries last failed >%.0fh ago.",
        stale_count, stale_error_age_sec / 3600,
    )
```

Two important nuances:

1. **Don't auto-retry HTTP 404s.** A 404 marks `fetched=True` (Phase A item 1.3) and has `error="HTTP 404"`. Auto-retry should only un-clear errors on entries with `fetched=False`. The check above naturally does this because 404s are `fetched=True` so they won't be retried (their error stays as a record). To explicitly retry 404s, the user still passes `--retry-failed`.

2. **Don't break the retry-failed contract.** `--retry-failed` should still pick up entries we *didn't* auto-retry (specifically, entries with errors fresher than the threshold, plus 404s). The current logic targets all entries with `e.error`, unchanged.

CLI flag:

```python
p.add_argument(
    "--auto-retry-after-hours",
    type=int,
    default=24,
    help=(
        "Auto-clear `error` on entries whose last failure was older than this many "
        "hours, so they retry naturally next run. Default 24. Set 0 to disable."
    ),
)
```

`--auto-retry-after-hours 0` disables the behaviour entirely.

### Schema migration

`last_error_iso` is a new field on `IndexEntry`. Old index files lack it. The dataclass default (`None`) handles this; the existing forward-compat `load_index` (which filters incoming dicts to known fields) is unaffected.

### Tests

```python
def test_stale_errors_auto_clear_after_threshold(tmp_path):
    # Build an index with one entry that errored 48h ago, one 1h ago.
    index = [
        IndexEntry(id="old", title=None, ..., error="net", last_error_iso=iso_48h_ago),
        IndexEntry(id="new", title=None, ..., error="net", last_error_iso=iso_1h_ago),
    ]
    apply_auto_retry(index, stale_error_age_sec=24*3600)
    assert index[0].error is None
    assert index[1].error == "net"

def test_auto_retry_zero_disables():
    ...
    apply_auto_retry(index, stale_error_age_sec=0)
    assert index[0].error is not None
```

Factor the auto-retry logic into a pure function `apply_auto_retry(index, threshold_sec)` for testability.

### Acceptance

- A run with `--auto-retry-after-hours 1` after a recent failed run picks up the failed entries again, without `--retry-failed`.
- `--auto-retry-after-hours 0` is a no-op even with stale errors present.
- Tests pass.

---

## Item 3. Progress checkpoints

### Problem

Right now, "how is the run going?" requires running a one-off Python script against `state/conversations_index.json`. There's no machine-readable progress trail across time, no easy way to plot pace vs. throttling.

### Design

Append one JSON line to `state/progress.jsonl` every N successful fetches (default 50; CLI `--progress-every-n`). Format:

```json
{"ts":"2026-05-09T13:42:01Z","fetched":1700,"pending":480,"disk_only":446,"level":"L2","total_429s":94,"total_successes":554}
```

Implementation: in `process_one`, after marking the entry fetched and saving the index, increment a counter; when it crosses N, write the line and reset.

```python
# Module-level on FetchPlan or Runner; passed via plan.
plan.progress_counter += 1
if plan.progress_counter >= plan.progress_every_n:
    write_progress_checkpoint(plan, index)
    plan.progress_counter = 0
```

Pure-function `write_progress_checkpoint` for testability:

```python
def write_progress_checkpoint(plan: FetchPlan, index: list[IndexEntry]) -> None:
    fetched = sum(1 for e in index if e.fetched)
    pending = sum(1 for e in index if not e.fetched)
    disk_only = sum(1 for e in index if e.fetched and not e.listed)
    record = {
        "ts": datetime.now(tz=timezone.utc).isoformat(),
        "fetched": fetched,
        "pending": pending,
        "disk_only": disk_only,
        "level": plan.controller.levels[plan.controller.state.level_idx].name
                 if plan.controller else None,
        "total_429s": plan.controller.state.total_429s if plan.controller else 0,
        "total_successes": plan.controller.state.total_successes if plan.controller else 0,
    }
    progress_path = plan.state_dir / "progress.jsonl"
    with progress_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
```

Also: write a final checkpoint at end-of-run regardless of counter, so the file always reflects terminal state.

### Acceptance

- A run with `--limit 100 --progress-every-n 25` writes 4 progress entries (plus 1 final = 5).
- Each entry is one valid JSON object on its own line.
- A second run appends rather than overwrites.

### Why JSONL not JSON

Append-only, line-streamable, robust to truncation. Standard for telemetry.

---

## Item 4, `--quiet` and `--progress` log modes

### Problem

A 2000-conversation run currently produces 2000+ stderr lines. `--verbose` exists but only adds debug; there's no way to ask for *less*. Two specific UX modes worth supporting:

- `--quiet`: log only RateController transitions, errors, and run-end summary. Skip per-fetch lines.
- `--progress`: replace per-fetch lines with a single carriage-return-overwriting status line, like `[1234/2180] L2 (30s drip)  ETA 2h14m`.

### Design

Two flags, mutually exclusive with `--verbose`:

```python
verbosity = p.add_mutually_exclusive_group()
verbosity.add_argument("--verbose", action="store_true", help="Debug logging.")
verbosity.add_argument("--quiet", action="store_true",
                       help="Log only state transitions and errors.")
verbosity.add_argument("--progress", action="store_true",
                       help="Single-line updating progress on stderr; suppress per-fetch logs.")
```

Implementation:

- `--quiet`: set the file handler at DEBUG (full archive) but the console handler at WARNING. Still log transitions (INFO), they're rare.

Wait. The "RateController: ..." transition lines are INFO. To keep them visible in `--quiet`, route them through a dedicated logger or use a custom level. Cleanest: introduce a `KEY_INFO` log level (between INFO and WARNING) for transitions. Then `--quiet` sets console to KEY_INFO. The file handler stays at DEBUG so the full archive is preserved.

Actually simpler: just emit transitions at WARNING level in --quiet mode? That's misleading. Better: use a filter on the console handler that lets through only known "structural" log records, identified by a `key=True` attribute.

```python
class StructuralFilter(logging.Filter):
    def filter(self, record):
        return getattr(record, "structural", False)

# When emitting state transitions:
log.info("RateController: L1 -> L2 (429_escalate)", extra={"structural": True})
```

Tag every "structural" log call (transitions, errors, summary). Per-fetch lines stay untagged. `--quiet` adds the filter to the console handler.

- `--progress`: console handler suppresses INFO; instead a periodic "ProgressPrinter" rewrites stderr in place every K seconds.

```python
class ProgressPrinter:
    def __init__(self, plan, interval_sec=2.0):
        self.plan = plan
        self.interval = interval_sec
        self._task: asyncio.Task | None = None

    async def _loop(self):
        while True:
            self._render()
            await asyncio.sleep(self.interval)

    def _render(self):
        fetched = sum(1 for e in self.plan.index if e.fetched)
        total = len(self.plan.index)
        level = self.plan.controller.current_level_name() if self.plan.controller else "?"
        rate_429 = (self.plan.controller.state.total_429s
                    / max(1, self.plan.controller.state.total_successes))
        sys.stderr.write(f"\r[{fetched}/{total}] level={level} rate_429={rate_429:.2f}    ")
        sys.stderr.flush()
```

Spawn at runner.run() start, cancel at runner.run() end. Final newline on cancel so the prompt comes back clean.

### Tests

```python
def test_structural_filter_passes_tagged():
    record = logging.LogRecord(...); record.structural = True
    assert StructuralFilter().filter(record) is True

def test_structural_filter_blocks_untagged():
    record = logging.LogRecord(...)
    assert StructuralFilter().filter(record) is False
```

### Acceptance

- `--quiet --limit 100` produces fewer than 30 console lines (some transitions, summary).
- `--quiet` still writes the full INFO log to `state/run.log`.
- `--progress --limit 100` shows a single updating line; final state ends with a newline.
- `--verbose`, `--quiet`, `--progress` are mutually exclusive (argparse rejects combinations).

---

## Item 5. Manifest enrichment

### Problem

`manifest.json` currently has counts, date range, workspace info, memories. Useful but not enough to answer questions like "what fraction of my conversations were on GPT-5?" or "what's my median conversation length?" without re-parsing every JSON.

### Design

Compute these at end-of-run from in-memory data plus a single pass over `raw/` to read JSON files we've already written. No extra API calls.

Add to `manifest.json`:

```json
{
  ...existing fields...,
  "model_histogram": {
    "gpt-5-3": 1247,
    "gpt-4o": 388,
    "o1-preview": 32,
    "(unknown)": 87
  },
  "length_percentiles_chars": {
    "p50": 4218,
    "p75": 11203,
    "p90": 32501,
    "p99": 156402
  },
  "branch_stats": {
    "conversations_with_branches": 412,
    "max_branches_in_conversation": 17
  },
  "size_bytes": {
    "raw_total": 1387293421,
    "markdown_total": 421382013
  }
}
```

Implementation: a new `enrich_manifest(manifest, plan, index) -> dict` function called from `write_manifest`. Reads each `raw/{id}.json`, extracts `default_model_slug`, walks the mapping to count branches and characters, accumulates totals.

```python
def enrich_manifest(plan, index):
    model_counts = Counter()
    length_chars = []
    branch_counts = []
    raw_total = 0
    md_total = 0

    for entry in index:
        if not entry.fetched:
            continue
        raw_path = plan.raw_dir / f"{entry.id}.json"
        if not raw_path.exists():
            continue
        size = raw_path.stat().st_size
        raw_total += size
        try:
            data = json.loads(raw_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        model_counts[data.get("default_model_slug") or "(unknown)"] += 1
        mapping = data.get("mapping") or {}
        # Char count of all message text
        char_count = 0
        branch_count = 0
        for node in mapping.values():
            msg = node.get("message")
            if not msg:
                continue
            content = msg.get("content") or {}
            for part in content.get("parts") or []:
                if isinstance(part, str):
                    char_count += len(part)
            if len(node.get("children") or []) > 1:
                branch_count += 1
        length_chars.append(char_count)
        branch_counts.append(branch_count)

    # Markdown directory size
    if plan.md_dir.exists():
        md_total = sum(p.stat().st_size for p in plan.md_dir.glob("*.md"))

    def pct(values, p):
        if not values:
            return None
        sorted_vals = sorted(values)
        idx = min(int(len(sorted_vals) * p / 100), len(sorted_vals) - 1)
        return sorted_vals[idx]

    return {
        "model_histogram": dict(model_counts.most_common()),
        "length_percentiles_chars": {
            "p50": pct(length_chars, 50),
            "p75": pct(length_chars, 75),
            "p90": pct(length_chars, 90),
            "p99": pct(length_chars, 99),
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
```

### Cost

Single pass over `raw/`. On a 2000-conversation export with average raw file ~700KB, that's ~1.4GB of disk read at the end of the run. Cheap (sub-30s on SSD), happens once. No API calls.

### Tests

```python
def test_enrich_manifest_computes_model_histogram(tmp_path):
    # Write a few fake raw files with different model slugs.
    ...
    plan = FetchPlan(raw_dir=tmp_path / "raw", ...)
    enriched = enrich_manifest(plan, index)
    assert enriched["model_histogram"]["gpt-5-3"] == 2

def test_enrich_manifest_handles_missing_raw_files():
    # An entry marked fetched=True but raw file absent shouldn't crash.
    ...

def test_length_percentiles_handles_empty():
    enriched = enrich_manifest(plan_with_no_fetched, [])
    assert enriched["length_percentiles_chars"]["p50"] is None
```

### Acceptance

- `manifest.json` includes the four new sections.
- Numbers are non-zero on a real export.
- Tests pass.

---

## Item 6. Truncated normal jitter

### Problem

Drip-level waits are uniform between `drip/2` and `drip`. That's wide; at L2 the wait varies 15-30s. A truncated normal centered on `drip` with sigma `drip/6` (3-sigma fits within `drip/2`) produces a tighter, more predictable rhythm.

### Design

```python
import statistics

def _jittered_drip(drip_seconds: float) -> float:
    """Sample a wait time clustered near `drip_seconds` with light jitter.

    Truncated normal: centered on drip, sigma = drip/6 so the 3-sigma range
    covers (drip/2, 3*drip/2). Resample if outside (drip/2, drip).
    """
    sigma = drip_seconds / 6
    for _ in range(10):  # bounded retry
        sample = random.normalvariate(drip_seconds, sigma)
        if drip_seconds / 2 <= sample <= drip_seconds:
            return sample
    return drip_seconds  # give up gracefully
```

Drop-in replacement in `RateController.wait_before_request`:

```python
if level.drip_seconds > 0:
    await asyncio.sleep(_jittered_drip(level.drip_seconds))
```

### Tests

```python
def test_jittered_drip_in_bounds():
    for _ in range(1000):
        v = _jittered_drip(30.0)
        assert 15.0 <= v <= 30.0

def test_jittered_drip_centers_near_target():
    samples = [_jittered_drip(30.0) for _ in range(10000)]
    mean = sum(samples) / len(samples)
    # Expected mean is below drip because we resample outside (drip/2, drip)
    # but should still cluster in the upper half.
    assert 22.0 <= mean <= 30.0
```

### Risk

Negligible. If the resample loop spirals, we cap at 10 attempts and fall back. Worst case: the wait is exactly `drip_seconds` 0.001% of the time.

### Acceptance

- Test passes.
- Existing rate-controller tests remain unaffected (waits still in range).

---

## Cross-cutting decisions

### Verbosity flag interaction

`--quiet`, `--verbose`, `--progress` are mutually exclusive (argparse group). Default behaviour is the current per-fetch logging. `--quiet` silences fetches; `--progress` replaces them with an in-place counter; `--verbose` adds DEBUG.

State of the file handler (`state/run.log`) stays at DEBUG regardless. The flags affect only the console handler.

### Per-entry timestamps

Items 2 and 5 both touch `IndexEntry`. Item 2 adds `last_error_iso`. Item 5 doesn't add fields but reads existing ones. No conflict.

### Backwards compat

No persistence schema changes here (just a new optional field on `IndexEntry`). Existing index files load fine; the auto-retry pass simply skips entries with no `last_error_iso` (falls through `if not entry.last_error_iso: continue`).

### Test coverage target

Phase A established a test culture. Phase B should not regress it. Each item adds 2-4 unit tests. Target: maintain >=80% branch coverage of the new functions; existing >=80% on RateController unchanged.

## Implementation sequence

Order is engineering-risk-driven, not user-impact-driven. The first three items are additive and low-risk; do them first to bank quick wins. Items 4 and 5 are bigger, ship later.

1. **Item 1 (`--include-archived` default).** 5 min. One-line diff. Smoke test.
2. **Item 2 (auto-retry stale).** 30 min. Pure function + tests + CLI flag. No interaction with running pacing.
3. **Item 6 (truncated jitter).** 15 min. Drop-in. Tests.
4. **Item 3 (progress checkpoints).** 30 min. JSONL append, plus end-of-run final write.
5. **Item 5 (manifest enrichment).** 45 min. Single pass over raw/, tests.
6. **Item 4 (quiet/progress log modes).** 45 min. The biggest piece; touches logging config and adds an async ProgressPrinter task.

Total: about 2 hours 50 minutes of code + test work. Each step independently shippable.

## Acceptance for Phase B as a whole

After all six items land, a fresh smoke run on the live workspace shows:

- **A.** Bare command (`python chatgpt_export.py --output-dir ./out --session-token-file .session-token.txt`) produces an export that includes archived conversations.
- **B.** A failed run, left for >24h, auto-resumes its failed entries on the next run without `--retry-failed`.
- **C.** `state/progress.jsonl` exists after any non-trivial run and is valid JSONL.
- **D.** `--quiet --limit 100` produces fewer than 30 console lines.
- **E.** `--progress --limit 100` shows a single updating status line.
- **F.** `manifest.json` includes `model_histogram`, `length_percentiles_chars`, `branch_stats`, `size_bytes`.
- **G.** All tests pass; `pytest -q` finishes in <2s.

If all seven pass, Phase B is done.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Default `--include-archived` slows listing on a workspace with thousands of archived items | Listing is paginated and paced through the controller; worst case is a few minutes more startup. Acceptable given the alternative is silently dropping data |
| Progress printer interferes with `--verbose` debug output | Mutually exclusive flags; combinations rejected |
| Auto-retry loops on a server that's permanently 5xx-ing one specific conversation | Each retry consumes RateController budget; the controller will throttle the retries naturally. Plus `--auto-retry-after-hours 0` opt-out exists |
| Manifest enrichment adds 30-60s to end-of-run | Document; consider `--skip-enrichment` flag if it ever bites |
| `argparse.BooleanOptionalAction` requires Python 3.9+ | Already required by curl_cffi; non-issue |

## Open questions

1. **Progress checkpoint cadence default.** 50 fetches feels right at the throttled-mode pace (~1/min => one checkpoint per hour). At burst rate (~10/sec) it'd be 5 entries per second, too noisy. Might need a min-interval-between-checkpoints (e.g., 30s floor regardless of count). Recommendation: ship with both `--progress-every-n 50` and an internal floor of 30 seconds; revisit if logs get noisy.

2. **Should `--quiet` suppress the "Listed N conversations so far" pagination log?** Probably yes, those are progress-during-startup, not structural events. Recommendation: tag listing-progress logs as non-structural, suppressed under `--quiet`.

3. **`enrich_manifest` and incomplete runs.** If the export hasn't finished, percentiles are partial. Should the enriched manifest reflect that explicitly (e.g., a `partial: true` flag)? Recommendation: yes, set `partial = (runner_state != "COMPLETE")`.

4. **Should `last_error_iso` also capture `last_attempt_iso` for successful fetches?** Useful for "when did I last touch this conversation?" but expensive to write on every success. Out of scope for Phase B; revisit if anyone asks.

## Sources

- [SPEC_PHASE_A.md](SPEC_PHASE_A.md), the foundation this builds on
- [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md), where Phase B items came from
- [Python BooleanOptionalAction docs](https://docs.python.org/3/library/argparse.html#argparse.BooleanOptionalAction)
- [JSONL format spec](https://jsonlines.org/), format choice for progress checkpoints
