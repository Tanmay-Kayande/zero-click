"""One speech channel with a deterministic gate: the agent stays quiet unless speaking is useful."""

from __future__ import annotations

import logging
from typing import Literal, Protocol

log = logging.getLogger(__name__)

Priority = Literal["ack", "done", "result", "question", "confirm", "error"]
Verbosity = Literal["silent", "terse", "normal", "chatty"]
URGENT: frozenset[str] = frozenset({"question", "confirm", "error"})
LONG_TASK_S = 3.0


class Speaker(Protocol):
    def speak(self, text: str) -> None: ...

    def stop(self) -> None: ...

    def is_speaking(self) -> bool: ...


class SayGate:
    def __init__(self, speaker: Speaker, verbosity: Verbosity = "terse") -> None:
        self.speaker = speaker
        self.verbosity: Verbosity = verbosity
        self._acked = False

    def new_turn(self) -> None:
        """The user started speaking: stop talking at once (barge-in) and reset per-turn limits."""
        self.speaker.stop()
        self._acked = False

    def say(self, text: str, priority: Priority, task_s: float = 0.0) -> bool:
        if not self._allowed(priority, task_s):
            return False
        if priority not in URGENT and self.speaker.is_speaking():
            return False  # never talk over ourselves with something unimportant
        if priority == "ack":
            self._acked = True
        try:
            self.speaker.speak(text)
        except Exception:  # speech output failing must not break the agent
            log.exception("speech output failed")
            return False
        return True

    def _allowed(self, priority: Priority, task_s: float) -> bool:
        if self.verbosity == "silent":
            return priority in ("question", "confirm")  # these need an answer
        if priority == "ack":
            return not self._acked and self.verbosity in ("normal", "chatty")
        if priority == "done":
            return self.verbosity == "chatty" or task_s >= LONG_TASK_S
        return True  # result, question, confirm, error


class SapiSpeaker:
    """Windows' built-in text-to-speech (SAPI) through COM; asynchronous and interruptible."""

    SVSF_ASYNC = 1
    SVSF_PURGE = 2
    RUNNING = 2

    def __init__(self, rate: int = 2) -> None:
        import comtypes.client

        self._voice = comtypes.client.CreateObject("SAPI.SpVoice")
        self._voice.Rate = rate

    def speak(self, text: str) -> None:
        self._voice.Speak(text, self.SVSF_ASYNC | self.SVSF_PURGE)

    def stop(self) -> None:
        self._voice.Speak("", self.SVSF_ASYNC | self.SVSF_PURGE)

    def is_speaking(self) -> bool:
        return bool(self._voice.Status.RunningState == self.RUNNING)
