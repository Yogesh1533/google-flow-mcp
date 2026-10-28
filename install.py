#!/usr/bin/env python3
"""Flow Studio MCP installer for Windows, macOS and Linux. Standard library only.

    python install.py                  install + print the config for your OS (changes nothing else)
    python install.py --write-config   also merge the server into Claude Desktop's config (asks first, makes a backup)
    python install.py --check          run the environment check only

It creates a private virtual environment in ./.venv, installs the dependencies from PyPI and prints exactly
what to paste into your MCP client. It never edits anything outside this folder unless you pass --write-config.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
IS_WIN = sys.platform == "win32"


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if IS_WIN else "bin/python")


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def claude_desktop_config_path() -> Path:
    home = Path.home()
    if IS_WIN:
        return Path(os.environ.get("APPDATA", home / "AppData" / "Roaming")) / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "Claude" / "claude_desktop_config.json"


def server_entry() -> dict:
    return {"command": str(venv_python()), "args": ["-m", "flow_mcp.server"],
            "env": {"FLOW_STUDIO_HOME": str(Path.home() / "FlowStudio"),
                    "MCP_LICENSE_KEY": "PASTE_YOUR_mcp_live_KEY_HERE"}}


def merge_config(path: Path, entry: dict) -> Path | None:
    """Merge our server into the config. Returns the backup path (None if there was no file)."""
    backup = None
    data: dict = {}
    if path.exists():
        raw = path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as e:
            raise SystemExit(f"{path} is not valid JSON ({e}). Fix or move it, or paste the block by hand.")
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
    data.setdefault("mcpServers", {})["flow-studio"] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return backup


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write-config", action="store_true", help="merge into Claude Desktop's config (asks first)")
    ap.add_argument("--check", action="store_true", help="only run the environment check")
    ap.add_argument("--no-venv", action="store_true", help="install into the current Python instead of ./.venv")
    args = ap.parse_args()

    if sys.version_info < (3, 10):
        print(f"Python 3.10+ is required, this is {sys.version.split()[0]}. Get it from https://www.python.org/downloads/")
        return 1

    if args.no_venv:
        py = Path(sys.executable)
    else:
        py = venv_python()
        if not py.exists():
            print(f"Creating virtual environment in {VENV} ...")
            run([sys.executable, "-m", "venv", VENV])
    if not args.check:
        print("Installing Flow Studio MCP and its dependencies (needs internet, one time) ...")
        run([py, "-m", "pip", "install", "--quiet", "--upgrade", "pip"])
        run([py, "-m", "pip", "install", "--quiet", HERE])

    print()
    rc = subprocess.run([str(py), "-m", "flow_mcp.doctor"], cwd=HERE).returncode
    if args.check:
        return rc

    entry = server_entry() if not args.no_venv else {**server_entry(), "command": str(py)}
    block = json.dumps({"mcpServers": {"flow-studio": entry}}, indent=2)
    cfg = claude_desktop_config_path()
    print("\n================ NEXT STEPS ================")
    print(f"1. Sign in to Google once (opens a normal Chrome window):\n   \"{py}\" -m flow_mcp.login\n")
    print("2. Claude Desktop: add this to your config (merge into \"mcpServers\" if you already have servers):")
    print(f"   {cfg}\n{block}\n")
    print("   Claude Code: run\n   claude mcp add flow-studio -- \"%s\" -m flow_mcp.server\n" % py)
    print("   Replace PASTE_YOUR_mcp_live_KEY_HERE with your licence key (starts with mcp_live_, from your MCP Marketplace purchases).")
    print("   Treat the key like a password. Do not post it or commit it.\n")
    print("3. Fully quit and reopen Claude Desktop, then ask: \"Run flow_status\".")
    print("4. Read RISKS.md once. This tool automates Google Flow's web UI, which Google does not support.")

    if args.write_config:
        ans = input(f"\nMerge flow-studio into {cfg} now? A backup is made first. [y/N] ").strip().lower()
        if ans == "y":
            backup = merge_config(cfg, entry)
            print(f"Done. Backup: {backup}" if backup else "Done (new config file created).")
        else:
            print("Skipped. Nothing was changed.")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
