# Maintenance and diagnostic tools

These scripts are not part of a normal export run. They're for one-off
maintenance, post-mortem investigation, or operator support. They share
the production code's magic-byte detection (`mime_detection.py`) and
follow the same code-comment standards.

If you need to extend any of these, lean toward keeping them small and
self-contained. Their presence in this directory is a deliberate signal:
"useful, audited, but not on the hot path."

## `fix_bin_assets.py`

**When to run:** after a `--download-assets` harvest if the output
contains files with the `.bin` extension. The CDN occasionally serves
images as `application/octet-stream`, which the production downloader
used to default to `.bin`. Phase 3's `_ext_from_mime_or_bytes` should
prevent this on fresh runs, but pre-Phase-3 exports may still have
`.bin` files that this script can repair.

**What it does:**

- Walks `chatgpt-export/assets/*.bin`
- Detects each file's actual format from its first 16 bytes
- Renames the file to its correct extension (e.g., `.bin` -> `.jpg`)
- Updates the matching `.meta.json` sidecar
- Updates `state/assets_index.json`
- Rewrites `markdown/*.md` to point at the new paths

**Idempotent.** Re-running on an export with no `.bin` files is a
no-op. Use `--dry-run` first to preview the changes.

```
python tools/fix_bin_assets.py --dry-run
python tools/fix_bin_assets.py
```

Custom export directory:

```
python tools/fix_bin_assets.py --export-dir ./other-export
```

## `diag_failed_assets.py`

**When to run:** when the asset-harvest summary reports failures and
you want to know what the server is actually returning.

**What it does:**

- Reads `chatgpt-export/state/assets_index.json`
- Picks 5 distinct failed assets (spread across the failure list)
- For each, makes the same `/backend-api/files/{id}/download` call the
  production code makes
- Prints status, headers, and full response body

**Used during Phase 3** to discover that ChatGPT returns a 200 with
`{"status":"error","error_code":"file_not_found"}` for assets that
have been aged out of storage. That finding drove the Phase 3 (1.1)
production fix that treats the envelope as terminal.

```
python tools/diag_failed_assets.py
```

## `diag_bin_assets.py`

**When to run:** when you want to know what kinds of files ended up as
`.bin` (sanity check before running `fix_bin_assets.py`, or to confirm
a Phase 3 fix is working).

**What it does:**

- Walks `chatgpt-export/assets/*.bin`
- For each, reads the `.meta.json` sidecar to see the recorded
  `mime_type`
- Reads the first 16 bytes and runs them through
  `mime_detection.detect_extension_from_bytes`
- Cross-tabs MIME-type vs detected magic to surface mismatches

**Used during Phase 3** to discover that 248 of 248 `.bin` files were
actually `.jpg` (208) or `.png` (40), all served as
`application/octet-stream` by the CDN.

```
python tools/diag_bin_assets.py
```

## Project layout note

These tools were originally created in `exploration/` during Phase 3
investigations. They moved here once they proved useful enough to keep
as part of the supported toolset. `exploration/` is now reserved for
"design directions we tested but did not ship" - see
`exploration/README.md`.
