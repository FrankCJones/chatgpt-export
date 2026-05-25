"""Unit tests for Phase C additions: project metadata, asset collection,
markdown rewrite, search index build.

Network-touching code (download_one_asset, fetch_projects) is tested only
for its pure-function components. Full integration tests would need a live
mock server; out of scope for the unit-test pass.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import chatgpt_export as mod


# ---------------------------------------------------------------------------
# Asset pointer collection
# ---------------------------------------------------------------------------


def _write_raw(tmp_path: Path, conv_id: str, parts: list) -> None:
    """Write a synthetic raw/{id}.json with the given content parts."""
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(exist_ok=True)
    payload = {
        "conversation_id": conv_id,
        "title": f"convo-{conv_id}",
        "default_model_slug": "gpt-5-3",
        "mapping": {
            "n1": {
                "id": "n1",
                "message": {
                    "content": {"content_type": "multimodal_text", "parts": parts}
                },
                "children": [],
            },
        },
    }
    (raw_dir / f"{conv_id}.json").write_text(json.dumps(payload))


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


def _entry(conv_id: str, fetched: bool = True) -> mod.IndexEntry:
    return mod.IndexEntry(
        id=conv_id, title=None, create_time=None, update_time=None,
        fetched=fetched,
    )


def test_collect_asset_pointers_finds_file_service_refs(tmp_path):
    _write_raw(tmp_path, "c1", [
        "user typed something",
        {"content_type": "image_asset_pointer", "asset_pointer": "file-service://file-AAA"},
        "and then more text",
        {"content_type": "audio_asset_pointer", "asset_pointer": "file-service://file-BBB"},
    ])
    plan = _make_plan(tmp_path)
    refs = mod.collect_asset_pointers(plan, [_entry("c1")])
    assert "file-AAA" in refs
    assert "file-BBB" in refs
    assert refs["file-AAA"] == ["c1"]


def test_collect_asset_pointers_dedups_across_conversations(tmp_path):
    _write_raw(tmp_path, "c1", [
        {"content_type": "image_asset_pointer", "asset_pointer": "file-service://file-XXX"},
    ])
    _write_raw(tmp_path, "c2", [
        {"content_type": "image_asset_pointer", "asset_pointer": "file-service://file-XXX"},
    ])
    plan = _make_plan(tmp_path)
    refs = mod.collect_asset_pointers(plan, [_entry("c1"), _entry("c2")])
    assert list(refs.keys()) == ["file-XXX"]
    assert sorted(refs["file-XXX"]) == ["c1", "c2"]


def test_collect_asset_pointers_skips_unfetched_entries(tmp_path):
    _write_raw(tmp_path, "c1", [
        {"content_type": "image_asset_pointer", "asset_pointer": "file-service://file-AAA"},
    ])
    plan = _make_plan(tmp_path)
    # Entry is in the index but not fetched - we shouldn't even look at the file.
    refs = mod.collect_asset_pointers(plan, [_entry("c1", fetched=False)])
    assert refs == {}


def test_collect_asset_pointers_handles_missing_files(tmp_path):
    """An index entry whose raw/ file is missing shouldn't crash."""
    plan = _make_plan(tmp_path)
    plan.raw_dir.mkdir()
    refs = mod.collect_asset_pointers(plan, [_entry("ghost")])
    assert refs == {}


# ---------------------------------------------------------------------------
# load/save assets index
# ---------------------------------------------------------------------------


def test_load_or_init_assets_index_creates_new(tmp_path):
    refs = {"file-A": ["c1"], "file-B": ["c1", "c2"]}
    entries = mod.load_or_init_assets_index(tmp_path / "assets_index.json", refs)
    by_id = {e.file_id: e for e in entries}
    assert "file-A" in by_id
    assert by_id["file-B"].referenced_by == ["c1", "c2"]
    assert all(not e.fetched for e in entries)


def test_load_or_init_assets_index_merges_existing(tmp_path):
    """Existing entries keep state; new file_ids get fresh entries."""
    path = tmp_path / "assets_index.json"
    existing = [{
        "file_id": "file-A",
        "referenced_by": ["c1"],
        "fetched": True,
        "extension": "png",
        "size_bytes": 12345,
        "fetch_iso": "2026-05-09T00:00:00+00:00",
    }]
    path.write_text(json.dumps(existing))

    refs = {"file-A": ["c1", "c3"], "file-NEW": ["c2"]}  # c3 is a new ref
    entries = mod.load_or_init_assets_index(path, refs)
    by_id = {e.file_id: e for e in entries}

    # Existing fetched=True is preserved; new ref c3 was added.
    assert by_id["file-A"].fetched
    assert "c3" in by_id["file-A"].referenced_by
    # New file gets a fresh entry.
    assert "file-NEW" in by_id
    assert not by_id["file-NEW"].fetched


# ---------------------------------------------------------------------------
# MIME -> extension
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mime,expected", [
    ("image/png", "png"),
    ("image/jpeg", "jpg"),
    ("image/jpeg; charset=binary", "jpg"),
    ("application/pdf", "pdf"),
    ("audio/wav", "wav"),
    ("application/octet-stream", "bin"),
    ("application/x-something-weird", "bin"),
    (None, "bin"),
    ("", "bin"),
])
def test_ext_from_mime_no_bytes(mime, expected):
    """Phase 3 refactor: _ext_from_mime() became _ext_from_mime_or_bytes(),
    centralized in mime_detection.py. With body=None, the helper falls
    back to MIME-only inference; behavior matches the pre-refactor table."""
    assert mod._ext_from_mime_or_bytes(mime, None) == expected


@pytest.mark.parametrize("mime,head,expected", [
    # MIME wins when known.
    ("image/png", b"\xff\xd8\xff", "png"),
    # MIME unknown -> magic bytes win.
    ("application/octet-stream", b"\xff\xd8\xff\xe0\x00\x10JFIF", "jpg"),
    ("application/octet-stream", b"\x89PNG\r\n\x1a\n........", "png"),
    ("application/octet-stream", b"GIF89a..............", "gif"),
    ("application/octet-stream", b"%PDF-1.4........", "pdf"),
    ("application/octet-stream", b"RIFF\x00\x00\x00\x00WEBPVP8", "webp"),
    # Both unknown -> bin.
    ("application/octet-stream", b"random binary garbage with no signature", "bin"),
    (None, b"\xff\xd8\xff", "jpg"),
    (None, None, "bin"),
])
def test_ext_from_mime_or_bytes(mime, head, expected):
    """Phase 3 (1.2): magic-byte fallback recovers extensions for assets
    that the CDN serves as application/octet-stream. See mime_detection."""
    assert mod._ext_from_mime_or_bytes(mime, head) == expected


# ---------------------------------------------------------------------------
# Markdown rewrite
# ---------------------------------------------------------------------------


def _make_md(tmp_path: Path, name: str, body: str) -> Path:
    md_dir = tmp_path / "markdown"
    md_dir.mkdir(exist_ok=True)
    p = md_dir / name
    p.write_text(body, encoding="utf-8")
    return p


def test_rewrite_replaces_image_pointer(tmp_path):
    plan = _make_plan(tmp_path)
    md = _make_md(
        tmp_path, "x.md",
        "# Hi\n\n[Image: file-service://file-XXX]\n\nbye\n"
    )
    assets = [mod.AssetIndexEntry(
        file_id="file-XXX", referenced_by=["x"],
        fetched=True, extension="png",
    )]
    n = mod.rewrite_markdown_for_assets(plan, assets)
    assert n == 1
    new = md.read_text(encoding="utf-8")
    assert "../assets/file-XXX.png" in new
    assert "asset-rewritten:file-XXX" in new


def test_rewrite_skips_unfetched_assets(tmp_path):
    plan = _make_plan(tmp_path)
    md = _make_md(
        tmp_path, "x.md", "[Image: file-service://file-MISSING]"
    )
    assets = [mod.AssetIndexEntry(
        file_id="file-MISSING", referenced_by=["x"], fetched=False,
    )]
    n = mod.rewrite_markdown_for_assets(plan, assets)
    assert n == 0
    assert md.read_text(encoding="utf-8") == "[Image: file-service://file-MISSING]"


def test_rewrite_handles_audio_pointer(tmp_path):
    plan = _make_plan(tmp_path)
    md = _make_md(tmp_path, "x.md", "[Audio: file-service://file-AAA]")
    assets = [mod.AssetIndexEntry(
        file_id="file-AAA", referenced_by=["x"],
        fetched=True, extension="mp3",
    )]
    n = mod.rewrite_markdown_for_assets(plan, assets)
    assert n == 1
    assert "../assets/file-AAA.mp3" in md.read_text(encoding="utf-8")


def test_rewrite_idempotent(tmp_path):
    """A second pass over an already-rewritten file is a no-op."""
    plan = _make_plan(tmp_path)
    md = _make_md(tmp_path, "x.md", "[Image: file-service://file-X]")
    assets = [mod.AssetIndexEntry(
        file_id="file-X", referenced_by=["x"],
        fetched=True, extension="png",
    )]
    mod.rewrite_markdown_for_assets(plan, assets)
    first_pass = md.read_text(encoding="utf-8")
    mod.rewrite_markdown_for_assets(plan, assets)
    second_pass = md.read_text(encoding="utf-8")
    assert first_pass == second_pass


# ---------------------------------------------------------------------------
# Search tool: index build + query
# ---------------------------------------------------------------------------


def test_search_index_build_and_query(tmp_path):
    """End-to-end: write a couple of raw conversations + manifest, build the
    index, run a query, get hits."""
    import chatgpt_search as search

    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    for cid, title, body in [
        ("c1", "Invoicing best practices", "What is the best invoicing software for SaaS?"),
        ("c2", "Trip planning", "Where should I go in Thailand?"),
        ("c3", "Invoice receipt", "Help me draft an invoice receipt email."),
    ]:
        (raw_dir / f"{cid}.json").write_text(json.dumps({
            "conversation_id": cid,
            "title": title,
            "default_model_slug": "gpt-5-3",
            "create_time": 1700000000,
            "update_time": 1700001000,
            "mapping": {
                "n1": {
                    "id": "n1",
                    "message": {"content": {"content_type": "text", "parts": [body]}},
                    "children": [],
                }
            },
        }))
    (tmp_path / "manifest.json").write_text(json.dumps({"projects": {}, "_index_by_gizmo_id": {}}))

    db_path = search.build_index(tmp_path)
    assert db_path.exists()

    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, title FROM conversations WHERE conversations MATCH ?",
            ("invoice OR invoicing",),
        ).fetchall()
        ids = sorted(r[0] for r in rows)
        # FTS porter stemming should match "invoice" and "invoicing" both.
        assert "c1" in ids
        assert "c3" in ids
        assert "c2" not in ids
    finally:
        conn.close()


def test_search_index_build_handles_corrupt_json(tmp_path):
    """One bad JSON file shouldn't tank the whole index build."""
    import chatgpt_search as search

    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "good.json").write_text(json.dumps({
        "conversation_id": "good",
        "title": "Good",
        "default_model_slug": "gpt-5-3",
        "mapping": {},
    }))
    (raw_dir / "bad.json").write_text("{not json")

    search.build_index(tmp_path)

    import sqlite3
    conn = sqlite3.connect(tmp_path / "search.db")
    try:
        n = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        assert n == 1
    finally:
        conn.close()


def test_search_extract_body_text_handles_multimodal(tmp_path):
    """The body extractor pulls text from string parts and dict-with-text parts."""
    import chatgpt_search as search
    conv = {
        "mapping": {
            "n1": {"message": {"content": {
                "content_type": "multimodal_text",
                "parts": ["hello", {"content_type": "image_asset_pointer", "asset_pointer": "..."}, {"text": "tool said hi"}],
            }}},
            "n2": {"message": {"content": {"content_type": "code", "text": "print(1)"}}},
        }
    }
    body = search._extract_body_text(conv)
    assert "hello" in body
    assert "tool said hi" in body
    assert "print(1)" in body
