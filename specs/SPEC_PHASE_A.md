# Phase A Spec. Complete the Data Picture

**Status:** Proposed
**Scope:** The five highest-impact items from [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md): orphan citizenship, archived inclusion, burst-level pacing, list-endpoint pacing, and RateController unit tests.
**Predecessors:** [SPEC_RATE_CONTROLLER.md](SPEC_RATE_CONTROLLER.md), [SPEC_RUNNER_FIXES.md](SPEC_RUNNER_FIXES.md), [SPEC_AUTONOMOUS_RUNNER.md](SPEC_AUTONOMOUS_RUNNER.md)

---

## TL;DR

Five focused changes, each shippable on its own. Together they (a) make the export's manifest reflect 100% of the data we have on disk, not just the subset currently listed, and (b) eliminate two known sources of unnecessary 429s (cold-start under-utilization and unpaced list-endpoint bursts). Plus tests, so the next refactor doesn't break the pacing logic that took three iterations to get right.

Total effort: ~6 hours of careful work. After Phase A, the export reaches genuine COMPLETE without manual intervention on any workspace, including ones with archived conversations or projects.

## Goals

In priority order:

1. **The export's manifest reflects everything on disk.** No more "446 raw files we don't know what they are." Disk-only orphan files must appear in the index, the manifest, and any future search/analysis tooling.
2. **Cold starts use available burst capacity.** A fresh-bucket workspace can absorb ~150 fast fetches; we shouldn't cap at 12/min when 120/min works.
3. **Listing doesn't drain the bucket invisibly.** The list endpoint shares the rate-limit budget with conversation fetches; route it through the same controller.
4. **Future changes don't regress the controller.** Adding tests now is cheaper than discovering a regression in production six weeks from now.

## Non-goals

- Notification backends (deferred; user explicitly handles start/stop manually).
- Multi-workspace orchestration.
- Image/file asset downloading (deferred to Phase C).
- Project/folder metadata enrichment (deferred to Phase C).

---

## Item 1. Orphan-disk citizenship

### Problem

The current reconciliation pass marks index entries as `fetched=True` if `raw/{id}.json` exists. But for raw files whose ID is *not* in the current listing (446 of them in our run), nothing happens, the file is on disk, the data is real, but the index has no entry, the manifest reports the wrong count, and nothing in the rest of the pipeline knows the conversation exists. They're ghost data.

### Design

Add a `listed: bool = True` field to `IndexEntry`. Run a second pass after the existing reconciliation:

```python
# Pass 1 (existing): for each entry not yet fetched, mark fetched if disk has it.
for entry in index:
    if not entry.fetched and (raw_dir / f"{entry.id}.json").exists():
        entry.fetched = True

# Pass 2 (new): for each disk file with no index entry, create one.
known_ids = {e.id for e in index}
for raw_path in raw_dir.glob("*.json"):
    cid = raw_path.stem
    if cid in known_ids:
        continue
    try:
        data = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning("Could not parse orphan raw/%s: %s", raw_path.name, e)
        continue
    index.append(IndexEntry(
        id=cid,
        title=data.get("title"),
        create_time=data.get("create_time"),
        update_time=data.get("update_time"),
        fetched=True,
        listed=False,
    ))
```

### Behavior

- `pending = [e for e in index if not e.fetched and not e.error]` is unchanged. Orphans don't add work.
- `manifest.json` gets a new `disk_only_count` field: number of fetched entries with `listed=False`.
- `--retry-failed` ignores `listed=False` entries unless they have an error (since they came in via disk reconciliation, not via fetch failure).
- Markdown filenames already include the ID, so orphans get rendered into `markdown/` on first reconciled run (if `markdown_only`/`json_only` permits).

### Migration

Existing index files use old schema (no `listed` field). The dataclass default of `True` handles this, old entries are assumed listed at the time of their original fetch, which is correct.

### Acceptance

- After running once on a workspace with N raw files, `len(index) >= N`.
- `manifest.json` includes a `"disk_only_count"` integer >= 0.
- A subsequent re-list does not lose `listed=False` entries.

---

## Item 2, `--include-archived` investigation and default

### Problem

We've never run with `--include-archived` set. The 446 disk-orphans may simply be archived conversations that fall out of the default listing. The flag exists in the CLI but is opt-in.

### Design

Two-phase: investigate, then decide.

**Investigate (one-time, manual):**

1. Run once with `--include-archived` against the live workspace.
2. Compare the new listing's IDs against the existing 446 disk-orphan IDs.
3. If overlap is high (>50%): archived inclusion is the answer; flip the default.
4. If overlap is low: orphans are some other category (deleted, project-only, etc.); document and continue investigating.

**Make default if validated:**

```python
p.add_argument(
    "--include-archived",
    action=argparse.BooleanOptionalAction,
    default=True,                                        # <- now default
    help="Enumerate archived conversations alongside active ones (default: yes)."
)
```

`--no-include-archived` opts out for users who don't want them.

### Acceptance

- Document the investigation result in `STATUS.md`.
- If flipped to default: a smoke run shows the listing returning more conversations than `--no-include-archived` does.
- If not flipped: the orphans are explained (e.g., "these are conversations from a deleted Project") in `STATUS.md`.

---

## Item 3. L_neg1 burst level

### Problem

A fresh-bucket workspace can absorb ~150 fast fetches before any throttling. Current L0 = 5s drip = 12/min, leaving the burst capacity unused. Every cold start (and every recency-window-triggered reset) loses 10-15 minutes of free throughput.

### Design

Prepend a faster level to the ladder:

```python
RateLevel("L_BURST", drip_seconds=0.5, cool_seconds=0, return_level_idx=1, is_cool=False),
```

Renumber existing levels (L0 -> L1, L1 -> L2, ...) and rename them in display. The persisted `level_idx` becomes ambiguous across the ladder change, so:

**Migration:**

On startup, if the persisted `state/rate_controller.json` has a `level_idx` value but the ladder length doesn't match (we've added a level), bump every persisted `level_idx` by 1 (or wipe the state and start at L_BURST). Cleanest: bump.

```python
def _migrate_state(state, current_ladder_len, prior_ladder_len):
    if current_ladder_len == prior_ladder_len:
        return state
    if current_ladder_len == prior_ladder_len + 1:
        log.info("RateController: ladder grew by 1 level; bumping persisted index.")
        state.level_idx = min(state.level_idx + 1, current_ladder_len - 1)
    return state
```

Persist a `ladder_version` field in the state file to make migration explicit:

```json
{
  "ladder_version": 2,
  "level_idx": 0,
  ...
}
```

`ladder_version=1` was implicit (10 levels). `ladder_version=2` is 11 levels with L_BURST prepended.

### Behavior

- New runs start at L_BURST (0.5s drip), absorb burst capacity.
- First 429 escalates to L0 (5s drip).
- L_BURST decays back from L0 only via the success-decay rule (so we don't oscillate).
- After `--rate-recency-window-min` of idleness, cold-start at L_BURST again.

### Acceptance

- Cold start from no-state, fetches first 50 conversations in < 30 seconds (was ~4 minutes at L0).
- After the first 429, level transitions L_BURST -> L0 logged in `rate_controller.history.jsonl`.
- A run with `--force-rate-reset` always lands at L_BURST.

---

## Item 4. List endpoint paced through controller

### Problem

The conversation list endpoint (`/backend-api/conversations?offset=N`) bypasses the controller. A re-list fires ~22 list requests in quick succession (~1 per second), each consuming ~1 token from the same rate-limit bucket the controller is trying to manage. By the time fetching starts, the bucket has been silently drained.

### Design

Wire `controller` into `fetch_conversation_list`. It already uses `backend_get`, which already accepts a `controller` keyword argument; we just need to thread it through and pass it from `amain`.

```python
async def fetch_conversation_list(
    client, auth, *, is_archived=False, limit_total=None,
    controller=None,                                 # new
):
    items = []
    offset = 0
    while True:
        params = {"offset": offset, "limit": LIST_PAGE_SIZE, "order": "updated"}
        if is_archived:
            params["is_archived"] = "true"
        data = await backend_get(
            client, auth, "/backend-api/conversations",
            params=params, controller=controller,    # threaded through
        )
        ...
```

In `amain`, construct the controller before listing and pass it in:

```python
# Construct controller earlier, before listing
controller = RateController(...)
list_items = await fetch_conversation_list(
    client, auth, limit_total=args.limit, controller=controller,
)
```

### Subtle decision: 429s on list pages

The controller's `on_429` increments `total_429s` and escalates the level. Should list-page 429s count? Two views:

- **Yes:** they represent the same bucket pressure; ignoring them means our state lies.
- **No:** list pages are infrequent and bursty by nature; counting them inflates the level for the fetch phase.

**Decision:** Yes, count them. The controller's whole premise is "the bucket is shared; pace everything." Excluding listing would be self-deception.

### Acceptance

- `state/run.log` shows `RateController: ...` lines during the listing phase, not just the fetching phase.
- A re-list does not fire >5 consecutive list pages without at least one drip-level wait.
- If a list page returns 429, the controller escalates, the next list page waits the new level's drip.

---

## Item 5. RateController unit tests

### Problem

The controller has 7 transition rules (escalate, decay, cool-enter, cool-complete, retry-after-honor, max-cool-stuck, recency-window-reset). Three iterations of bug-fixing later, no unit tests exist. The next refactor will break something.

### Design

Add `tests/test_rate_controller.py`. Mock-free where possible: the controller's three hooks (`wait_before_request`, `on_429`, `on_success`) are async but pure, given a state and inputs, the output state is deterministic. The only async dependency is `asyncio.sleep`, which we monkeypatch.

```python
import pytest
import chatgpt_export as mod

@pytest.fixture
def controller(tmp_path, monkeypatch):
    sleeps = []
    async def fake_sleep(s):
        sleeps.append(s)
    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    c = mod.RateController(
        levels=mod.default_rate_levels(),
        decay_after_successes=3,         # smaller for tests
        recency_window_min=60,
        state_path=tmp_path / "rc.json",
        history_path=tmp_path / "rc.history.jsonl",
        stuck_after_max_cools=2,
    )
    c._sleeps = sleeps
    return c

@pytest.mark.asyncio
async def test_escalates_on_429(controller):
    assert controller.state.level_idx == 0
    await controller.on_429(retry_after_sec=None)
    assert controller.state.level_idx == 1
    await controller.on_429(retry_after_sec=None)
    assert controller.state.level_idx == 2

@pytest.mark.asyncio
async def test_decay_after_successes(controller):
    await controller.on_429(None)
    await controller.on_429(None)
    assert controller.state.level_idx == 2
    for _ in range(3):                    # decay_after_successes=3
        await controller.on_success()
    assert controller.state.level_idx == 1

@pytest.mark.asyncio
async def test_retry_after_is_honored(controller):
    controller._sleeps.clear()
    await controller.on_429(retry_after_sec=42)
    assert 42 in controller._sleeps

@pytest.mark.asyncio
async def test_cool_level_sleeps_then_returns(controller):
    # force level to L4 (first cool level)
    for _ in range(4):
        await controller.on_429(None)
    assert controller.levels[controller.state.level_idx].is_cool
    controller._sleeps.clear()
    await controller.wait_before_request()
    # cool sleep happened
    assert any(s >= 300 for s in controller._sleeps)
    # transitioned to return level
    assert not controller.levels[controller.state.level_idx].is_cool

@pytest.mark.asyncio
async def test_recency_window_resets_state(tmp_path, monkeypatch):
    # write a state file with last_429 long ago
    old_state = {
        "level_idx": 5, "consecutive_successes": 0,
        "consecutive_max_cool_failures": 0, "total_429s": 100,
        "total_successes": 200,
        "last_429_iso": "2020-01-01T00:00:00+00:00",
        "last_transition_iso": "2020-01-01T00:00:00+00:00",
        "cool_until_iso": None,
    }
    (tmp_path / "rc.json").write_text(json.dumps(old_state))
    c = mod.RateController(... recency_window_min=60 ...)
    assert c.state.level_idx == 0   # reset to L0

@pytest.mark.asyncio
async def test_stuck_after_max_cool_failures(controller):
    # walk to max level
    for _ in range(len(controller.levels)):
        await controller.on_429(None)
    # repeat 429s at max should accumulate consecutive_max_cool_failures
    for _ in range(2):
        await controller.on_429(None)
    assert controller.should_stop_for_human()

@pytest.mark.asyncio
async def test_success_resets_max_cool_failures(controller):
    for _ in range(len(controller.levels) + 1):
        await controller.on_429(None)
    assert controller.state.consecutive_max_cool_failures > 0
    await controller.on_success()
    assert controller.state.consecutive_max_cool_failures == 0
```

Plus tests for the burst-level migration once Item 3 lands.

### Acceptance

- `pytest tests/test_rate_controller.py` passes with >=8 test cases.
- Branch coverage of `RateController` >= 80% (measured with `coverage run -m pytest`).
- Tests run in <2 seconds (no real sleeps).

---

## Cross-cutting decisions

### Persistence schema versioning

Items 1, 3 both touch on-disk schemas. Adopt one rule consistently:

- Top-level state files (`runner.json`, `rate_controller.json`) get a `schema_version` field.
- On load, if the version is older than current, run a migration function.
- If newer, log a warning and accept what we can (forward-compatibility is not a goal but graceful degradation is).

Implementation: a 5-line `_migrate(state, from_version, to_version)` per state file.

### Backwards-compat with in-flight runs

The user has a partial export at `chatgpt-export/` with index entries from before this work. Phase A must not require deleting that directory. Specifically:

- Existing `IndexEntry` records get `listed=True` by default (Item 1).
- Existing `rate_controller.json` migrates `level_idx` up by 1 if ladder grew (Item 3).
- No other state files change shape.

### Logging changes

Each item adds at most one new log line per occurrence:

- Item 1: `Created N index entries from disk-only raw files.` (once per startup, only if N > 0)
- Item 2: no new lines (just changes which path is taken)
- Item 3: `RateController: starting at L_BURST (...)` (once per startup, when applicable)
- Item 4: `RateController: paced list page N (level=L_BURST, drip=0.5s)` (every list page, INFO level)
- Item 5: tests don't run in production logs

## Implementation sequence

Each step shippable on its own.

1. **Item 5 (tests)**, *first*, against the existing controller code. No behavior change; we want the safety net before we add new behavior. ~2 hours.
2. **Item 1 (orphans)**, additive, no risk to existing flows. ~30 min.
3. **Item 2 (archived)**, one-line CLI default change *after* an investigation run. ~5 min.
4. **Item 4 (list pacing)**, thread `controller` through `fetch_conversation_list`. ~20 min.
5. **Item 3 (burst level)**, last because it's the schema-migration heavy one and we want all tests passing first. ~30 min plus migration tests.

Total: ~3.5 hours of code + 30 min of investigation + 30 min of validation runs.

## Acceptance for Phase A as a whole

After all five items land, a fresh smoke run on the live workspace shows:

- **A.** Cold start fetches the first 50 conversations in <30 seconds (Item 3).
- **B.** Listing phase shows controller pacing in `state/run.log` (Item 4).
- **C.** End-of-run manifest's `disk_only_count` matches `find raw/ | wc -l` minus listed entries (Item 1).
- **D.** A second run with `--include-archived` enumerates more conversations than the first run (Item 2, if the experiment shows archived inclusion is the cause of orphans).
- **E.** `pytest tests/` passes (Item 5).

If all five pass, Phase A is done.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Burst level (L_BURST) drains the bucket faster than it refills, hurting throughput long-term | Easy revert: just remove the level, bump persisted state down 1. Validation run watches first-30-min 429 count |
| Orphan ingestion finds malformed/partial JSON files from prior interrupted writes | Pass-2 reconciliation wraps `json.loads` in try/except, logs and skips bad files |
| `--include-archived` doubles the listing time | Already paginated, just more pages. Worst case: minutes more startup. Acceptable |
| Test suite drifts from production code | CI hook (when we add CI). For now, run before every commit; `pytest -q` is fast enough |
| List-pacing changes break the listing during high-throttle periods (controller cools mid-list) | List requests are paced but their 429s shouldn't trigger STUCK; consider a `count_for_stuck=False` flag on `controller.on_429`. Document and decide during impl |

## Open questions to resolve before coding

1. **Should orphan-only entries get re-rendered to markdown on each run?** Currently markdown is written once at fetch time. If the user passes `--markdown-only` on a later run, should orphans get markdown generated from their on-disk JSON? Recommendation: yes, optionally, behind `--regenerate-markdown` flag. Outside Phase A scope but worth noting.

2. **L_BURST drip = 0.5s or faster?** The empirical burst peak was 100/min (~0.6s/req). 0.5s is conservative. We could go to 0.3s if cold-start data warrants it. Recommendation: ship 0.5s, validate, tune in a follow-up if needed.

3. **Should `--no-include-archived` be the user-friendly name, or should we remove the flag entirely once we make it default?** Recommendation: keep `--no-include-archived` for users who genuinely don't want archived; explicit opt-out is friendlier than no option.

4. **What's the right way to expose `disk_only_count` in the run-end summary?** Currently the script prints `Fetched: X / Y`, for orphans, X may exceed Y if we're not careful. Recommendation: print as `Fetched: X / Y (+ Z disk-only)` when Z > 0.

## Sources

- [SPEC_RATE_CONTROLLER.md](SPEC_RATE_CONTROLLER.md), the algorithm Phase A extends
- [SPEC_RUNNER_FIXES.md](SPEC_RUNNER_FIXES.md), the v1.1 lessons that informed disk-vs-index reconciliation
- [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md), where Phase A came from
- [pytest-asyncio for async test support](https://pytest-asyncio.readthedocs.io/)
