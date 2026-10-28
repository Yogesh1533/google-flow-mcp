"""Paths and settings for Flow Studio MCP."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path(os.environ.get("FLOW_STUDIO_HOME", Path.home() / "FlowStudio")).expanduser()
PROFILE_DIR = HOME / ".browser-profile"      # dedicated Chrome profile (your Flow login lives here)
PROJECTS_DIR = HOME / "projects"
CHARACTERS_DIR = HOME / "characters"
SELECTORS_PATH = HOME / "selectors.json"     # editable copy, self-healing via selectors_update
JOBS_PATH = HOME / ".jobs.json"
LOG_PATH = HOME / "flow_mcp.log"
DEFAULT_SELECTORS = Path(__file__).with_name("selectors.json")

# Chrome is started as a NORMAL browser (no automation flags, so Google lets you sign in) with a
# debugging port, and the server attaches to it over CDP.
CDP_PORT = int(os.environ.get("FLOW_CDP_PORT", "9333"))
CDP_URL = os.environ.get("FLOW_CDP_URL", f"http://127.0.0.1:{CDP_PORT}")
IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


def _chrome_candidates() -> list[str | None]:
    """Where Google Chrome / Chromium lives on each OS. FLOW_CHROME_PATH always wins."""
    out: list[str | None] = [os.environ.get("FLOW_CHROME_PATH")]
    if IS_WINDOWS:
        for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(var)
            if base:
                out.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
        out.append(shutil.which("chrome"))
    elif IS_MAC:
        out += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    else:
        out += [shutil.which(n) for n in ("google-chrome", "google-chrome-stable", "chromium",
                                          "chromium-browser", "chrome")]
    return out


def chrome_path() -> str | None:
    return next((c for c in _chrome_candidates() if c and Path(c).exists()), None)


def spawn_detached(cmd: list[str]) -> subprocess.Popen:
    """Start a process that outlives this server (Chrome stays open between sessions), on any OS."""
    kw: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if IS_WINDOWS:
        kw["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                               | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(cmd, **kw)


# Background mode: the server starts Chrome headless (no window, no Dock icon, no visible tabs).
# The saved login in the profile still applies. Set FLOW_HEADLESS=0 to watch Flow in a real window.
# `login.py` always passes headless=False because Google sign-in needs a visible window.
HEADLESS = os.environ.get("FLOW_HEADLESS", "1").strip().lower() not in ("0", "false", "no", "off")


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


# Spend safety. Caps are enforced in code (0 = no limit). CONFIRM: "auto" shows an Accept/Decline prompt when the
# MCP client supports it, "strict" refuses to generate without one, "off" never prompts.
MAX_CREDITS_PER_JOB = _int_env("FLOW_MAX_CREDITS_PER_JOB", 100)
MAX_CREDITS_PER_SESSION = _int_env("FLOW_MAX_CREDITS_PER_SESSION", 300)
CONFIRM_MODE = os.environ.get("FLOW_CONFIRM", "auto").strip().lower()
if CONFIRM_MODE not in ("auto", "strict", "off"):
    CONFIRM_MODE = "auto"


def chrome_command(extra: list[str] | None = None, headless: bool | None = None) -> list[str]:
    exe = chrome_path()
    if not exe:
        raise RuntimeError("Google Chrome not found. Install it from google.com/chrome "
                           "(or set FLOW_CHROME_PATH to its full path).")
    extra_env = os.environ.get("FLOW_CHROME_ARGS", "").split()
    headless = HEADLESS if headless is None else headless
    mode = ["--headless=new", "--window-size=1440,900", "--hide-scrollbars", "--mute-audio"] if headless else []
    return [exe, f"--remote-debugging-port={CDP_PORT}", f"--user-data-dir={PROFILE_DIR}",
            "--no-first-run", "--no-default-browser-check", *mode, *extra_env, *(extra or [])]


def cdp_alive() -> bool:
    import urllib.request
    try:
        urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=1.5).read()
        return True
    except Exception:
        return False


def ensure_dirs() -> None:
    for d in (HOME, PROFILE_DIR, PROJECTS_DIR, CHARACTERS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _merge(default: dict, user: dict) -> dict:
    out = dict(user)
    for k, v in default.items():
        if k not in out:
            out[k] = v
        elif isinstance(v, dict) and isinstance(out[k], dict):
            out[k] = _merge(v, out[k])
    return out


def load_selectors() -> dict:
    ensure_dirs()
    default = json.loads(DEFAULT_SELECTORS.read_text(encoding="utf-8"))
    if not SELECTORS_PATH.exists():
        shutil.copy(DEFAULT_SELECTORS, SELECTORS_PATH)
        return default
    try:
        user = json.loads(SELECTORS_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default
    return _merge(default, user)


def save_selectors(data: dict) -> None:
    ensure_dirs()
    SELECTORS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
