# Runner Refinements. Design Spec

**Status:** Proposed
**Author:** Drafted from observed behavior of the v1 runner on 2026-05-08
**Predecessor:** [SPEC_AUTONOMOUS_RUNNER.md](SPEC_AUTONOMOUS_RUNNER.md)

---

## 1. Context

The v1 runner (`Runner` class shipped earlier today) works, it transitions ACTIVE / COOLING / SLEEPING / NEED_HUMAN / COMPLETE, persists state, and survives restart. First production run validated the core flow:

```
Started ACTIVE
Fetched 5 conversations across ~3 minutes (heavy 429s throughout)
Governor signaled degradation after 5 fetches
Runner: ACTIVE -> SLEEPING
Sleeping 15 minutes (interval idx 1/5)
```

Watching it run surfaced a tight set of issues. Some are bugs, some are wasted work, some are missing affordances that turn out to matter. This spec packages all of them.

## 2. Goals

In priority order:

1. **Correctness:** stop retrying entries that will never succeed; don't refetch entries we already have on disk; honor the spec'd sleep ladder.
2. **Efficiency:** when the bucket reopens, find out quickly without burning the active window; don't carry stale per-request delay across sleeps.
3. **Robustness:** make ladder decay back to zero on sustained success, so a long export that hits one bad patch isn't permanently sleeping at 240-min intervals.
4. **Honesty:** either fix concurrency > 1 or document that it doesn't currently parallelise.
5. **Observability:** make state transitions and re-list deltas readable from the log without grepping JSON.

## 3. Non-goals

Same as v1: no GUI, no notifier (yet), no MCP-based cookie auto-refresh.

## 4. Issues, ranked

### 4.1 [BUG] Sleep ladder skips the 5-min entry

**Observed:** First short ACTIVE window (5 fetches) transitioned straight to SLEEPING with `sleep_interval_idx=1` -> 15 minutes. The spec ladder is `[5, 15, 30, 60, 120, 240]`; we were supposed to start at 5.

**Root cause:** the transition advances the index *before* using it:

```python
new_idx = min(self.data.sleep_interval_idx + 1, ...)
self._transition(SLEEPING, sleep_interval_idx=new_idx,
                 wake_after_iso=_wake_after_minutes(SLEEP_INTERVALS_MIN[new_idx]))
```

**Fix:** sleep at the *current* idx, advance for *next time*:

```python
sleep_min = SLEEP_INTERVALS_MIN[self.data.sleep_interval_idx]
next_idx  = min(self.data.sleep_interval_idx + 1, MAX_IDX)
self._transition(SLEEPING, sleep_interval_idx=next_idx,
                 wake_after_iso=_wake_after_minutes(sleep_min))
```

The persisted `sleep_interval_idx` then represents "what we'll do next time," and `wake_after_iso` is the source of truth for the current sleep duration.

**Severity:** medium. We're sleeping 3x longer than intended on the first cool-down. Compounds across cycles.

### 4.2 [BUG] Governor ceiling is still 15s

**Observed:** the governor pushed `current_delay_ms` to 15000ms during the active window before the runner cooled it down. The class default is now 5000, but `amain` still constructs `RateGovernor(base_delay_ms=args.delay_ms, max_delay_ms=15_000)`.

**Fix:** change `amain` to use the class default (drop the explicit override) or pass `5_000`. Same change in two characters.

**Severity:** medium. Per-request delay above ~5s is wasted, the runner state machine should be making the "wait longer" decision, not the governor.

### 4.3 [BUG] Permanent failures are never marked terminal

**Observed:** `process_one` records `entry.error` but never sets `entry.fetched = True` for 404s or for exceptions after retry exhaustion. So:

- `pending = [e for e in index if not e.fetched]` returns those entries forever.
- The runner can never reach COMPLETE if any entry 404'd.
- Each run wastes one cycle re-attempting deleted conversations.

**Fix:** introduce a tri-state for entry status. Two equally clean options:

- Add `permanent_failure: bool = False` field. `pending = [e for e in index if not e.fetched and not e.permanent_failure]`.
- Or: treat `entry.fetched = True` as "we're done with this entry" and rely on `entry.error` to distinguish success from terminal failure.

Option B requires fewer code changes and matches the existing "`fetched` means we won't ask again" mental model. Picking B unless someone objects.

Behavior:

- HTTP 404 -> set `fetched = True`, set `error = "HTTP 404"`. Counted as failed in summary, won't be retried in normal runs.
- Other exceptions after MAX_RETRIES -> set `error` only, leave `fetched = False`. These are transient and worth re-trying next run.
- `--retry-failed` flag should clear `error` AND `fetched` for any entry with an error, so 404s can also be force-re-attempted if the user thinks they were transient.

**Severity:** high. Without this fix, the runner will never complete on a workspace with any deleted conversations.

### 4.4 [WASTE] Re-listing drops entries we have on disk

**Observed:** Counts across runs: 2180 -> 2024 -> 1734. Disk has 328+ raw JSON files; index only knew about 130 fetched after the latest re-list. Conversations that get archived or unlisted between runs fall out of the index entirely, taking their `fetched: true` flags with them. If they re-appear in a later list, we fetch them again from scratch.

**Fix:** during index-build, before deciding whether an entry is `fetched`, check `raw/{id}.json` on disk. If present, mark `fetched=True` regardless of prior index state. Optionally also re-derive `title`, `update_time` from the file so the index reflects the saved data.

This makes the disk the source of truth for "what we have," which is more honest than the index. The index becomes a control plane (queue of work) on top of the data plane (raw/).

**Severity:** medium. Currently bearable because re-list happens infrequently, but on a workspace where conversations move in and out of "listed" state we'd burn the rate-limit bucket on duplicate work.

### 4.5 [WASTE] Governor delay is not reset on wake from sleep

**Observed:** governor pushed delay to 15000ms during the ACTIVE window that triggered SLEEPING. After the sleep, `governor.reset_window()` is called, but `current_delay_ms` is not. So the very first request after a 15-minute sleep waits up to 15 seconds before firing.

**Fix:** add a `reset_for_new_window()` method on the governor that:

- Clears the recent-outcome window (existing behavior).
- Resets `current_delay_ms` to `base_delay_ms`.
- Resets `success_streak` to 0.

The runner calls this when transitioning *into* ACTIVE from any non-ACTIVE state.

**Severity:** low. Saves a few seconds per wake but consistent with the "fresh start" intent of the transition.

### 4.6 [MISSING] Sleep ladder never decays after sustained success

**Observed:** `sleep_interval_idx` only ever increases. The spec called for "Reset to 5min after a successful ACTIVE window of >100 fetches." Not implemented.

**Fix:** in the ACTIVE -> COOLING/SLEEPING transition logic:

```python
if fetched_this_window >= LADDER_RESET_THRESHOLD:  # default 100
    next_idx = 0
elif fetched_this_window < SHORT_ACTIVE_THRESHOLD:  # default 10
    next_idx = min(self.data.sleep_interval_idx + 1, MAX_IDX)
else:
    next_idx = self.data.sleep_interval_idx  # neither escalate nor reset
```

This means a healthy stretch resets the ladder; a marginal stretch holds it; a bad stretch escalates. Independent of which sleep state we transition to (COOLING vs SLEEPING).

**Severity:** medium. On a multi-day run, without decay we'd plateau at 240-min sleeps even after the workspace's rate limit fully recovered.

### 4.7 [MISSING] No probe-then-ramp after wake

**Observed:** every wake from SLEEPING goes straight back into the full ACTIVE loop. The first request after wake fires at full intended rate; if the bucket's still dry, we burn the first ~5 fetches of the next window proving it, then go back to sleep.

**Fix:** insert a PROBING sub-state between waking and fully ACTIVE. PROBING fetches *one* conversation:

- Success on first attempt (no 429) -> transition to ACTIVE with the ladder *decayed by one*. We have positive evidence the bucket is open.
- 429s on the probe -> immediately transition back to SLEEPING at the *next* idx. We have evidence the bucket is still dry.

This lets a probe fail cheaply (~5s of HTTP + a state transition) instead of consuming the next ACTIVE window.

Implementation note: PROBING is a thin wrapper over `process_one` that observes the governor's `total_429` delta. Don't make it a separate code path, reuse the worker.

**Severity:** medium. Saves 30-90s per wake when the bucket isn't actually open.

### 4.8 [HONESTY] Concurrency > 1 silently does nothing

**Observed:** `Runner._run_active_window` processes entries in a sequential `for` loop with a `Semaphore(1)`. The `--concurrency` flag is accepted but ignored.

**Fix:** two acceptable options:

- **Option A:** Restrict `--concurrency` to 1 in the runner path; emit a warning if user passes higher. Document that parallel fetches were tried and didn't help in throttled conditions.
- **Option B:** Implement real concurrency in the active window. Spawn N workers from a shared queue, check `should_cool_down()` between batches, cancel in-flight tasks on cool-down (caller may need to handle partial entries gracefully).

Picking A. We tried concurrency 4 in early runs and it accelerated 429-bucket drainage without improving throughput long-term. Until we have evidence that parallelism helps in the runner regime, single-worker is honest. If we revisit later, the fix is localised.

**Severity:** low. Doesn't break anything; just misleading.

### 4.9 [DEAD CODE] AuthError handling in amain is unreachable

**Observed:** the runner internally catches `AuthError` and transitions to NEED_HUMAN. The `try / except AuthError` around `runner.run()` in `amain` is therefore dead.

**Fix:** delete the outer try/except. Trust the runner. If a future code path raises AuthError outside the runner (e.g. during initial auth in `amain`), it'll propagate up to `main()`'s top-level handler, which should also be taught to print the friendly cookie-refresh message.

**Severity:** trivial. Code hygiene.

### 4.10 [OBSERVABILITY] Re-list deltas should be visible

**Observed:** between runs, the index can grow by 100s or shrink by 100s of entries. The only signal is the `Found N conversations in workspace` log line and a comparison against memory.

**Fix:** when building the new index, compute `added = new_ids - old_ids` and `removed = old_ids - new_ids`. Log:

```
Re-list: 1734 conversations (now); 2024 prior; +12 added, -302 removed.
```

Append a row to a new file `state/list_deltas.jsonl`:

```
{"ts": "...", "total": 1734, "prior_total": 2024, "added": 12, "removed": 302, "removed_ids": ["abc", ...]}
```

Useful for post-mortem on "where did 446 conversations go?" Disk-vs-index reconciliation (4.4) makes the data side fine; this delta log makes the *human* side investigable.

**Severity:** low. Pure observability.

### 4.11 [ROBUSTNESS] STUCK state from v1 spec is not implemented

The v1 spec defined STUCK = three failed 240-min probes -> halt and notify. v1 ships without it; the runner just keeps SLEEPING at 240-min forever if rate limits never recover.

**Fix:** add a `consecutive_max_sleep_failures` counter. Increment on a wake-then-immediately-sleep cycle while at idx=MAX. After 3, transition to STUCK with a clear `stuck_reason`. Log loudly. Exit non-zero so `--unattended` mode (when added) can trigger a notifier.

For now, without notifications, STUCK functions as a safety net: the script halts after ~12 hours of fruitless sleeping rather than running indefinitely.

**Severity:** medium. Wasn't urgent in v1 because someone is watching the script; becomes urgent when we move to truly unattended operation.

## 5. Implementation order

Each step is independently shippable. Suggested order (highest correctness impact first):

1. **4.3** terminal-failure handling (blocks COMPLETE without it).
2. **4.4** disk-vs-index reconciliation (prevents wasted refetches across re-lists).
3. **4.1** sleep-ladder bug.
4. **4.2** governor ceiling.
5. **4.5** + **4.6** governor delay reset on wake; ladder decay on sustained success. These pair naturally; ship together.
6. **4.7** probe-then-ramp PROBING sub-state.
7. **4.10** re-list delta logging.
8. **4.11** STUCK state.
9. **4.8** concurrency honesty (restrict > 1 with a warning).
10. **4.9** dead-code cleanup.

Steps 1-4 are within an hour of careful work. 5-8 are the larger pieces. 9-10 are cleanup that should ship with whichever other change is in flight.

## 6. Acceptance tests

After all changes, verify:

- **A.** Run with `--limit 3` against a fresh dir: completes, exits 0, `runner.json` shows COMPLETE.
- **B.** Run, kill mid-SLEEPING, restart same command: resumes the remaining sleep, then proceeds. Both behaviors visible in `runner.history.jsonl`.
- **C.** Force a 404 on a known-deleted conversation ID by editing the index: that entry is marked `fetched=True` with `error=HTTP 404`, doesn't show up in next run's pending.
- **D.** Delete a `raw/{id}.json` file and re-run: the entry's `fetched` flag is reset to False during reconciliation, and the conversation is re-fetched.
- **E.** Manually edit `runner.json` to set `sleep_interval_idx=5, state=SLEEPING, wake_after_iso=<future>`: re-run waits the remaining time, wakes, attempts a probe, transitions appropriately.
- **F.** With cookies expired (corrupt `.session-token.txt`): runner transitions to NEED_HUMAN, exits with code 2, prints a clear cookie-refresh instruction.

## 7. Open questions (for the committer to decide before coding)

1. **Disk reconciliation strictness.** When we find `raw/{id}.json` for an entry not in the current list, do we (a) keep it as fetched but tagged "no longer listed," (b) remove it from the index entirely (data still on disk), or (c) keep it fetched and unlabeled? Recommendation: (a), with a `listed: bool` flag on `IndexEntry`. Doesn't change behavior but makes the manifest's "current workspace state" calculable.

2. **PROBING ladder decay.** A successful probe could reset the ladder to 0, or only step it back by one. Recommendation: step back by one. A single probe is weak evidence; full reset should require an ACTIVE window of >= LADDER_RESET_THRESHOLD.

3. **STUCK threshold.** The v1 spec says 3 consecutive 240-min failures (~12 hours). Should it be configurable? Recommendation: yes, `--stuck-after-max-sleeps N` flag, default 3.

4. **Should `--retry-failed` also clear `permanent_failure`/`fetched=True+error`?** Recommendation: yes. The user is explicitly asking to retry; honor that.
