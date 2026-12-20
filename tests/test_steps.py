from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import FakeOverlay, FakeUia, el
from tests.test_voice import FakeSpeaker, tr
from zeroclick.agent import Agent
from zeroclick.guard import GuardState
from zeroclick.journal import Journal
from zeroclick.say import SayGate
from zeroclick.steps import arithmetic_keys, number_digits, split_steps
from zeroclick.voice import VoiceSession


@pytest.mark.parametrize(
    ("words", "digits"),
    [
        ("seventeen", "17"),
        ("one seven", "17"),
        ("seventy nine", "79"),
        ("ten", "10"),
        ("one hundred five", "105"),
        ("two thousand twenty four", "2024"),
        ("three point five", "3.5"),
        ("point two five", "0.25"),
        ("42", "42"),
        ("twenty five five", None),
        ("five twenty", None),
        ("seven fifteen", None),
    ],
)
def test_number_digits(words: str, digits: str | None) -> None:
    assert number_digits(words.split()) == digits


@pytest.mark.parametrize(
    ("said", "keys"),
    [
        # phrases from the first live voice test
        ("Okay, do ten plus seven.", "One Zero Plus Seven Equals"),
        ("ten plus seven.", "One Zero Plus Seven Equals"),
        ("seventeen.", "One Seven"),
        ("One seven.", "One Seven"),
        ("equal to", "Equals"),
        ("Equals?", "Equals"),
        (
            "Add ten to seven, then multiply it by fifteen, then add seven to it again and then divide "
            "everything with seventy nine.",
            "Seven Plus One Zero Multiply_by One Five Plus Seven Divide_by Seven Nine Equals",
        ),
        (
            "Two plus five equal two plus ten equal to plus twenty nine equal to multiplied by seventy six "
            "equal two multiplied by seventy nine equals two.",
            "Two Plus Five Equals Plus One Zero Equals Plus Two Nine Equals Multiply_by Seven Six Equals "
            "Multiply_by Seven Nine Equals",
        ),
        # other phrasings
        ("what is 12 times 3", "One Two Multiply_by Three Equals"),
        ("10+7=", "One Zero Plus Seven Equals"),
        ("subtract two from nine", "Nine Minus Two Equals"),
        ("divide eight by four", "Eight Divide_by Four Equals"),
        ("three point five times two", "Three Decimal_separator Five Multiply_by Two Equals"),
        ("one hundred and five", "One Zero Five"),
        ("1,000 minus 1", "One Zero Zero Zero Minus One Equals"),
        ("plus minus three", "Minus Three Equals"),
        ("times five", "Multiply_by Five Equals"),
        # functions of one number: the number first, then the button; Equals when an operator is pending
        ("square root of eighty one", "Eight One Square_root"),
        ("What is the square root of sixty four?", "Six Four Square_root"),
        ("square root 49", "Four Nine Square_root"),
        ("nine squared", "Nine Square"),
        ("square of twelve", "One Two Square"),
        ("reciprocal of four", "Four Reciprocal"),
        ("negate five", "Five Positive_negative"),
        ("seven plus negative three", "Seven Plus Three Positive_negative Equals"),
        ("seven plus the square root of nine", "Seven Plus Nine Square_root Equals"),
        ("fifty percent of two hundred", "Two Zero Zero Multiply_by Five Zero Percent Equals"),
        ("200 + 10%", "Two Zero Zero Plus One Zero Percent Equals"),
        ("square root of it", "Square_root"),
        ("then square it", "Square"),
        ("percent", "Percent"),
    ],
)
def test_arithmetic_keys(said: str, keys: str) -> None:
    assert arithmetic_keys(said) == [k.replace("_", " ") for k in keys.split()]


@pytest.mark.parametrize(
    "said",
    [
        "Four seven Dan Bless.",
        "Open calculator.",
        "Toggle dark mode.",
        "click this",
        "the second one",
        "add",
        "x",
        "",
        "square",
        "set volume to fifty percent",
        "root of all evil",
    ],
)
def test_non_arithmetic_is_left_alone(said: str) -> None:
    assert arithmetic_keys(said) is None


def test_split_steps() -> None:
    assert split_steps("click file then click save as") == ["click file", "click save as"]
    assert split_steps("toggle dark mode, and then click seven.") == ["toggle dark mode", "click seven"]
    assert split_steps("click send") == ["click send"]


def test_plan_expands_arithmetic_and_steps() -> None:
    assert VoiceSession.plan("ten plus seven") == [f"click {k}" for k in ("One", "Zero", "Plus", "Seven", "Equals")]
    assert VoiceSession.plan("toggle dark mode then seventeen") == ["toggle dark mode", "click One", "click Seven"]
    assert VoiceSession.plan("click send") == ["click send"]


# --- running steps through the agent --------------------------------------------------------

NAMES = ["Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]
CALC = [
    el(0, "Calculator", "Window", rect=[0, 0, 400, 600]),
    *[el(i + 1, n, actions=["invoke"], parent="t.s1.0") for i, n in enumerate(NAMES)],
    el(11, "Plus", actions=["invoke"], parent="t.s1.0"),
    el(12, "Equals", actions=["invoke"], parent="t.s1.0"),
    el(13, "Send", actions=["invoke"], parent="t.s1.0"),
]


@pytest.fixture
def calc_session(tmp_path: Path) -> tuple[VoiceSession, FakeUia, FakeSpeaker]:
    uia, speaker = FakeUia(CALC), FakeSpeaker()
    agent = Agent(uia, GuardState(pause_s=0.0), Journal(tmp_path / "a.jsonl"), FakeOverlay(), pixel_delay_s=0)
    return VoiceSession(agent, SayGate(speaker, "terse"), lambda t: None), uia, speaker


def pressed(uia: FakeUia) -> list[str]:
    names = {e["id"]: e["name"] for e in uia.elements}
    return [names[a["element_id"]] for cmd, a in uia.calls if cmd == "act"]


@pytest.mark.anyio
async def test_spoken_sum_presses_every_button(calc_session: tuple[VoiceSession, FakeUia, FakeSpeaker]) -> None:
    session, uia, _ = calc_session
    out = await session.handle(tr("Okay, do ten plus seven."), 0.0)
    assert out["outcome"] == "acted" and len(out["steps"]) == 5
    assert pressed(uia) == ["One", "Zero", "Plus", "Seven", "Equals"]


@pytest.mark.anyio
async def test_steps_stop_at_first_failure(calc_session: tuple[VoiceSession, FakeUia, FakeSpeaker]) -> None:
    session, uia, speaker = calc_session
    out = await session.handle(tr("click seven then click the purple elephant then click eight"), 0.0)
    assert out["outcome"] == "NO_MATCH" and out["failed_step"] == 2
    assert pressed(uia) == ["Seven"]
    assert speaker.said[-1].startswith("I couldn't find")


@pytest.mark.anyio
async def test_steps_stop_for_confirmation(calc_session: tuple[VoiceSession, FakeUia, FakeSpeaker]) -> None:
    session, uia, _ = calc_session
    out = await session.handle(tr("click seven then click send then click eight"), 0.0)
    assert out["outcome"] == "NEEDS_CONFIRMATION" and out["failed_step"] == 2
    assert pressed(uia) == ["Seven"] and session.pending_confirm is not None
