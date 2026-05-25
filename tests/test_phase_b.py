"""Unit tests for Phase B additions: auto-retry, jitter, manifest enrichment,
progress checkpoints, structural log filter.

These don't touch the network. apply_auto_retry, _jittered_drip, enrich_manifest
are pure functions; we exercise them on synthesized inputs.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import chatgpt_export as mod


# ---------------------------------------------------------------------------
# apply_auto_retry
# ---------------------------------------------------------------------------


def _make_entry(**kwargs) -> mod.IndexEntry:
    defaults = dict(id="x", title=None, create_time=None, update_time=None)
    defaults.update(kwargs)
    return mod.IndexEntry(**defaults)


def _iso_hours_ago(h: float) -> str:
    return (
        datetime.now(tz=timezone.utc) - timedelta(hours=h)
    ).isoformat()


def test_auto_retry_clears_old_errors():
    """An entry that errored 48h ago with threshold 24h should clear."""
    entries = [
        _make_entry(id="old", error="net", last_error_iso=_iso_hours_ago(48)),
        _make_entry(id="new", error="net", last_error_iso=_iso_hours_ago(1)),
    ]
    cleared = mod.apply_auto_retry(entries, stale_error_age_sec=24 * 3600)
    assert cleared == 1
    assert entries[0].error is None
    assert entries[1].error == "net"


def test_auto_retry_zero_disables():
    entries = [
        _make_entry(id="old", error="net", last_error_iso=_iso_hours_ago(48)),
    ]
    cleared = mod.apply_auto_retry(entries, stale_error_age_sec=0)
    assert cleared == 0
    assert entries[0].error == "net"


def test_auto_retry_skips_fetched_404s():
    """404s are marked fetched=True; auto-retry should not clear their error.

    The user can still force a retry via --retry-failed; auto-retry is
    deliberately conservative for terminal-shaped errors.
    """
    entries = [
        _make_entry(
            id="404", error="HTTP 404", fetched=True,
            last_error_iso=_iso_hours_ago(72),
        ),
    ]
    cleared = mod.apply_auto_retry(entries, stale_error_age_sec=24 * 3600)
    assert cleared == 0
    assert entries[0].error == "HTTP 404"


def test_auto_retry_skips_entries_without_last_error_iso():
    """An entry with error but no last_error_iso (e.g. from a pre-Phase-B
    index file) is left alone. Without a timestamp, we can't decide if it's
    stale; safer to leave it for --retry-failed."""
    entries = [
        _make_entry(id="legacy", error="net", last_error_iso=None),
    ]
    cleared = mod.apply_auto_retry(entries, stale_error_age_sec=24 * 3600)
    assert cleared == 0


# ---------------------------------------------------------------------------
# _jittered_drip
# ---------------------------------------------------------------------------


def test_jittered_drip_in_bounds():
    """Always lands in (drip/2, drip] inclusive."""
    for _ in range(1000):
        v = mod._jittered_drip(30.0)
        assert 15.0 <= v <= 30.0


def test_jittered_drip_zero_is_zero():
    """Zero drip returns zero."""
    assert mod._jittered_drip(0.0) == 0.0


def test_jittered_drip_clusters_in_upper_half():
    """Truncated normal centered at drip with sigma=drip/6, clamped to
    (drip/2, drip), should produce a mean clearly above drip*0.7.
    """
    samples = [mod._jittered_drip(30.0) for _ in range(5000)]
    mean = sum(samples) / len(samples)
    assert mean > 21.0  # drip * 0.7


# ---------------------------------------------------------------------------
# enrich_manifest
# ---------------------------------------------------------------------------


def _make_plan(tmp_path: Path) -> mod.FetchPlan:
    return mod.FetchPlan(
        output_dir=tmp_path,
        raw_dir=tmp_path / "raw",
        md_dir=tmp_path / "markdown",
        state_dir=tmp_path / "state",
        assets_dir=tmp_path / "assets",
        write_json=True,
        write_md=True,
        include_system=False,
        include_branches=False,
        workspace_name="test",
        delay_ms=0,
        concurrency=1,
    )


def _write_raw(tmp_path: Path, conv_id: str, model: str, text_chars: int):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(exist_ok=True)
    text = "x" * text_chars
    payload = {
        "default_model_slug": model,
        "title": f"convo-{conv_id}",
        "mapping": {
            "n1": {
                "id": "n1",
                "message": {
                    "content": {"content_type": "text", "parts": [text]}
                },
                "children": [],
            },
        },
    }
    (raw_dir / f"{conv_id}.json").write_text(json.dumps(payload))


def test_enrich_manifest_basic(tmp_path):
    plan = _make_plan(tmp_path)
    _write_raw(tmp_path, "a", "gpt-5-3", 100)
    _write_raw(tmp_path, "b", "gpt-5-3", 200)
    _write_raw(tmp_path, "c", "gpt-4o", 300)
    index = [
        _make_entry(id="a", fetched=True),
        _make_entry(id="b", fetched=True),
        _make_entry(id="c", fetched=True),
    ]
    out = mod.enrich_manifest(plan, index)
    assert out["model_histogram"] == {"gpt-5-3": 2, "gpt-4o": 1}
    assert out["length_percentiles_chars"]["p50"] in (100, 200)
    assert out["size_bytes"]["raw_total"] > 0


def test_enrich_manifest_handles_missing_files(tmp_path):
    """An entry marked fetched=True but raw file missing shouldn't crash."""
    plan = _make_plan(tmp_path)
    plan.raw_dir.mkdir()
    index = [_make_entry(id="ghost", fetched=True)]
    out = mod.enrich_manifest(plan, index)
    assert out["model_histogram"] == {}
    assert out["length_percentiles_chars"]["p50"] is None


def test_enrich_manifest_handles_unparseable_files(tmp_path):
    """Corrupt JSON gets logged and skipped, not raised."""
    plan = _make_plan(tmp_path)
    plan.raw_dir.mkdir()
    (plan.raw_dir / "bad.json").write_text("{not json")
    _write_raw(tmp_path, "good", "gpt-5-3", 50)
    index = [
        _make_entry(id="bad", fetched=True),
        _make_entry(id="good", fetched=True),
    ]
    out = mod.enrich_manifest(plan, index)
    # Good file's data shows up; bad file is silently dropped from stats.
    assert out["model_histogram"] == {"gpt-5-3": 1}


# ---------------------------------------------------------------------------
# progress checkpoints
# ---------------------------------------------------------------------------


def test_write_progress_checkpoint_creates_jsonl(tmp_path):
    plan = _make_plan(tmp_path)
    plan.state_dir.mkdir()
    index = [_make_entry(id="a", fetched=True), _make_entry(id="b", fetched=False)]
    mod.write_progress_checkpoint(plan, index)
    progress_path = plan.state_dir / "progress.jsonl"
    assert progress_path.exists()
    line = progress_path.read_text(encoding="utf-8").strip()
    record = json.loads(line)
    assert record["fetched"] == 1
    assert record["pending"] == 1
    assert "ts" in record


def test_write_progress_checkpoint_appends(tmp_path):
    plan = _make_plan(tmp_path)
    plan.state_dir.mkdir()
    index = [_make_entry(id="a", fetched=True)]
    mod.write_progress_checkpoint(plan, index)
    mod.write_progress_checkpoint(plan, index)
    lines = (plan.state_dir / "progress.jsonl").read_text(
        encoding="utf-8"
    ).strip().split("\n")
    assert len(lines) == 2


# ---------------------------------------------------------------------------
# structural log filter
# ---------------------------------------------------------------------------


def _record(level: int, msg: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="t", level=level, pathname="", lineno=0,
        msg=msg, args=(), exc_info=None,
    )


def test_structural_filter_passes_warnings_and_above():
    f = mod.StructuralFilter()
    assert f.filter(_record(logging.WARNING, "anything"))
    assert f.filter(_record(logging.ERROR, "boom"))


def test_structural_filter_passes_known_prefixes():
    f = mod.StructuralFilter()
    assert f.filter(_record(logging.INFO, "RateController: L1 -> L2 (...)"))
    assert f.filter(_record(logging.INFO, "Runner: ACTIVE -> COMPLETE"))
    assert f.filter(_record(logging.INFO, "Reconciled 446 entries from raw/"))


def test_structural_filter_blocks_per_fetch_lines():
    f = mod.StructuralFilter()
    assert not f.filter(_record(logging.INFO, "Fetched abc-123 (My Conversation)"))
    assert not f.filter(_record(
        logging.INFO, "Listed 100 conversations so far (archived=False)"
    ))


def test_structural_filter_passes_extra_tag():
    """Records with extra={'structural': True} pass even if no prefix match."""
    f = mod.StructuralFilter()
    rec = _record(logging.INFO, "weird custom message")
    rec.structural = True
    assert f.filter(rec)


# ---------------------------------------------------------------------------
# _parse_token_text
#
# Five accepted input shapes (see docstring on the function under test). We
# cover each shape plus a few realistic-paste edge cases (whitespace, line
# wrapping, leading "Cookie:" prefix). The intent is to lock the function
# against regressions when we touch the cookie pipeline next.
# ---------------------------------------------------------------------------


def test_parse_token_empty_string_yields_empty_dict():
    assert mod._parse_token_text("") == {}
    assert mod._parse_token_text("   \n  ") == {}


def test_parse_token_json_object():
    text = '{"__Secure-next-auth.session-token": "abc", "cf_clearance": "xyz"}'
    out = mod._parse_token_text(text)
    assert out == {"__Secure-next-auth.session-token": "abc", "cf_clearance": "xyz"}


def test_parse_token_json_object_coerces_values_to_str():
    """Tolerate numbers etc. — chrome devtools JSON sometimes has them."""
    out = mod._parse_token_text('{"k": 123}')
    assert out == {"k": "123"}


def test_parse_token_cookie_header_with_prefix():
    text = "Cookie: a=1; b=two; cf_clearance=zzz"
    out = mod._parse_token_text(text)
    assert out == {"a": "1", "b": "two", "cf_clearance": "zzz"}


def test_parse_token_cookie_header_without_prefix():
    """The body of a cookie line — what 'Copy as cURL' usually yields."""
    text = "a=1; b=two; cf_clearance=zzz"
    out = mod._parse_token_text(text)
    assert out["a"] == "1"
    assert out["cf_clearance"] == "zzz"


def test_parse_token_cookie_header_collapses_wrapped_whitespace():
    """A multi-line paste from a wrapped DevTools view should still parse."""
    text = "a=1;\n   b=two;\n\tcf_clearance=zzz"
    out = mod._parse_token_text(text)
    assert out == {"a": "1", "b": "two", "cf_clearance": "zzz"}


def test_parse_token_single_bare_value():
    """One line, no '=' or ';' -> treated as the session token itself."""
    out = mod._parse_token_text("eyJhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0..raw")
    assert out == {mod.SESSION_COOKIE_NAME: "eyJhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0..raw"}


def test_parse_token_chunked_token_lines():
    """Multiple bare-value lines -> name.0, name.1, ... (chunked token)."""
    out = mod._parse_token_text("chunk-zero\nchunk-one\nchunk-two")
    assert out == {
        f"{mod.SESSION_COOKIE_NAME}.0": "chunk-zero",
        f"{mod.SESSION_COOKIE_NAME}.1": "chunk-one",
        f"{mod.SESSION_COOKIE_NAME}.2": "chunk-two",
    }


def test_parse_token_malformed_json_falls_through_to_header_parse():
    """Starts with '{' but isn't valid JSON. The function falls through; with
    no '=;' it ends up in the bare-value branch as a single line."""
    out = mod._parse_token_text("{not json at all}")
    # Falls through to the single-line branch because there's no ';'.
    assert out == {mod.SESSION_COOKIE_NAME: "{not json at all}"}


def test_parse_token_json_array_is_not_object():
    """JSON arrays are valid JSON but not dict — fall through to header
    parsing, then bare-line; since it has no '=' or ';' it ends up as a
    single-line bare value."""
    out = mod._parse_token_text("[1, 2, 3]")
    # Doesn't start with '{' so JSON branch isn't even tried; goes to
    # single-line bare-value path.
    assert out == {mod.SESSION_COOKIE_NAME: "[1, 2, 3]"}
