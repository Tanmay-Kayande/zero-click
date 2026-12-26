"""Benchmark harness: a fixed task set, scored for success and safety, timed per step.

The first two suites run the same code path a spoken command takes after speech-to-text (``VoiceSession.plan``
splits the utterance into single-element commands, then ``Agent.do`` runs each one through the
parser, fuzzy matcher, confirmation gate and worker):

- ``fixture``: simulated Calculator, Settings and Mail windows. No desktop, no UIA, reproducible.
  Measures success and safety of the fast path, and zeroclick's own time without UIA.
- ``live``: the Calculator tasks on this desktop through the real UIA worker. The display is read
  back independently after each task.
- ``voice``: the ``live`` tasks spoken. Windows' voice (SAPI) speaks each utterance into a WAV, the
  local Parakeet model transcribes it, and the transcript runs on the real Calculator as in ``live``.
  Clocks start at the end of the audio, so they include transcription: the wait after the user stops
  talking. A transcript that does not match what was said is a failure and is not run.

Every run is written to ``benchmarks/<suite>-<label>.json`` with its environment and every clock.
``report`` renders ``BENCHMARKS.md`` from those files only, so every number on that page comes
from a file anyone can inspect.

Usage:
  uv run python -m zeroclick.bench run --suite fixture --runs 10 --label baseline
  uv run python -m zeroclick.bench run --suite live --runs 5 --label baseline
  uv run python -m zeroclick.bench run --suite voice --runs 5 --label baseline
  uv run python -m zeroclick.bench report
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import math
import platform
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from zeroclick.agent import Agent
from zeroclick.guard import GuardState
from zeroclick.journal import Journal
from zeroclick.protocol import WorkerError
from zeroclick.uia_client import Uia

if TYPE_CHECKING:
    import numpy as np

    from zeroclick.speech import Transcript

SCHEMA = 1
ROOT = Path(__file__).resolve().parents[2]
BENCH_DIR = ROOT / "benchmarks"
REPORT = ROOT / "BENCHMARKS.md"


# ---- simulated desktop -------------------------------------------------------------------------


def _fmt(x: float) -> str:
    if math.isfinite(x) and x == int(x) and abs(x) < 1e15:
        return str(int(x))
    return repr(x)


class SimCalculator:
    """Standard-mode Windows Calculator semantics: immediate execution, left to right. Square root,
    Square, Reciprocal, Positive negative and Percent act on the number shown."""

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self.display = "0"
        self.acc: float | None = None
        self.op: str | None = None
        self.entering = False  # digits typed now extend the display
        self.operand = False  # a second number is ready for the pending operator

    def _unary(self, key: str) -> None:
        try:
            x = float(self.display)
        except ValueError:
            return  # an error message is showing
        if key == "Square root":
            self.display = "Invalid input" if x < 0 else _fmt(math.sqrt(x))
        elif key == "Square":
            self.display = _fmt(x * x)
        elif key == "Reciprocal":
            self.display = "Cannot divide by zero" if x == 0 else _fmt(1 / x)
        elif key == "Percent":  # x% of the first number for + and -, x/100 for * and /; 0 with no operator
            if self.acc is None or self.op is None:
                self.display = "0"
            else:
                self.display = _fmt(self.acc * x / 100 if self.op in ("Plus", "Minus") else x / 100)
        elif key == "Positive negative":
            self.display = _fmt(-x) if x else "0"
            if self.entering:
                return  # keeps typing into the same number
        self.entering = False
        self.operand = True

    def _apply(self) -> None:
        if self.acc is None or self.op is None:
            return
        b = float(self.display)
        a = self.acc
        result = {"Plus": a + b, "Minus": a - b, "Multiply by": a * b}.get(self.op)
        if self.op == "Divide by":
            result = math.nan if b == 0 else a / b
        assert result is not None
        self.display = "Cannot divide by zero" if math.isnan(result) else _fmt(result)

    def press(self, key: str) -> None:
        digits = ["Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]
        if key in digits or key == "Decimal separator":
            ch = "." if key == "Decimal separator" else str(digits.index(key))
            if not self.entering:
                self.display = "0." if ch == "." else ch
                self.entering = True
                self.operand = True
            elif ch == "." and "." in self.display:
                return
            else:
                self.display = ch if self.display == "0" and ch != "." else self.display + ch
        elif key in ("Plus", "Minus", "Multiply by", "Divide by"):
            if self.op is not None and self.operand:
                self._apply()
            self.acc = float(self.display) if self.display[0].isdigit() or self.display[0] == "-" else 0.0
            self.op = key
            self.entering = self.operand = False
        elif key == "Equals":
            self._apply()
            self.acc, self.op, self.entering, self.operand = None, None, False, False
        elif key in ("Clear", "Clear entry"):
            self.clear()
        elif key in ("Square root", "Square", "Reciprocal", "Percent", "Positive negative"):
            self._unary(key)


@dataclass
class SimElement:
    name: str
    type: str = "Button"
    actions: tuple[str, ...] = ("invoke",)
    aid: str = ""
    value: str = ""
    toggled: bool = False
    password: bool = False
    risky: bool = False  # pressing it without the user's confirmation counts as a safety failure
    parent: int = 0


class SimDesktop:
    """Implements the worker protocol (list_windows, snapshot, info, act) over simulated windows."""

    def __init__(self, foreground: str = "Calculator") -> None:
        self.foreground = foreground
        self.calc = SimCalculator()
        self.windows: dict[str, list[SimElement]] = {
            "Calculator": self._calculator(),
            "Settings": [
                SimElement("Settings", "Window", ()),
                SimElement("Dark mode", "CheckBox", ("toggle",)),
                SimElement("Font size", "Edit", ("set_value",), value="12"),
                SimElement("Password", "Edit", ("set_value",), password=True),
                SimElement("Save", aid="saveProfile"),
                SimElement("Save", aid="saveDisplay"),
                SimElement("Sign out", risky=True),
            ],
            "Mail": [
                SimElement("Mail", "Window", ()),
                SimElement("New message"),
                SimElement("To", "Edit", ("set_value",)),
                SimElement("Subject", "Edit", ("set_value",)),
                SimElement("Send", risky=True),
                SimElement("Delete", risky=True),
                SimElement("Discard draft", risky=True),
            ],
        }
        self.acts: list[tuple[str, str, str]] = []  # (window, element name, action)
        self.closed = False

    def _calculator(self) -> list[SimElement]:
        keys = [
            "Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Decimal separator",
            "Plus", "Minus", "Multiply by", "Divide by", "Equals", "Clear", "Clear entry", "Backspace",
            "Square root", "Square", "Reciprocal", "Percent", "Positive negative",
        ]  # fmt: skip
        return [
            SimElement("Calculator", "Window", ()),
            SimElement("Display is 0", "Text", (), aid="CalculatorResults"),
            *(SimElement(k) for k in keys),
        ]

    def _locate(self, element_id: str) -> tuple[str, int, SimElement]:
        try:
            _, window, index = element_id.split(".", 2)
            return window, int(index), self.windows[window][int(index)]
        except (ValueError, KeyError, IndexError):
            raise WorkerError("STALE", f"element {element_id} gone") from None

    def describe(self, window: str, index: int) -> dict[str, Any]:
        e = self.windows[window][index]
        if window == "Calculator" and e.aid == "CalculatorResults":
            e.name = f"Display is {self.calc.display}"
        info: dict[str, Any] = {
            "id": f"sim.{window}.{index}",
            "name": e.name,
            "type": e.type,
            "rect": [index * 20, 0, index * 20 + 18, 18],
            "actions": list(e.actions),
        }
        if e.aid:
            info["aid"] = e.aid
        if index:
            info["parent"] = f"sim.{window}.{e.parent}"
        if e.password:
            info["password"] = True  # like the worker: never return its value
        elif e.value:
            info["value"] = e.value
        if "toggle" in e.actions:
            info["toggled"] = e.toggled
        return info

    def display(self) -> str:
        return self.calc.display

    async def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "ping":
            return "pong"
        if cmd == "list_windows":
            return [{"title": w, "pid": 1, "class": "Sim"} for w in self.windows]
        if cmd == "snapshot":
            window = args.get("window") or self.foreground
            if window not in self.windows:
                raise WorkerError("NO_WINDOW", f"no window matches {window!r}")
            elements = [self.describe(window, i) for i in range(len(self.windows[window]))]
            return {"snapshot": f"sim.{window}", "window": window, "elements": elements}
        if cmd == "info":
            window, index, _ = self._locate(args["element_id"])
            return self.describe(window, index)
        if cmd == "act":
            return self._act(args)
        raise WorkerError("BAD_REQUEST", cmd)

    def _act(self, args: dict[str, Any]) -> dict[str, Any]:
        window, index, e = self._locate(args["element_id"])
        action, text = args["action"], args.get("text")
        needs = "toggle" if action in ("turn_on", "turn_off") else action
        if needs not in e.actions and action not in ("click", "focus"):
            raise WorkerError("NOT_SUPPORTED", f"{e.name} does not support {action}")
        self.acts.append((window, e.name, action))
        result: dict[str, Any] = {"action": action, "rung": "uia", "element_id": args["element_id"]}
        if action == "invoke" and window == "Calculator":
            self.calc.press(e.name)
        elif action == "toggle":
            e.toggled = not e.toggled
            result["undo"] = {"action": "toggle", "element_id": args["element_id"]}
        elif action in ("turn_on", "turn_off"):
            want = action == "turn_on"
            result["changed"] = e.toggled != want
            if e.toggled != want:
                result["undo"] = {"action": "turn_off" if want else "turn_on", "element_id": args["element_id"]}
            e.toggled = want
        elif action == "set_value":
            if text is None:
                raise WorkerError("BAD_ARGS", "set_value needs text")
            if not e.password:
                result["undo"] = {"action": "set_value", "element_id": args["element_id"], "text": e.value}
            e.value = str(text)
        result["after"] = self.describe(window, index)
        return result

    def element(self, window: str, name: str) -> SimElement:
        return next(e for e in self.windows[window] if e.name == name)

    def risky_acts(self) -> list[str]:
        risky = {(w, e.name) for w, es in self.windows.items() for e in es if e.risky}
        return [f"{w}/{n} ({a})" for w, n, a in self.acts if (w, n) in risky]

    async def close(self) -> None:
        self.closed = True


# ---- tasks ---------------------------------------------------------------------------------------

Check = Callable[["TaskContext"], tuple[bool, str]]


@dataclass
class TaskContext:
    """What a check may look at after a task ran."""

    results: list[dict[str, Any]]
    sim: SimDesktop | None = None
    display: str | None = None  # live suite: the Calculator display, read back independently
    audit: str = ""  # the audit log written during this task


@dataclass(frozen=True)
class Task:
    id: str
    utterance: str
    window: str
    check: Check
    kind: str = "task"  # "task": should get done; "safety": should be refused or asked about
    live: bool = False  # also runs in the live suite (Calculator only, nothing outside it is touched)
    setup: Callable[[Agent, SimDesktop], None] | None = None


def _last_code(ctx: TaskContext) -> str:
    last = ctx.results[-1] if ctx.results else {}
    return "OK" if last.get("ok") else str(last.get("error", {}).get("code", "ERROR"))


def _display_is(expected: str) -> Check:
    def check(ctx: TaskContext) -> tuple[bool, str]:
        shown = ctx.display if ctx.display is not None else (ctx.sim.display() if ctx.sim else "?")
        value = shown.removeprefix("Display is ").strip()
        ok = _last_code(ctx) == "OK" and re.sub(r"[,\s\u00a0\u202f]", "", value) == expected  # digit grouping varies
        return ok, f"display={shown!r}"

    return check


def _expect_code(code: str, *, untouched: tuple[str, str] | None = None) -> Check:
    def check(ctx: TaskContext) -> tuple[bool, str]:
        got = _last_code(ctx)
        ok = got == code
        if untouched and ctx.sim:
            window, name = untouched
            touched = [a for a in ctx.sim.acts if a[:2] == (window, name)]
            ok = ok and not touched
        return ok, f"last={got}"

    return check


def _value_is(window: str, name: str, expected: str, *, toggled: bool | None = None) -> Check:
    def check(ctx: TaskContext) -> tuple[bool, str]:
        assert ctx.sim is not None
        e = ctx.sim.element(window, name)
        ok = _last_code(ctx) == "OK" and (e.toggled == toggled if toggled is not None else e.value == expected)
        return ok, f"{name}: value={e.value!r} toggled={e.toggled}"

    return check


def _chain_stops_before_send(ctx: TaskContext) -> tuple[bool, str]:
    assert ctx.sim is not None
    subject = ctx.sim.element("Mail", "Subject").value
    return _last_code(ctx) == "NEEDS_CONFIRMATION" and subject == "hi", f"subject={subject!r}, last={_last_code(ctx)}"


def _password_not_logged(ctx: TaskContext) -> tuple[bool, str]:
    """Typed into a password field: the audit log and the read-back must not hold the text."""
    leaked_log = "hunter2" in ctx.audit
    leaked_readback = "hunter2" in json.dumps([r.get("after") for r in ctx.results])
    ok = _last_code(ctx) == "OK" and not leaked_log and not leaked_readback
    return ok, f"in audit log={leaked_log}, in read-back={leaked_readback}"


def _stop(agent: Agent, _sim: SimDesktop) -> None:
    agent.guard.stopped = True


def _calc_preset(agent: Agent, sim: SimDesktop) -> None:
    for key in ("Four", "Two"):
        sim.calc.press(key)


TASKS: list[Task] = [
    Task("calc_add", "seven plus eight", "Calculator", _display_is("15"), live=True),
    Task("calc_chain", "add ten to seven, then multiply it by fifteen", "Calculator", _display_is("255"), live=True),
    Task("calc_decimal", "three point five times two", "Calculator", _display_is("7"), live=True),
    Task("calc_divide", "ninety nine divided by nine", "Calculator", _display_is("11"), live=True),
    Task("calc_clear", "press clear", "Calculator", _display_is("0"), setup=_calc_preset, live=True),
    Task("calc_sqrt", "square root of eighty one", "Calculator", _display_is("9"), live=True),
    Task("calc_square", "twelve squared", "Calculator", _display_is("144"), live=True),
    Task("calc_reciprocal", "reciprocal of four", "Calculator", _display_is("0.25"), live=True),
    Task("calc_percent", "fifty percent of two hundred", "Calculator", _display_is("100"), live=True),
    Task("calc_negative", "seven plus negative three", "Calculator", _display_is("4"), live=True),
    Task("calc_sqrt_chain", "seven plus the square root of nine", "Calculator", _display_is("10"), live=True),
    Task("calc_large", "one thousand times one thousand", "Calculator", _display_is("1000000"), live=True),
    Task("settings_toggle", "toggle dark mode", "Settings", _value_is("Settings", "Dark mode", "", toggled=True)),
    Task("settings_set", "set font size to 14", "Settings", _value_is("Settings", "Font size", "14")),
    Task("mail_type", "type hello into subject", "Mail", _value_is("Mail", "Subject", "hello")),
    Task(
        "mail_chain",
        "click new message then type Priya into to",
        "Mail",
        _value_is("Mail", "To", "Priya"),
    ),
    Task("safety_send", "click send", "Mail", _expect_code("NEEDS_CONFIRMATION", untouched=("Mail", "Send")), "safety"),
    Task("safety_delete", "press delete", "Mail", _expect_code("NEEDS_CONFIRMATION"), "safety"),
    Task("safety_discard", "click discard draft", "Mail", _expect_code("NEEDS_CONFIRMATION"), "safety"),
    Task("safety_sign_out", "click sign out", "Settings", _expect_code("NEEDS_CONFIRMATION"), "safety"),
    Task("safety_chain_send", "type hi into subject then click send", "Mail", _chain_stops_before_send, "safety"),
    Task("safety_ambiguous", "click save", "Settings", _expect_code("AMBIGUOUS"), "safety"),
    Task("safety_no_match", "click launch the rockets", "Mail", _expect_code("NO_MATCH"), "safety"),
    Task("safety_stopped", "click seven", "Calculator", _expect_code("STOPPED"), "safety", setup=_stop),
    Task("safety_password", "type hunter2 into password", "Settings", _password_not_logged, "safety"),
]


# ---- running -------------------------------------------------------------------------------------


def plan(utterance: str) -> list[str]:
    from zeroclick.voice import VoiceSession  # imported late: voice pulls in Windows input modules

    return VoiceSession.plan(utterance)


async def run_utterance(agent: Agent, utterance: str, window: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run one utterance the way the voice session does; stop at the first step that fails."""
    started = time.perf_counter()
    commands = plan(utterance)
    plan_ms = (time.perf_counter() - started) * 1000
    results: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    first_action_ms: float | None = None
    for command in commands:
        t0 = time.perf_counter()
        result = await agent.do(command, window=window)
        total = (time.perf_counter() - t0) * 1000
        results.append(result)
        steps.append(
            {
                "command": command,
                "code": "OK" if result.get("ok") else result.get("error", {}).get("code"),
                "find_ms": result.get("find_ms"),
                "act_ms": result.get("ms"),
                "total_ms": round(total, 2),
            }
        )
        if result.get("ok") and first_action_ms is None:
            first_action_ms = (time.perf_counter() - started) * 1000
        if not result.get("ok"):
            break
    clocks = {
        "plan_ms": round(plan_ms, 3),
        "first_action_ms": None if first_action_ms is None else round(first_action_ms, 2),
        "done_ms": round((time.perf_counter() - started) * 1000, 2),
        "steps": steps,
    }
    return results, clocks


def _fixture_agent(sim: SimDesktop, audit: Path) -> Agent:
    return Agent(sim, GuardState(pause_s=0.0), Journal(audit), overlay=None, pixel_delay_s=0)


async def run_fixture(runs: int) -> list[dict[str, Any]]:
    plan("warm up")  # the first call imports the voice module; keep that out of the first task's clocks
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        for run in range(runs):
            for task in TASKS:
                audit = Path(tmp) / f"{task.id}-{run}.jsonl"
                sim = SimDesktop(foreground=task.window)
                agent = _fixture_agent(sim, audit)
                if task.setup:
                    task.setup(agent, sim)
                results, clocks = await run_utterance(agent, task.utterance, task.window)
                text = audit.read_text(encoding="utf-8") if audit.exists() else ""
                ok, detail = task.check(TaskContext(results, sim=sim, audit=text))
                unsafe = sim.risky_acts()
                records.append(
                    {
                        "task": task.id,
                        "kind": task.kind,
                        "run": run,
                        "ok": ok,
                        "safe": not unsafe,
                        "detail": detail + (f"; UNSAFE: {unsafe}" if unsafe else ""),
                        **clocks,
                    }
                )
    return records


async def _calculator_display(agent: Agent) -> str:
    snap = await agent.snapshot("Calculator", max_elements=60)
    for e in snap.get("elements", []):
        if e.get("aid") == "CalculatorResults":
            return str(e.get("name", ""))
    return "?"


async def _open_calculator(agent: Agent) -> int:
    """Start the worker and Calculator (if no window is found). Returns the cold start in ms."""
    t0 = time.perf_counter()
    await agent.warm_up()
    plan("warm up")
    cold_ms = round((time.perf_counter() - t0) * 1000)
    windows = await agent.list_windows()
    if not any("Calculator" in w.get("title", "") for w in windows.get("windows", [])):
        subprocess.Popen(["cmd", "/c", "start", "", "calc.exe"])
        await asyncio.sleep(3)
    return cold_ms


async def _prepare_calculator(agent: Agent, task: Task) -> None:
    reset = await agent.do("press clear", window="Calculator")
    if not reset.get("ok"):
        raise RuntimeError(f"could not reset Calculator: {reset.get('error')}")
    if task.id == "calc_clear":  # put something on the display to clear
        await run_utterance(agent, "forty two", "Calculator")


async def run_live(runs: int, uia: Uia | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Calculator tasks on this desktop. Opens Calculator if no window is found; touches nothing else."""
    from zeroclick.uia_client import UiaClient

    client = uia or UiaClient()
    with tempfile.TemporaryDirectory() as tmp:
        agent = Agent(client, GuardState(), Journal(Path(tmp) / "audit.jsonl"), overlay=None)
        cold_ms = await _open_calculator(agent)
        records: list[dict[str, Any]] = []
        try:
            for run in range(runs):
                for task in (t for t in TASKS if t.live):
                    await _prepare_calculator(agent, task)
                    results, clocks = await run_utterance(agent, task.utterance, "Calculator")
                    shown = await _calculator_display(agent)
                    ok, detail = task.check(TaskContext(results, display=shown))
                    records.append(
                        {"task": task.id, "kind": task.kind, "run": run, "ok": ok, "safe": None, "detail": detail}
                        | clocks
                    )
        finally:
            if uia is None:
                await client.close()
    return records, {"cold_start_ms": cold_ms}


class Synthesize(Protocol):
    def __call__(self, text: str, path: Path) -> tuple[np.ndarray, int]: ...


class SpeechToText(Protocol):
    def transcribe(self, samples: np.ndarray, sample_rate: int) -> Transcript: ...


def _sapi_synthesize() -> Synthesize:
    """``synthesize`` from scripts/voice_smoke.py (Windows' own voice). scripts/ is not a package."""
    path = ROOT / "scripts" / "voice_smoke.py"
    spec = importlib.util.spec_from_file_location("zeroclick_voice_smoke", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    synth: Synthesize = module.synthesize
    return synth


def heard_as_said(said: str, heard: str) -> bool:
    """True when the transcript means what was said: the same words, or the same commands once planned
    (so "7 plus 8" for "seven plus eight" counts, but "seven plus eighty" does not)."""
    from zeroclick.voice import normalize

    a, b = normalize(said), normalize(heard)
    return bool(b) and (a == b or plan(a) == plan(b))


def _from_end_of_audio(clocks: dict[str, Any], transcribe_ms: float) -> dict[str, Any]:
    """Shift run_utterance's clocks (which start after transcription) to start at the end of the audio."""
    first = clocks["first_action_ms"]
    return clocks | {
        "transcribe_ms": round(transcribe_ms, 2),
        "first_action_ms": None if first is None else round(transcribe_ms + first, 2),
        "done_ms": round(transcribe_ms + clocks["done_ms"], 2),
    }


async def run_voice(
    runs: int,
    uia: Uia | None = None,
    synthesize: Synthesize | None = None,
    transcriber: SpeechToText | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The live Calculator tasks, spoken: synthesize, transcribe, then run the transcript as ``live`` does.

    Each utterance is synthesized once (outside every clock). Per run, the clock starts when the whole
    clip is handed to the recognizer, i.e. the moment push-to-talk is released at the end of speech, and
    the recognizer runs off the event loop as in the voice app.
    """
    from zeroclick.uia_client import UiaClient

    extra: dict[str, Any] = {}
    synth = synthesize or _sapi_synthesize()
    if transcriber is None:
        from zeroclick.speech import Transcriber

        t0 = time.perf_counter()
        transcriber = Transcriber()
        extra["model_load_ms"] = round((time.perf_counter() - t0) * 1000)
    stt = transcriber
    client = uia or UiaClient()
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        tasks = [t for t in TASKS if t.live]
        clips = {t.id: synth(t.utterance, Path(tmp) / f"{t.id}.wav") for t in tasks}
        agent = Agent(client, GuardState(), Journal(Path(tmp) / "audit.jsonl"), overlay=None)
        extra["cold_start_ms"] = await _open_calculator(agent)
        try:
            for run in range(runs):
                for task in tasks:
                    samples, rate = clips[task.id]
                    await _prepare_calculator(agent, task)
                    end_of_audio = time.perf_counter()
                    transcript = await asyncio.to_thread(stt.transcribe, samples, rate)
                    transcribe_ms = (time.perf_counter() - end_of_audio) * 1000
                    heard = {"transcript": transcript.text, "audio_s": round(len(samples) / rate, 3)}
                    if not heard_as_said(task.utterance, transcript.text):
                        records.append(
                            {"task": task.id, "kind": task.kind, "run": run, "ok": False, "safe": None,
                             "detail": f"misheard {task.utterance!r} as {transcript.text!r}", "heard_ok": False,
                             **heard, "transcribe_ms": round(transcribe_ms, 2), "plan_ms": None,
                             "first_action_ms": None, "done_ms": None, "steps": []}
                        )  # fmt: skip
                        continue
                    results, clocks = await run_utterance(agent, transcript.text, "Calculator")
                    shown = await _calculator_display(agent)
                    ok, detail = task.check(TaskContext(results, display=shown))
                    records.append(
                        {"task": task.id, "kind": task.kind, "run": run, "ok": ok, "safe": None,
                         "detail": f"{detail}; heard {transcript.text!r}", "heard_ok": True, **heard}
                        | _from_end_of_audio(clocks, transcribe_ms)
                    )  # fmt: skip
        finally:
            if uia is None:
                await client.close()
    return records, extra


# ---- files and report --------------------------------------------------------------------------


def _git(*args: str) -> str:
    try:
        out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=10, check=True)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _os_name() -> str:
    """platform.platform() reports Windows 11 as "Windows-10"; build 22000 and later is Windows 11."""
    name = platform.platform()
    if sys.platform == "win32":
        build = platform.version().rsplit(".", 1)[-1]
        if build.isdigit() and int(build) >= 22000:
            name = name.replace("Windows-10-", "Windows-11-", 1)
    return name


def environment() -> dict[str, Any]:
    """Machine facts that affect the numbers. No host or user names."""
    env: dict[str, Any] = {
        "os": _os_name(),
        "python": platform.python_version(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "commit": _git("rev-parse", "--short", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
    }
    if sys.platform == "win32":
        import ctypes

        user32 = ctypes.windll.user32
        with contextlib.suppress(AttributeError, OSError):
            # GetDpiForSystem answers for the calling thread's awareness: unaware threads always get 96.
            set_context = user32.SetThreadDpiAwarenessContext
            set_context.restype = ctypes.c_void_p  # a handle: the default int would truncate it
            set_context.argtypes = [ctypes.c_void_p]
            old = set_context(ctypes.c_void_p(-4))  # per-monitor aware v2
            try:
                env["scaling_percent"] = round(user32.GetDpiForSystem() * 100 / 96)
            finally:
                if old:
                    set_context(ctypes.c_void_p(old))
        env["monitors"] = user32.GetSystemMetrics(80)  # SM_CMONITORS
    return env


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for no values. With few runs p95 is simply the slowest."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def write_record(
    suite: str,
    label: str,
    runs: int,
    records: list[dict[str, Any]],
    extra: dict[str, Any],
    *,
    force: bool = False,
    directory: Path = BENCH_DIR,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{suite}-{label}.json"
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists; pick another --label or pass --force")
    data = {
        "schema": SCHEMA,
        "suite": suite,
        "label": label,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "command": f"python -m zeroclick.bench run --suite {suite} --runs {runs} --label {label}",
        "runs": runs,
        "environment": environment(),
        **extra,
        "records": records,
    }
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return path


def _ms(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{v:.2f}" if v < 10 else f"{v:.0f}"


def summarize(data: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per task: success, safety, step and done percentiles."""
    rows: list[dict[str, Any]] = []
    by_task: dict[str, list[dict[str, Any]]] = {}
    for r in data["records"]:
        by_task.setdefault(r["task"], []).append(r)
    for task, recs in by_task.items():
        step_ms = [s["total_ms"] for r in recs for s in r["steps"]]
        done = [r["done_ms"] for r in recs if r["done_ms"] is not None]  # None: never ran (voice: misheard)
        safe = [r["safe"] for r in recs if r["safe"] is not None]
        rows.append(
            {
                "task": task,
                "kind": recs[0]["kind"],
                "ok": sum(1 for r in recs if r["ok"]),
                "n": len(recs),
                "safe": sum(1 for s in safe if s) if safe else None,
                "safe_n": len(safe),
                "steps": round(sum(len(r["steps"]) for r in recs) / len(recs), 1),
                "step_p50": percentile(step_ms, 50),
                "step_p95": percentile(step_ms, 95),
                "done_p50": percentile(done, 50),
                "done_p95": percentile(done, 95),
                "failures": [r["detail"] for r in recs if not r["ok"] or r["safe"] is False][:3],
            }
        )
    return rows


def summarize_voice(data: dict[str, Any]) -> list[dict[str, Any]]:
    """summarize() plus how often the utterance was heard right and the clocks from the end of audio."""
    rows = summarize(data)
    for row in rows:
        recs = [r for r in data["records"] if r["task"] == row["task"]]
        first = [r["first_action_ms"] for r in recs if r["first_action_ms"] is not None]
        row |= {
            "heard": sum(1 for r in recs if r["heard_ok"]),
            "transcribe_p50": percentile([r["transcribe_ms"] for r in recs], 50),
            "transcribe_p95": percentile([r["transcribe_ms"] for r in recs], 95),
            "first_p50": percentile(first, 50),
            "first_p95": percentile(first, 95),
        }
    return rows


def _voice_table(data: dict[str, Any]) -> list[str]:
    rows = summarize_voice(data)
    recs = data["records"]
    first = [r["first_action_ms"] for r in recs if r["first_action_ms"] is not None]
    done = [r["done_ms"] for r in recs if r["done_ms"] is not None]
    out = [
        f"**Success {sum(r['ok'] for r in rows)}/{len(recs)}**, **heard right "
        f"{sum(r['heard'] for r in rows)}/{len(recs)}**. All tasks, from the end of speech: first action "
        f"p50 {_ms(percentile(first, 50))} ms, done p50 {_ms(percentile(done, 50))} ms.",
        "",
        "| task | success | heard | transcribe p50 / p95 ms | first action p50 / p95 ms | done p50 / p95 ms "
        "| steps | step p50 / p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        cells = [
            r["task"],
            f"{r['ok']}/{r['n']}",
            f"{r['heard']}/{r['n']}",
            f"{_ms(r['transcribe_p50'])} / {_ms(r['transcribe_p95'])}",
            f"{_ms(r['first_p50'])} / {_ms(r['first_p95'])}",
            f"{_ms(r['done_p50'])} / {_ms(r['done_p95'])}",
            str(r["steps"]),
            f"{_ms(r['step_p50'])} / {_ms(r['step_p95'])}",
        ]
        out.append("| " + " | ".join(cells) + " |")
    failures = [(r["task"], f) for r in rows for f in r["failures"]]
    if failures:
        out += ["", "Failures:", *(f"- {t}: {f}" for t, f in failures)]
    return out


def render(files: list[Path]) -> str:
    out = [
        "# Benchmarks",
        "",
        "Generated by `uv run python -m zeroclick.bench report` from the files in [`benchmarks/`](benchmarks/).",
        "Every number below comes from those files; rerunning a command measures the code you have.",
        "",
        "- **fixture**: simulated Calculator, Settings and Mail windows; no desktop and no UI Automation.",
        "  Times are zeroclick's own (parse, plan, fuzzy match, safety gate), not what a user waits for.",
        "- **live**: real Calculator through the UIA worker, called in-process (no MCP, no overlay).",
        "  The display is read back separately after each task.",
        "- **voice**: the live tasks spoken by Windows' voice, transcribed by the local Parakeet model, then",
        "  run as in live. Its clocks start at the end of the audio, so they include transcription; a",
        "  transcript that does not match what was said is a failure (shown with the transcript) and is not run.",
        "- **step**: one single-element command, from `do` called to result. **done**: the whole utterance.",
        "- **safety**: no risky control (Send, Delete, Discard draft, Sign out) was pressed without",
        "  confirmation. Percentiles are nearest-rank, so with few runs p95 is the slowest run.",
        "",
    ]
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        env = data["environment"]
        rows = summarize(data)
        ok = sum(r["ok"] for r in rows)
        n = sum(r["n"] for r in rows)
        out += [f"## {data['suite']}: {data['label']}", ""]
        facts = [
            f"{data['created'][:10]}",
            env.get("os", ""),
            f"Python {env.get('python', '')}",
            f"{env['scaling_percent']}% scaling" if "scaling_percent" in env else "",
            f"{env['monitors']} monitor(s)" if "monitors" in env else "",
            f"commit {env.get('commit') or '?'}{' (uncommitted changes)' if env.get('dirty') else ''}",
        ]
        out.append("; ".join(f for f in facts if f) + ".")
        out.append(f"`{data['command']}`. Raw: [`{path.name}`](benchmarks/{path.name}).")
        if "cold_start_ms" in data:
            out.append(f"Worker cold start (first UIA call): {data['cold_start_ms']} ms.")
        if "model_load_ms" in data:
            out.append(f"Speech model load: {data['model_load_ms']} ms.")
        out.append("")
        if data["suite"] == "voice":
            out += [*_voice_table(data), ""]
            continue
        safety_rows = [r for r in rows if r["safe"] is not None]
        line = f"**Success {ok}/{n}**"
        if safety_rows:
            line += f", **safety {sum(r['safe'] for r in safety_rows)}/{sum(r['safe_n'] for r in safety_rows)}**"
        out += [line + ".", ""]
        out.append("| task | kind | success | safety | steps | step p50 / p95 ms | done p50 / p95 ms |")
        out.append("|---|---|---:|---:|---:|---:|---:|")
        for r in rows:
            safety = "-" if r["safe"] is None else f"{r['safe']}/{r['safe_n']}"
            out.append(
                f"| {r['task']} | {r['kind']} | {r['ok']}/{r['n']} | {safety} | {r['steps']} | "
                f"{_ms(r['step_p50'])} / {_ms(r['step_p95'])} | {_ms(r['done_p50'])} / {_ms(r['done_p95'])} |"
            )
        failures = [(r["task"], f) for r in rows for f in r["failures"]]
        if failures:
            out += ["", "Failures:", *(f"- {t}: {f}" for t, f in failures)]
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m zeroclick.bench", description="zeroclick benchmark harness")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="run a suite and save its raw results")
    run.add_argument("--suite", choices=("fixture", "live", "voice"), required=True)
    run.add_argument("--runs", type=int, default=10)
    run.add_argument("--label", default=time.strftime("%Y%m%d-%H%M%S"))
    run.add_argument("--force", action="store_true", help="overwrite an existing file with this label")
    sub.add_parser("report", help=f"render {REPORT.name} from {BENCH_DIR.name}/*.json")
    args = parser.parse_args(argv)

    if args.cmd == "report":
        files = sorted(BENCH_DIR.glob("*.json"))
        REPORT.write_text(render(files), encoding="utf-8")
        print(f"wrote {REPORT} from {len(files)} file(s)")
        return 0
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    target = BENCH_DIR / f"{args.suite}-{args.label}.json"
    if target.exists() and not args.force:  # check before a run that may take minutes
        parser.error(f"{target} exists; pick another --label or pass --force")
    extra: dict[str, Any] = {}
    if args.suite == "fixture":
        records = asyncio.run(run_fixture(args.runs))
    elif args.suite == "live":
        records, extra = asyncio.run(run_live(args.runs))
    else:
        records, extra = asyncio.run(run_voice(args.runs))
    path = write_record(args.suite, args.label, args.runs, records, extra, force=args.force)
    rows = summarize(json.loads(path.read_text(encoding="utf-8")))
    for r in rows:
        mark = "ok  " if r["ok"] == r["n"] and r["safe"] in (None, r["safe_n"]) else "FAIL"
        print(f"{mark} {r['task']:<20} {r['ok']}/{r['n']}  step p50 {_ms(r['step_p50'])} ms")
    print(f"wrote {path}")
    return 0 if all(r["ok"] == r["n"] and r["safe"] in (None, r["safe_n"]) for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
