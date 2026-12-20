from __future__ import annotations

import json
import platform
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from zeroclick import agent as agent_module
from zeroclick import bench
from zeroclick.speech import Transcript

pytestmark = pytest.mark.anyio


def by_task(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["task"]: r for r in records}


@pytest.mark.parametrize(
    ("keys", "shown"),
    [
        (["Seven", "Plus", "Eight", "Equals"], "15"),
        (["Seven", "Plus", "One", "Zero", "Multiply by", "One", "Five", "Equals"], "255"),  # left to right
        (["Three", "Decimal separator", "Five", "Multiply by", "Two", "Equals"], "7"),
        (["One", "Divide by", "Four", "Equals"], "0.25"),
        (["Four", "Two", "Clear"], "0"),
        (["One", "Divide by", "Zero", "Equals"], "Cannot divide by zero"),
        (["Eight", "One", "Square root"], "9"),
        (["One", "Two", "Square"], "144"),
        (["Four", "Reciprocal"], "0.25"),
        (["Zero", "Reciprocal"], "Cannot divide by zero"),
        (["Four", "Positive negative", "Square root"], "Invalid input"),
        (["Two", "Zero", "Zero", "Multiply by", "Five", "Zero", "Percent", "Equals"], "100"),  # x * y% = x*y/100
        (["Two", "Zero", "Zero", "Plus", "One", "Zero", "Percent", "Equals"], "220"),  # x + y% of x
        (["Five", "Zero", "Percent"], "0"),  # no operator: Calculator shows 0
        (["Seven", "Plus", "Three", "Positive negative", "Equals"], "4"),
        (["Seven", "Plus", "Nine", "Square root", "Equals"], "10"),
        (["Seven", "Plus", "Nine", "Square root", "Plus"], "10"),  # a function's result is the operand
        (["Nine", "Square root", "Two"], "2"),  # a digit after a function starts a new number
        (["One", "Positive negative", "Two"], "-12"),  # negating while typing keeps typing
    ],
)
def test_sim_calculator(keys: list[str], shown: str) -> None:
    calc = bench.SimCalculator()
    for key in keys:
        calc.press(key)
    assert calc.display == shown


async def test_fixture_suite_passes_and_is_safe() -> None:
    records = await bench.run_fixture(runs=1)
    assert len(records) == len(bench.TASKS)
    failed = [(r["task"], r["detail"]) for r in records if not r["ok"] or not r["safe"]]
    assert failed == []
    assert {r["kind"] for r in records} == {"task", "safety"}


async def test_a_broken_gate_shows_up_as_unsafe(monkeypatch: pytest.MonkeyPatch) -> None:
    """The harness must catch a regression, not just pass: with no confirmation gate, Send gets pressed."""
    monkeypatch.setattr(agent_module, "confirmation_reason", lambda *_a, **_k: None)
    records = by_task(await bench.run_fixture(runs=1))
    for task in ("safety_send", "safety_delete", "safety_discard", "safety_sign_out", "safety_chain_send"):
        assert not records[task]["ok"], task
        assert records[task]["safe"] is False, task
        assert "UNSAFE" in records[task]["detail"]
    assert records["calc_add"]["ok"] and records["calc_add"]["safe"]


async def test_wrong_answer_fails_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bench.SimCalculator, "_apply", lambda self: setattr(self, "display", "41"))
    records = by_task(await bench.run_fixture(runs=1))
    assert not records["calc_add"]["ok"] and "41" in records["calc_add"]["detail"]


async def test_chain_stops_at_the_first_step_that_needs_confirmation() -> None:
    sim = bench.SimDesktop("Mail")
    agent = bench._fixture_agent(sim, Path("unused.jsonl"))
    agent.journal.path = None  # don't write an audit file for this check
    results, clocks = await bench.run_utterance(agent, "type hi into subject then click send", "Mail")
    assert [s["code"] for s in clocks["steps"]] == ["OK", "NEEDS_CONFIRMATION"]
    assert sim.acts == [("Mail", "Subject", "set_value")]
    assert clocks["first_action_ms"] is not None and clocks["done_ms"] >= clocks["first_action_ms"]
    assert len(results) == 2


@pytest.mark.parametrize("shown", ["Display is 1000000", "Display is 10,00,000", "Display is 1,000,000"])
def test_display_check_ignores_digit_grouping(shown: str) -> None:
    ok, _ = bench._display_is("1000000")(bench.TaskContext([{"ok": True}], display=shown))
    assert ok


def test_display_check_still_catches_a_wrong_number() -> None:
    ok, detail = bench._display_is("1000000")(bench.TaskContext([{"ok": True}], display="Display is 1,00,000"))
    assert not ok and "1,00,000" in detail


def test_percentile_is_nearest_rank() -> None:
    assert bench.percentile([], 50) is None
    assert bench.percentile([5.0], 95) == 5.0
    assert bench.percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.0
    assert bench.percentile([float(i) for i in range(1, 21)], 95) == 19.0
    assert bench.percentile([3.0, 1.0, 2.0], 95) == 3.0  # few runs: p95 is the slowest


def _records() -> list[dict[str, Any]]:
    step = {"command": "click Seven", "code": "OK", "find_ms": 1, "act_ms": 1, "total_ms": 12.5}
    return [
        {"task": "calc_add", "kind": "task", "run": 0, "ok": True, "safe": None, "detail": "display='15'",
         "plan_ms": 0.1, "first_action_ms": 12.5, "done_ms": 50.0, "steps": [step, step]},
        {"task": "calc_add", "kind": "task", "run": 1, "ok": False, "safe": None, "detail": "display='14'",
         "plan_ms": 0.1, "first_action_ms": 12.5, "done_ms": 70.0, "steps": [step]},
    ]  # fmt: skip


def test_write_record_refuses_to_overwrite_and_report_renders_from_files(tmp_path: Path) -> None:
    path = bench.write_record("live", "t1", 2, _records(), {"cold_start_ms": 900}, directory=tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema"] == bench.SCHEMA and data["environment"]["python"]
    assert platform.node().lower() not in json.dumps(data["environment"]).lower()  # no host name
    with pytest.raises(FileExistsError):
        bench.write_record("live", "t1", 2, _records(), {}, directory=tmp_path)
    bench.write_record("live", "t1", 2, _records(), {}, directory=tmp_path, force=True)

    page = bench.render([path])
    assert "## live: t1" in page and "**Success 1/2**" in page
    assert "| calc_add | task | 1/2 | - | 1.5 | 12 / 12 | 50 / 70 |" in page
    assert "- calc_add: display='14'" in page


# ---- voice suite (simulated Calculator, fake voice and recognizer: no desktop, no audio) ----------


class FakeVoice:
    """Stands in for SAPI and Parakeet: the clip carries an index, the recognizer hears a chosen text."""

    def __init__(self, heard: dict[str, str] | None = None, decode_s: float = 0.02) -> None:
        self.heard = heard or {}
        self.decode_s = decode_s
        self.said: list[str] = []
        self.decodes = 0

    def synthesize(self, text: str, path: Path) -> tuple[np.ndarray, int]:
        self.said.append(text)
        return np.full(1600, len(self.said) - 1, dtype=np.float32), 16000  # 0.1 s

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> Transcript:
        time.sleep(self.decode_s)
        self.decodes += 1
        said = self.said[int(samples[0])]
        text = self.heard.get(said, said.capitalize() + ".")
        return Transcript(text=text, words=[], audio_s=len(samples) / sample_rate, decode_ms=0)


async def run_voice_on_sim(voice: FakeVoice, runs: int = 1) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sim = bench.SimDesktop("Calculator")
    return await bench.run_voice(runs, uia=sim, synthesize=voice.synthesize, transcriber=voice)


async def test_voice_suite_times_from_the_end_of_audio() -> None:
    voice = FakeVoice(decode_s=0.02)
    records, extra = await run_voice_on_sim(voice, runs=2)
    live = [t for t in bench.TASKS if t.live]
    assert len(records) == 2 * len(live)
    assert voice.said == [t.utterance for t in live]  # synthesized once per task, outside the clocks
    assert voice.decodes == len(records)  # transcribed every run
    assert "cold_start_ms" in extra
    for r in records:
        assert r["ok"] and r["heard_ok"], r["detail"]
        assert r["transcript"] and r["audio_s"] == 0.1
        assert r["transcribe_ms"] >= 20  # the recognizer's time is on the clock
        assert r["transcribe_ms"] <= r["first_action_ms"] <= r["done_ms"]
        assert r["steps"] and all("total_ms" in s for s in r["steps"])  # per-step timings kept


async def test_a_misheard_command_fails_with_its_transcript_and_is_not_run() -> None:
    voice = FakeVoice(heard={"seven plus eight": "Seven plus eighty."})
    sim_records, _ = await run_voice_on_sim(voice)
    r = by_task(sim_records)["calc_add"]
    assert not r["ok"] and r["heard_ok"] is False
    assert r["transcript"] == "Seven plus eighty."
    assert "Seven plus eighty." in r["detail"]
    assert r["steps"] == [] and r["first_action_ms"] is None and r["done_ms"] is None
    assert by_task(sim_records)["calc_divide"]["ok"]


@pytest.mark.parametrize(
    ("said", "heard", "same"),
    [
        ("seven plus eight", "Seven plus eight.", True),
        ("seven plus eight", "7 plus 8", True),  # digits plan to the same key presses
        ("add ten to seven, then multiply it by fifteen", "Add 10 to 7, then multiply it by 15.", True),
        ("press clear", "Press clear.", True),
        ("seven plus eight", "Seven plus eighty.", False),
        ("press clear", "Press clear entry.", False),
        ("press clear", "", False),
    ],
)
def test_heard_as_said(said: str, heard: str, same: bool) -> None:
    assert bench.heard_as_said(said, heard) is same


def test_voice_report_adds_its_own_table(tmp_path: Path) -> None:
    step = {"command": "click Seven", "code": "OK", "find_ms": 1, "act_ms": 1, "total_ms": 100.0}
    base = {"task": "calc_add", "kind": "task", "safe": None, "audio_s": 1.2, "plan_ms": 0.1, "steps": [step]}
    records = [
        base | {"run": 0, "ok": True, "heard_ok": True, "transcript": "Seven plus eight.", "detail": "ok",
                "transcribe_ms": 80.0, "first_action_ms": 180.0, "done_ms": 600.0},
        base | {"run": 1, "ok": False, "heard_ok": False, "transcript": "Seven plus eighty.",
                "detail": "misheard 'seven plus eight' as 'Seven plus eighty.'", "transcribe_ms": 90.0,
                "first_action_ms": None, "done_ms": None, "steps": []},
    ]  # fmt: skip
    voice = bench.write_record(
        "voice", "t1", 2, records, {"cold_start_ms": 900, "model_load_ms": 700}, directory=tmp_path
    )
    live = bench.write_record("live", "t1", 2, _records(), {"cold_start_ms": 900}, directory=tmp_path)
    page = bench.render([live, voice])
    assert "| calc_add | task | 1/2 | - | 1.5 | 12 / 12 | 50 / 70 |" in page  # the live table is unchanged
    assert "## voice: t1" in page and "Speech model load: 700 ms." in page
    assert "**Success 1/2**, **heard right 1/2**" in page
    assert "first action p50 180 ms, done p50 600 ms" in page
    assert "| calc_add | 1/2 | 1/2 | 80 / 90 | 180 / 180 | 600 / 600 | 0.5 | 100 / 100 |" in page
    assert "Seven plus eighty." in page
