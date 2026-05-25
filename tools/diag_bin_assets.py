"""Diagnostic: classify the 248 .bin assets by mime type and magic bytes.

Goal: identify what file types ended up as .bin so we can either extend
_MIME_TO_EXT in chatgpt_export.py, or magic-byte-detect and rename.

Output groups:
  - by mime_type recorded in meta.json (what server told us)
  - by magic-byte signature (what the file actually is)
  - cross-tab: mime_type vs magic-byte (catches mismatches)
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "chatgpt-export" / "assets"

# Phase 3 (2.8): the magic-byte detection lives in the shared
# mime_detection module so this script and the production downloader
# stay in sync. Add ROOT to sys.path so the import works no matter where
# the user runs the script from.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from mime_detection import detect_extension_from_bytes


def detect_signature(head: bytes) -> str:
    """Thin shim over mime_detection.detect_extension_from_bytes that
    preserves the historical 'unknown' string for detection failures
    (the diagnostic's reporting expects it)."""
    ext = detect_extension_from_bytes(head)
    return ext if ext is not None else "unknown"


def main() -> None:
    if not ASSETS_DIR.exists():
        print(f"ERROR: {ASSETS_DIR} not found")
        sys.exit(1)

    bin_files = sorted(ASSETS_DIR.glob("*.bin"))
    print(f"Found {len(bin_files)} .bin files in {ASSETS_DIR}\n")

    by_mime = Counter()
    by_magic = Counter()
    cross_tab: dict[str, Counter[str]] = defaultdict(Counter)
    samples_per_mime: dict[str, list[str]] = defaultdict(list)
    no_meta = 0

    for bin_path in bin_files:
        meta_path = bin_path.with_suffix(".meta.json")
        # Note: with_suffix on .bin -> .meta.json doesn't work because the
        # meta file is alongside, not a suffix-replacement. Use the file_id.
        file_id = bin_path.stem
        meta_path = ASSETS_DIR / f"{file_id}.meta.json"

        mime = "(no meta)"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                mime = (meta.get("mime_type") or "(empty)").strip()
            except Exception:
                mime = "(unparseable)"
        else:
            no_meta += 1

        # Strip parameter (e.g., charset)
        mime_main = mime.split(";", 1)[0].strip()
        by_mime[mime_main] += 1

        head = bin_path.read_bytes()[:12]
        magic = detect_signature(head)
        by_magic[magic] += 1
        cross_tab[mime_main][magic] += 1

        if len(samples_per_mime[mime_main]) < 2:
            samples_per_mime[mime_main].append(file_id)

    print("By mime_type recorded in meta.json:")
    for mime, n in by_mime.most_common():
        print(f"  {n:5d}  {mime}")

    print("\nBy magic-byte detection:")
    for magic, n in by_magic.most_common():
        print(f"  {n:5d}  .{magic}")

    print(f"\nFiles with no meta.json: {no_meta}")

    print("\nCross-tab (mime_type x magic detected, top combos):")
    flat = []
    for mime, magic_counter in cross_tab.items():
        for magic, n in magic_counter.items():
            flat.append((n, mime, magic))
    flat.sort(reverse=True)
    for n, mime, magic in flat[:15]:
        print(f"  {n:5d}  mime={mime:50s}  magic={magic}")


if __name__ == "__main__":
    main()
