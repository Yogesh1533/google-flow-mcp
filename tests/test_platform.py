"""OS-portability logic. Runs on every OS in CI; the OS-specific branches are exercised by faking the platform."""
import subprocess
from pathlib import Path

from flow_mcp import config


def _fake(monkeypatch, win=False, mac=False):
    monkeypatch.setattr(config, "IS_WINDOWS", win)
    monkeypatch.setattr(config, "IS_MAC", mac)


def test_windows_chrome_candidates(monkeypatch, tmp_path):
    _fake(monkeypatch, win=True)
    chrome = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("x")
    monkeypatch.delenv("FLOW_CHROME_PATH", raising=False)
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert config.chrome_path() == str(chrome)


def test_env_override_wins_everywhere(monkeypatch, tmp_path):
    exe = tmp_path / "mychrome"
    exe.write_text("x")
    monkeypatch.setenv("FLOW_CHROME_PATH", str(exe))
    for win, mac in ((True, False), (False, True), (False, False)):
        _fake(monkeypatch, win=win, mac=mac)
        assert config.chrome_path() == str(exe)


def test_mac_and_linux_candidates_listed(monkeypatch):
    monkeypatch.delenv("FLOW_CHROME_PATH", raising=False)
    _fake(monkeypatch, mac=True)
    assert any("Google Chrome.app" in str(c) for c in config._chrome_candidates())
    _fake(monkeypatch)
    # Linux: resolved through PATH only, never a hardcoded macOS path
    assert not any("Applications" in str(c) for c in config._chrome_candidates() if c)


def test_spawn_detached_flags_per_os(monkeypatch):
    seen = {}

    def fake_popen(cmd, **kw):
        seen.update(kw)
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    _fake(monkeypatch, win=True)
    config.spawn_detached(["x"])
    assert seen["creationflags"] & 0x00000008 and "start_new_session" not in seen  # DETACHED_PROCESS
    seen.clear()
    _fake(monkeypatch)
    config.spawn_detached(["x"])
    assert seen["start_new_session"] is True and "creationflags" not in seen


def test_chrome_command_has_debug_port_and_profile(monkeypatch, tmp_path):
    exe = tmp_path / "c"
    exe.write_text("x")
    monkeypatch.setenv("FLOW_CHROME_PATH", str(exe))
    cmd = config.chrome_command(["https://flow.google.com/"], headless=True)
    assert f"--remote-debugging-port={config.CDP_PORT}" in cmd
    assert any(a.startswith("--user-data-dir=") for a in cmd) and "--headless=new" in cmd
    assert "--headless=new" not in config.chrome_command(headless=False)


def test_no_macos_only_code_left():
    src = "\n".join(p.read_text(encoding="utf-8") for p in Path(config.__file__).parent.glob("*.py"))
    for needle in ("osascript", "/opt/homebrew/bin\"", "reveal_in_finder"):
        assert needle not in src.replace('"/opt/homebrew/bin", "/usr/local/bin"', "")
