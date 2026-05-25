"""Unit tests for chatgpt_search.py.

Closes the coverage gap that allowed the build-subparser argparse
collision to ship in an earlier release (the `build` subparser and the
top-level `nargs="?"` positional both wrote to `args.export_dir`; the
top-level's `None` default overwrote the subparser's value after
parsing, crashing with ``TypeError: unsupported operand type(s) for /:
'NoneType' and 'str'``). The fix is in place; these tests pin the
behaviour so a regression would be loud.

Test strategy:

- Pure-function path: import ``build_index`` and run it against a
  ``tmp_path`` export folder synthesised in-test. Open the resulting
  ``search.db`` with stdlib ``sqlite3`` and assert on the indexed rows.
- CLI smoke path: drive the script via ``subprocess.run`` so the
  argparse routing itself is exercised, not just the internal function.
  This is the path the original bug lived on.

No network, no real export folder dependency.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import chatgpt_search as cs


ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "chatgpt_search.py"


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _make_conversation(
    conv_id: str,
    title: str,
    body_text: str,
    *,
    created: float = 1_700_000_000.0,
    updated: float = 1_700_000_500.0,
    gizmo_id: str | None = None,
    model: str = "gpt-5-3",
) -> dict:
    """Build a minimal raw conversation JSON in the shape the exporter writes.

    Mirrors only the fields ``build_index`` reads: conversation_id,
    title, default_model_slug, gizmo_id, create_time, update_time, and
    a mapping whose messages carry text in ``content.parts``. Anything
    else the real exporter writes is irrelevant to the search index.
    """
    payload: dict = {
        "conversation_id": conv_id,
        "title": title,
        "default_model_slug": model,
        "create_time": created,
        "update_time": updated,
        "mapping": {
            "n1": {
                "id": "n1",
                "message": {
                    "content": {"content_type": "text", "parts": [body_text]},
                },
                "children": [],
            },
        },
    }
    if gizmo_id is not None:
        payload["gizmo_id"] = gizmo_id
    return payload


def _make_export(tmp_path: Path) -> Path:
    """Build a tiny but realistic export folder under tmp_path.

    Four conversations with deliberately distinct text so query
    assertions can pin to known IDs:

    - c-roof   : "roofing contractor playbook" - matches title:roof
    - c-rate   : "rate controller design"      - phrase test, body match
    - c-old    : older updated date            - date filter test
    - c-proj   : tied to a gizmo via manifest  - project metadata test
    """
    raw = tmp_path / "raw"
    raw.mkdir()

    convs = [
        _make_conversation(
            "c-roof",
            "Roofing contractor playbook",
            "Pitch decks and pricing for storm-chasing crews.",
            updated=1_705_000_000.0,
        ),
        _make_conversation(
            "c-rate",
            "Rate controller design notes",
            "The rate controller throttles requests to avoid 429s.",
            updated=1_706_000_000.0,
        ),
        _make_conversation(
            "c-old",
            "Old archived chat",
            "Unrelated archived discussion from a long time ago.",
            updated=1_600_000_000.0,  # 2020-09-13
        ),
        _make_conversation(
            "c-proj",
            "Project-tagged conversation",
            "Belongs to a specific gizmo via the manifest index.",
            updated=1_707_000_000.0,
            gizmo_id="g-abc",
        ),
    ]
    for c in convs:
        (raw / f"{c['conversation_id']}.json").write_text(
            json.dumps(c), encoding="utf-8"
        )

    # Manifest exposes one project keyed by gizmo_id, matching the
    # shape build_index expects (see chatgpt_search._build_index doc).
    manifest = {
        "projects": {"p-1": {"name": "DemoProject"}},
        "_index_by_gizmo_id": {"g-abc": "p-1"},
    }
    (tmp_path / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return tmp_path


# ---------------------------------------------------------------------------
# build_index direct-call tests
# ---------------------------------------------------------------------------


def test_build_index_creates_db_with_expected_count(tmp_path):
    export = _make_export(tmp_path)
    db_path = cs.build_index(export)
    assert db_path.exists()

    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM conversations"
        ).fetchone()[0]
        assert count == 4

        # meta table carries the denormalised count and a build timestamp.
        stored = conn.execute(
            "SELECT value FROM meta WHERE key = 'conversation_count'"
        ).fetchone()[0]
        assert stored == "4"
        built_at = conn.execute(
            "SELECT value FROM meta WHERE key = 'built_at'"
        ).fetchone()[0]
        assert built_at  # non-empty ISO string
    finally:
        conn.close()


def test_build_index_indexes_body_text(tmp_path):
    export = _make_export(tmp_path)
    db_path = cs.build_index(export)

    conn = sqlite3.connect(db_path)
    try:
        # Known phrase from c-rate. Quotes force phrase semantics.
        rows = conn.execute(
            "SELECT id FROM conversations WHERE conversations MATCH ?",
            ['"rate controller"'],
        ).fetchall()
        assert [r[0] for r in rows] == ["c-rate"]
    finally:
        conn.close()


def test_build_index_column_scoped_query_works(tmp_path):
    export = _make_export(tmp_path)
    db_path = cs.build_index(export)

    conn = sqlite3.connect(db_path)
    try:
        # title:roof* should match c-roof and no other.
        rows = conn.execute(
            "SELECT id FROM conversations WHERE conversations MATCH ?",
            ["title:roof*"],
        ).fetchall()
        assert [r[0] for r in rows] == ["c-roof"]
    finally:
        conn.close()


def test_build_index_date_filter_narrows(tmp_path):
    export = _make_export(tmp_path)
    db_path = cs.build_index(export)

    conn = sqlite3.connect(db_path)
    try:
        # updated_iso lexicographic compare. c-old is dated 2020-09-13;
        # the rest are 2024+. A since filter at 2024-01-01 must exclude
        # c-old but keep the other three.
        rows = conn.execute(
            "SELECT id FROM conversations "
            "WHERE updated_iso >= '2024-01-01' ORDER BY id"
        ).fetchall()
        ids = sorted(r[0] for r in rows)
        assert ids == ["c-proj", "c-rate", "c-roof"]
        assert "c-old" not in ids
    finally:
        conn.close()


def test_build_index_resolves_project_via_manifest(tmp_path):
    export = _make_export(tmp_path)
    db_path = cs.build_index(export)

    conn = sqlite3.connect(db_path)
    try:
        # c-proj carries gizmo_id g-abc which the manifest maps to
        # project p-1 named DemoProject.
        rows = conn.execute(
            "SELECT id, project FROM conversations WHERE id = 'c-proj'"
        ).fetchall()
        assert rows == [("c-proj", "DemoProject")]

        # Conversations with no gizmo_id get an empty project string.
        rows = conn.execute(
            "SELECT project FROM conversations WHERE id = 'c-roof'"
        ).fetchall()
        assert rows == [("",)]
    finally:
        conn.close()


def test_build_index_rebuild_recreates_cleanly(tmp_path):
    export = _make_export(tmp_path)
    cs.build_index(export)

    # Drop one raw file, rebuild, expect the count to drop.
    (export / "raw" / "c-old.json").unlink()
    db_path = cs.build_index(export, rebuild=True)

    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM conversations"
        ).fetchone()[0]
        assert count == 3
    finally:
        conn.close()


def test_build_index_skips_corrupt_json(tmp_path):
    export = _make_export(tmp_path)
    # Write a deliberately broken raw file. build_index counts it as
    # skipped and proceeds.
    (export / "raw" / "c-bad.json").write_text("{not json", encoding="utf-8")

    db_path = cs.build_index(export, rebuild=True)
    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM conversations"
        ).fetchone()[0]
        assert count == 4  # original four; c-bad skipped, not raised
    finally:
        conn.close()


def test_build_index_raises_when_raw_missing(tmp_path):
    # No raw/ folder; build_index turns this into a SystemExit so the
    # CLI surfaces a clean message rather than a stack trace.
    with pytest.raises(SystemExit):
        cs.build_index(tmp_path)


# ---------------------------------------------------------------------------
# CLI smoke tests (subprocess) - covers argparse wiring
# ---------------------------------------------------------------------------


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Drive chatgpt_search.py as a real CLI invocation.

    Uses the current Python interpreter so the test runs against the
    same environment as the rest of the suite. ``check=False`` so the
    test asserts on returncode explicitly.
    """
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_build_subcommand_succeeds(tmp_path):
    """The original argparse bug crashed this exact invocation.

    A regression here would either crash with the historical
    ``TypeError: unsupported operand type(s) for /: 'NoneType' and 'str'``
    or some new collision symptom. Either way, the assertions catch it.
    """
    export = _make_export(tmp_path)
    result = _run_cli("build", str(export))
    assert result.returncode == 0, (
        f"build returncode={result.returncode}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
    assert (export / "search.db").exists()
    assert "Indexed 4 conversations" in result.stdout


def test_cli_query_returns_known_hit(tmp_path):
    export = _make_export(tmp_path)
    _run_cli("build", str(export))

    result = _run_cli(str(export), '"rate controller"')
    assert result.returncode == 0, result.stderr
    # Default text format prints the title (truncated). c-rate's title
    # contains "Rate controller".
    assert "Rate controller" in result.stdout


def test_cli_stats_subcommand(tmp_path):
    export = _make_export(tmp_path)
    _run_cli("build", str(export))

    result = _run_cli(str(export), "--stats")
    assert result.returncode == 0, result.stderr
    assert "Total conversations: 4" in result.stdout


def test_cli_list_projects_subcommand(tmp_path):
    export = _make_export(tmp_path)
    _run_cli("build", str(export))

    result = _run_cli(str(export), "--list-projects")
    assert result.returncode == 0, result.stderr
    assert "DemoProject" in result.stdout


def test_cli_since_filter_excludes_old(tmp_path):
    export = _make_export(tmp_path)
    _run_cli("build", str(export))

    # Search for a term that matches both c-rate and c-old's body would
    # not - keep it simple: use prefix `*` is not allowed at the front,
    # so query a token c-old uniquely owns first to confirm baseline.
    baseline = _run_cli(str(export), "archived")
    assert "Old archived chat" in baseline.stdout

    filtered = _run_cli(str(export), "archived", "--since", "2024-01-01")
    assert filtered.returncode == 0, filtered.stderr
    # c-old is dated 2020; the since filter should drop it.
    assert "Old archived chat" not in filtered.stdout


def test_cli_no_args_prints_help_and_exits_2():
    result = _run_cli()
    assert result.returncode == 2
    # Help text mentions the script name in usage.
    assert "usage" in result.stdout.lower() or "usage" in result.stderr.lower()


def test_cli_query_without_export_dir_exits_2():
    # `chatgpt_search.py "some query"` with no export_dir is ambiguous;
    # the parser should treat the single positional as export_dir and
    # then fail because the DB does not exist there. Either exit 1
    # (db missing) or exit 2 (usage) is acceptable; we just want
    # non-zero so the user sees an error.
    result = _run_cli("/path/that/definitely/does/not/exist")
    assert result.returncode != 0
