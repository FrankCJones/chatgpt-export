"""Tests for `tools/fix_bin_assets.py`.

This is a one-shot maintenance utility, but it touches real bytes on
disk and rewrites markdown — exactly the kind of script you want a
safety net under before re-running it on a real export folder. Tests
build a synthetic mini-export in tmp_path and assert each helper does
the right thing on real and pathological inputs.

Helpers under test:
  - fix_one             : magic-byte detection + rename
  - update_meta_json    : sidecar rewrite
  - update_assets_index : state file rewrite (atomic)
  - update_markdown     : in-place link rewrite

We don't drive `main()` end-to-end; that's just glue around the helpers
and would re-test what each helper already covers.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


# Make `tools/` importable. `tools/` has no __init__.py, so we add the
# project root then import via importlib.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "fix_bin_assets", _PROJECT_ROOT / "tools" / "fix_bin_assets.py"
)
fix_bin_assets = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fix_bin_assets)


# ---------------------------------------------------------------------------
# Synthetic byte sequences. Just enough header to trip the detector; the
# rest of the file content is irrelevant to magic-byte sniffing.
# ---------------------------------------------------------------------------

PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG_HEADER = b"\xff\xd8\xff\xe0" + b"\x00" * 12
GIF_HEADER = b"GIF89a" + b"\x00" * 10
WEBP_HEADER = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 4
GARBAGE = b"this is not a known image format at all" + b"\x00" * 16


# ---------------------------------------------------------------------------
# fix_one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header,expected_ext",
    [
        (PNG_HEADER, "png"),
        (JPEG_HEADER, "jpg"),
        (GIF_HEADER, "gif"),
        (WEBP_HEADER, "webp"),
    ],
)
def test_fix_one_renames_known_format(tmp_path, header, expected_ext):
    bin_path = tmp_path / "file-abc123.bin"
    bin_path.write_bytes(header)
    new_path, new_ext = fix_bin_assets.fix_one(bin_path, tmp_path, dry_run=False)
    assert new_ext == expected_ext
    assert new_path == tmp_path / f"file-abc123.{expected_ext}"
    assert new_path.exists()
    assert not bin_path.exists()


def test_fix_one_unknown_format_left_alone(tmp_path):
    bin_path = tmp_path / "file-mystery.bin"
    bin_path.write_bytes(GARBAGE)
    new_path, new_ext = fix_bin_assets.fix_one(bin_path, tmp_path, dry_run=False)
    assert new_path is None
    assert new_ext is None
    assert bin_path.exists(), "should not have moved/renamed an undetectable file"


def test_fix_one_dry_run_does_not_rename(tmp_path):
    bin_path = tmp_path / "file-abc.bin"
    bin_path.write_bytes(PNG_HEADER)
    new_path, new_ext = fix_bin_assets.fix_one(bin_path, tmp_path, dry_run=True)
    assert new_ext == "png"
    assert new_path == tmp_path / "file-abc.png"
    assert bin_path.exists(), "dry-run must not move the file"
    assert not (tmp_path / "file-abc.png").exists()


def test_fix_one_skips_when_target_already_exists(tmp_path):
    """Idempotency guardrail. A previous run may have already renamed
    the file; if both .bin and .png exist (e.g. partial state), don't
    clobber the .png."""
    bin_path = tmp_path / "file-abc.bin"
    png_path = tmp_path / "file-abc.png"
    bin_path.write_bytes(PNG_HEADER)
    png_path.write_bytes(b"existing-different-content")
    new_path, new_ext = fix_bin_assets.fix_one(bin_path, tmp_path, dry_run=False)
    assert new_path is None
    assert new_ext is None
    assert bin_path.exists()
    assert png_path.read_bytes() == b"existing-different-content"


# ---------------------------------------------------------------------------
# update_meta_json
# ---------------------------------------------------------------------------


def test_update_meta_json_rewrites_extension(tmp_path):
    fid = "file-xyz"
    meta_path = tmp_path / f"{fid}.meta.json"
    meta_path.write_text(json.dumps({"extension": "bin", "size": 1234}))
    changed = fix_bin_assets.update_meta_json(fid, "jpg", tmp_path, dry_run=False)
    assert changed is True
    on_disk = json.loads(meta_path.read_text())
    assert on_disk["extension"] == "jpg"
    assert on_disk["size"] == 1234  # other keys preserved


def test_update_meta_json_idempotent(tmp_path):
    """Running twice should be safe and the second call reports no-change."""
    fid = "file-xyz"
    meta_path = tmp_path / f"{fid}.meta.json"
    meta_path.write_text(json.dumps({"extension": "jpg"}))
    changed = fix_bin_assets.update_meta_json(fid, "jpg", tmp_path, dry_run=False)
    assert changed is False


def test_update_meta_json_missing_file_returns_false(tmp_path):
    assert fix_bin_assets.update_meta_json("file-nope", "jpg", tmp_path, False) is False


def test_update_meta_json_unparseable_returns_false(tmp_path):
    fid = "file-bad"
    (tmp_path / f"{fid}.meta.json").write_text("{not json")
    assert fix_bin_assets.update_meta_json(fid, "jpg", tmp_path, False) is False


def test_update_meta_json_dry_run_does_not_write(tmp_path):
    fid = "file-xyz"
    meta_path = tmp_path / f"{fid}.meta.json"
    meta_path.write_text(json.dumps({"extension": "bin"}))
    changed = fix_bin_assets.update_meta_json(fid, "jpg", tmp_path, dry_run=True)
    assert changed is True  # would-change
    on_disk = json.loads(meta_path.read_text())
    assert on_disk["extension"] == "bin"  # but didn't


# ---------------------------------------------------------------------------
# update_assets_index
# ---------------------------------------------------------------------------


def test_update_assets_index_rewrites_matching_entries(tmp_path):
    state_dir = tmp_path
    idx_path = state_dir / "assets_index.json"
    idx_path.write_text(json.dumps([
        {"file_id": "f1", "extension": "bin"},
        {"file_id": "f2", "extension": "bin"},
        {"file_id": "f3", "extension": "png"},  # already correct
    ]))
    fixes = {"f1": "jpg", "f2": "png", "f3": "png"}
    n = fix_bin_assets.update_assets_index(fixes, state_dir, dry_run=False)
    assert n == 2  # f1 and f2; f3 was already correct
    final = json.loads(idx_path.read_text())
    by_id = {e["file_id"]: e["extension"] for e in final}
    assert by_id == {"f1": "jpg", "f2": "png", "f3": "png"}


def test_update_assets_index_missing_file_returns_zero(tmp_path):
    assert fix_bin_assets.update_assets_index({"f1": "jpg"}, tmp_path, False) == 0


# ---------------------------------------------------------------------------
# update_markdown
# ---------------------------------------------------------------------------


def test_update_markdown_swaps_bin_extension(tmp_path):
    md_dir = tmp_path / "markdown"
    md_dir.mkdir()
    md = md_dir / "convo.md"
    md.write_text(
        "Some text.\n"
        "![image](../assets/file-aaa.bin)\n"
        "More text.\n"
        "![other](../assets/file-bbb.bin)\n"
        "![untouched](../assets/file-ccc.png)\n"
    )
    fixes = {"file-aaa": "jpg", "file-bbb": "png"}
    n = fix_bin_assets.update_markdown(fixes, md_dir, dry_run=False)
    assert n == 1  # one file modified
    out = md.read_text()
    assert "../assets/file-aaa.jpg" in out
    assert "../assets/file-bbb.png" in out
    assert "../assets/file-ccc.png" in out
    assert ".bin" not in out


def test_update_markdown_missing_dir_returns_zero(tmp_path):
    assert fix_bin_assets.update_markdown({"f": "jpg"}, tmp_path / "nope", False) == 0


def test_update_markdown_dry_run_does_not_write(tmp_path):
    md_dir = tmp_path / "markdown"
    md_dir.mkdir()
    md = md_dir / "convo.md"
    original = "![](../assets/file-aaa.bin)\n"
    md.write_text(original)
    n = fix_bin_assets.update_markdown({"file-aaa": "jpg"}, md_dir, dry_run=True)
    assert n == 1
    assert md.read_text() == original
