"""install.py helpers: config paths per OS, safe merge with backup, JSON escaping of Windows paths."""
import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("flow_install", Path(__file__).resolve().parents[1] / "install.py")
inst = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inst)


def test_config_path_per_os(monkeypatch, tmp_path):
    monkeypatch.setattr(inst.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(inst, "IS_WIN", True)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert inst.claude_desktop_config_path() == tmp_path / "Roaming" / "Claude" / "claude_desktop_config.json"
    monkeypatch.setattr(inst, "IS_WIN", False)
    monkeypatch.setattr(inst.sys, "platform", "darwin")
    assert "Library/Application Support/Claude" in inst.claude_desktop_config_path().as_posix()
    monkeypatch.setattr(inst.sys, "platform", "linux")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert inst.claude_desktop_config_path().as_posix().endswith(".config/Claude/claude_desktop_config.json")


def test_merge_preserves_other_servers_and_backs_up(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text(json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    entry = {"command": r"C:\Users\Sam Lee\flow\.venv\Scripts\python.exe", "args": ["-m", "flow_mcp.server"]}
    backup = inst.merge_config(cfg, entry)
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["theme"] == "dark" and data["mcpServers"]["other"] == {"command": "x"}
    assert data["mcpServers"]["flow-studio"]["command"] == entry["command"]  # backslashes + space survive JSON
    assert backup and json.loads(backup.read_text(encoding="utf-8"))["mcpServers"] == {"other": {"command": "x"}}


def test_merge_creates_missing_file_and_is_idempotent(tmp_path):
    cfg = tmp_path / "deep" / "dir" / "claude_desktop_config.json"
    assert inst.merge_config(cfg, {"command": "a"}) is None
    inst.merge_config(cfg, {"command": "b"})
    assert json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"] == {"flow-studio": {"command": "b"}}


def test_merge_refuses_broken_json_and_leaves_it_alone(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text("{ not json", encoding="utf-8")
    with pytest.raises(SystemExit):
        inst.merge_config(cfg, {"command": "a"})
    assert cfg.read_text(encoding="utf-8") == "{ not json"


def test_server_entry_uses_module_not_shim():
    e = inst.server_entry()
    assert e["args"] == ["-m", "flow_mcp.server"] and Path(e["command"]).name in ("python", "python.exe")
