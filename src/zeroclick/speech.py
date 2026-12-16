"""Local speech-to-text with Parakeet (sherpa-onnx) and push-to-talk recording. Audio never leaves the machine."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

DEFAULT_MODEL_DIR = (
    Path(__file__).resolve().parents[2] / "models" / "sherpa-onnx-nemo-parakeet_tdt_transducer_110m-en-36000-int8"
)
_PUNCT = re.compile(r"[^\w']+")


@dataclass(frozen=True)
class Word:
    text: str  # lower-case, punctuation stripped
    start: float  # seconds from the start of the clip


@dataclass(frozen=True)
class Transcript:
    text: str
    words: list[Word]
    audio_s: float
    decode_ms: int


def words_from_tokens(tokens: list[str], timestamps: list[float]) -> list[Word]:
    """Group sub-word tokens into words. A token starting with a space begins a new word."""
    words: list[Word] = []
    current, start = "", 0.0
    for token, ts in zip(tokens, timestamps, strict=False):
        if token.startswith(" ") or not current:
            if current:
                cleaned = _PUNCT.sub("", current).lower()
                if cleaned:
                    words.append(Word(cleaned, start))
            current, start = token.strip(), ts
        else:
            current += token
    cleaned = _PUNCT.sub("", current).lower()
    if cleaned:
        words.append(Word(cleaned, start))
    return words


class Transcriber:
    def __init__(self, model_dir: Path = DEFAULT_MODEL_DIR, threads: int = 4) -> None:
        import sherpa_onnx

        if not (model_dir / "tokens.txt").exists():
            raise FileNotFoundError(f"speech model not found in {model_dir}; see README for the download")
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.int8.onnx"),
            joiner=str(model_dir / "joiner.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            model_type="nemo_transducer",
            num_threads=threads,
        )

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> Transcript:
        started = time.perf_counter()
        stream = self._recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples.astype(np.float32))
        self._recognizer.decode_stream(stream)
        result = stream.result
        return Transcript(
            text=result.text.strip(),
            words=words_from_tokens(list(result.tokens), list(result.timestamps)),
            audio_s=len(samples) / sample_rate,
            decode_ms=round((time.perf_counter() - started) * 1000),
        )


class Recorder:
    """Records from the default microphone between start() and stop(). Nothing is written to disk."""

    def __init__(self, max_seconds: float = 30.0) -> None:
        self.max_seconds = max_seconds
        self._chunks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._stream: Any = None
        self.sample_rate = 16000
        self.started_at = 0.0  # time.monotonic() of the first sample

    def start(self) -> None:
        import sounddevice as sd

        if self._stream is not None:
            return
        device = sd.query_devices(kind="input")
        self.sample_rate = int(device["default_samplerate"])
        with self._lock:
            self._chunks = []
        limit = int(self.max_seconds * self.sample_rate)

        def callback(indata: np.ndarray, frames: int, _time: Any, _status: Any) -> None:
            with self._lock:
                if sum(len(c) for c in self._chunks) < limit:
                    self._chunks.append(indata[:, 0].copy())

        self._stream = sd.InputStream(samplerate=self.sample_rate, channels=1, dtype="float32", callback=callback)
        self.started_at = time.monotonic()
        self._stream.start()

    def stop(self) -> np.ndarray:
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.stop()
            stream.close()
        with self._lock:
            chunks, self._chunks = self._chunks, []
        return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
