"""One-shot test: prove (or disprove) that Playwright can read HttpOnly
cookies from a logged-in ChatGPT session.

What this does:
  1. Launches a fresh Playwright-managed Chromium with its own profile.
     (Doesn't touch your normal Chrome.)
  2. Navigates to chatgpt.com.
  3. Polls every 2 seconds for the session-token cookie to appear, which
     happens after you log in. Maximum wait: 10 minutes.
  4. Once detected, reads back all cookies, prints which ones are HttpOnly.
  5. Saves the cookie jar in our standard `name=value; ...` format to
     ./test-playwright-cookies.txt.

If `cf_clearance` and `__Secure-next-auth.session-token.0` come back with
httpOnly=True, the Playwright path is validated for cookie auto-refresh.

The Chromium window pops up visibly. Just sign in via Google or email.
The script auto-detects the login and exits.
"""

import asyncio
import sys
from pathlib import Path

from playwright.async_api import async_playwright

# Avoid "Shared with Claude" path - Windows child-process spawn occasionally
# fails on paths with spaces. Park the profile under the user's temp dir.
import tempfile
PROFILE_DIR = Path(tempfile.gettempdir()) / "pw-chatgpt-test-profile"
OUT_FILE = Path("./test-playwright-cookies.txt").resolve()
LOGIN_TIMEOUT_SEC = 600
POLL_INTERVAL_SEC = 2


async def wait_for_login(ctx) -> bool:
    """Poll cookies until session-token shows up or we time out."""
    elapsed = 0
    while elapsed < LOGIN_TIMEOUT_SEC:
        cookies = await ctx.cookies("https://chatgpt.com")
        names = {c["name"] for c in cookies}
        if any(n.startswith("__Secure-next-auth.session-token") for n in names):
            return True
        await asyncio.sleep(POLL_INTERVAL_SEC)
        elapsed += POLL_INTERVAL_SEC
    return False


async def main() -> None:
    async with async_playwright() as p:
        # Use the user's installed Chrome (not Playwright's bundled Chromium).
        # The bundled Chromium fails with WinError 14001 on this machine due
        # to a missing/broken VC++ Redistributable; the user's normal Chrome
        # has its own DLLs and works fine. channel='chrome' tells Playwright
        # to drive the system Chrome installation.
        #
        # Anti-bot evasion: Cloudflare sniffs `navigator.webdriver === true`
        # which Playwright sets via --enable-automation. ignore_default_args
        # removes that flag; --disable-blink-features=AutomationControlled
        # silences a few other CDP-flavored detection hooks.
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",
            headless=False,
            viewport={"width": 1100, "height": 800},
            ignore_default_args=["--enable-automation"],
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-default-browser-check",
            ],
        )
        # Belt-and-suspenders: also strip navigator.webdriver via JS.
        await ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', "
            "{get: () => undefined});"
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://chatgpt.com")
        print("=" * 60, flush=True)
        print("CHROMIUM WINDOW OPEN. Sign in to ChatGPT in that window.", flush=True)
        print(f"This script polls every {POLL_INTERVAL_SEC}s and exits", flush=True)
        print(f"automatically once the session cookie appears.", flush=True)
        print(f"Maximum wait: {LOGIN_TIMEOUT_SEC // 60} minutes.", flush=True)
        print("=" * 60, flush=True)

        if not await wait_for_login(ctx):
            print("TIMEOUT: no login detected after waiting.", flush=True)
            await ctx.close()
            sys.exit(2)

        # Login detected. Give the page a moment to settle so cf_clearance
        # has a chance to fully populate.
        await asyncio.sleep(3)
        cookies = await ctx.cookies("https://chatgpt.com")

        print(f"\nGot {len(cookies)} cookies for chatgpt.com:", flush=True)
        print(
            f"  {'cookie name':<48s}  HttpOnly  Secure  size", flush=True
        )
        print(
            f"  {'-' * 48}  --------  ------  ----", flush=True
        )
        critical = {
            "cf_clearance": False,
            "__Secure-next-auth.session-token.0": False,
        }
        for c in sorted(cookies, key=lambda x: x["name"]):
            name = c["name"]
            httponly = "yes" if c.get("httpOnly") else "no"
            secure = "yes" if c.get("secure") else "no"
            print(
                f"  {name:<48s}  {httponly:<8s}  {secure:<6s}  {len(c['value'])}",
                flush=True,
            )
            if name in critical:
                critical[name] = c.get("httpOnly", False)

        header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        OUT_FILE.write_text(header, encoding="utf-8")
        print(f"\nWrote cookie header ({len(header)} chars) to:\n  {OUT_FILE}", flush=True)

        if all(critical.values()):
            print("\nPASS: cf_clearance and __Secure-next-auth.session-token.0", flush=True)
            print("      both came back with httpOnly=True.", flush=True)
            print("      Playwright is viable for cookie auto-refresh.", flush=True)
        else:
            print("\nPARTIAL:", flush=True)
            for k, v in critical.items():
                marker = "PRESENT (httpOnly=true)" if v else "MISSING or non-HttpOnly"
                print(f"  {k}: {marker}", flush=True)

        await ctx.close()


if __name__ == "__main__":
    asyncio.run(main())
