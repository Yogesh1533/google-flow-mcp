"""Licence gate: no key or a bad key means the server never starts. No network is used."""
import pytest

import mcp_marketplace_license as mml
from flow_mcp import doctor, licensing


class Dummy:
    def __init__(self):
        self.ran = False

    def run(self):
        self.ran = True


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("FLOW_LICENSE_CHECK", "on")
    monkeypatch.delenv("MCP_LICENSE_KEY", raising=False)


def test_missing_key_exits_and_does_not_run(capsys):
    s = licensing.apply(Dummy())
    with pytest.raises(SystemExit) as e:
        s.run()
    assert e.value.code == 1
    assert not s.ran
    assert "License key required" in capsys.readouterr().err


def test_invalid_key_exits(monkeypatch):
    monkeypatch.setenv("MCP_LICENSE_KEY", "mcp_live_bad")
    monkeypatch.setattr(mml, "verify_license", lambda slug, **kw: {"valid": False, "reason": "not_found"})
    s = licensing.apply(Dummy())
    with pytest.raises(SystemExit):
        s.run()
    assert not s.ran


def test_valid_key_runs_and_uses_our_slug(monkeypatch):
    seen = {}

    def fake(slug, **kw):
        seen["slug"] = slug
        return {"valid": True}

    monkeypatch.setenv("MCP_LICENSE_KEY", "mcp_live_good")
    monkeypatch.setattr(mml, "verify_license", fake)
    s = licensing.apply(Dummy())
    s.run()
    assert s.ran and seen["slug"] == licensing.LICENSE_SLUG


def test_off_switch_leaves_server_unwrapped(monkeypatch):
    monkeypatch.setenv("FLOW_LICENSE_CHECK", "off")
    d = Dummy()
    orig = d.run
    assert licensing.apply(d).run == orig


def test_slug_is_not_overridable_by_env(monkeypatch):
    monkeypatch.setenv("FLOW_LICENSE_SLUG", "some-cheap-listing")
    assert licensing.LICENSE_SLUG == "flow-studio-mcp"


def test_doctor_reports_key_format_only(monkeypatch):
    monkeypatch.setenv("MCP_LICENSE_KEY", "mcp_live_abc")
    row = next(r for r in doctor.run() if r["check"] == "licence key")
    assert row["ok"] and "mcp_live_abc" not in row["detail"]
    monkeypatch.delenv("MCP_LICENSE_KEY")
    row = next(r for r in doctor.run() if r["check"] == "licence key")
    assert not row["ok"] and not row["required"]
