"""One-time login. Opens a NORMAL Chrome window (no automation flags) so Google lets you sign in.

Run:  python -m flow_mcp.login      (the installer prints the exact command for your OS)
Close any Chrome window that uses the Flow Studio profile first.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time

from . import config


async def _close_chrome_gracefully() -> bool:
    """Ask Chrome to quit through the debug port so it flushes cookies to disk. True on success."""
    try:
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(config.CDP_URL)
            session = await browser.new_browser_cdp_session()
            try:
                await session.send("Browser.close")
            except Exception:  # noqa: BLE001  (Chrome drops the socket while closing)
                pass
        return True
    except Exception:  # noqa: BLE001
        return False


def _stop(proc: subprocess.Popen) -> None:
    if asyncio.run(_close_chrome_gracefully()):
        try:
            proc.wait(timeout=20)
            return
        except subprocess.TimeoutExpired:
            pass
    if sys.platform == "win32":  # terminate() would only stop the parent chrome.exe
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()


def main() -> None:
    config.ensure_dirs()
    sel = config.load_selectors()
    if config.cdp_alive():
        print("A Flow Studio Chrome is already running. Sign in there, then press Enter.")
        input("Press Enter when you're signed in... ")
        return
    try:
        cmd = config.chrome_command([sel["flow_home_url"]], headless=False)
    except RuntimeError as e:
        raise SystemExit(str(e))
    proc = subprocess.Popen(cmd)
    print("\n=== Flow Studio login ===")
    print("1. In the Chrome window that opened, sign in with the Google account that has Flow (Google AI Pro/Ultra).")
    print("2. Open Flow once and accept any terms so you can see your projects.")
    print("3. Come back here and press Enter. (Chrome will close; your login is saved.)\n")
    input("Press Enter when you're signed in... ")
    _stop(proc)
    time.sleep(1)
    print("Saved. Session lives in:", config.PROFILE_DIR)


if __name__ == "__main__":
    main()
