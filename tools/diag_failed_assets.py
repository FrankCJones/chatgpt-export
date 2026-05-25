"""Diagnostic: inspect the full server response for assets that failed
with 'no download_url in response' during the Phase C harvest.

Output goes to stdout. Picks 5 distinct failed asset IDs and prints:
  - request URL
  - response status code
  - response headers (subset)
  - response body (truncated to 2000 chars per response)

Run from the project root:
    python exploration/diag_failed_assets.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

# Ensure imports from the project root work.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import chatgpt_export as mod
from curl_cffi.requests import AsyncSession


SAMPLE_SIZE = 5
ASSETS_INDEX_PATH = ROOT / "chatgpt-export" / "state" / "assets_index.json"
COOKIES_PATH = ROOT / ".session-token.txt"


async def main() -> None:
    if not ASSETS_INDEX_PATH.exists():
        print(f"ERROR: {ASSETS_INDEX_PATH} not found", file=sys.stderr)
        sys.exit(1)

    idx = json.loads(ASSETS_INDEX_PATH.read_text(encoding="utf-8"))
    failed = [a for a in idx if a.get("error")]
    print(f"Total assets in index: {len(idx)}")
    print(f"Failed assets: {len(failed)}")
    if not failed:
        print("No failed assets to investigate.")
        return

    # Group by error message to see if there's variety.
    from collections import Counter
    by_error = Counter(a["error"] for a in failed)
    print("\nFailure reasons:")
    for err, n in by_error.most_common():
        print(f"  {n:5d}  {err}")

    # Pick samples spread across the failure list.
    step = max(1, len(failed) // SAMPLE_SIZE)
    samples = failed[::step][:SAMPLE_SIZE]
    print(f"\nSampling {len(samples)} failed assets...")

    # Load cookies from the file (bridge mirror is fresh enough).
    if not COOKIES_PATH.exists():
        print(f"ERROR: {COOKIES_PATH} not found", file=sys.stderr)
        sys.exit(1)
    cookies_text = COOKIES_PATH.read_text(encoding="utf-8").strip()
    parsed = mod._parse_token_text(cookies_text)
    print(f"Loaded {len(parsed)} cookies for auth.\n")

    auth = mod.Auth(session_cookies=parsed)
    async with AsyncSession(impersonate="chrome124") as client:
        await mod.refresh_access_token(client, auth)

        for i, asset in enumerate(samples, 1):
            file_id = asset["file_id"]
            url = f"{mod.BASE_URL}/backend-api/files/{file_id}/download"
            print("=" * 70)
            print(f"Sample {i}/{len(samples)}: {file_id}")
            print(f"Referenced by conversations: {asset.get('referenced_by', [])[:3]}")
            print(f"URL: {url}")
            try:
                resp = await client.get(
                    url,
                    headers=mod._backend_headers(auth),
                    cookies=auth.session_cookies,
                    timeout=30.0,
                )
                print(f"Status: {resp.status_code}")
                print("Headers (subset):")
                for k in ("content-type", "content-length", "x-request-id"):
                    if k in resp.headers:
                        print(f"  {k}: {resp.headers[k]}")
                body = resp.text or ""
                print(f"Body ({len(body)} bytes):")
                print(body[:2000])
                if len(body) > 2000:
                    print("...[truncated]")
            except Exception as e:
                print(f"Exception: {type(e).__name__}: {e}")
            print()


if __name__ == "__main__":
    asyncio.run(main())
