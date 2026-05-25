# Phase 3 -- Polish and Hardening

**Status:** Proposed
**Scope:** Bundle of correctness fixes, UX touches, test coverage gaps, and code hygiene items surfaced after the first complete production run on 2026-05-09. None are blocking; together they take the project from "works" to "would survive a senior-dev code review without a sigh."
**Predecessors:** [SPEC_PHASE_2_INTEGRATION.md](SPEC_PHASE_2_INTEGRATION.md), [SPEC_COOKIE_BRIDGE.md](SPEC_COOKIE_BRIDGE.md), [SPEC_PHASE_C.md](SPEC_PHASE_C.md), and prior phase specs in this folder.
**Stops production?** No. Every change is either additive or localized to a function the running export doesn't touch during normal operation. The export keeps fetching during the build.

---

## TL;DR

After a real 2,180-conversation run plus 1,111-asset harvest plus the Cookie Bridge integration, the system works end-to-end. It also exposed about 25 small issues -- some minor bugs, some missing tests, some documentation drift, some code cleanup. This spec bundles them into three sequenced batches that can be shipped incrementally without stopping the production export. After this phase, a senior dev opening the repo cold sees: typed code, narrow public interfaces, tests at the right boundaries, no dead code paths, no documentation lies, no magic numbers without comments.

## Goals

In priority order:

1. **Eliminate the known-incorrect behaviors** before they trip up a future operator.
2. **Cover the test gaps** that would make a refactor scary.
3. **Resolve documentation drift** -- references that go nowhere, defaults that are described wrong, security implications that aren't surfaced.
4. **Reduce maintenance friction** -- duplicated logic, mislocated artifacts, missing dev requirements.
5. **No regressions.** All 83 existing tests stay green; new tests bring total coverage forward.

## Non-goals

- Any new features. This phase is hardening.
- Refactoring the runner state machine, the rate controller, or the cookie source abstraction -- they're working.
- Performance work. The system isn't slow; it's bottlenecked by server-side rate limits, which we already model correctly.
- Web Store distribution of the extension. Local install remains the supported path.

---

## Code commenting and design standards (already established)

This phase preserves Phase 2's standards verbatim:

- Module-level docstrings explain *why*, not *what*.
- Class docstrings document invariants.
- Comments justify decisions, never restate behavior.
- Public APIs typed and documented; internal helpers can be terse.
- TODOs are dated and named.
- Decommissioned code lives under `exploration/` with a README explaining what it is and why it didn't ship.

Each item below is held to those standards. Where an item adds new code, the spec calls out the docstring or comment burden explicitly.

---

## Batch 1: Correctness fixes (~1 hour)

These fix observed bugs from the production run. Each is small, surgical, and ships with tests.

### 1.1 -- Treat `file_not_found` envelope as terminal

**File:** `chatgpt_export.py`, `download_one_asset()` after the presign call.

**Bug observed:** During the 2026-05-09 asset harvest, 317 of 1,111 assets returned HTTP 200 with body `{"status":"error","error_code":"file_not_found","error_type":"GetDownloadLinkError"}`. The current code reads the JSON, doesn't see a `download_url` field, and records `error="presign: no download_url in response"` with `fetched=False`. A future `--retry-failed` would re-attempt all 317 forever.

**Fix:**

```python
# Detect the deleted-server-side envelope. ChatGPT returns 200 with this
# body when DALL-E generations or other ephemeral files have been aged
# out of storage. Treat exactly like an HTTP 404: terminal, fetched=True,
# don't waste future runs retrying.
if isinstance(presign, dict) and presign.get("status") == "error" \
        and presign.get("error_code") == "file_not_found":
    entry.fetched = True
    entry.error = "file_not_found (deleted server-side)"
    entry.last_error_iso = datetime.now(tz=timezone.utc).isoformat()
    log.warning(
        "Asset %s: server reports deleted (DALL-E aged out, etc.)",
        entry.file_id,
    )
    return
```

**Tests:** Add `tests/test_phase_c.py::test_download_one_asset_handles_file_not_found_envelope` -- mock the presign response, assert terminal marking, assert no binary download attempt.

**Acceptance:** A re-run of `--retry-failed` on the current export shows 0 failed-asset retries instead of 317.

### 1.2 -- Magic-byte fallback in `_ext_from_mime`

**File:** `chatgpt_export.py`, new helper alongside `_ext_from_mime`.

**Bug observed:** The CDN returned `application/octet-stream` for 248 assets (image bytes), which mapped to `.bin` via the conservative fallback. We patched the existing export with `fix_bin_assets.py` (now in `tools/`, see batch 2 item 2.10), but the production code path will still produce `.bin` files on future runs.

**Fix:** Two-layer extension inference. Use the table for known MIMEs; for `application/octet-stream` (and any unmapped type), inspect the first 16 bytes against a magic-byte signature table. New helper:

```python
# Magic-byte signatures. Source: file(1) and the format specs. Keep ordered:
# longer signatures first so e.g. WebP doesn't match as plain RIFF.
_MAGIC_SIGNATURES: list[tuple[bytes, str]] = [
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff",      "jpg"),
    (b"GIF87a",            "gif"),
    (b"GIF89a",            "gif"),
    (b"%PDF-",             "pdf"),
    # ...PK, RIFF, ftyp, etc.
]


def _ext_from_bytes(head: bytes) -> str | None:
    """Best-effort extension inference from the first ~16 bytes.

    Returns None if no signature matches. Used as fallback when the server
    Content-Type is uninformative (typically application/octet-stream).
    """
    ...


def _ext_from_mime_or_bytes(mime: str | None, body: bytes) -> str:
    """Determine an extension from MIME first, falling back to magic bytes,
    finally to 'bin'. Existing _ext_from_mime is kept and reused; this
    wraps it to add the byte-inspection fallback."""
    primary = _ext_from_mime(mime)
    if primary != "bin":
        return primary
    by_bytes = _ext_from_bytes(body[:16])
    return by_bytes or "bin"
```

`download_one_asset` swaps the call site from `_ext_from_mime(mime)` to `_ext_from_mime_or_bytes(mime, content)`.

**Tests:** ~6 cases in `tests/test_phase_c.py`: PNG, JPEG, WebP, GIF, PDF, octet-stream-with-jpeg-bytes, octet-stream-with-truly-binary-bytes (should return "bin").

**Acceptance:** A future `--download-assets` run produces zero `.bin` files when the bytes are recognizable. `tools/fix_bin_assets.py` becomes a no-op on fresh runs.

### 1.3 -- `disk_only` count: reset `listed=True` on listing match

**File:** `chatgpt_export.py`, the index-build loop in `amain` (`prior` reuse branch).

**Bug observed:** Progress checkpoints reported `disk_only: 1419` while the actual disk-only count was much smaller. The cause: when a prior `IndexEntry` has `listed=False` (orphan-adopted in an earlier run) but appears in the current workspace listing, we reuse the prior entry without resetting `listed=True`. The flag stays stale forever.

**Fix:** When the current listing produces a hit for a prior orphan entry, that entry is no longer orphan; flip the flag back.

```python
prior = existing_by_id.get(cid)
if prior and args.resume and not args.force_refresh:
    prior.title = item.get("title") or prior.title
    prior.update_time = item.get("update_time") or prior.update_time
    # Phase 3 fix: if a previously-orphan entry is back in the listing,
    # un-mark its disk_only status. Without this, disk_only counts grow
    # monotonically and progress checkpoints become misleading.
    prior.listed = True
    new_index.append(prior)
```

**Tests:** Add `tests/test_phase_a.py::test_relisted_orphan_resets_listed_flag`. Construct an index with an orphan entry, simulate a re-list that includes the entry, assert `listed=True`.

**Acceptance:** A test run where an orphan ID re-enters the listing shows the entry with `listed=True` afterward. Production progress checkpoints' `disk_only` reflects only entries that are *currently* orphans.

### 1.4 -- Pre-v2 runner state normalization persists immediately

**File:** `chatgpt_export.py`, `Runner._load_or_init_state`.

**Bug observed:** The legacy state names `SLEEPING/COOLING/PROBING` from the pre-v2 runner are normalized to `ACTIVE` at load time, but the rewrite to disk only happens at the next transition. If the script crashes between load and the first transition, the same legacy name re-loads on the next run. Cosmetic, not destructive, but documented as a "known issue" in `STATUS.md`. Removing it tightens up the load semantics.

**Fix:** When normalization triggers, save immediately:

```python
if state.state not in {s.value for s in RunnerState}:
    log.info(
        "Runner: normalizing pre-v2 state %r -> ACTIVE on load.",
        state.state,
    )
    state.state = RunnerState.ACTIVE.value
    # Persist now so we don't keep normalizing on every restart if the
    # script doesn't reach a transition. atomic_write_json is safe here.
    atomic_write_json(self.state_path, asdict(state))
```

**Tests:** Add to `tests/test_runner.py` (new file from batch 3 item 3.4): write a pre-v2 state file, instantiate `Runner`, assert state is `ACTIVE` *and* the on-disk file has been updated to ACTIVE.

**Acceptance:** The "Known issues" entry in `STATUS.md` for legacy state names can be deleted.

### 1.5 -- Type `Auth.cookie_source` properly

**File:** `chatgpt_export.py`, `Auth` dataclass.

**Issue observed:** Currently typed as `Any` to dodge an import cycle (cookie_sources imports refer to chatgpt_export's Auth, etc.). Defeats IDE assistance and mypy. The cycle is avoidable with `from __future__ import annotations` (already present) plus `TYPE_CHECKING`.

**Fix:**

```python
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from cookie_sources import CookieSource

@dataclass
class Auth:
    ...
    cookie_source: "CookieSource | None" = None
```

**Tests:** none; type-only change. Verify with `mypy --strict chatgpt_export.py` if mypy ever lands.

**Acceptance:** The `# Untyped here to avoid an import cycle` comment is replaced with the real type.

---

## Batch 2: UX, documentation, and code hygiene (~2 hours)

### 2.1 -- `--include-archived` help text reflects the default

**File:** `chatgpt_export.py`, `parse_args`.

**Issue:** Help says "Use --no-include-archived to skip them" but doesn't make the *default* explicit.

**Fix:** Append `(default: yes)` to the help string. ~1 character.

### 2.2 -- Hide `--asset-test-limit` from the production help

**File:** `chatgpt_export.py`, `parse_args`.

**Issue:** `--asset-test-limit` is documented in code as "dev/validation". Its presence in `--help` confuses operators who think it's a real run mode.

**Fix:** `argparse.SUPPRESS` on the flag, plus a one-line note in `specs/SPEC_PHASE_C.md` explaining where to find it.

### 2.3 -- Document `tools/fix_bin_assets.py` in README

**File:** `README.md`.

**Issue:** The maintenance utility we shipped to clean up bad-extension files isn't mentioned anywhere in the operator docs.

**Fix:** Add a "Maintenance utilities" subsection under "Common operations" or similar. Two short paragraphs: what `fix_bin_assets.py` does, when to run it.

### 2.4 -- Mirror-disable flag for `BridgeSource`

**File:** `chatgpt_export.py` (`parse_args`) and `cookie_sources.py` (`BridgeSource.__init__`).

**Issue:** `BridgeSource` writes fresh cookies to `.session-token.txt` on every successful delivery. Some users (security audits, ephemeral / multi-user machines) won't want that. There's no way to disable.

**Fix:**

```python
p.add_argument(
    "--no-mirror-cookies",
    action="store_true",
    help=(
        "Don't mirror bridge-delivered cookies to .session-token.txt. "
        "Cookies are still used for the run; they just aren't persisted "
        "as a fallback for future runs without the extension."
    ),
)
```

`create_from_args` honors it by passing `mirror_file=None` to `BridgeSource`.

**Documentation:** README's "Choose a cookie method" section gets one sentence about the mirror behavior and the opt-out.

### 2.5 -- Create `CHANGELOG.md`

**File:** new file at project root.

**Issue:** `STATUS.md` references a CHANGELOG that doesn't exist. The version history is scattered across `specs/SPEC_*.md` and the per-phase blocks in `STATUS.md`.

**Fix:** Single chronological log, "Keep a Changelog" format (https://keepachangelog.com). One entry per phase from this project's history (Phase A through Phase 2 plus Phase 3 itself). Future change entries go at the top under an `## Unreleased` heading. ~150 lines.

### 2.6 -- Update or remove `STATUS.md` references to nonexistent docs

**File:** `STATUS.md`.

**Issue:** Currently links to `RUNBOOK.md`, `CHANGELOG.md`, and `ARCHITECTURE.md`. Only `CHANGELOG.md` is being created (item 2.5). `RUNBOOK.md` and `ARCHITECTURE.md` aren't worth their weight today.

**Fix:** Update STATUS.md to link only `CHANGELOG.md`. Remove the other two references. Note in passing that detailed architecture lives in `specs/`.

### 2.7 -- Add `requirements-dev.txt`

**File:** new file at project root.

**Issue:** `pytest` and `pytest-asyncio` are required to run tests but aren't in any requirements file.

**Fix:**

```
# requirements-dev.txt
# Test-time dependencies. Not needed at runtime; install only when
# developing or running the test suite.
-r requirements.txt
pytest>=8.0
pytest-asyncio>=0.23
```

README adds a one-line note: "for test runs, `pip install -r requirements-dev.txt`".

### 2.8 -- Consolidate magic-byte detection

**Files:** new `mime_detection.py`, edits to `tools/diag_bin_assets.py` and `tools/fix_bin_assets.py` and the new `_ext_from_bytes` helper from item 1.2.

**Issue:** Three places will end up with magic-byte tables: the production `_ext_from_bytes` (1.2), `tools/diag_bin_assets.py`, `tools/fix_bin_assets.py`. Duplicated.

**Fix:** New `mime_detection.py` module exposing two functions:

```python
def detect_extension_from_bytes(head: bytes) -> str | None: ...
def detect_extension(mime: str | None, head: bytes) -> str: ...
```

All three call sites import from this module. Module has its own tests (~10 test cases).

### 2.9 -- Move diagnostic scripts from `exploration/` to `tools/`

**Files:** `tools/` directory (new), move `exploration/diag_failed_assets.py` and `exploration/diag_bin_assets.py`. `exploration/README.md` updated to remove their entries.

**Issue:** `exploration/README.md` says it contains "design directions we tested but did not ship". The diagnostic scripts *did* ship and are useful operator tools. Wrong directory.

**Fix:** New `tools/README.md` describes what each tool is for and when to run it. Each tool's import paths updated since `tools/` is one level shallower than `exploration/` was.

### 2.10 -- Promote `fix_bin_assets.py` to `tools/`

**File:** move `fix_bin_assets.py` to `tools/fix_bin_assets.py`.

**Issue:** The maintenance script is at the project root, mixed with operator-facing scripts (`chatgpt_export.py`, `chatgpt_search.py`). Keeping it separate signals that it's a one-shot maintenance utility, not a regular run.

**Fix:** Move file. Update `IMPROVEMENT_PLAN.md` reference. Add an entry to `tools/README.md`. README's maintenance section (item 2.3) references the new path.

### 2.11 -- `.gitignore` updates

**File:** `.gitignore`.

**Additions:** `pw-test-profile/`, `**/pw-test-profile/`, `*.bridge-mirror.tmp`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`. Each is a clean way to avoid accidentally committing transient state.

### 2.12 -- Markdown rewrite for known-deleted assets

**File:** `chatgpt_export.py`, `rewrite_markdown_for_assets()`.

**Issue:** When 1.1 lands and `file_not_found` errors are recorded, the markdown for those 317 conversations still shows `[Image: file-service://file-XXX]` -- looks like the rewriter forgot, not like the data is gone.

**Fix:** Extend `rewrite_markdown_for_assets` to handle the deleted case:

```python
# An asset with error="file_not_found ..." gets a different rewrite:
# instead of a working image link, render a self-explanatory placeholder
# so the archive's gaps don't look like rendering bugs.
elif asset.error and "file_not_found" in asset.error:
    return (
        f"{_REWRITE_MARKER}{file_id} -->\n"
        f"_[Image deleted server-side: {file_id}]_"
    )
```

**Tests:** One case in `tests/test_phase_c.py` covering the deleted-asset rewrite path.

**Acceptance:** Re-running `--download-assets` after batches 1.1 + 2.12 produces markdown with explicit "deleted server-side" placeholders for the 317 unrecoverable items.

### 2.13 -- `AuthError` top-level message acknowledges the bridge

**File:** `chatgpt_export.py`, `main()` `except AuthError` block.

**Issue:** Currently prints "Refresh .session-token.txt with a current cookie header (see README) and re-run the same command, or run `python chatgpt_export.py setup` for guided setup." That's fine but doesn't direct the user to `doctor` first, which is the cheapest diagnosis.

**Fix:** New message:

```
ACTION REQUIRED: {error}

Diagnose:
  python chatgpt_export.py doctor

Reconfigure cookies (interactive walkthrough):
  python chatgpt_export.py setup

If you already use manual paste, refresh .session-token.txt and re-run.
```

### 2.14 -- Asset progress checkpoints

**File:** `chatgpt_export.py`, `harvest_assets()`.

**Issue:** Text fetch writes `state/progress.jsonl` periodically. Asset harvest doesn't. Inconsistent observability.

**Fix:** Write `state/asset_progress.jsonl` every 50 successful asset downloads. One JSON line per checkpoint:

```json
{"ts": "...", "fetched": 250, "failed": 12, "pending": 849, "bytes": 67108864}
```

Tests: extend `tests/test_phase_c.py` (or add `tests/test_assets.py`).

---

## Batch 3: Test coverage and final polish (~3 hours)

These take longer because tests on existing complex code are non-trivial.

### 3.1 -- Tests for the runner state machine

**File:** new `tests/test_runner.py` (~150 lines).

**Coverage targets:**

- ACTIVE -> COMPLETE transition when queue is empty
- ACTIVE -> NEED_HUMAN on AuthError from `process_one`
- ACTIVE -> STUCK on `controller.should_stop_for_human()`
- Resume from a runner.json with each terminal state -> early return without doing work
- Pre-v2 state name normalization (covers item 1.4 acceptance)

Uses fakes for `process_one` and `controller`; no real network.

### 3.2 -- Tests for `_parse_token_text`

**File:** add to `tests/test_phase_b.py`.

**Coverage targets:** the five accepted input shapes and three malformed cases.

### 3.3 -- Tests for `setup` and `doctor` underlying functions

**File:** new `tests/test_setup_doctor.py` (~80 lines).

**Coverage targets:** the bridge probe in `_run_doctor`, the cookie-validation logic shared by both subcommands. Interactive `input()` calls are not tested directly (out of scope for unit tests); the testable inner functions are isolated and called.

### 3.4 -- Tests for `tools/fix_bin_assets.py`

**File:** new `tests/test_tools_fix_bin_assets.py` (~50 lines).

**Coverage:** synthetic byte sequences for each detected format, plus an "unhandled" case.

### 3.5 -- `BridgeSource` mirror lock

**File:** `cookie_sources.py`, `BridgeSource`.

**Issue:** Two concurrent `get_cookies(force_refresh=True)` calls would race on the mirror file. Currently no guard.

**Fix:** `asyncio.Lock` around the mirror write. The write is fast (small file), so no real contention impact. Tests in `tests/test_cookie_sources.py`.

---

## Sequencing

Each batch is independently shippable. Tests pass at the end of every batch.

| Batch | Items | Estimated effort | Risk |
|---|---|---|---|
| **1 (correctness)** | 1.1, 1.2, 1.3, 1.4, 1.5 | ~1 hour | Low; each is localized |
| **2 (UX/docs/hygiene)** | 2.1 -- 2.14 | ~2 hours | Low; mostly docs and refactor |
| **3 (tests/polish)** | 3.1 -- 3.5 | ~3 hours | Low; new tests can fail loudly without affecting behavior |

The production export keeps fetching during batch 1 work (the bug fixes are localized to functions called only at specific lifecycle points -- next run picks up the fixes). Batch 2 likewise. Batch 3 adds test files; doesn't touch production code paths.

If schedule permits, ship batches 1 and 2 in one cycle and batch 3 in a follow-on. Or all three at once. No hard dependency between them other than 1.4 + 3.1 sharing test setup.

## Acceptance criteria

After all three batches land:

- **A.** `python -m pytest -q` reports 100+ tests passing in <10 seconds.
- **B.** `mypy --strict chatgpt_export.py cookie_sources.py bridge_server.py` passes with no errors (informational; we don't enforce mypy yet, but the code should be clean).
- **C.** A re-run of `--download-assets` on the current export reports zero failed-asset retries (item 1.1 working) and zero `.bin` extensions on disk (item 1.2 working).
- **D.** Progress checkpoints from a running export show `disk_only` matching `find raw -name "*.json" | wc -l - listed_count` (item 1.3 working).
- **E.** A fresh clone -> `pip install -r requirements-dev.txt` -> `pytest` -> all tests pass with no manual setup.
- **F.** `STATUS.md` references no missing files. `CHANGELOG.md` exists and accurately reflects the project's history.
- **G.** The maintenance utilities are in `tools/` with a `README.md`. Diagnostic scripts no longer in `exploration/`.
- **H.** `python chatgpt_export.py --help` shows clean output: no `--asset-test-limit`, accurate default for `--include-archived`, new `--no-mirror-cookies` documented.
- **I.** A run with `--no-mirror-cookies` does not write to `.session-token.txt`.
- **J.** Re-running `tools/fix_bin_assets.py` on a current export is a no-op.

If any of A-J fails, that's the diagnosis target before declaring done.

## Risks and mitigations

| Risk | Mitigation |
|---|---|
| Magic-byte detection misclassifies a binary file (e.g., HTML-with-embedded-PNG-in-comment) | Conservative table; only classify on positive match. Untouched bytes default to "bin" as today. |
| Removing the AuthError comment about file paths breaks scripted re-runs | Tests assert exit code 2 on AuthError, not output text. |
| Moving diagnostic scripts breaks user habits | `exploration/README.md` retains a redirect note: "diagnostic scripts moved to tools/". |
| Mirror-disable lock deadlocks | The async lock is held only across a tiny write; can't deadlock with itself. |
| Pre-v2 normalization save adds an unexpected disk write on every startup | Only fires when state is non-canonical; on a v2-or-newer file it's a no-op. |
| Test additions slow down `pytest` | Current 83 tests run in ~7s. Adding ~40 more tests likely brings total to ~10-12s. Acceptable. |

## What this spec deliberately doesn't cover

- **Distributed scaling, real-time sync, GUI installer.** Permanently out of scope.
- **`Y. doctor probe shortcut`** from the review. 10s probe vs 3s probe is too small a win.
- **`X. Listener-during-cool optimization`** from the review. The 30s alarm consuming a few CPU cycles is not a real cost.
- **Multi-workspace orchestration.** Different problem; revisit if a user actually needs it.

## Open questions for you to decide before I write code

1. **Should `fix_bin_assets.py` ever auto-run as part of `--download-assets` post-harvest?** Argument for: zero-friction for users. Argument against: changes data files automatically, surprising. **Recommendation:** no; keep it explicit. Mention in the run-end summary if `.bin` files were produced.

2. **`requirements-dev.txt` or a single `requirements.txt` with optional extras?** **Recommendation:** separate file. Keeps the production install path narrow.

3. **Item 2.13's wording: do we want to lead with `doctor` or `setup`?** **Recommendation:** `doctor` first. Doctor is the cheaper diagnosis; setup is the fix.

4. **`CHANGELOG.md` granularity: per-phase or per-feature?** **Recommendation:** per-phase. The phases were the meaningful units of release. Per-feature would be too granular for a single-author project.

5. **Should `tools/` have its own README, or just inline doc inside each script?** **Recommendation:** both. README lists everything; each script's docstring explains its own use.

---

## Bottom line

After this phase, the project should pass a senior dev's checklist:

- Every observed bug has a fix queued or shipped
- Every test gap has a corresponding new test file or test case
- Every documentation reference points at a real file
- No silent fallbacks that produce wrong-looking output (`.bin` files, stale `disk_only` counts, cookies that aren't there)
- Code organization reflects intent: production path top-level, tools in `tools/`, exploration in `exploration/`, history in `specs/`
- The whole project from clean clone -> running export takes one `pip install` and the `setup` command, with no manual setup or hidden steps

Approve, push back, or amend before I write code.
