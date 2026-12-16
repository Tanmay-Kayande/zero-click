from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.conftest import FakeOverlay, FakeUia, el
from zeroclick.agent import Agent
from zeroclick.guard import GuardState
from zeroclick.journal import Journal
from zeroclick.say import SayGate
from zeroclick.speech import Transcript, Word, words_from_tokens
from zeroclick.voice import VoiceSession, normalize


class FakeSpeaker:
    def __init__(self) -> None:
        self.said: list[str] = []
        self.stops = 0
        self.speaking = False

    def speak(self, text: str) -> None:
        self.said.append(text)

    def stop(self) -> None:
        self.stops += 1
        self.speaking = False

    def is_speaking(self) -> bool:
        return self.speaking


def tr(text: str, words: list[tuple[str, float]] | None = None) -> Transcript:
    ws = [Word(w, t) for w, t in words] if words else [Word(w, i * 0.2) for i, w in enumerate(normalize(text).split())]
    return Transcript(text=text, words=ws, audio_s=1.0, decode_ms=10)


# --- speech ---------------------------------------------------------------


def test_words_from_tokens_groups_subwords_and_strips_punctuation() -> None:
    tokens = [" Well", ",", " I", " don", "'", "t", " click", " th", "is", "."]
    times = [0.48, 0.64, 0.8, 0.88, 0.96, 1.04, 1.2, 1.4, 1.5, 1.6]
    words = words_from_tokens(tokens, times)
    assert [w.text for w in words] == ["well", "i", "don't", "click", "this"]
    assert words[-1].start == 1.4


def test_words_from_tokens_handles_first_token_without_space_and_empty() -> None:
    assert [w.text for w in words_from_tokens(["click", " seven"], [0.0, 0.3])] == ["click", "seven"]
    assert words_from_tokens([], []) == []
    assert words_from_tokens([" ."], [0.1]) == []


# --- say gate -------------------------------------------------------------


def test_terse_gate_skips_acks_and_short_dones_but_speaks_problems() -> None:
    speaker = FakeSpeaker()
    gate = SayGate(speaker, "terse")
    assert not gate.say("On it.", "ack")
    assert not gate.say("Done.", "done", task_s=0.5)
    assert gate.say("Done.", "done", task_s=5.0)
    assert gate.say("Which one?", "question")
    assert speaker.said == ["Done.", "Which one?"]


def test_silent_gate_only_asks_what_needs_an_answer() -> None:
    speaker = FakeSpeaker()
    gate = SayGate(speaker, "silent")
    assert not gate.say("I couldn't find it.", "error")
    assert not gate.say("Fifteen.", "result")
    assert gate.say("Send? Say yes to confirm.", "confirm")


def test_one_ack_per_turn_and_barge_in_stops_speech() -> None:
    speaker = FakeSpeaker()
    gate = SayGate(speaker, "normal")
    assert gate.say("On it.", "ack")
    assert not gate.say("On it.", "ack")
    speaker.speaking = True
    gate.new_turn()
    assert speaker.stops == 1 and gate.say("On it.", "ack")


def test_unimportant_speech_never_talks_over_itself() -> None:
    speaker = FakeSpeaker()
    gate = SayGate(speaker, "chatty")
    speaker.speaking = True
    assert not gate.say("Done.", "done")
    assert gate.say("That didn't work.", "error")


def test_speaker_failure_does_not_raise() -> None:
    class Broken(FakeSpeaker):
        def speak(self, text: str) -> None:
            raise OSError("no audio device")

    assert not SayGate(Broken(), "terse").say("Which one?", "question")


# --- voice session ----------------------------------------------------------


@pytest.fixture
def speaker() -> FakeSpeaker:
    return FakeSpeaker()


def session(agent: Agent, speaker: FakeSpeaker, pointer: Any = None) -> VoiceSession:
    return VoiceSession(agent, SayGate(speaker, "terse"), pointer or (lambda t: None))


@pytest.mark.anyio
async def test_command_goes_to_fast_path_quietly(agent: Agent, speaker: FakeSpeaker) -> None:
    out = await session(agent, speaker).handle(tr("Click seven."), 0.0)
    assert out["outcome"] == "acted" and out["result"]["element"]["name"] == "Seven"
    assert speaker.said == []  # terse: a quick success needs no words


@pytest.mark.anyio
async def test_consequential_command_asks_then_acts_on_yes(
    agent: Agent, speaker: FakeSpeaker, fake_uia: FakeUia
) -> None:
    s = session(agent, speaker)
    first = await s.handle(tr("Click send."), 0.0)
    assert first["outcome"] == "NEEDS_CONFIRMATION" and "Send" in speaker.said[-1]
    assert not any(cmd == "act" for cmd, _ in fake_uia.calls)
    second = await s.handle(tr("Yes."), 0.0)
    assert second["outcome"] == "acted" and second["result"]["element"]["name"] == "Send"


@pytest.mark.anyio
async def test_no_cancels_a_pending_confirmation(agent: Agent, speaker: FakeSpeaker, fake_uia: FakeUia) -> None:
    s = session(agent, speaker)
    await s.handle(tr("Click send."), 0.0)
    out = await s.handle(tr("No, cancel."), 0.0)
    assert out["outcome"] == "cancelled" and s.pending_confirm is None
    assert not any(cmd == "act" for cmd, _ in fake_uia.calls)


@pytest.mark.anyio
async def test_ambiguous_command_asks_and_accepts_an_ordinal(speaker: FakeSpeaker, tmp_path: Path) -> None:
    elements = [
        el(0, "Dialog", "Window", rect=[0, 0, 400, 400]),
        el(1, "OK", actions=["invoke"], parent="t.s1.0"),
        el(2, "OK", actions=["invoke"], parent="t.s1.0"),
    ]
    uia = FakeUia(elements)
    agent = Agent(uia, GuardState(pause_s=0.0), Journal(tmp_path / "a.jsonl"), FakeOverlay(), pixel_delay_s=0)
    s = session(agent, speaker)
    first = await s.handle(tr("Click OK."), 0.0)
    assert first["outcome"] == "AMBIGUOUS" and speaker.said[-1].startswith("Which one? first, OK")
    second = await s.handle(tr("The second one."), 0.0)
    assert second["outcome"] == "acted"
    assert second["result"]["element"]["id"] == first["result"]["candidates"][1]["id"]


@pytest.mark.anyio
async def test_no_match_is_spoken(agent: Agent, speaker: FakeSpeaker) -> None:
    out = await session(agent, speaker).handle(tr("Click the purple elephant."), 0.0)
    assert out["outcome"] == "NO_MATCH" and speaker.said[-1].startswith("I couldn't find")


@pytest.mark.anyio
async def test_this_uses_where_the_pointer_was_when_the_word_was_spoken(
    agent: Agent, speaker: FakeSpeaker, fake_uia: FakeUia
) -> None:
    asked: list[float] = []

    def pointer(t: float) -> tuple[int, int]:
        asked.append(t)
        return (120, 120)  # over "Seven"; the live cursor (FakeUia.cursor) is elsewhere

    fake_uia.cursor = (395, 595)
    out = await session(agent, speaker, pointer).handle(tr("click this", [("click", 0.1), ("this", 0.42)]), 100.0)
    assert asked == [pytest.approx(100.42)]
    assert out["outcome"] == "acted" and out["result"]["element"]["name"] == "Seven"
    assert ("element_at", {"x": 120, "y": 120}) in fake_uia.calls


@pytest.mark.anyio
async def test_what_is_this_reads_the_element_aloud(agent: Agent, speaker: FakeSpeaker) -> None:
    out = await session(agent, speaker, lambda t: (205, 5)).handle(
        tr("What is this?", [("what", 0.0), ("is", 0.2), ("this", 0.3)]), 0.0
    )
    assert out["outcome"] == "read"
    assert speaker.said == [out["said"]]


@pytest.mark.anyio
async def test_mute_then_unmute(agent: Agent, speaker: FakeSpeaker) -> None:
    s = session(agent, speaker)
    await s.handle(tr("Mute."), 0.0)
    await s.handle(tr("Click the purple elephant."), 0.0)
    assert speaker.said == []
    await s.handle(tr("Unmute."), 0.0)
    assert speaker.said == ["Okay."]


@pytest.mark.anyio
async def test_stopped_agent_says_so_and_resume_works(agent: Agent, speaker: FakeSpeaker) -> None:
    s = session(agent, speaker)
    agent.guard.stopped = True
    out = await s.handle(tr("Click seven."), 0.0)
    assert out["outcome"] == "STOPPED" and "resume" in speaker.said[-1]
    await s.handle(tr("Resume."), 0.0)
    assert (await s.handle(tr("Click seven."), 0.0))["outcome"] == "acted"


@pytest.mark.anyio
async def test_voice_undo(agent: Agent, speaker: FakeSpeaker, fake_uia: FakeUia) -> None:
    s = session(agent, speaker)
    await s.handle(tr("Toggle dark mode."), 0.0)
    out = await s.handle(tr("Undo that."), 0.0)
    assert out["outcome"] == "acted"
    assert [a["action"] for c, a in fake_uia.calls if c == "act"] == ["toggle", "toggle"]


@pytest.mark.anyio
async def test_empty_transcript_is_ignored(agent: Agent, speaker: FakeSpeaker, fake_uia: FakeUia) -> None:
    assert (await session(agent, speaker).handle(tr(""), 0.0))["outcome"] == "ignored"
    assert fake_uia.calls == []


def test_pointer_history_returns_latest_sample_at_or_before() -> None:
    from zeroclick.guard import GuardState

    g = GuardState()
    assert g.position_at(5.0) is None
    g.on_human_mouse(1.0, 10, 10)
    g.on_human_mouse(2.0, 20, 20)
    g.on_human_mouse(3.0, 30, 30)
    assert g.position_at(2.5) == (20, 20)
    assert g.position_at(3.0) == (30, 30)
    assert g.position_at(0.5) is None
