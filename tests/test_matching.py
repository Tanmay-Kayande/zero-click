"""Regressions found by driving Character Map: extra words were ignored, and "turn on" only flipped."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import FakeUia, el
from zeroclick import reflex, worker
from zeroclick.agent import Agent
from zeroclick.protocol import WorkerError


def buttons(*names: str) -> list[dict[str, Any]]:
    return [el(i, name, actions=["invoke"]) for i, name in enumerate(names)]


def resolve(command: str, elements: list[dict[str, Any]]) -> reflex.Resolution:
    return reflex.resolve(reflex.parse(command), elements)


# ---- every spoken word must be accounted for ---------------------------------------------------


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ("click Copy to nowhere button xyz", ["Copy"]),
        ("click Save as", ["Save"]),
        ("click Save all", ["Save"]),
        ("click Copy link", ["Copy"]),  # "link" names a type, but Copy is a Button
        ("click New tab", ["New"]),
        ("you should not click Save", ["Save"]),
        ("don't save", ["Save"]),
        ("click connect", ["Disconnect"]),
        ("click select all", ["Deselect all"]),
        ("click 100", ["1000"]),
    ],
)
def test_unmatched_words_do_not_act(command: str, names: list[str]) -> None:
    assert resolve(command, buttons(*names)).status == "no_match"


def test_near_miss_is_still_offered_as_a_candidate() -> None:
    res = resolve("click Save as", buttons("Save", "Help"))
    assert [c.element["name"] for c in res.alternatives][:1] == ["Save"]


@pytest.mark.parametrize(
    ("command", "element"),
    [
        ("click the Save button", el(0, "Save", actions=["invoke"])),
        ("click Save as", el(0, "Save as...", actions=["invoke"])),
        ("click setting", el(0, "Settings", actions=["invoke"])),
        ("click settings", el(0, "Open settings", actions=["invoke"])),
        ("click back space", el(0, "Backspace", actions=["invoke"])),
        ("toggle wifi", el(0, "Wi-Fi", "CheckBox", actions=["toggle"])),
        ("click wifi settings", el(0, "Wi-Fi settings", actions=["invoke"])),
        ("tick the Dark mode check box", el(0, "Dark mode", "CheckBox", actions=["toggle"])),
        ("type cats into the search box", el(0, "Search", "Edit", actions=["set_value"])),
        ("click the Help link", el(0, "Help", "Hyperlink", actions=["invoke"])),
        ("click clear entry button", el(0, "", actions=["invoke"], aid="clearEntryButton")),
        ("don't save", el(0, "Don\u2019t save", actions=["invoke"])),
        ("click Don't save", el(0, "Don't save", actions=["invoke"])),
    ],
)
def test_legitimate_phrasings_still_match(command: str, element: dict[str, Any]) -> None:
    assert resolve(command, [element]).status == "match"


# ---- negated commands --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "don't click Save",
        "Don\u2019t click Save",
        "do not press Save",
        "please do not press Save",
        "never click Save",
        "can you not click Save",
        "don't turn on Bluetooth",
        "don't type hello into Search",
        "don't click this",
    ],
)
def test_negated_command_is_rejected(command: str) -> None:
    with pytest.raises(reflex.NegatedCommand):
        reflex.parse(command)


@pytest.mark.anyio
async def test_negated_command_never_reaches_the_desktop(agent: Agent, fake_uia: FakeUia) -> None:
    result = await agent.do("don't click seven")
    assert result["error"]["code"] == "NEGATED"
    assert fake_uia.calls == []


# ---- on and off are not the same as toggle -----------------------------------------------------


@pytest.mark.parametrize(
    ("command", "verb", "target"),
    [
        ("turn on Wi-Fi", "turn_on", "Wi-Fi"),
        ("turn Wi-Fi on", "turn_on", "Wi-Fi"),
        ("switch on Wi-Fi", "turn_on", "Wi-Fi"),
        ("check Dark mode", "turn_on", "Dark mode"),
        ("tick Dark mode", "turn_on", "Dark mode"),
        ("turn off Wi-Fi", "turn_off", "Wi-Fi"),
        ("switch the Wi-Fi off", "turn_off", "Wi-Fi"),
        ("uncheck Dark mode", "turn_off", "Dark mode"),
        ("untick Dark mode", "turn_off", "Dark mode"),
        ("toggle Dark mode", "toggle", "Dark mode"),
        ("switch Dark mode", "toggle", "Dark mode"),
    ],
)
def test_parse_on_off(command: str, verb: str, target: str) -> None:
    cmd = reflex.parse(command)
    assert (cmd.verb, cmd.target) == (verb, target)


@pytest.mark.anyio
async def test_turn_on_twice_stays_on_and_undo_reverses_only_the_real_change(agent: Agent, fake_uia: FakeUia) -> None:
    dark = fake_uia.elements[7]
    first = await agent.do("turn on dark mode")
    assert first["ok"] and first["changed"] and dark["toggled"] is True
    second = await agent.do("turn on dark mode")
    assert second["ok"] and not second["changed"] and dark["toggled"] is True
    assert (await agent.undo())["ok"] and dark["toggled"] is False
    assert (await agent.undo())["error"]["code"] == "NOTHING_TO_UNDO"


class _Toggle:
    """A toggle pattern that cycles through `cycle`; stuck=True never changes."""

    def __init__(self, state: int, cycle: tuple[int, ...] = (0, 1), stuck: bool = False) -> None:
        self.ToggleState = state
        self.cycle = cycle
        self.stuck = stuck
        self.presses = 0

    def Toggle(self, waitTime: float = 0) -> bool:
        self.presses += 1
        if not self.stuck:
            self.ToggleState = self.cycle[(self.cycle.index(self.ToggleState) + 1) % len(self.cycle)]
        return True


@pytest.mark.parametrize(
    ("start", "want_on", "presses", "undo"),
    [(0, True, 1, "turn_off"), (1, True, 0, None), (1, False, 1, "turn_on"), (0, False, 0, None)],
)
def test_worker_sets_toggle_state(start: int, want_on: bool, presses: int, undo: str | None) -> None:
    pattern = _Toggle(start)
    assert worker.set_toggle(pattern, want_on) == undo
    assert pattern.presses == presses and pattern.ToggleState == int(want_on)


def test_worker_reaches_on_through_the_mixed_state() -> None:
    pattern = _Toggle(2, cycle=(0, 1, 2))
    assert worker.set_toggle(pattern, True) is None  # mixed cannot be restored exactly, so no undo is offered
    assert pattern.ToggleState == 1 and pattern.presses == 2


def test_worker_reports_a_toggle_that_does_not_move_and_presses_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "TOGGLE_WAIT_S", 0.0)
    pattern = _Toggle(0, stuck=True)
    with pytest.raises(WorkerError) as exc:
        worker.set_toggle(pattern, True)
    assert exc.value.code == "STATE_UNCHANGED" and pattern.presses == 1
