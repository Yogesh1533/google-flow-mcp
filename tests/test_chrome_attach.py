"""Real browser integration: launch Chrome detached on this OS, attach over CDP, open a tab, find elements, take a
JPEG screenshot, shut down. Uses a local mock page instead of Google Flow, so it proves the launch/attach/driver
plumbing on Windows, macOS and Linux, NOT Flow's real UI. Skipped when no Chrome/Chromium exists."""
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOCK = b"""<!doctype html><title>mock flow</title><body>
<div role="textbox" contenteditable="true" aria-label="What do you want to create?"></div>
<button aria-label="Start generation">Start generation</button>
<button aria-label="Settings trigger">Video x1</button></body>"""

DRIVER = r"""
import asyncio, json, sys
from flow_mcp import config
from flow_mcp.browser import FlowBrowser

async def main():
    b = FlowBrowser()
    out = {}
    page = await b.ensure()
    out["url"] = page.url
    out["alive_after_launch"] = config.cdp_alive()
    out["prompt_box"] = await b.find("prompt_box", timeout=5) is not None
    out["submit"] = await b.find("submit_button", timeout=5) is not None
    out["status"] = (await b.status())["logged_in"]
    shot = await b.screenshot()
    out["jpeg"] = shot[:3] == b"\xff\xd8\xff"
    out["snapshot_has_textbox"] = "textbox" in await b.snapshot()
    # shut Chrome down through the debug port so nothing is left running
    from flow_mcp.login import _close_chrome_gracefully
    out["closed"] = await _close_chrome_gracefully()
    print("RESULT" + json.dumps(out))

asyncio.run(main())
"""


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _find_chrome():
    from flow_mcp import config
    exe = config.chrome_path()
    if exe:
        return exe
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            c = p.chromium.executable_path
            return c if Path(c).exists() else None
    except Exception:  # noqa: BLE001
        return None


def test_launch_attach_drive_and_close(tmp_path):
    chrome = _find_chrome()
    if not chrome:
        pytest.skip("no Chrome/Chromium on this machine")

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(MOCK)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    home.mkdir()
    (home / "selectors.json").write_text(json.dumps({"flow_home_url": f"http://127.0.0.1:{srv.server_address[1]}/"}),
                                         encoding="utf-8")
    port = _free_port()
    env = dict(os.environ, FLOW_STUDIO_HOME=str(home), FLOW_CDP_PORT=str(port), FLOW_CHROME_PATH=chrome,
               FLOW_CHROME_ARGS="--no-sandbox --disable-gpu", PYTHONPATH=str(ROOT))
    env.pop("FLOW_CDP_URL", None)
    try:
        r = subprocess.run([sys.executable, "-c", DRIVER], capture_output=True, text=True, env=env, timeout=120,
                           encoding="utf-8", errors="replace")
    finally:
        srv.shutdown()
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, f"driver crashed:\nSTDOUT {r.stdout[-600:]}\nSTDERR {r.stderr[-1500:]}"
    out = json.loads(line[len("RESULT"):])
    assert out["alive_after_launch"] and out["prompt_box"] and out["submit"] and out["status"]
    assert out["jpeg"] and out["snapshot_has_textbox"] and out["closed"]
