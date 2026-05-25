"""Shared MIME / extension inference.

Why this module exists
----------------------
Three places in the project need to figure out a file extension from
either an HTTP Content-Type or the raw bytes of a file:

  1. chatgpt_export.download_one_asset (production code; the asset
     has just been downloaded, decide what extension to save it under).
  2. tools/diag_bin_assets.py (post-mortem: what mime types ended up
     as .bin and what magic bytes do they actually have?).
  3. tools/fix_bin_assets.py (one-shot maintenance: scan an existing
     export's assets/ directory, detect bytes, rename and rewrite).

Each used to carry its own copy of the magic-byte table. This module
unifies them. The single source of truth lives here; the three callers
import these helpers.

Design notes
------------
- The byte-signature table is conservative. Only formats with stable
  magic bytes are listed. We never guess from suffix or fuzzy heuristics.
- Order matters within SIGNATURES: longer signatures come first so e.g.
  WebP doesn't get matched as plain RIFF before its 4-byte sub-type
  is checked.
- RIFF and ftyp containers need offset-based checks; we handle them
  inline rather than encoding offset metadata in the signature table.
- The "no match" return is None (from detect_extension_from_bytes) or
  "bin" (from detect_extension, which always returns something). Callers
  pick the form that fits their use site.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# MIME -> extension map
# ---------------------------------------------------------------------------

# Strict mapping of well-known MIME types to canonical extensions. Used as
# the primary inference. When a server's Content-Type isn't in this map
# (or is the catch-all application/octet-stream), callers fall through to
# byte-based detection.
#
# Keep this minimal; expanding indiscriminately invites mismatches between
# what we save and what the actual bytes are. New entries should be added
# only after verification with real responses.
MIME_TO_EXT: dict[str, str] = {
    # Images
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    "image/heic": "heic",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    # Audio
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/ogg": "ogg",
    "audio/webm": "weba",
    # Video
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    # Documents and other binaries
    "application/pdf": "pdf",
    "application/json": "json",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "application/octet-stream": "bin",  # signal to fall through to bytes
    # Text
    "text/plain": "txt",
    "text/csv": "csv",
    "text/markdown": "md",
    "text/html": "html",
    "text/xml": "xml",
    "application/xml": "xml",
}


# ---------------------------------------------------------------------------
# Magic-byte signatures
# ---------------------------------------------------------------------------

# Each entry: (signature_bytes, extension). Checked in order; first match
# wins. Designed for the first 16 bytes of a file. Sources cross-checked
# against file(1)'s magic database and the relevant format specs.
#
# Containers (RIFF, ISO BMFF / ftyp) are handled separately below because
# the discriminating bytes aren't at offset 0.
_PREFIX_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    # Images
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff",       "jpg"),
    (b"GIF87a",             "gif"),
    (b"GIF89a",             "gif"),
    (b"BM",                 "bmp"),
    (b"\x00\x00\x01\x00",   "ico"),
    # Documents
    (b"%PDF-",              "pdf"),
    # Archives
    (b"PK\x03\x04",         "zip"),  # also docx / xlsx / pptx / jar
    (b"\x1f\x8b",           "gz"),
    # Audio (non-RIFF)
    (b"OggS",               "ogg"),
    (b"ID3",                "mp3"),
    (b"\xff\xfb",           "mp3"),
    (b"\xff\xf3",           "mp3"),
    (b"\xff\xf2",           "mp3"),
    # Text-ish (case-sensitive prefixes)
    (b"<!DOCTYPE",          "html"),
    (b"<!doctype",          "html"),
    (b"<html",              "html"),
    (b"<HTML",              "html"),
    (b"<svg",               "svg"),
    (b"<SVG",               "svg"),
    (b"<?xml",              "xml"),
)


# RIFF container sub-types live at byte offset 8-12.
_RIFF_TYPES: dict[bytes, str] = {
    b"WEBP": "webp",
    b"WAVE": "wav",
    b"AVI ": "avi",
}


# ISO BMFF (MP4-family) ftyp brand at byte offset 8-12.
# Order matters: the M4 / qt prefixes are checked before the catch-all.
_MP4_BRANDS_M4A: frozenset[bytes] = frozenset({b"M4A ", b"M4B ", b"M4P "})
_MP4_BRANDS_MP4: frozenset[bytes] = frozenset({b"isom", b"mp42", b"mp41", b"avc1"})


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def detect_extension_from_bytes(head: bytes) -> str | None:
    """Best-effort extension inference from the first ~16 bytes of a file.

    Returns the canonical extension (no leading dot) on a positive match,
    or None when the bytes don't match any known signature. The caller
    decides how to handle "unknown": typically default to "bin" or raise.

    The function is conservative; only well-defined magic bytes match.
    """
    if not head:
        return None

    # Most formats are identified by a fixed prefix.
    for sig, ext in _PREFIX_SIGNATURES:
        if head.startswith(sig):
            return ext

    # RIFF containers: bytes 0-3 == "RIFF", bytes 8-11 == sub-type.
    if len(head) >= 12 and head[0:4] == b"RIFF":
        sub = head[8:12]
        if sub in _RIFF_TYPES:
            return _RIFF_TYPES[sub]

    # ISO BMFF (MP4-family): bytes 4-7 == "ftyp", bytes 8-11 == brand.
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _MP4_BRANDS_M4A:
            return "m4a"
        if brand in _MP4_BRANDS_MP4 or brand[:2] == b"M4":
            return "mp4"
        # Generic MP4 if we recognize the container but not the brand.
        return "mp4"

    return None


def detect_extension_from_mime(mime: str | None) -> str | None:
    """Strict MIME-to-extension lookup. Returns None when the MIME isn't
    in our table or is missing.

    The caller is expected to fall through to byte-based detection on
    None or on the catch-all 'application/octet-stream' return of 'bin'.
    """
    if not mime:
        return None
    primary = mime.split(";", 1)[0].strip().lower()
    return MIME_TO_EXT.get(primary)


def detect_extension(mime: str | None, head: bytes | None = None) -> str:
    """Combined inference: MIME first, then magic bytes, then 'bin' fallback.

    This is the call site most production code wants. Returns a canonical
    extension string (no leading dot). Always returns something; never None.

    `head` may be None if the caller hasn't downloaded the bytes yet -- in
    that case detection falls through to MIME-only and may return 'bin' on
    application/octet-stream.
    """
    by_mime = detect_extension_from_mime(mime)
    # The MIME map has 'application/octet-stream' -> 'bin' as a sentinel;
    # treat that the same as "no MIME match" so we try bytes.
    if by_mime is not None and by_mime != "bin":
        return by_mime
    if head:
        by_bytes = detect_extension_from_bytes(head)
        if by_bytes is not None:
            return by_bytes
    return "bin"
