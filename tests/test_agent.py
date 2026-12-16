from __future__ import annotations

import json
from typing import Any

import pytest
from mcp.client.client import Client

from tests.conftest import FakeOverlay, FakeUia
from zeroclick.agent import Agent
from zeroclick.server import create_server

pytestmark = pytest.mark.anyio


def audit(agent: Agent) -> list[dict[str, Any]]:
    assert agent.journal.path is not None
    return [json.loads(line) for line in agent.journal.path.read_text(encoding="utf-8").splitlines()]


async def test_do_clicks_by_name_and_highlights(agent: Agent, fake_uia: FakeUia) -> None:
    result = await agent.do("click 7")
    assert result["ok"] and result["element"]["name"] == "Seven" and result["action"] == "invoke"
    assert isinstance(agent.overlay, FakeOverlay) and agent.overlay.rects == [[100, 100, 150, 150]]
    assert audit(agent)[-1]["event"] == "act"


async def test_consequential_action_needs_confirmation(agent: Agent, fake_uia: FakeUia) -> None:
    result = await agent.do("click send")
    assert not result["ok"] and result["error"]["code"] == "NEEDS_CONFIRMATION"
    assert not any(cmd == "act" for cmd, _ in fake_uia.calls)
    confirmed = await agent.do("click send", confirm=True)
    assert confirmed["ok"]


async def test_stopped_agent_refuses_to_act(agent: Agent, fake_uia: FakeUia) -> None:
    agent.guard.stopped = True
    result = await agent.do("click 7")
    assert result["error"]["code"] == "STOPPED"
    assert not any(cmd == "act" for cmd, _ in fake_uia.calls)
    agent.resume()
    assert (await agent.do("click 7"))["ok"]


async def test_ambiguous_returns_candidates_without_acting(agent: Agent, fake_uia: FakeUia) -> None:
    fake_uia.elements.append({**fake_uia.elements[6], "id": "t.s1.99"})  # a second "Plus"
    result = await agent.do("click plus")
    assert result["error"]["code"] == "AMBIGUOUS" and len(result["candidates"]) == 2
    assert not any(cmd == "act" for cmd, _ in fake_uia.calls)


async def test_type_into_edit_uses_set_value_and_undo_restores(agent: Agent, fake_uia: FakeUia) -> None:
    result = await agent.do("type cats into search")
    assert result["ok"] and result["action"] == "set_value"
    assert fake_uia.elements[8]["value"] == "cats"
    undone = await agent.undo()
    assert undone["ok"] and fake_uia.elements[8]["value"] == "old"
    assert (await agent.undo())["error"]["code"] == "NOTHING_TO_UNDO"  # undo does not re-push itself


async def test_toggle_undo(agent: Agent) -> None:
    assert (await agent.do("toggle dark mode"))["ok"]
    assert (await agent.undo())["action"] == "toggle"


async def test_password_text_is_redacted_in_audit(agent: Agent) -> None:
    result = await agent.act("t.s1.9", "set_value", "hunter2")
    assert result["ok"]
    assert "hunter2" not in agent.journal.path.read_text(encoding="utf-8")  # type: ignore[union-attr]
    assert agent.journal.pop_undo() is None  # no undo entry that would hold the old password


async def test_click_this_uses_smallest_actionable_element_under_cursor(agent: Agent) -> None:
    result = await agent.do("click this")
    assert result["ok"] and result["element"]["name"] == "Seven"


async def test_bad_action_rejected(agent: Agent) -> None:
    assert (await agent.act("t.s1.4", "explode"))["error"]["code"] == "BAD_ARGS"


async def test_stale_element(agent: Agent) -> None:
    assert (await agent.act("t.s1.404"))["error"]["code"] == "STALE"


async def test_mcp_server_exposes_tools_and_runs_do(agent: Agent, fake_uia: FakeUia) -> None:
    server = create_server(agent)
    async with Client(server) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        assert {"snapshot", "act", "do", "element_at_cursor", "undo", "resume", "status"} <= tools
        result = await client.call_tool("do", {"command": "click plus"})
        assert not result.is_error
        assert result.structured_content is not None and result.structured_content["ok"]
    assert fake_uia.closed  # lifespan closed the worker
