# Runbook

Operator-facing recovery procedures. If something goes wrong during a
run, this document is your first stop. Each section starts with the
symptom you would observe.

For diagnostic context, see [STATUS.md](STATUS.md). For the architecture,
see [ARCHITECTURE.md](ARCHITECTURE.md).

## First-line diagnostic

When in doubt, run:

```
python chatgpt_export.py doctor
```

This reports environment state, both cookie sources, and a real auth
attempt. Most misconfigurations show up here.

## Cookie expired during run

### Symptoms

- Process exits with code 2 and a banner that reads
  `ACTION REQUIRED: ... cookies expired`
- `state/run.log` shows `AuthError` and possibly
  `/api/auth/session returned 401` or `Cloudflare clearance expired`
- `runner.json` shows `state: NEED_HUMAN`

### Recovery (Cookie Bridge installed)

The bridge should have refreshed cookies automatically. If you got
NEED_HUMAN with the bridge installed, one of:

1. Chrome closed.
2. ChatGPT signed out.
3. Extension disabled.
4. The Cloudflare challenge appeared and is waiting for you to click.

Open chatgpt.com in Chrome, sign in if needed, click any Cloudflare
"verify human" box, then re-run:

```
python chatgpt_export.py --output-dir ./chatgpt-export --quiet
```

### Recovery (manual paste)

1. In Chrome, navigate to https://chatgpt.com (sign in if needed).
2. Open DevTools (F12), Network tab.
3. Reload the page.
4. Click any row whose URL contains `backend-api`.
5. Right-click the row, Copy, "Copy as cURL (bash)".
6. Save the output to `.session-token.txt` (overwrite).
7. Re-run the same command.

### Verification

```
python chatgpt_export.py doctor
```

The auth section should show `[OK] /api/auth/session: authenticated as <your email>`.

## 429 storm beyond L4

### Symptoms

- `state/rate_controller.json` shows `level_idx >= 5` (L5 or deeper)
- `rate_controller.history.jsonl` shows repeated escalations and cool
  entries within a short window
- Wall clock time progressing slowly

### Triage

Most of the time, this is normal behaviour and the controller will
recover. The cool-then-decay loop pauses for 15 to 30 minutes per cool
on shallow levels (L4 to L6) and 1 to 4 hours on deep levels (L7 to L9).

Check whether the controller is making progress:

```
tail -n 1 chatgpt-export/state/progress.jsonl
```

If the most recent checkpoint shows successful fetches accumulating, the
controller is working. Wait it out.

### When to intervene

Intervene only if all three are true:

1. `consecutive_max_cool_failures` is approaching `--stuck-after-max-sleeps`
   (default 3).
2. `total_429s` is climbing without `total_successes` keeping pace.
3. The cf_clearance cookie is older than 30 minutes (run `doctor`).

In that case, refresh cookies and restart with `--force-rate-reset`:

```
python chatgpt_export.py --output-dir ./chatgpt-export --force-rate-reset --quiet
```

## STUCK state (server-side throttling does not recover)

### Symptoms

- Process exits with code 3
- Final summary line: `STUCK: server is sustaining heavy throttling and probes haven't recovered`
- `runner.json` shows `state: STUCK`

### Recovery

This is the rare case where waiting longer is the only answer. The
controller has tried its deepest cool (4 hours) and is still hitting
429s.

1. Wait at least 6 hours so the recency window resets the controller to
   L_BURST on next start.
2. Check OpenAI status (https://status.openai.com) for any incidents.
3. Re-run normally:

```
python chatgpt_export.py --output-dir ./chatgpt-export --quiet
```

The recency window will cold-reset the controller. If the bucket has
recovered, the run progresses normally. If not, the controller will
re-escalate; STUCK again means the rate-limit posture has changed and
the run may need to wait substantially longer.

## Network failure

### Symptoms

- `state/run.log` shows `Network error on /backend-api/conversation/...`
  with a `RequestsError` message
- Per-request retries (5s to 60s) inside `backend_get` exhaust and a
  conversation is marked failed

### Recovery

Usually transient. The auto-retry pass on next startup
(`--auto-retry-after-hours`, default 24) will clear the error and
re-attempt. To force an immediate retry:

```
python chatgpt_export.py --output-dir ./chatgpt-export --retry-failed
```

If many conversations fail to network errors in a row, your network is
the suspect, not OpenAI:

1. Confirm general connectivity.
2. Confirm DNS resolves chatgpt.com.
3. If using a VPN, try without it (Cloudflare may treat the egress IP
   as suspicious).

## Partial JSON write or corrupt raw file

### Symptoms

- `state/run.log` shows `Could not parse orphan raw/<id>.json` during
  the orphan adoption pass
- `manifest.json` enrichment skips a file with a `Manifest enrichment
  failed` warning

### Recovery

Atomic writes via tmp + rename mean a kill mid-write cannot leave a
half-written `raw/{id}.json`. If you find a corrupt file, the more
likely cause is filesystem corruption or a manual edit. Either way:

1. Delete the corrupt file: `rm chatgpt-export/raw/<id>.json`
2. Find its index entry: `grep <id> chatgpt-export/state/conversations_index.json`
3. If the entry exists, set `fetched=False` for that ID (edit the JSON).
4. Re-run. The runner re-fetches the entry on the next pass.

If the corrupt file came from an orphan adoption (no index entry), just
deleting it is sufficient.

## Resuming a halted run

### Symptoms

- You stopped the run with Ctrl+C (`KeyboardInterrupt`, exit 130)
- `runner.json` shows `state: ACTIVE`

### Recovery

Just re-run the same command. The script:

1. Reads `state/conversations_index.json`. Any entry with `fetched=True`
   is skipped.
2. Reconciles disk vs index. Marks anything found on disk as fetched.
3. Adopts orphans. Adds index entries for `raw/{id}.json` files with no
   matching ID in the listing.
4. Auto-retries stale errors (older than `--auto-retry-after-hours`).
5. Resumes the controller at its persisted level (or cold-starts at
   L_BURST if the recency window expired).

```
python chatgpt_export.py --output-dir ./chatgpt-export --quiet
```

You should see lines like:

```
Reconciled N entries from raw/ on disk (no fetch needed).
Adopted M orphan disk file(s) into the index (listed=False).
Auto-retry: cleared `error` on K entries last failed >24h ago.
To fetch: P (skipping Q already fetched)
```

## Validating output integrity

After a run reaches COMPLETE, run the following checks.

### Counts match

```
ls chatgpt-export/raw | wc -l
jq '.counts.fetched' chatgpt-export/manifest.json
```

These should match. If they differ, the index has fewer entries than
disk; run with `--no-resume` (briefly) to force a re-list, then go back
to default.

### Markdown count matches raw count

```
ls chatgpt-export/raw | wc -l
ls chatgpt-export/markdown | wc -l
```

These should match unless you ran with `--json-only` or
`--markdown-only`.

### No conversation IDs are silently missing

```
jq '.counts' chatgpt-export/manifest.json
```

Look at:

- `indexed`: total conversations the runner knows about
- `fetched`: how many have raw JSON on disk
- `failed`: how many have error set
- `disk_only`: data we have but the workspace listing no longer returns

`indexed = fetched + (entries with fetched=False)`. `failed` overlaps
with the unfetched count; some failures are 404s with `fetched=True`.

### Search index builds clean

```
python chatgpt_search.py build chatgpt-export
```

Expect a line: `Indexed N conversations (M skipped) into chatgpt-export/search.db`.
M should be 0 in normal runs. Non-zero M means corrupt JSONs were
encountered; investigate the names mentioned in `state/run.log`.

## Concurrency tuning

### When to escalate concurrency

Do not. The controller is single-worker by design. The `--concurrency`
flag exists for historical reasons; values above 1 are silently
treated as 1 and a warning is logged. Empirical: parallelism does not
help when the bottleneck is server-side rate limiting.

### When to drop concurrency

Already at 1.

### When to tune the controller

The controller is auto-tuning. The flags that exist are escape hatches
for unusual situations:

- `--decay-after-successes N` (default 30) lowers or raises how
  aggressively the controller decays. Lower values decay faster.
- `--rate-recency-window-min N` (default 360) controls how stale the
  last 429 has to be before cold-starting at L_BURST. Set to 1 to force
  a cold start every run.
- `--force-rate-reset` deletes `rate_controller.json` and cold-starts
  unconditionally.
- `--stuck-after-max-sleeps N` (default 3) controls how many failed
  attempts at the deepest cool level cause STUCK.

In practice none of these need to change. If you find yourself reaching
for them, run `doctor` and confirm cookies are fresh first.

## Bridge port conflict

### Symptoms

- Startup fails with
  `BridgeServer cannot bind 127.0.0.1:47821 (Address already in use)`

### Recovery

Another local tool has the port. Pick a different one:

```
python chatgpt_export.py --bridge-port 47822 --output-dir ./chatgpt-export --quiet
```

Update the extension's `host_permissions` in
`chrome-cookie-bridge/manifest.json` if you want this to be permanent.

## When to escalate

Open a discussion with the maintainer if:

- The runner reaches STUCK after a 6+ hour wait and re-run.
- 429s appear on a workspace with zero observable load on your side and
  doctor shows fresh cookies.
- Atomic-write semantics are violated (you find a half-written
  `state/conversations_index.json`).
- The controller transitions in a way that the SPEC does not document.
- You see secrets in the manifest, the logs, or any committed file.

In all cases, attach:

- `state/runner.json`
- `state/rate_controller.json`
- The last 200 lines of `state/run.log`
- `state/list_deltas.jsonl`
- The output of `python chatgpt_export.py doctor`

Do NOT attach `.session-token.txt` or any file containing cookies.
