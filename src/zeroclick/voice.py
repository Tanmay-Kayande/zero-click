"""Push-to-talk voice front end: local speech recognition into the fast path, quiet spoken feedback.

Hold F8 and speak a command ("click seven", "toggle dark mode", "click this", "what is this").
Hold F9 and speak to dictate into the focused field. Press Esc twice to stop the agent.
Run with ``uv run zeroclick-voice``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from zeroclick import clipboard, dictation, steps, wininput
from zeroclick.agent import Agent
from zeroclick.say import SayGate
from zeroclick.speech import Transcript

log = logging.getLogger(__name__)

VK_F8, VK_F9 = 0x77, 0x78
MIN_AUDIO_S = 0.25
_YES = re.compile(r"^(?:yes|yeah|yep|confirm|do it|go ahead|sure|okay|ok)\b")
_NO = re.compile(r"^(?:no|nope|cancel|don't|do not|never mind|nevermind)\b")
_WHAT = re.compile(r"^(?:what's|what is|whats|read)\s+(?:this|that|it)\b")
_ORDINALS = {
    "first": 0, "one": 0, "1": 0, "second": 1, "two": 1, "2": 1,
    "third": 2, "three": 2, "3": 2, "fourth": 3, "four": 3, "4": 3,
}  # fmt: skip
_ORDINAL_NAMES = ("first", "second", "third", "fourth", "fifth")
DEICTIC_WORDS = frozenset({"this", "that", "here", "there", "it"})
_MUTE = re.compile(r"^(?:mute|be quiet|quiet|silent mode|stop talking)\b")
_UNMUTE = re.compile(r"^(?:unmute|talk to me|speak up)\b")


def normalize(text: str) -> str:
    return re.sub(r"[^\w' ]+", " ", text.lower()).strip()


@dataclass
class VoiceSession:
    """Routes one transcript to the agent and decides what, if anything, to say back."""

    agent: Agent
    gate: SayGate
    pointer: Callable[[float], tuple[int, int] | None]
    pending_confirm: dict[str, Any] | None = None
    pending_choice: list[dict[str, Any]] = field(default_factory=list)
    pending_action: str = "auto"
    pending_text: str | None = None
    window: str | None = None  # None: the foreground window, i.e. the app the user is looking at

    def deictic_point(self, transcript: Transcript, t0: float) -> tuple[int, int] | None:
        """Where the user's pointer was when they said 'this' (or 'that', 'here'...)."""
        for word in transcript.words:
            if word.text in DEICTIC_WORDS:
                return self.pointer(t0 + word.start)
        return None

    async def handle(self, transcript: Transcript, t0: float) -> dict[str, Any]:
        started = time.monotonic()
        text = normalize(transcript.text)
        if not text:
            return {"heard": "", "outcome": "ignored"}

        if _MUTE.match(text):
            self.gate.verbosity = "silent"
            return {"heard": text, "outcome": "muted"}
        if _UNMUTE.match(text):
            self.gate.verbosity = "terse"
            self.gate.say("Okay.", "result")
            return {"heard": text, "outcome": "unmuted"}
        if text in ("resume", "continue", "carry on"):
            self.agent.resume()
            self.gate.say("Resumed.", "result")
            return {"heard": text, "outcome": "resumed"}
        if text in ("undo", "undo that", "undo it"):
            return self._report(text, await self.agent.undo(), started)

        if self.pending_confirm is not None:
            pending, self.pending_confirm = self.pending_confirm, None
            if _YES.match(text):
                result = await self.agent.act(
                    pending["element_id"], pending["action"], pending.get("text"), confirm=True, source="voice"
                )
                return self._report(text, result, started)
            if _NO.match(text):
                self.gate.say("Cancelled.", "result")
                return {"heard": text, "outcome": "cancelled"}

        if self.pending_choice:
            choice, self.pending_choice = self.pending_choice, []
            index = next((_ORDINALS[w] for w in text.split() if w in _ORDINALS), None)
            if index is not None and index < len(choice):
                result = await self.agent.act(choice[index]["id"], self.pending_action, self.pending_text)
                return self._report(text, result, started)

        if not _WHAT.match(text):
            plan = self.plan(transcript.text)
            if len(plan) > 1 or plan[0] != transcript.text:
                return await self._run_steps(text, plan, started)

        point = self.deictic_point(transcript, t0)
        if _WHAT.match(text):
            found = await self.agent.element_at(point)
            if not found.get("ok"):
                return self._report(text, found, started)
            element = found["element"]
            spoken = element.get("name") or element.get("type", "something unnamed")
            if element.get("value"):
                spoken += f", {element['value']}"
            self.gate.say(spoken, "result")
            return {"heard": text, "outcome": "read", "said": spoken}

        result = await self.agent.do(transcript.text, window=self.window, point=point)
        return self._report(text, result, started)

    @staticmethod
    def plan(utterance: str) -> list[str]:
        """Single-element commands for an utterance: arithmetic becomes button presses, 'then' splits steps.
        Returns [utterance] unchanged when there is nothing to expand."""
        whole = steps.arithmetic_keys(utterance)
        if whole is not None:
            return [f"click {key}" for key in whole]
        parts = steps.split_steps(utterance)
        if len(parts) <= 1:
            return [utterance]
        commands: list[str] = []
        for part in parts:
            keys = steps.arithmetic_keys(part)
            commands.extend([f"click {key}" for key in keys] if keys is not None else [part])
        return commands

    async def _run_steps(self, heard: str, commands: list[str], started: float) -> dict[str, Any]:
        """Run commands in order; stop at the first one that fails (or needs confirmation)."""
        result: dict[str, Any] = {}
        for i, command in enumerate(commands):
            result = await self.agent.do(command, window=self.window)
            if not result.get("ok"):
                outcome = self._report(heard, result, started)
                return {**outcome, "steps": commands, "failed_step": i + 1, "failed_command": command}
        outcome = self._report(heard, result, started)
        return {**outcome, "steps": commands}

    def _report(self, heard: str, result: dict[str, Any], started: float) -> dict[str, Any]:
        task_s = time.monotonic() - started
        if result.get("ok"):
            self.gate.say("Done.", "done", task_s)
            return {"heard": heard, "outcome": "acted", "result": result}
        err = result.get("error", {})
        code = err.get("code", "ERROR")
        element = result.get("element") or {}
        name = element.get("name") or "that"
        if code == "NEEDS_CONFIRMATION":
            self.pending_confirm = {
                "element_id": element.get("id"),
                "action": result.get("action", "auto"),
                "text": (result.get("parsed") or {}).get("text"),
            }
            self.gate.say(f"{name}? Say yes to confirm.", "confirm")
        elif code == "AMBIGUOUS":
            self.pending_choice = result.get("candidates", [])[:5]
            parsed = result.get("parsed") or {}
            verb = parsed.get("verb", "auto")
            self.pending_action = "set_value" if verb == "type" else verb
            self.pending_text = parsed.get("text")
            options = ", or ".join(
                f"{_ORDINAL_NAMES[i]}, {c.get('name') or c.get('type')}" for i, c in enumerate(self.pending_choice)
            )
            self.gate.say(f"Which one? {options}.", "question")
        elif code == "NO_MATCH":
            target = (result.get("parsed") or {}).get("target", "that")
            self.gate.say(f"I couldn't find {target}.", "error")
        elif code == "DISABLED":
            self.gate.say(f"{name} is disabled.", "error")
        elif code == "NEGATED":
            self.gate.say("Okay, I didn't.", "result")
        elif code == "STOPPED":
            self.gate.say("I'm stopped. Say resume to continue.", "error")
        elif code == "PAUSED":
            self.gate.say("You're using the mouse. Try again.", "error")
        else:
            self.gate.say("That didn't work.", "error")
        return {"heard": heard, "outcome": code, "result": result}


class VoiceApp:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.paste_lock = asyncio.Lock()  # one paste at a time, so a clipboard restore never clobbers the next
        self.tasks: set[asyncio.Task[None]] = set()

    def _post(self, mode: str) -> Callable[[bool], None]:
        def callback(pressed: bool) -> None:  # runs on the hook thread: hand over and return at once
            if self.loop is not None:
                self.loop.call_soon_threadsafe(self.queue.put_nowait, (mode, pressed))

        return callback

    async def run(self) -> None:
        from zeroclick.guard import Guard
        from zeroclick.journal import Journal
        from zeroclick.overlay import OverlayClient
        from zeroclick.say import SapiSpeaker
        from zeroclick.server import default_log_path
        from zeroclick.speech import Recorder, Transcriber
        from zeroclick.uia_client import UiaClient

        wininput.set_dpi_aware()
        self.loop = asyncio.get_running_loop()
        print("Loading speech model...", flush=True)
        transcriber = await asyncio.to_thread(Transcriber)
        guard = Guard(hotkeys={VK_F8: self._post("command"), VK_F9: self._post("dictate")})
        guard.start()
        if not guard.active:
            print("Could not install keyboard hooks; exiting.", file=sys.stderr)
            return
        overlay = OverlayClient()
        journal = Journal(default_log_path())
        agent = Agent(UiaClient(), guard.state, journal, overlay)
        await agent.warm_up()
        await overlay.start()
        gate = SayGate(SapiSpeaker())
        session = VoiceSession(agent, gate, guard.state.position_at)
        recorder = Recorder()
        mode: str | None = None
        print("Ready. Hold F8 and speak a command; hold F9 to dictate; Esc Esc stops; Ctrl+C quits.", flush=True)
        try:
            while True:
                event, pressed = await self.queue.get()
                if pressed:
                    if mode is None:
                        gate.new_turn()  # barge-in: stop talking the moment the user starts
                        recorder.start()
                        mode = event
                    continue
                if event != mode:
                    continue
                audio = recorder.stop()
                started_at, rate, mode = recorder.started_at, recorder.sample_rate, None
                if len(audio) / rate < MIN_AUDIO_S:
                    continue
                transcript = await asyncio.to_thread(transcriber.transcribe, audio, rate)
                print(f"heard ({transcript.decode_ms} ms): {transcript.text!r}", flush=True)
                if event == "dictate":  # pasting waits ~1 s; don't block the next recording on it
                    task = asyncio.create_task(self._dictate(transcript, agent, journal))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                    continue
                outcome = await session.handle(transcript, started_at)
                print(f"  -> {outcome.get('outcome')} {_summary(outcome)}", flush=True)
        finally:
            guard.stop()
            await agent.uia.close()
            await overlay.close()

    async def _dictate(self, transcript: Transcript, agent: Agent, journal: Any) -> None:
        if agent.guard.stopped:  # the mouse pause doesn't apply: the user is dictating on purpose
            print("  -> not typed: stopped (Esc Esc); say 'resume' with F8 first", flush=True)
            return
        if not transcript.text:
            return
        edit = dictation.parse_edit(transcript.text)
        if edit is not None:
            try:
                async with self.paste_lock:  # after any paste still in flight
                    await asyncio.to_thread(wininput.press_chords, edit.chords)
            except wininput.InputBlocked as exc:
                print(f"  -> edit not done: {exc}", flush=True)
                return
            print(f"  -> edit: {edit.name}", flush=True)
            journal.record("dictate_edit", command=edit.name)
            return
        text = dictation.format_text(transcript.text)
        if not text.endswith("\n"):
            text += " "
        try:
            async with self.paste_lock:
                restored = await asyncio.to_thread(clipboard.paste_text, text)
        except (wininput.InputBlocked, clipboard.ClipboardBusy) as exc:
            print(f"  -> not typed: {exc}", flush=True)
            return
        if not restored:
            print(
                "  -> note: your clipboard also held rich text, an image or files; only its plain text was restored",
                flush=True,
            )
        journal.record("dictate", chars=len(transcript.text))  # length only: dictated text stays private


def _summary(outcome: dict[str, Any]) -> str:
    result = outcome.get("result") or {}
    if outcome.get("steps"):
        names = [c.removeprefix("click ") for c in outcome["steps"]]
        done = outcome.get("failed_step", len(names) + 1) - 1
        failed = (
            f", failed at step {outcome['failed_step']} ({outcome['failed_command']!r})"
            if "failed_step" in outcome
            else ""
        )
        return f"{done}/{len(names)} steps: {' '.join(names)}{failed}"
    element = result.get("element") or {}
    if outcome.get("said"):
        return f"said {outcome['said']!r}"
    if element:
        return f"{element.get('name')!r} in {result.get('total_ms', result.get('ms'))} ms"
    return str((result.get("error") or {}).get("message", ""))


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(VoiceApp().run())


if __name__ == "__main__":
    main()
