# Rate Controller. Design Spec

**Status:** Proposed
**Predecessors:** [SPEC_AUTONOMOUS_RUNNER.md](SPEC_AUTONOMOUS_RUNNER.md), [SPEC_RUNNER_FIXES.md](SPEC_RUNNER_FIXES.md)
**Author:** Drafted from observed behavior 2026-05-08 to 2026-05-09

---

## TL;DR

The current pattern (burst-then-sleep) wastes ~82% of requests on 429 retries because the per-request retries themselves consume rate-limit budget. Replace it with a **discrete-level rate controller**: deterministic delay-between-requests escalation on 429s, fixed cooling periods at high-pressure levels, and recovery via sustained-success counting. Net effect: the system paces just under the server's threshold instead of repeatedly slamming into it.

This is the user's proposal, refined with two additions (success-driven decay; honor `Retry-After`) and one substitution (discrete drip levels with explicit transitions instead of the v1 governor's continuous multiplicative scaling).

## 1. Empirical findings from production logs (2026-05-08)

Mined from `state/run.log` across every run today:

```
Top 10 busiest minutes:
  09:37:00: 114 fetched, 0 429s    (initial burst)
  09:36:00:  66 fetched, 0 429s
  16:02:00:  45 fetched, 0 429s    (post-cool burst)
  16:00-01:  ~40 fetched each
  09:38:00:  21 fetched, 16 429s   <-- bucket starts emptying

Total fetches in log:        952
Total 429 events:            779
429-per-fetch ratio:         0.82
ACTIVE-window fetch counts:  [23, 23, 23, 23, 23, 23, 24, 23, 23, 23, 24]
ACTIVE windows analyzed:     11
```

Three concrete observations:

1. **Initial burst capacity is large.** A fresh start or long-idle account can sustain ~100 req/min for 1-2 minutes before any throttling. Suggests a token-bucket style limit with bucket size ~150-200.
2. **Steady-state ACTIVE windows produce a freakishly consistent ~23 fetches.** Same number across 11 different cycles. Strongly suggests a per-window quota that refills during sleep.
3. **429 retries dominate request volume in throttled mode.** 779 of 952 requests (82%) were retries. Every successful fetch in throttled mode pays a ~1.6x request multiplier in 429s.

Implication: at ~23 useful fetches per 15-min sleep cycle, we're sustaining ~92/hour useful work in throttled mode. A pure steady drip at 1 req per 40s = 90/hour with **zero 429 retry overhead**, so the steady-state efficiency is comparable. But steady drip never enters cooling mode at all if it stays under threshold, so its real-world throughput could be 2-3x what we're getting.

## 2. Industry context

What the literature says (sources at end):

- **OpenAI's own guidance** on 429 handling: exponential backoff with jitter, plus a `Semaphore`-bounded concurrency cap. Their cookbook treats this as the default pattern.
- **Token bucket + exponential backoff** is the recommended *combination* for rate-limited scrapers. Bucket models the steady allowed rate; exponential backoff handles transient overruns.
- **Adaptive concurrency** (Netflix concurrency-limits, Envoy adaptive_concurrency, Vector ARC): Gradient/AIMD/Vegas algorithms adjust *concurrency limits* based on observed latency. Useful when the server's limit is hidden but signals (latency, queueing) are observable. **For our case the signal is 429 itself, not latency.**
- **Vector ARC (AIMD-based)**: increase concurrency by 1 each success, multiplicative decrease on failure. The user's proposal is structurally similar but operates on inter-request *delay* instead of *concurrency* (we're sequential).
- **Cloudflare/Stripe/AWS rate limit handling guides** all converge on the same three primitives: exponential backoff, `Retry-After` header respect, jitter.

What we're doing differently from off-the-shelf:

- We have **no concurrency to control**. We're a single-worker fetcher. So Netflix-style adaptive concurrency doesn't apply.
- The rate limit window is **multi-minute, not per-second.** Standard exponential backoff at the request level (5s -> 60s) doesn't reach the right time scale; cooling periods (5-30 min) do.
- We have **no `Retry-After` headers from OpenAI's web backend** in observation. We have to make up our own waits.
- We have **state across runs.** A fresh script start can use historical data (last seen 429, last successful rate) to prime the controller, instead of starting from zero every run.

## 3. Goals

In priority order:

1. **Eliminate wasted 429 retries.** Target: <5% 429-per-fetch ratio in steady state, vs current 82%.
2. **Match or beat current useful-fetches/hour.** Floor: 90/hour (current observed). Target: >150/hour after the controller learns.
3. **Self-tune.** No manual `--delay-ms` tweaking session-to-session. The controller's persisted state captures what it learned about the bucket; next run starts from that, not from zero.
4. **Stay simple to reason about.** A senior dev should be able to read the algorithm and predict what it does on any given input.
5. **Keep the runner's terminal states** (NEED_HUMAN, STUCK) and resumability guarantees.

## 4. Non-goals

- Concurrent requests > 1. Stays out until we have evidence parallelism helps in throttled regimes.
- Predictive token-budget tracking (estimating remaining bucket capacity from request history). Possible future enhancement; v1 just reacts to observed 429s.
- Per-endpoint rate limiting (different limits for `/conversation/{id}` vs `/conversations`). Not needed for a single-purpose script.
- A pluggable strategy interface. One controller, configurable via CLI; ship that and iterate.

## 5. The algorithm

A single state object, the **`RateController`**, replaces both the v1.1 `RateGovernor` (per-request adaptive delay) and the runner's COOLING/SLEEPING transitions (multi-minute pauses). The runner state machine keeps its outer states (ACTIVE / PROBING / NEED_HUMAN / STUCK / COMPLETE) but no longer makes pacing decisions; it asks the controller "what should I do before the next request?" and follows.

### 5.1 Levels

A finite ladder of levels. Each level encodes either a **drip delay** (sub-minute, between every request) or a **cool period** (multi-minute, fired once on entry). Tunable via CLI; defaults below were chosen from the empirical findings:

| Level | Action | Rationale |
|---|---|---|
| L0  | drip 5s    | Burst-friendly; the observed initial-burst pattern allows much faster, but L0 is the first throttled-mode setting |
| L1  | drip 10s   | One step past L0 |
| L2  | drip 30s   | At our observed steady state of ~23/(15 min), this is roughly the natural refill rate (1 token per ~39s); L2 is "match the bucket" |
| L3  | drip 60s   | Conservative below the natural rate; should be sustainable indefinitely |
| L4  | cool 5min, return to L2  | First multi-minute pause when drip alone isn't enough |
| L5  | cool 15min, return to L2 | Roughly the v1 sleep that empirically worked |
| L6  | cool 30min, return to L2 | |
| L7  | cool 60min, return to L3 | Drop to safer return level when escalation continues |
| L8  | cool 120min, return to L3 | |
| L9  | cool 240min, return to L3 | Max, 4 hours |

After 3 consecutive failed probes at L9, the runner transitions to STUCK (existing behaviour, unchanged).

### 5.2 Transitions

Three transition rules. Together they fully define the controller's behaviour:

**RULE 1, 429 escalates by one level.**

```
on_429():
  if Retry-After header present:
    pause for Retry-After seconds before evaluating further
  level = min(level + 1, MAX_LEVEL)
  consecutive_successes = 0
```

**RULE 2. N consecutive successes decay by one level.**

Default `N = 30`. Tunable via `--decay-after-successes`.

```
on_success():
  consecutive_successes += 1
  if consecutive_successes >= N and level > 0:
    level -= 1
    consecutive_successes = 0
```

**RULE 3. Cool levels are entered once, then transition to a return level.**

```
before_request():
  if level <= L3:           # drip levels
    sleep(level.drip_seconds + jitter)
    return  # then make the request
  else:                      # cool levels
    log("Entering cool, sleeping {level.cool_seconds}s")
    sleep(level.cool_seconds)
    level = level.return_level     # e.g. L4 -> L2, L7 -> L3
    consecutive_successes = 0
    # Next request will be a probe; if probe 429s, on_429() fires
    # and pushes us back up.
```

That is the entire algorithm. There is nothing else.

### 5.3 Why these specific shapes

Three design choices warrant explicit defense:

**Why discrete levels instead of continuous multiplicative scaling?** Because the bucket dynamics are themselves discrete: at some delay, the bucket can keep up indefinitely (continuous mode), and at some shorter delay, it cannot (cool mode). Continuous scaling fights the binary nature of "bucket has tokens / doesn't" with smooth math. Discrete levels match the underlying physics.

**Why "return to L2" from cool levels rather than reset to L0?** Because we just spent N minutes proving the bucket was dry. Restarting at the optimistic L0 would re-enter cool almost immediately. L2 is the "match the bucket's natural rate" level; it's the natural floor to return to. As successes accumulate, decay walks back to L0/L1.

**Why decay by level instead of fixed time?** Time-based decay (e.g. "after 5 min of no 429s, step back") is fragile because a workspace under cool isn't sending requests, so its decay timer is meaningless. Success-count decay is grounded in observed behaviour: 30 clean fetches is real evidence the rate is sustainable.

### 5.4 Worked example: matches our observed data

Suppose we resume an export with the controller starting at L0 (the v1 default behaviour, no controller state from prior run). Predicted behaviour on a freshly-rested workspace bucket:

```
Request   Outcome   Level after   Notes
1-5       200       L0            burst capacity, drip 5s each
6-100     200       L0            still burst, ~5s drip = 12/min
101       429       L1            (level escalates)
102       429       L2            
103       429       L3            
104       200       L3            slowed to 60s drip
... 30 successes at L3 ...
134       200       L2            decay
... 30 more successes at L2 ...
164       200       L1            decay
... and so on, back toward L0
```

Total predicted: ~30 fast bursts + ~steady drip at L2-L3. No cool periods entered. **Compare to v1 observation: 23 fetches per 15-min sleep cycle**. The controller spends those 15 min making ~25-30 successful requests at 30-60s drip instead of waiting in silence.

If the bucket really is harder than the controller can pace at L3 (60s), 429s continue, level walks to L4, controller takes a 5-min cool, returns to L2, tries again. **The cool levels are a safety net, not the steady state.**

## 6. Integration with the runner state machine

Minimal changes:

- The runner's `RateGovernor` field is replaced with a `RateController`. Same call sites (`before_request`, `on_429`, `on_success`).
- The runner's COOLING and SLEEPING states are removed. The controller handles all pacing internally; from the runner's view, every request is just "ACTIVE, maybe with a long pause baked into the controller's `before_request()`".
- The runner's `should_cool_down()` check is removed (controller doesn't expose that signal, it just sleeps when needed inside `before_request`).
- PROBING is kept but simplified: it's just one request after a cool period exits.
- NEED_HUMAN, STUCK, COMPLETE unchanged.

The new state machine is essentially:

```
   START -> AUTH -> ACTIVE -> COMPLETE
                       |  ^
                       v  |
                   NEED_HUMAN / STUCK
```

ACTIVE delegates pacing to the controller. ACTIVE runs until queue drained, auth fails, or controller's STUCK_TRIGGER fires.

## 7. Persistence

The controller's state is persisted to `state/rate_controller.json` after every transition (analog to `runner.json`):

```json
{
  "level": 2,
  "consecutive_successes": 7,
  "consecutive_429s_at_max": 0,
  "total_429s": 142,
  "total_successes": 506,
  "last_429_iso": "2026-05-09T03:42:18Z",
  "last_transition_iso": "2026-05-09T03:43:01Z"
}
```

On startup, the controller loads this state. If `last_429_iso` is older than `RECENCY_WINDOW` (default 6 hours), we assume the bucket has fully recovered and start at L0 with fresh counters. Otherwise we resume at the persisted level. This is what makes "kill, walk away, come back tomorrow" land in the right place automatically.

`state/rate_controller.history.jsonl` (append-only) records every escalation, decay, and cool entry/exit, with timestamps. This is the post-mortem data we need to verify the controller is doing what it should.

## 8. Configuration (CLI flags)

```
--rate-levels 5,10,30,60,300,900,1800,3600,7200,14400  (drip-secs at L0-L3, cool-secs at L4-L9; default tuned)
--decay-after-successes 30
--cool-return-level 2          (where L4-L6 return to)
--cool-return-deep 3            (where L7-L9 return to)
--rate-recency-window-min 360   (after this much idle, reset to L0 on startup)
--max-level 9                   (cap; setting lower truncates the ladder)
```

Sensible defaults from sections 5.1 and 5.4. Flags exist for tuning without code changes.

## 9. Observability requirements

The controller must be legible from logs alone, no JSON archaeology required to know what it's doing.

Required log lines, all `INFO`:

- On 429: `RateController: 429 observed, level L1 -> L2 (drip 30s)`
- On decay: `RateController: 30 clean successes, level L2 -> L1 (drip 10s)`
- On cool entry: `RateController: entering L4 cool (5 min). Wake at 18:43:21.`
- On cool exit: `RateController: cool complete, returning to L2 (drip 30s).`
- On startup, if recency-window expired: `RateController: last 429 was 8h ago, resetting to L0.`
- On startup, resuming: `RateController: resuming at L2 (last 429 was 18 min ago).`

Plus a final-summary line at run end: `RateController: ended at L2; saw 142 429s, 506 successes, max level reached L4.`

## 10. Implementation plan

Each step independently shippable.

1. **`RateController` class** with the algorithm in section 5. Pure data class, no I/O, no logging in the hot path; logging goes through the runner. ~80 lines.
2. **Persistence**: `rate_controller.json` + history JSONL via the existing `atomic_write_json` helper. ~20 lines.
3. **Wire it into `process_one`**: replace the governor calls with controller calls. Remove the governor entirely. ~10 line diff.
4. **Strip the runner state machine**: remove COOLING and SLEEPING handlers. The runner becomes a thin wrapper around the active loop. ~50 lines deleted; ~10 added.
5. **Honor `Retry-After`**: 5-line change; OpenAI's web backend doesn't seem to send it consistently but other rate-limited services do.
6. **CLI flags**: add the controller config flags. ~30 lines.
7. **Validation run**: 30-min smoke run on the live workspace. Confirm log shows controller transitions; confirm no cool periods entered (or fast recovery if entered).
8. **Cleanup of stale code**: remove RateGovernor class, remove sliding-window detector, remove SLEEPING/COOLING constants. ~150 lines deleted.

Steps 1-4 land the new behaviour. Step 7 validates. Step 8 is hygiene, ship after step 7 passes.

## 11. Acceptance criteria

After implementation, on a 30-minute live run:

- **A.** No request waits longer than the level's drip (or cool) duration. Controller never produces unexpected pauses.
- **B.** 429-per-fetch ratio is < 0.10 (was 0.82). Measured from log.
- **C.** At least 60 useful fetches in 30 minutes (was ~46 in the v1.1 observed cycle). 30-min target is forgiving; expect higher.
- **D.** State persists: kill the run mid-drip, restart, controller resumes at the same level.
- **E.** With `--rate-recency-window-min 1` (force expiry on every restart), startup logs `resetting to L0` on every restart.
- **F.** A simulated burst of 429s (mock the response, or hit a synthetic endpoint) walks the level to L4 and triggers a cool period.
- **G.** On `Retry-After: 30` response, the next request waits >= 30s regardless of current level.

## 12. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Controller paces too slow, total runtime longer than v1 | Observability (section 9) lets us catch this in 30 min and tune flags |
| Bucket dynamics differ from observed; the L2 "match the bucket" level is wrong | Tunable via `--rate-levels`. Algorithm is generic; numbers are configurable |
| OpenAI changes rate-limit behaviour | Same as today; the controller's adaptive nature degrades gracefully (more 429s -> higher levels -> longer waits) |
| Persisted state file gets corrupted across runs | Same atomic write pattern as `runner.json`; corruption -> fall back to L0 cold start |
| User wants to force a fresh start | `--force-rate-reset` flag (or `rm state/rate_controller.json`) |

## 13. Open questions

1. **Initial burst handling.** L0 = 5s drip means even a fresh-bucket startup throttles at 12/min. Empirically the bucket can take 100/min for 1-2 minutes. Worth a "burst level" L_neg1 = 0.5s drip that exits to L0 after the first 429? Recommendation: yes, ship it as L0=0.5s, and rename current L0->L1, etc. Adds one row to the table.
2. **Probe semantics after cool.** Currently the next request after cool is just "the next request", if it 429s, we re-escalate. Worth giving the probe special treatment (log it explicitly, count it separately) for observability? Recommendation: yes; cheap.
3. **`Retry-After` floor vs ceiling.** If server says 30s but we're already at L4 cool (5 min), do we wait 30s or 5 min? Recommendation: max of the two, `Retry-After` is a server hint that we're definitely throttled, not a permission to ignore our own learned state.

## Sources

- [OpenAI API Rate Limits documentation](https://developers.openai.com/api/docs/guides/rate-limits)
- [OpenAI Cookbook: How to handle rate limits](https://cookbook.openai.com/examples/how_to_handle_rate_limits)
- [Token bucket algorithm overview](https://en.wikipedia.org/wiki/Token_bucket)
- [Vector: Adaptive Request Concurrency (ARC)](https://vector.dev/blog/adaptive-request-concurrency/)
- [Netflix: concurrency-limits library](https://github.com/Netflix/concurrency-limits)
- [Envoy: Adaptive Concurrency filter (Gradient/AIMD/Vegas)](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/adaptive_concurrency_filter)
- [API7: Token bucket vs leaky bucket](https://api7.ai/blog/token-bucket-vs-leaky-best-rate-limiting-algorithm)
- [Web scraping rate limit + exponential backoff guide](https://substack.thewebscraping.club/p/rate-limit-scraping-exponential-backoff)
- [OpenAI: best practices for managing rate limits](https://help.openai.com/en/articles/6891753-what-are-the-best-practices-for-managing-my-rate-limits-in-the-api)
