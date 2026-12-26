"""Found in Character Map: a greyed-out Search button was reported as "no element matches"."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import FakeUia, el
from zeroclick import reflex
from zeroclick.agent import Agent


def resolve(command: str, *elements: dict[str, Any]) -> reflex.Resolution:
    return reflex.resolve(reflex.parse(command), list(elements))


def button(i: int, name: str, **extra: Any) -> dict[str, Any]:
    return el(i, name, actions=["invoke"], **extra)


def test_disabled_control_is_named_not_missing() -> None:
    res = resolve("click search", button(0, "Search", enabled=False))
    assert res.status == "disabled" and res.best is not None and res.best.element["name"] == "Search"


def test_weaker_enabled_match_is_not_pressed_instead() -> None:
    res = resolve("click search", button(0, "Search", enabled=False), button(1, "Search options"))
    assert res.status == "disabled"


def test_enabled_twin_wins_over_disabled_one() -> None:
    res = resolve("click save", button(0, "Save", enabled=False), button(1, "Save"))
    assert res.status == "match" and res.best is not None and res.best.element["id"] == "t.s1.1"


def test_label_inside_a_disabled_button_does_not_press_what_is_around_it() -> None:
    row = button(0, "Row")
    save = button(1, "", enabled=False, parent="t.s1.0")
    assert resolve("click save", row, save, el(2, "Save", "Text", parent="t.s1.1")).status == "disabled"


def test_unrelated_disabled_control_is_still_no_match() -> None:
    assert resolve("click zebra", button(0, "Search", enabled=False)).status == "no_match"


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["click 7", "click this"])  # the fake cursor is over Seven
async def test_agent_reports_disabled_and_does_not_act(agent: Agent, fake_uia: FakeUia, command: str) -> None:
    fake_uia.elements[4]["enabled"] = False
    result = await agent.do(command)
    assert result["error"] == {"code": "DISABLED", "message": "'Seven' is disabled right now"}
    assert result["element"]["name"] == "Seven"
    assert not any(cmd == "act" for cmd, _ in fake_uia.calls)
