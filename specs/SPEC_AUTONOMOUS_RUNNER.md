# Autonomous Runner. Design Spec

**Status:** Proposed
**Author:** Drafted from observed behavior across runs on 2026-05-08
**Goal:** End the babysitting. User pastes cookies once and walks away; system finishes the export, only pings the user when it actually needs them.

---

## 1. Problem statement

The current script is correct but requires constant operator attention. From the runs on 2026-05-08:

- **Run 1 (concurrency 4):** ~15/min for the first 14 minutes (216 fetched), then the rate-limit bucket drained and throughput collapsed.
- **Run 2 (concurrency 1, no governor):** ~1-3/min for hours, hammering 429s on every request.
- **Multi-hour break + Run 3:** ~1-2/sec for ~5 minutes (the bucket had refilled), then collapsed back to throttled.
- **Run 4 (with adaptive governor):** Governor pinned at 15s ceiling and was *still* seeing 429s, the actual server tolerance was tighter than 1 req per 15 seconds.

The cookies also rotate (Cloudflare `cf_clearance` has a TTL; the next-auth session token rotates after long idle). That introduces a second axis of unattended-failure: even if the script were perfectly self-pacing, it would eventually 401/403 and need a fresh paste.

**What we have:** a correct fetcher with reactive per-request retry and a small adaptive governor.
**What we need:** a *scheduler* that knows when to stop trying, when to come back, when to give up and ask for help.

## 2. Goals

In priority order:

1. **Complete a 2000+ conversation export with at most one user touch (the initial cookie paste).**
2. **When the system needs the user, it tells them clearly and stops, it does not silently spin.** Examples: cookies rotated, hard-block from the server, disk full.
3. **No wasted requests.** If the bucket is dry, sleep, don't keep slamming 429s.
4. **Restartable at any moment.** Existing atomic-write resume guarantees stay intact.
5. **Observability.** From a single log/state file the operator can see: where we are, why we're sleeping, when we'll wake.

## 3. Non-goals

- Real-time streaming sync (one-shot bulk export only).
- Multi-account / multi-workspace orchestration.
- A daemon that runs across reboots without user awareness. Reboot-survival is nice-to-have, not required.
- A GUI.

## 4. Behavioral model: the runner state machine

The runner is a long-lived process with a small state machine. State transitions are driven by *observed* server behavior, not fixed schedules.

```
                       (cookies invalid)
                  +-------------------------+
                  v                         |
   START ---> AUTH ----> ACTIVE <---> COOLING <---> SLEEPING
                            |             |             |
                            v             v             v
                         COMPLETE      STUCK         STUCK
                                          |
                                          v
                                    NEED_HUMAN (terminal)
```

### States

| State | Meaning | Behavior | Exit conditions |
|---|---|---|---|
| `AUTH` | Validating cookies, exchanging for access token, picking workspace | Single auth flow, no fetching | success -> ACTIVE; auth failure -> NEED_HUMAN |
| `ACTIVE` | Fetching conversations as fast as the server allows | Adaptive governor + worker pool | clean queue -> COMPLETE; sustained 429s -> COOLING; auth fail mid-run -> AUTH |
| `COOLING` | Throughput is degrading; reduce request rate aggressively before the bucket fully drains | Pause for short fixed period (60-300s), then probe with a single request | probe succeeds -> ACTIVE; probe still 429s -> SLEEPING |
| `SLEEPING` | The bucket is dry. Stop entirely for a tunable longer interval. | No requests at all. State persisted to disk, log says "sleeping until T". | Wake at T -> probe; success -> ACTIVE; failure -> SLEEPING (longer) or STUCK |
| `STUCK` | We've slept the maximum interval and probes still 429. Either rate limits are extreme or something else is wrong. | Halt fetch loop, write state, send notification. | User intervenes (resumes or fixes) |
| `NEED_HUMAN` | Auth-level failure (cookies invalid). | Halt fetch loop, write state, send notification with cookie-refresh instructions. | User pastes new cookies and resumes |
| `COMPLETE` | All indexed conversations have a `fetched: true` (or definitive `error`). | Write final manifest, send completion notification. | Terminal. |

### Transition triggers (observed-behavior thresholds)

These numbers are seeded from observation; they are tunable via CLI flags.

- `ACTIVE -> COOLING`: 429 rate exceeds **30% of the last 20 requests** OR 5 consecutive 429s on different conversations.
- `COOLING -> ACTIVE`: probe request returns 200 with no retry needed.
- `COOLING -> SLEEPING`: probe still 429s after one cooldown period.
- `SLEEPING wake intervals` (exponential, capped): 5min -> 15min -> 30min -> 60min -> 120min -> 240min. Reset to 5min after a successful ACTIVE window of >100 fetches.
- `SLEEPING -> STUCK`: probes have failed at the 240-min interval **N=3** times in a row.
- `* -> NEED_HUMAN`: `/api/auth/session` returns non-200, OR a backend-api request returns 401 *after* a forced token refresh, OR a 403 with the Cloudflare challenge HTML in the body.

### Why this works given what we observed

- The **first ~14 minutes after a fresh start** are basically free. ACTIVE captures that and gets work done fast.
- The bucket draining manifests as **rising 429 rate**. COOLING catches it before we waste 30 minutes hammering on retries.
- The bucket appears to refill on a **multi-hour timescale**. SLEEPING with exponential intervals lands a probe somewhere in that refill window without spamming.
- **Cookie rotation** is rare but blocking; NEED_HUMAN is the only state that requires a notification, and it gives the user clear instructions.

## 5. Algorithm details

### 5.1 Pacing inside ACTIVE

Keep the existing `RateGovernor` (already implemented). Lower its ceiling, 15s is too long for in-state pacing; that's a SLEEPING-class wait, not a per-request wait. Suggested ceiling: **5 seconds**. Once we'd want to wait longer than 5s per request, we should be in COOLING/SLEEPING instead.

### 5.2 Detecting "we should cool down"

Maintain a sliding window of the last 20 request outcomes (200 vs 429). On each completion:

- If `count_429 / window_size >= 0.3` AND we have at least 10 samples: transition to COOLING.
- If 5 different conversation IDs in a row got at least one 429: transition to COOLING.

The second rule catches a slower-onset rate-limit pattern that the percentage might miss (e.g. every other request 429s).

### 5.3 COOLING

Pause the worker pool. Wait `cooldown_seconds` (default 90s). Issue **one** probe: a `GET /backend-api/conversation/{id}` for the next pending entry. Two outcomes:

- 200 first try -> reset window stats, transition to ACTIVE.
- 429 (any retry needed) -> transition to SLEEPING with `wake_after = sleep_intervals[0]`.

### 5.4 SLEEPING

Persist `{state: "SLEEPING", wake_after_iso: ..., next_interval_idx: i}` to `state/runner.json`. Log: `Sleeping until 18:42:00 (interval 5min, idx=0)`. Sleep. On wake: probe. Same outcomes as COOLING but on success we go ACTIVE and reset the interval index; on failure we advance the interval index (capped) and SLEEP again.

If a SLEEPING run is killed and restarted, the new process reads `runner.json` and resumes from the persisted `wake_after_iso`. (No double-sleep, no skipped sleep.)

### 5.5 NEED_HUMAN: cookie failure detection

We detect cookie failure in three places:

1. **Startup auth:** `/api/auth/session` returns non-200 -> NEED_HUMAN with reason "cookies expired or invalid".
2. **Mid-run 401:** existing code already refreshes once; if the refresh itself returns 401/403, NEED_HUMAN.
3. **Cloudflare challenge HTML:** if a backend-api response is 403 and the body contains `<title>Just a moment...</title>` or similar, NEED_HUMAN with reason "Cloudflare clearance expired".

NEED_HUMAN writes a notification (see section 6) and exits cleanly. Resume after the user updates `.session-token.txt` is the same command that started the run.

### 5.6 STUCK

Three failed 240-min probes is roughly **12 hours of sleeping with nothing working**. At that point either OpenAI has hard-blocked the account, the workspace was deleted, or something we haven't anticipated is going on. Write state, notify, exit. Don't keep grinding.

## 6. Notification surface

The script currently logs to stderr and `state/run.log`. That's fine for an operator at a terminal; useless for a user who walked away.

**Design:** a pluggable `Notifier` interface with multiple backends. At least one backend must be configured for the runner to enter unattended mode (`--unattended` flag). Without it, the script exits with an error so we don't silently fail to alert.

### Backends to support (in this order)

1. **Desktop notification (default on macOS/Windows).**
   - macOS: `osascript -e 'display notification "..."'`.
   - Windows: PowerShell `New-BurntToastNotification` if available, else fall back to `msg.exe`.
   - Pros: zero config, immediate.
   - Cons: only works if user is at the machine.

2. **File-based.** Write `NOTIFY.txt` in the output dir. Atomic, trivially scriptable, a separate file watcher (or a Claude Code agent on a schedule) can detect it.

3. **Webhook (optional).** POST a JSON body to a configured URL (Slack, Discord, custom). Useful if the user is away from the machine.

4. **Email (optional, only if SMTP env vars are set).**

### What gets notified

- `NEED_HUMAN`: title "ChatGPT Export needs you", body "Cookies expired. Update .session-token.txt and re-run."
- `STUCK`: title "ChatGPT Export stuck", body "Slept 12+ hours, server still rate-limiting. Check OpenAI status."
- `COMPLETE`: title "ChatGPT Export done", body "Fetched X / Y conversations. See {output_dir}."

State transitions to/from SLEEPING are *not* notified, those are routine.

## 7. Cookie lifecycle handling

The user's mental model should be: "I paste cookies, walk away, get a notification."

If the system needs cookies again, the notification must say so clearly. The recovery path must be one step:

1. User opens DevTools, copies the `cookie:` header again.
2. User pastes into `.session-token.txt`, overwriting the file.
3. User runs `python chatgpt_export.py --output-dir ./chatgpt-export --unattended`. Same command as before.

The runner detects on startup that `runner.json` says `state: NEED_HUMAN`, retries auth, and if it works, transitions back to whatever state the run was in before. If the user is fast enough they don't even need to think about which state we were in.

**Future improvement (not in v1):** integrate with the Claude in Chrome MCP so Claude can read the cookies directly from a logged-in browser session, eliminating the manual copy-paste entirely. The script's resolve_session_cookies path already accepts JSON, so a thin "fetch from browser" helper could write the cookies file before invoking the runner. Out of scope for this spec.

## 8. Failure modes and recovery

| Failure | Detection | Response |
|---|---|---|
| Network outage (no DNS / no route) | `RequestsError` on every attempt | Per-request backoff already handles short outages; on sustained failure (>5 minutes of all-failures) -> SLEEPING |
| Cookie rotation | 401 after refresh, or 403 with challenge HTML | NEED_HUMAN |
| Server-side hard block (account flagged) | Sustained 403 (not Cloudflare) or 429 even after 12+ hours of sleep | STUCK |
| Disk full | OSError on `write_text` | STUCK with disk-space message |
| Process killed | nothing | resume from `runner.json` + atomic index |
| Power off | nothing | same as process killed |
| Conversation deleted mid-run | 404 on individual fetch | record as error, move on (already implemented) |

## 9. Operator interface (CLI surface changes)

New flags (additive; existing flags unchanged):

```
--unattended                Enable runner mode (state machine + notifications).
                             Required for autonomous operation.
--notifier desktop,file      Comma-separated list of notification backends.
                             Default: desktop on Mac/Win, file on Linux.
--notify-webhook URL         Optional webhook URL for notifications.
--cooldown-sec N             COOLING duration. Default 90.
--max-sleep-min N            Cap on SLEEPING interval. Default 240.
--stuck-after-N N            Number of max-sleep-interval failures before STUCK.
                             Default 3.
```

Existing flags (`--concurrency`, `--delay-ms`, `--resume`, etc.) keep working in non-unattended mode for testing.

## 10. State files

Two new files in `state/`:

- `state/runner.json`, the state machine's persisted context.
  ```
  {
    "state": "SLEEPING",
    "wake_after_iso": "2026-05-08T19:30:00Z",
    "sleep_interval_idx": 2,
    "consecutive_max_sleeps": 0,
    "last_active_window_fetched": 47,
    "last_transition_iso": "2026-05-08T18:00:00Z",
    "stuck_reason": null
  }
  ```
- `state/runner.history.jsonl`, one JSON line per state transition. Append-only, useful for diagnosing post-mortem ("what was the script doing at 4am?").

## 11. Implementation plan (recommended order)

1. **Lower the governor ceiling to 5s.** Trivial, ships immediately. Makes the existing tool less wasteful in throttled conditions.
2. **Add the sliding-window 429 detector** inside `RateGovernor` or alongside it. Don't yet act on it; just log when it would have triggered. Run live and validate the threshold (30% / 20-window) actually catches the real degradation pattern.
3. **Build the state machine** as a wrapper around the existing fetch loop. Persist `runner.json`. Implement COOLING and SLEEPING. Skip NEED_HUMAN/STUCK initially (they fall back to current "exit on auth fail" behavior).
4. **Validate end-to-end** on a fresh run: confirm we naturally enter COOLING, then SLEEPING, then come back to ACTIVE.
5. **Add the Notifier abstraction** with desktop + file backends.
6. **Wire NEED_HUMAN detection** for both startup-auth and mid-run cookie failures.
7. **Wire STUCK and COMPLETE notifications.**
8. **Optional later:** webhook notifier, MCP-based cookie auto-refresh.

Each step is shippable on its own and improves the operator experience.

## 12. Acceptance criteria

The system passes if:

- A user pastes cookies, runs `python chatgpt_export.py --output-dir ./out --unattended` in the morning, and walks away.
- They get exactly one notification at the end: either "complete" with the count, or "needs you" with a clear next step.
- The export covers all currently-listed workspace conversations or explains why any were skipped.
- The total wall-clock time is at most 2x what an optimally-paced run would take (we accept some overhead from sleep-and-probe cycles in exchange for not having to babysit).
- Killing and restarting at any moment lands you in the same state, no duplicated work.

## 13. Open questions

1. **Probe behavior under SLEEPING:** should the probe count toward the bucket or do we have a "free probe" mechanism? Current proposal: it counts. We'll observe whether one probe per long-sleep cycle is enough drain to keep us out of trouble.
2. **Should COOLING actively *partial-pause* (e.g. drop concurrency to 1, keep going) instead of full pause?** Possibly faster total throughput. Tradeoff: more complex; harder to detect "is the cooldown working." Defer to v2 if v1 is not fast enough.
3. **Persisting governor state across runs?** A run that ended in throttle might want to start the next run already at a higher delay. Probably yes; cheap to do; persist `current_delay_ms` and recent-window stats in `runner.json`.
4. **Notification de-duplication:** if the runner is restarted and re-enters the same NEED_HUMAN state, do we re-notify? Default: yes (the user may have missed the first one). Add a `--quiet-renotify` flag if it gets annoying.
