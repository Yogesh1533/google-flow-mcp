"""Spend safety: hard caps, confirmation-gate decisions, and the real SDK paths (v2 in-memory client / v1 fake ctx)."""
import asyncio
from types import SimpleNamespace

import pytest

from flow_mcp import config, server

ARGS = dict(project="p", mode="create_image", prompt="TEST ONLY", model="Nano Banana Pro", aspect_ratio="9:16",
            outputs=1, confirmed_by_user=True, approved_credits=0)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(server, "_spent_this_session", 0)
    monkeypatch.setattr(config, "CONFIRM_MODE", "auto")
    monkeypatch.setattr(config, "MAX_CREDITS_PER_JOB", 100)
    monkeypatch.setattr(config, "MAX_CREDITS_PER_SESSION", 300)


# ---------- caps ----------
def test_per_job_cap_blocks():
    r = server._cap_check(101)
    assert r["blocked"] and r["reason"] == "over_job_cap"
    assert server._cap_check(100) is None


def test_session_cap_accumulates_and_blocks():
    for _ in range(3):
        assert server._cap_check(100) is None
        server._record_spend(100)
    r = server._cap_check(1)
    assert r["reason"] == "session_cap" and r["spent_this_session"] == 300


def test_zero_means_unlimited(monkeypatch):
    monkeypatch.setattr(config, "MAX_CREDITS_PER_JOB", 0)
    monkeypatch.setattr(config, "MAX_CREDITS_PER_SESSION", 0)
    assert server._cap_check(10_000) is None


def test_unknown_cost_counts_as_assumed(monkeypatch):
    monkeypatch.setattr(config, "MAX_CREDITS_PER_JOB", 10)
    assert server._cap_check(None)["reason"] == "over_job_cap"
    monkeypatch.setattr(config, "MAX_CREDITS_PER_JOB", 100)
    server._record_spend(None)
    assert server._spent_this_session == server.UNKNOWN_COST_ASSUMED


def test_cap_env_parsing(monkeypatch):
    monkeypatch.setenv("FLOW_MAX_CREDITS_PER_JOB", "abc")
    assert config._int_env("FLOW_MAX_CREDITS_PER_JOB", 100) == 100
    monkeypatch.setenv("FLOW_MAX_CREDITS_PER_JOB", "-5")
    assert config._int_env("FLOW_MAX_CREDITS_PER_JOB", 100) == 0


# ---------- gate decision matrix ----------
@pytest.mark.parametrize("mode,can,expected", [
    ("auto", True, "ask"), ("auto", False, "skip"),
    ("strict", True, "ask"), ("strict", False, "refuse"),
    ("off", True, "skip"), ("off", False, "skip"),
])
def test_gate_matrix(monkeypatch, mode, can, expected):
    monkeypatch.setattr(config, "CONFIRM_MODE", mode)
    assert server._gate_decision(can) == expected


def test_capability_detection_v1_and_v2_shapes():
    v2 = SimpleNamespace(client_capabilities=SimpleNamespace(elicitation=object()))
    v2_no = SimpleNamespace(client_capabilities=SimpleNamespace(elicitation=None))
    v1 = SimpleNamespace(client_capabilities=None, session=SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(elicitation=object()))))
    assert server._client_can_elicit(v2) and not server._client_can_elicit(v2_no)
    assert server._client_can_elicit(v1)
    assert not server._client_can_elicit(object())  # garbage ctx never raises


def test_message_shows_cost_and_unknown():
    assert "20 credits" in server._spend_message("t", "m", "16:9", 1, 20, "hi")
    assert "UNKNOWN" in server._spend_message("t", "m", "16:9", 1, -1, "hi")
    assert len(server._spend_message("t", "m", "16:9", 1, 5, "x" * 5000)) < 700


# ---------- v1 gate (fake ctx) ----------
class _Ctx:
    def __init__(self, action="accept", can=True, boom=False):
        self.action, self.boom = action, boom
        self.client_capabilities = SimpleNamespace(elicitation=object() if can else None)

    async def elicit(self, message, schema):
        if self.boom:
            raise RuntimeError("no back channel")
        return SimpleNamespace(action=self.action)


def _gate(ctx):
    return asyncio.run(server._human_gate_v1(ctx, "go?"))


def test_v1_accept_proceeds_decline_blocks():
    assert _gate(_Ctx("accept")) is None
    for a in ("decline", "cancel"):
        assert _gate(_Ctx(a))["reason"] == "declined_by_user"


def test_v1_no_prompt_support_auto_proceeds_strict_refuses(monkeypatch):
    assert _gate(_Ctx(can=False)) is None
    monkeypatch.setattr(config, "CONFIRM_MODE", "strict")
    assert _gate(_Ctx(can=False))["reason"] == "human_confirmation_unavailable"


def test_v1_prompt_failure_fails_closed():
    assert _gate(_Ctx(boom=True))["reason"] == "human_confirmation_unavailable"


def test_off_never_prompts(monkeypatch):
    monkeypatch.setattr(config, "CONFIRM_MODE", "off")
    assert _gate(_Ctx("decline")) is None


# ---------- real SDK v2 path: in-memory client ----------
pytestmark_v2 = pytest.mark.skipif(not server._SDK_V2, reason="SDK v2 only")


async def _call_v2(tool, args, action=None):
    from mcp.client import Client
    from mcp_types import ElicitResult

    async def cb(context, params):
        return ElicitResult(action=action, content={} if action == "accept" else None)

    kw = {"elicitation_callback": cb} if action else {}
    async with Client(server.mcp, **kw) as c:
        return await c.call_tool(tool, args)


@pytest.fixture
def stub_impl(monkeypatch):
    """Replace the real implementation so no browser is ever touched; record whether the body ran."""
    calls = []

    async def fake(*a, **k):
        calls.append(a)
        return {"reached_body": True}
    monkeypatch.setattr(server, "_submit_impl", fake)
    monkeypatch.setattr(server, "_extend_submit_impl", fake)
    return calls


@pytestmark_v2
def test_v2_decline_aborts_before_body(stub_impl):
    r = asyncio.run(_call_v2("flow_submit", ARGS, "decline"))
    assert r.is_error and not stub_impl


@pytestmark_v2
def test_v2_accept_reaches_body(stub_impl):
    r = asyncio.run(_call_v2("flow_submit", ARGS, "accept"))
    assert not r.is_error and stub_impl
    assert "reached_body" in r.content[0].text


@pytestmark_v2
def test_v2_client_without_elicitation_auto_proceeds(stub_impl):
    r = asyncio.run(_call_v2("flow_submit", ARGS, None))
    assert not r.is_error and stub_impl


@pytestmark_v2
def test_v2_client_without_elicitation_strict_refuses(stub_impl, monkeypatch):
    monkeypatch.setattr(config, "CONFIRM_MODE", "strict")
    r = asyncio.run(_call_v2("flow_submit", ARGS, None))
    assert r.is_error and not stub_impl


@pytestmark_v2
def test_v2_extend_gate_same_behaviour(stub_impl):
    a = dict(project="p", source_clip="clip", prompt="more", confirmed_by_user=True, approved_credits=10)
    assert asyncio.run(_call_v2("flow_extend_submit", a, "decline")).is_error and not stub_impl
    assert not asyncio.run(_call_v2("flow_extend_submit", a, "accept")).is_error and stub_impl


@pytestmark_v2
def test_v2_off_mode_skips_prompt_even_if_user_would_decline(stub_impl, monkeypatch):
    monkeypatch.setattr(config, "CONFIRM_MODE", "off")
    assert not asyncio.run(_call_v2("flow_submit", ARGS, "decline")).is_error and stub_impl


# ---------- real SDK v1 path: in-memory session ----------
pytestmark_v1 = pytest.mark.skipif(server._SDK_V2, reason="SDK v1 only")


async def _call_v1(tool, args, action=None):
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp.types import ElicitResult

    async def cb(context, params):
        return ElicitResult(action=action, content={} if action == "accept" else None)

    kw = {"elicitation_callback": cb} if action else {}
    async with create_connected_server_and_client_session(server.mcp._mcp_server, **kw) as c:
        return await c.call_tool(tool, args)


@pytestmark_v1
def test_v1_session_decline_blocks_accept_proceeds(stub_impl):
    r = asyncio.run(_call_v1("flow_submit", ARGS, "decline"))
    assert not stub_impl and "declined_by_user" in r.content[0].text
    r = asyncio.run(_call_v1("flow_submit", ARGS, "accept"))
    assert stub_impl and "reached_body" in r.content[0].text


@pytestmark_v1
def test_v1_session_no_elicitation_modes(stub_impl, monkeypatch):
    r = asyncio.run(_call_v1("flow_submit", ARGS, None))  # auto: proceeds
    assert "reached_body" in r.content[0].text
    stub_impl.clear()
    monkeypatch.setattr(config, "CONFIRM_MODE", "strict")
    r = asyncio.run(_call_v1("flow_submit", ARGS, None))
    assert not stub_impl and "human_confirmation_unavailable" in r.content[0].text


@pytestmark_v1
def test_v1_session_extend_gate(stub_impl):
    a = dict(project="p", source_clip="clip", prompt="more", confirmed_by_user=True, approved_credits=10)
    r = asyncio.run(_call_v1("flow_extend_submit", a, "decline"))
    assert not stub_impl and "declined_by_user" in r.content[0].text
