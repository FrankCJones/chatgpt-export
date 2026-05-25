#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""
ChatGPT Search - SQLite FTS5 index over an exported workspace.

Standalone companion to ``chatgpt_export.py``. Builds a full-text
search index over the raw JSON conversations already on disk and lets you
query it from the CLI.

Design rationale
================

Separate from the exporter, on purpose:

* Operates only on already-exported data. No network, no auth, no
  rate-limit pacing. Different concerns, different failure modes.
* Stdlib + sqlite3 only. Users who only want to search should not have to
  install ``curl_cffi`` (which exists for TLS impersonation and pulls in
  a C extension).
* Independently runnable. ``python chatgpt_search.py build PATH``
  is the entire dependency graph.

One FTS5 row per conversation (not per message). The body column
concatenates every message in the linear thread. Implications:

* A keyword anywhere in a 3 MB conversation surfaces that whole
  conversation. Good for "find anything that mentions X."
* BM25 ranks at the conversation level. A short conversation that
  mentions X twice may outrank a long one that mentions X ten times if
  density is higher.
* Snippets show ONE chunk of context per hit. For long conversations
  open the markdown file to see surrounding messages.

If we later want per-message filtering (e.g. "find user-authored
messages from 2024 about X"), the cheap path is a second FTS5 table
with a per-message schema. Not done now because no real query has
demanded it yet.

Tokenizer = ``porter unicode61``:

* ``unicode61`` normalises Unicode and splits on Unicode word boundaries.
  Underscore IS a boundary, so ``cf_clearance`` indexes as two tokens
  ``cf`` and ``clearance``. To find a literal underscore-joined
  identifier in the corpus, search the components separately.
* ``porter`` applies the Porter stemmer for English root matching
  (``run`` matches ``running``, ``runs``, etc.). Helpful for natural
  language; mildly noisy on technical terms.

CLI usage
=========

Build once after the export completes, then query repeatedly:

    python chatgpt_search.py build PATH/TO/EXPORT
    python chatgpt_search.py PATH/TO/EXPORT "invoicing"
    python chatgpt_search.py PATH/TO/EXPORT 'title:roofing'
    python chatgpt_search.py PATH/TO/EXPORT "agentic" --project Marketing
    python chatgpt_search.py PATH/TO/EXPORT --list-projects
    python chatgpt_search.py PATH/TO/EXPORT --stats

The index lives at ``EXPORT_DIR/search.db``. Re-running ``build``
drops and recreates the index from scratch; safe to do whenever
``raw/`` has new data. Build is fast: ~12 s for 2,180 conversations
on a workstation SSD.

FTS5 query syntax cheatsheet
============================

* Single token:           ``cloudflare``
* Phrase (use quotes):    ``"rate controller"``
* Implicit AND:           ``cloudflare DNS``  (matches both tokens, anywhere)
* Explicit boolean:       ``cloudflare AND NOT DNS``
* Prefix:                 ``roof*``
* Proximity:              ``NEAR(roofing contractor, 5)``
* Column-scoped:          ``title:ENC``, ``body:SEO``,
                          ``title:roofing AND body:SEO``

Underscore caveat: ``cf_clearance`` matches nothing (the tokenizer
splits it). Use ``cf clearance`` or ``clearance`` alone.

Output structure
================

Default text mode prints one hit per line:

    YYYY-MM-DD  [project]  Title (truncated to 60 chars)

With ``--show-snippets``, the FTS5 snippet appears on the next line,
indented, with ``<b>...</b>`` around matches.

JSON mode (``--format json``) emits an array of objects with ``id``,
``title``, ``project``, ``updated``, ``snippet``. Suitable for piping
into other tools.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Index build
# ---------------------------------------------------------------------------


# FTS5 virtual table + a tiny key/value `meta` table for build provenance.
#
# Column choices:
#   id, model, project, created_iso, updated_iso  -> UNINDEXED
#       These are filterable metadata, not searchable text. UNINDEXED
#       tells FTS5 to store but not tokenize. Saves space and avoids
#       polluting the token vocabulary with UUIDs/model slugs/dates that
#       would otherwise produce useless hits when typed as queries.
#   title, body  -> indexed
#       The two columns users actually search. Column-scoped queries
#       (`title:foo`, `body:bar`) work because they ARE indexed.
#
# Tokenizer: see module docstring for the porter+unicode61 rationale.
SCHEMA = """
CREATE VIRTUAL TABLE conversations USING fts5(
    id UNINDEXED,
    title,
    body,
    model UNINDEXED,
    project UNINDEXED,
    created_iso UNINDEXED,
    updated_iso UNINDEXED,
    tokenize='porter unicode61'
);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _extract_body_text(conv: dict[str, Any]) -> str:
    """Concatenate every text fragment in a conversation's mapping.

    Mirrors the markdown renderer's text extraction but flattens to a
    single string for FTS indexing. Formatting (headings, code fences,
    quotes) is dropped; only words matter for search.

    Conversation shape (abridged)::

        {
          "mapping": {
            "<node_id>": {
              "message": {
                "content": {
                  "content_type": "text" | "code" | "multimodal_text" | ...,
                  "parts": ["...", ...]  # text + possibly dicts
                  "text": "..."           # only for content_type=="code"
                },
                ...
              },
              "children": [...]
            },
            ...
          }
        }

    We handle three content shapes:

    1. ``parts`` containing plain strings - the common case.
    2. ``parts`` containing dicts with a ``text`` field - happens for
       tool-call results and multimodal payloads where the assistant's
       textual response is nested.
    3. ``content_type == "code"`` with a top-level ``text`` field -
       canvas/code-block messages store the body here, not in ``parts``.

    Anything else (e.g. image blobs, citations) is skipped silently.
    The exporter writes the raw JSON to disk; nothing is lost - it just
    is not searched.
    """
    parts: list[str] = []
    mapping = conv.get("mapping") or {}
    for node in mapping.values():
        msg = node.get("message")
        if not msg:
            continue
        content = msg.get("content") or {}

        # Shape 1 & 2: walk `parts`.
        for part in content.get("parts") or []:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                # Tool outputs and multimodal payloads sometimes carry
                # the textual portion in a `text` field.
                t = part.get("text")
                if isinstance(t, str):
                    parts.append(t)

        # Shape 3: code-content type stores text outside `parts`.
        if content.get("content_type") == "code" and isinstance(content.get("text"), str):
            parts.append(content["text"])

    return "\n".join(parts)


def _format_iso(t: float | None) -> str:
    """Convert a Unix timestamp (float seconds) to an ISO-8601 UTC string.

    Returns the empty string for missing or unparseable values. We
    swallow errors rather than raise because the FTS index should still
    build over a conversation whose timestamp is corrupt - the
    searchable text is what matters, dates are a nice-to-have filter.
    """
    if not t:
        return ""
    try:
        return datetime.fromtimestamp(float(t), tz=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return ""


def build_index(export_dir: Path, *, rebuild: bool = False) -> Path:
    """Build (or rebuild) the FTS5 index at ``EXPORT_DIR/search.db``.

    Reads ``manifest.json`` for project metadata if available, then
    walks every ``raw/*.json`` and inserts one row per conversation.

    Failure isolation: a corrupt or unreadable raw JSON is counted as
    "skipped" and indexing continues. One bad file should not prevent
    the other 2,000 from being searchable.

    Atomicity note: we DROP and recreate inside a single connection
    rather than building to a tmp DB and renaming. This is acceptable
    because (a) the build is fast (~12 s for 2K conversations), and
    (b) if it crashes mid-build the DB is in a clearly-broken state
    and the next ``build`` invocation will recreate it cleanly. If the
    build ever grows expensive enough that an interrupted state would
    cost the operator, switch to a tmp + rename pattern.

    Returns the absolute path to the resulting database.
    """
    raw_dir = export_dir / "raw"
    if not raw_dir.exists():
        raise SystemExit(
            f"ERROR: {raw_dir} does not exist. Run the main exporter first."
        )

    # Project metadata comes from the manifest, not from individual raw
    # JSONs (which only carry a gizmo_id). The manifest holds the
    # gizmo_id -> project_id index plus the project_id -> {name, ...}
    # map. Both are optional - if absent we still index, just with
    # empty project fields.
    manifest_path = export_dir / "manifest.json"
    projects: dict[str, dict[str, Any]] = {}
    by_gizmo: dict[str, str] = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            projects = manifest.get("projects") or {}
            by_gizmo = manifest.get("_index_by_gizmo_id") or {}
        except (OSError, ValueError) as e:
            # Non-fatal: warn and proceed with empty project metadata.
            print(
                f"WARN: could not parse manifest.json ({e}); "
                f"continuing without project metadata.",
                file=sys.stderr,
            )

    db_path = export_dir / "search.db"
    if rebuild and db_path.exists():
        db_path.unlink()
    fresh = not db_path.exists()

    conn = sqlite3.connect(db_path)
    try:
        if fresh:
            conn.executescript(SCHEMA)
        else:
            # An existing DB on a non-rebuild path is also recreated.
            # Rationale: we have no incremental-update protocol, so the
            # only correct semantics for a re-run is "match the current
            # raw/ folder." DROP + CREATE makes that explicit.
            conn.executescript(
                "DROP TABLE IF EXISTS conversations;"
                "DROP TABLE IF EXISTS meta;"
                + SCHEMA
            )

        inserted = 0
        skipped = 0
        for raw_path in sorted(raw_dir.glob("*.json")):
            try:
                conv = json.loads(raw_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # Corrupt JSON or unreadable file. Counted, not raised.
                # If the user wants to know which file, we could log
                # the path; today the total is sufficient signal.
                skipped += 1
                continue

            cid = conv.get("conversation_id") or raw_path.stem
            title = conv.get("title") or "Untitled"
            body = _extract_body_text(conv)
            model = conv.get("default_model_slug") or ""

            # Resolve gizmo_id -> project name via the manifest indices.
            # If either lookup fails we record an empty project string,
            # which the SELECT predicates and the CLI filters treat as
            # "no project."
            gizmo_id = conv.get("gizmo_id")
            project_name = ""
            if gizmo_id and gizmo_id in by_gizmo:
                pid = by_gizmo[gizmo_id]
                project_name = (projects.get(pid) or {}).get("name") or ""

            conn.execute(
                "INSERT INTO conversations "
                "(id, title, body, model, project, created_iso, updated_iso) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    cid,
                    title,
                    body,
                    model,
                    project_name,
                    _format_iso(conv.get("create_time")),
                    _format_iso(conv.get("update_time")),
                ),
            )
            inserted += 1

        # Build provenance: `--stats` reads `built_at` to show the user
        # how stale their index is. `conversation_count` is denormalised
        # for cheap stats queries (FTS5 COUNT(*) is also cheap, but
        # this future-proofs against schema changes).
        now_iso = datetime.now(tz=timezone.utc).isoformat()
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("built_at", now_iso),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("conversation_count", str(inserted)),
        )
        conn.commit()
        print(
            f"Indexed {inserted} conversations ({skipped} skipped) into {db_path}"
        )
    finally:
        conn.close()
    return db_path


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------


def _build_where(args: argparse.Namespace) -> tuple[str, list[Any]]:
    """Translate metadata filter flags into a SQL WHERE clause.

    Returns ``(clause_text, params)``. Caller is responsible for joining
    with the FTS5 MATCH predicate via ``AND``. We deliberately use
    parameter binding (``?``) for every value to keep the SQL injection
    surface zero - all user input flows through ``params``.

    All flags are ANDed. There is no UI for OR across metadata filters
    because no real query has wanted it.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if args.project:
        clauses.append("project = ?")
        params.append(args.project)
    if args.model:
        clauses.append("model = ?")
        params.append(args.model)
    if args.since:
        # Lexicographic comparison works on ISO-8601 timestamps because
        # the format is fixed-width and zero-padded. No need to parse.
        clauses.append("updated_iso >= ?")
        params.append(args.since)
    if args.until:
        clauses.append("updated_iso <= ?")
        params.append(args.until)
    where = " AND ".join(clauses) if clauses else ""
    return where, params


def query(args: argparse.Namespace) -> int:
    """Run a query, list-projects, list-models, or stats subcommand.

    Returns a process exit code:
      0 - success (zero or more hits printed)
      1 - the index does not exist (user must run ``build`` first)
      2 - usage error (no query and no list/stats flag)
    """
    db_path = args.export_dir / "search.db"
    if not db_path.exists():
        print(
            f"ERROR: {db_path} not found. Run "
            f"`{Path(sys.argv[0]).name} build {args.export_dir}` first.",
            file=sys.stderr,
        )
        return 1

    conn = sqlite3.connect(db_path)
    try:
        # --- Metadata-only subcommands. Each short-circuits and returns. ---

        if args.list_projects:
            # Filter out empty-string project to avoid printing a
            # "(blank)" row when many conversations have no project.
            rows = conn.execute(
                "SELECT project, COUNT(*) c FROM conversations "
                "WHERE project != '' GROUP BY project ORDER BY c DESC"
            ).fetchall()
            for project, count in rows:
                print(f"  {count:5d}  {project}")
            return 0

        if args.list_models:
            rows = conn.execute(
                "SELECT model, COUNT(*) c FROM conversations "
                "WHERE model != '' GROUP BY model ORDER BY c DESC"
            ).fetchall()
            for model, count in rows:
                print(f"  {count:5d}  {model}")
            return 0

        if args.stats:
            total = conn.execute(
                "SELECT COUNT(*) FROM conversations"
            ).fetchone()[0]
            built = conn.execute(
                "SELECT value FROM meta WHERE key = 'built_at'"
            ).fetchone()
            built_at = built[0] if built else "(unknown)"
            print(f"Total conversations: {total}")
            print(f"Index built at:      {built_at}")
            return 0

        # --- Real search path. ---

        if not args.query:
            print(
                "ERROR: provide a search query, or use --list-projects / "
                "--list-models / --stats.",
                file=sys.stderr,
            )
            return 2

        where_clause, where_params = _build_where(args)

        # The FTS5 query string passes through untouched. FTS5 has its
        # own well-defined query syntax (phrases, AND/OR/NOT, NEAR,
        # column scoping, prefix); we do not attempt to sanitise or
        # transform it. A malformed query yields a SQLite OperationalError
        # which bubbles up as a stack trace - acceptable for a single-
        # user CLI; if this ever becomes a service, wrap and rewrap.
        #
        # snippet(table, COL_INDEX, ...): COL_INDEX is 0-based on the
        # FTS5 column list. Column 2 is `body` (after id=0, title=1).
        # We snippet from the body deliberately; title snippets are
        # mostly redundant since the title is already printed.
        # The "8" is the snippet window size in tokens.
        #
        # ORDER BY rank: FTS5 exposes the BM25 score via the magic
        # `rank` column (lower is better in FTS5's convention). Without
        # an explicit ORDER BY rank, results would come back in
        # insertion order, which is useless for relevance.
        sql = (
            "SELECT id, title, project, updated_iso, "
            "       snippet(conversations, 2, '<b>', '</b>', '...', 8) "
            "FROM conversations WHERE conversations MATCH ?"
        )
        params: list[Any] = [args.query]
        if where_clause:
            sql += " AND " + where_clause
            params.extend(where_params)
        sql += f" ORDER BY rank LIMIT {int(args.limit)}"
        # NB: LIMIT uses int() coercion + f-string rather than a bound
        # parameter because some SQLite builds do not accept ? in LIMIT.
        # int() forces an integer cast and forecloses injection.

        rows = conn.execute(sql, params).fetchall()

        if args.format == "json":
            # JSON shape is intentionally flat and stable - external
            # tools should be able to pipe `--format json` and parse
            # without surprises across versions.
            out = [
                {
                    "id": r[0],
                    "title": r[1],
                    "project": r[2],
                    "updated": r[3],
                    "snippet": r[4],
                }
                for r in rows
            ]
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            # Text mode: one line per hit, optionally with a snippet
            # line indented below. We truncate the title at 60 chars so
            # the date and project columns stay aligned in a typical
            # 80-column terminal.
            for cid, title, project, updated, snippet in rows:
                date = (updated or "")[:10]
                proj = project or "-"
                title_short = (title or "")[:60]
                print(f"  {date}  [{proj}]  {title_short}")
                if args.show_snippets and snippet:
                    # The <b>...</b> markers from FTS5 are kept as-is.
                    # Terminals with HTML rendering ignore them; future
                    # work could swap them for ANSI bold here.
                    print(f"      {snippet}")
        return 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    """Route to either the build subcommand or a query.

    Two CLI shapes are supported, matching the README examples::

        chatgpt_search.py build EXPORT_DIR [--rebuild]
        chatgpt_search.py EXPORT_DIR QUERY  [--project ... etc]

    Implementation note (the reason this function looks split-brained):

    The natural argparse expression of the above - a `build` subparser
    plus a top-level optional `export_dir` positional - silently
    breaks. Both the subparser and the top-level positional write to
    the same Namespace, and a top-level ``nargs="?"`` positional with
    its default of ``None`` overwrites the subparser's value AFTER the
    subparser has parsed it correctly. The symptom is::

        $ python chatgpt_search.py build ./path
        TypeError: unsupported operand type(s) for /: 'NoneType' and 'str'

    Root cause is CPython issue 9351 (open since 2010, still present
    in 3.14). The fix here is to pre-route on ``sys.argv[1] == "build"``
    and parse the build subcommand with a dedicated parser that has
    no overlapping positionals. The query path then declares its own
    top-level positionals on a parser that has no subparser. Both
    documented CLI shapes work; neither path collides with the other.

    A regression test for this is on the public-release follow-up list
    (see ``HANDOFF.md`` in the public-release project).
    """
    # Build path: dedicated parser, no overlap with the query parser.
    if len(sys.argv) >= 2 and sys.argv[1] == "build":
        bp = argparse.ArgumentParser(
            prog="chatgpt_search.py build",
            description="Build or rebuild the FTS5 index.",
        )
        bp.add_argument("export_dir", type=Path)
        bp.add_argument(
            "--rebuild", action="store_true",
            help="Drop and recreate the index even if it already exists.",
        )
        bargs = bp.parse_args(sys.argv[2:])
        build_index(bargs.export_dir, rebuild=bargs.rebuild)
        sys.exit(0)

    # Query path: top-level positionals, no subparser.
    p = argparse.ArgumentParser(
        description=(
            "Search a ChatGPT export. Run `build` once, then query. "
            "FTS5 query syntax supported: phrases (\"...\"), boolean "
            "(AND/OR/NOT), prefix (foo*), proximity (NEAR(a b, 5)), and "
            "column scoping (title:foo, body:bar)."
        )
    )
    p.add_argument("export_dir", type=Path, nargs="?")
    p.add_argument(
        "query", nargs="?",
        help='FTS5 query. Use quotes for phrases: "rate controller".',
    )
    p.add_argument("--project", help="Filter to a specific project name.")
    p.add_argument("--model", help="Filter to a specific model slug.")
    p.add_argument(
        "--since",
        help="Filter: updated_iso >= this. ISO date (YYYY-MM-DD).",
    )
    p.add_argument(
        "--until",
        help="Filter: updated_iso <= this. ISO date (YYYY-MM-DD).",
    )
    p.add_argument(
        "--limit", type=int, default=20,
        help="Maximum hits to return (default 20).",
    )
    p.add_argument(
        "--format", choices=("text", "json"), default="text",
        help="Output format. Default text (one line per hit).",
    )
    p.add_argument(
        "--show-snippets", action="store_true",
        help="Include FTS snippets with <b>...</b> match markers.",
    )
    p.add_argument(
        "--list-projects", action="store_true",
        help="List projects with conversation counts and exit.",
    )
    p.add_argument(
        "--list-models", action="store_true",
        help="List models with conversation counts and exit.",
    )
    p.add_argument(
        "--stats", action="store_true",
        help="Print index build time and total count, then exit.",
    )

    args = p.parse_args()

    # No export_dir, no metadata flag, nothing to do. Print help so
    # the user sees the syntax cheatsheet and the flag list.
    if args.export_dir is None:
        p.print_help()
        sys.exit(2)

    sys.exit(query(args))


if __name__ == "__main__":
    main()
