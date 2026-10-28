"""The tool schemas keep the chat-side gates and hide plumbing parameters from the model."""
import asyncio

from flow_mcp import server


def _schema(name):
    tools = asyncio.run(server.mcp.list_tools())
    t = next(t for t in tools if t.name == name)
    return getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)


def test_submit_gates_stay_required_and_plumbing_hidden():
    s = _schema("flow_submit")
    assert {"confirmed_by_user", "approved_credits", "model", "aspect_ratio", "outputs"} <= set(s["required"])
    assert not {"gate", "ctx"} & set(s["properties"])


def test_extend_gates_stay_required_and_plumbing_hidden():
    s = _schema("flow_extend_submit")
    assert {"confirmed_by_user", "approved_credits", "source_clip", "prompt"} <= set(s["required"])
    assert not {"gate", "ctx"} & set(s["properties"])


def test_expected_tool_set():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert len(names) == 32
    assert "reveal_in_file_manager" in names and "reveal_in_finder" not in names
    assert {"flow_quote", "flow_submit", "flow_collect", "flow_extend_quote", "selectors_update"} <= names
