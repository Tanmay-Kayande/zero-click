"""Live voice smoke test without a microphone: Windows' own voice speaks commands into WAV
files, the local Parakeet model transcribes them, and VoiceSession drives the real Calculator.

Usage: uv run python scripts/voice_smoke.py
Writes WAVs only to a temp folder and deletes them. Nothing is sent over the network.
"""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import comtypes.client
import numpy as np

from zeroclick import wininput
from zeroclick.agent import Agent
from zeroclick.guard import GuardState
from zeroclick.journal import Journal
from zeroclick.overlay import OverlayClient
from zeroclick.say import SapiSpeaker, SayGate
from zeroclick.speech import Transcriber
from zeroclick.uia_client import UiaClient
from zeroclick.voice import VoiceSession

SSFM_CREATE_FOR_WRITE = 3
SAPI_16KHZ_16BIT_MONO = 18


def synthesize(text: str, path: Path) -> tuple[np.ndarray, int]:
    stream = comtypes.client.CreateObject("SAPI.SpFileStream")
    fmt = comtypes.client.CreateObject("SAPI.SpAudioFormat")
    fmt.Type = SAPI_16KHZ_16BIT_MONO
    stream.Format = fmt
    stream.Open(str(path), SSFM_CREATE_FOR_WRITE)
    voice = comtypes.client.CreateObject("SAPI.SpVoice")
    voice.AudioOutputStream = stream
    voice.Speak(text)
    stream.Close()
    with wave.open(str(path)) as w:
        rate = w.getframerate()
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    return audio, rate


async def main() -> None:
    wininput.set_dpi_aware()
    subprocess.Popen(["cmd", "/c", "start", "", "calc.exe"])
    t = time.perf_counter()
    transcriber = Transcriber()
    print(f"model load {round((time.perf_counter() - t) * 1000)} ms")
    overlay = OverlayClient()
    uia = UiaClient()
    agent = Agent(uia, GuardState(pause_s=0.0), Journal(None), overlay)
    await agent.warm_up()
    await overlay.start()
    await asyncio.sleep(2)

    spoken: list[str] = []

    class Recording(SapiSpeaker):
        def speak(self, text: str) -> None:
            spoken.append(text)
            super().speak(text)

    session = VoiceSession(agent, SayGate(Recording(), "terse"), lambda _t: None, window="Calculator")
    # (spoken phrase, expected Calculator display afterwards); the first phrases come from a live session
    cases = [
        ("Click clear.", None),
        ("Okay, do ten plus seven.", "17"),
        ("Click clear.", None),
        ("seventeen.", "17"),
        ("Click clear.", None),
        (
            "Add ten to seven, then multiply it by fifteen, then add seven to it again "
            "and then divide everything with seventy nine.",
            "3.316455696202532",
        ),
        ("Click clear.", None),
        ("Click seven.", None),
        ("Click plus.", None),
        ("Click eight.", None),
        ("Equal to.", "15"),
    ]
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, (command, expected) in enumerate(cases):
            audio, rate = synthesize(command, Path(tmp) / f"{i}.wav")
            transcript = transcriber.transcribe(audio, rate)
            t = time.perf_counter()
            out = await session.handle(transcript, time.monotonic())
            act_ms = round((time.perf_counter() - t) * 1000)
            shown = None
            if expected is not None:
                snap = await agent.snapshot("Calculator")
                shown = next((e["name"] for e in snap["elements"] if "Display is" in (e.get("name") or "")), None)
            ok = out["outcome"] == "acted" and (expected is None or shown == f"Display is {expected}")
            rows.append(ok)
            steps_n = len(out.get("steps") or [1])
            print(
                f"{'PASS' if ok else 'FAIL'} heard {transcript.text[:48]!r:52} stt {transcript.decode_ms:4} ms"
                f"  {steps_n:2} steps {act_ms:5} ms  {out['outcome']}" + (f"  [{shown}]" if shown else ""),
                flush=True,
            )
        snap = await agent.snapshot("Calculator")

        # "what is this" with the pointer over the display element (pointer history stand-in)
        target = next(e for e in snap["elements"] if "Display is" in (e.get("name") or ""))
        r = target["rect"]
        session.pointer = lambda _t: ((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
        audio, rate = synthesize("What is this?", Path(tmp) / "what.wav")
        transcript = transcriber.transcribe(audio, rate)
        out = await session.handle(transcript, time.monotonic())
        print(f"'What is this?' heard {transcript.text!r} -> {out['outcome']} said {out.get('said')!r}")
    print("spoken by agent:", spoken)
    ok = all(rows)
    print("RESULT:", "PASS" if ok else "FAIL")
    await asyncio.sleep(2)
    await uia.close()
    await overlay.close()


if __name__ == "__main__":
    asyncio.run(main())
