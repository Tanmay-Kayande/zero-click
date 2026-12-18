from __future__ import annotations

import json
import platform
from pathlib import Path
from typing import Any

import pytest

from zeroclick import agent as agent_module
from zeroclick import bench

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
