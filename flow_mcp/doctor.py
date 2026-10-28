"""Environment check. Run:  python -m flow_mcp.doctor   (add --json for machine-readable output)

Read-only: it never starts Chrome, never opens Flow and never touches your Google session.
"""
from __future__ import annotations

import importlib.util
import json
import platform
import socket
import sys
from importlib.metadata import version

from . import config, licensing


def _check(name: str, ok: bool, detail: str, fix: str = "", required: bool = True) -> dict:
    return {"check": name, "ok": ok, "detail": detail, "fix": fix, "required": required}


def run() -> list[dict]:
    out: list[dict] = []
    out.append(_check("python>=3.10", sys.version_info >= (3, 10), platform.python_version(),
                      "Install Python 3.10 or newer from python.org."))
    for pkg, mod in (("mcp sdk", "mcp"), ("playwright", "playwright")):
        if importlib.util.find_spec(mod):
            out.append(_check(pkg, True, f"{mod} {version(mod)}"))
        else:
            out.append(_check(pkg, False, "not installed", "Run the installer again (python install.py)."))

    chrome = config.chrome_path()
    out.append(_check("google chrome", bool(chrome), chrome or "not found",
                      "Install Google Chrome, or set FLOW_CHROME_PATH to chrome's full path."))

    try:
        from . import studio
        ff = studio._need("ffmpeg")
        out.append(_check("ffmpeg", True, ff, required=False))
    except Exception as e:  # noqa: BLE001
        out.append(_check("ffmpeg", False, str(e), "pip install imageio-ffmpeg (video_stitch/frame tools need it).",
                          required=False))

    try:
        config.ensure_dirs()
        probe = config.HOME / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        out.append(_check("studio folder writable", True, str(config.HOME)))
    except Exception as e:  # noqa: BLE001
        out.append(_check("studio folder writable", False, f"{config.HOME}: {e}",
                          "Set FLOW_STUDIO_HOME to a folder you can write to."))

    if config.cdp_alive():
        out.append(_check("debug port", True, f"Flow Chrome already listening on {config.CDP_PORT}", required=False))
    else:
        s = socket.socket()
        s.settimeout(0.5)
        busy = s.connect_ex(("127.0.0.1", config.CDP_PORT)) == 0
        s.close()
        out.append(_check("debug port", not busy,
                          f"port {config.CDP_PORT} is free" if not busy else f"port {config.CDP_PORT} is used by another program",
                          "Set FLOW_CDP_PORT to a free port in the server's environment."))

    if licensing.enabled():
        ok = licensing.key_format_ok()
        out.append(_check("licence key", ok,
                          f"{licensing.KEY_ENV} is set (format ok; validity is checked when the server starts)" if ok
                          else f"{licensing.KEY_ENV} is not set in this shell (fine if it is in your MCP client's env block)",
                          f"Buy or copy your key from {licensing.BUY_URL} and put it in the server's env block.",
                          required=False))
    else:
        out.append(_check("licence key", True, "check disabled (FLOW_LICENSE_CHECK=off, development only)",
                          required=False))

    prof = config.PROFILE_DIR
    signed = prof.exists() and any(prof.iterdir()) if prof.exists() else False
    out.append(_check("flow login saved", signed, str(prof) if signed else "no saved Google session yet",
                      "Run: python -m flow_mcp.login", required=False))
    out.append(_check("spend limits", True,
                      f"per generation {config.MAX_CREDITS_PER_JOB or 'no limit'}, per session "
                      f"{config.MAX_CREDITS_PER_SESSION or 'no limit'}, confirm={config.CONFIRM_MODE}",
                      required=False))
    return out


def main() -> int:
    res = run()
    if "--json" in sys.argv:
        print(json.dumps(res, indent=2))
    else:
        print(f"Flow Studio doctor ({platform.system()} {platform.release()}, Python {platform.python_version()})\n")
        for r in res:
            mark = "OK  " if r["ok"] else ("FAIL" if r["required"] else "WARN")
            print(f"[{mark}] {r['check']}: {r['detail']}")
            if not r["ok"] and r["fix"]:
                print(f"       -> {r['fix']}")
    return 0 if all(r["ok"] or not r["required"] for r in res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
