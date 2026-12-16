"""Async client for the UIA worker process: one request at a time, per-call timeouts, restart on hang."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any, Protocol

from zeroclick.protocol import Request, WorkerError, decode_response

log = logging.getLogger(__name__)

DEFAULT_TIMEOUTS = {"snapshot": 10.0, "act": 6.0}
FALLBACK_TIMEOUT = 4.0


class Uia(Protocol):
    """What the server needs from the UIA layer; tests substitute a fake."""

    async def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any: ...

    async def close(self) -> None: ...


class UiaClient:
    def __init__(self, python: str = sys.executable, timeouts: dict[str, float] | None = None) -> None:
        self._python = python
        self._timeouts = {**DEFAULT_TIMEOUTS, **(timeouts or {})}
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        self.restarts = 0

    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            self._proc = await asyncio.create_subprocess_exec(
                self._python,
                "-m",
                "zeroclick.worker",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=None,  # inherit: worker diagnostics go to our stderr, never to MCP stdout
                limit=16 * 1024 * 1024,  # snapshot lines can exceed asyncio's 64 KiB default
            )
        return self._proc

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                log.warning("UIA worker did not exit after kill")

    async def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        timeout = self._timeouts.get(cmd, FALLBACK_TIMEOUT)
        async with self._lock:
            proc = await self._ensure()
            assert proc.stdin is not None and proc.stdout is not None
            self._next_id += 1
            req = Request(self._next_id, cmd, args or {})
            try:
                proc.stdin.write(req.encode())
                await proc.stdin.drain()
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
            except TimeoutError:
                self.restarts += 1
                await self._kill()
                raise WorkerError(
                    "WORKER_TIMEOUT",
                    f"UIA did not answer {cmd!r} within {timeout:.0f}s (the app may be hung); worker restarted, "
                    "earlier element ids are now stale",
                ) from None
            except (BrokenPipeError, ConnectionResetError) as exc:
                await self._kill()
                raise WorkerError("WORKER_DIED", f"UIA worker exited: {exc}") from exc
            if not line:
                await self._kill()
                raise WorkerError("WORKER_DIED", "UIA worker exited unexpectedly")
            return decode_response(line.decode("utf-8"), req.id)

    async def close(self) -> None:
        async with self._lock:
            await self._kill()
