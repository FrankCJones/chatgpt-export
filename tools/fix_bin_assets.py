#!/usr/bin/env python3
"""One-shot maintenance: detect actual format of `.bin` assets via magic
bytes, rename them in place, fix sidecar `.meta.json`, fix `assets_index.json`,
and rewrite Markdown references that pointed at the old `.bin` path.

Why this script exists: during the 2026-05-09 asset harvest, ChatGPT's
CDN returned `application/octet-stream` for many image downloads. The
production `_ext_from_mime()` mapped that to `.bin`, so the bytes are
correct but the extension is wrong. As a result, markdown files that
reference `../assets/{file_id}.bin` don't render the image in viewers.

Run from the project root after a finished asset harvest:

    python fix_bin_assets.py [--export-dir PATH] [--dry-run]

Idempotent: re-running on an already-fixed export does nothing.

This is a *one-shot* maintenance utility, not part of the regular run.
The production code's longer-term fix (also extending _MIME_TO_EXT and
adding magic-byte fallback to download_one_asset) is tracked in
IMPROVEMENT_PLAN.md item B.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


# Phase 3 (2.8): import the shared magic-byte table from mime_detection
# so this maintenance script and the production downloader stay in sync.
# We add the project root to sys.path defensively in case the user runs
# this script from somewhere other than the project root.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
from mime_detection import detect_extension_from_bytes as detect_extension


def fix_one(
    bin_path: Path, assets_dir: Path, dry_run: bool
) -> tuple[Path | None, str | None]:
    """Return (new_path, new_ext) on rename, (None, None) if not actionable."""
    head = bin_path.read_bytes()[:16]
    ext = detect_extension(head)
    if ext is None:
        return None, None
    new_path = bin_path.with_suffix(f".{ext}")
    if new_path.exists():
        # Already renamed (idempotent re-run) or collision; leave alone.
        return None, None
    if not dry_run:
        bin_path.rename(new_path)
    return new_path, ext


def update_meta_json(
    file_id: str, new_ext: str, assets_dir: Path, dry_run: bool
) -> bool:
    meta_path = assets_dir / f"{file_id}.meta.json"
    if not meta_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if meta.get("extension") == new_ext:
        return False
    meta["extension"] = new_ext
    if not dry_run:
        meta_path.write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return True


def update_assets_index(
    fixes: dict[str, str], state_dir: Path, dry_run: bool
) -> int:
    """fixes: file_id -> new_ext. Returns count of rows updated."""
    idx_path = state_dir / "assets_index.json"
    if not idx_path.exists():
        return 0
    try:
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    updated = 0
    for entry in idx:
        fid = entry.get("file_id")
        if fid in fixes and entry.get("extension") != fixes[fid]:
            entry["extension"] = fixes[fid]
            updated += 1
    if updated and not dry_run:
        # Atomic write: tmp + rename, like the production code's
        # atomic_write_json helper.
        tmp = idx_path.with_suffix(idx_path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(idx, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        tmp.replace(idx_path)
    return updated


def update_markdown(
    fixes: dict[str, str], md_dir: Path, dry_run: bool
) -> int:
    """Find each `../assets/{file_id}.bin` reference in markdown files and
    swap the extension. Returns the number of files modified."""
    if not md_dir.exists():
        return 0
    modified = 0
    for md_path in md_dir.glob("*.md"):
        text = md_path.read_text(encoding="utf-8")
        new_text = text
        for fid, ext in fixes.items():
            old_ref = f"../assets/{fid}.bin"
            new_ref = f"../assets/{fid}.{ext}"
            if old_ref in new_text:
                new_text = new_text.replace(old_ref, new_ref)
        if new_text != text:
            modified += 1
            if not dry_run:
                md_path.write_text(new_text, encoding="utf-8")
    return modified


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument(
        "--export-dir",
        type=Path,
        default=Path("./chatgpt-export"),
        help="Export directory containing assets/, markdown/, state/.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change without writing anything.",
    )
    args = p.parse_args()

    assets_dir = args.export_dir / "assets"
    md_dir = args.export_dir / "markdown"
    state_dir = args.export_dir / "state"

    if not assets_dir.exists():
        print(f"ERROR: {assets_dir} does not exist.", file=sys.stderr)
        sys.exit(1)

    bin_files = sorted(assets_dir.glob("*.bin"))
    print(f"Found {len(bin_files)} .bin files in {assets_dir}.")
    if not bin_files:
        print("Nothing to do.")
        return

    fixes: dict[str, str] = {}  # file_id -> new_ext
    unhandled = 0
    for bin_path in bin_files:
        new_path, new_ext = fix_one(bin_path, assets_dir, args.dry_run)
        if new_ext is None:
            unhandled += 1
            continue
        fixes[bin_path.stem] = new_ext

    print(
        f"Renamed {len(fixes)} files "
        f"({'dry-run' if args.dry_run else 'live'}). "
        f"{unhandled} unhandled (kept as .bin)."
    )

    # Show breakdown.
    by_ext: dict[str, int] = {}
    for ext in fixes.values():
        by_ext[ext] = by_ext.get(ext, 0) + 1
    for ext, n in sorted(by_ext.items(), key=lambda kv: -kv[1]):
        print(f"  -> .{ext}: {n}")

    # Update meta.json sidecars.
    meta_updated = sum(
        1 for fid, ext in fixes.items()
        if update_meta_json(fid, ext, assets_dir, args.dry_run)
    )
    print(f"Updated {meta_updated} meta.json sidecars.")

    # Update assets_index.json.
    idx_updated = update_assets_index(fixes, state_dir, args.dry_run)
    print(f"Updated {idx_updated} entries in assets_index.json.")

    # Update markdown references.
    md_updated = update_markdown(fixes, md_dir, args.dry_run)
    print(f"Rewrote {md_updated} markdown file(s) with corrected paths.")

    print()
    print("Done." + (" (dry-run; no files written)" if args.dry_run else ""))


if __name__ == "__main__":
    main()
