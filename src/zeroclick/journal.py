"""Append-only audit log (JSON lines) and a small undo stack."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
MAX_UNDO = 50


class Journal:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.undo_stack: list[dict[str, Any]] = []
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, event: str, **fields: Any) -> None:
        if self.path is None:
            return
        entry = {"ts": round(time.time(), 3), "event": event, **fields}
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        except OSError:
            log.exception("could not write audit log %s", self.path)

    def push_undo(self, inverse: dict[str, Any]) -> None:
        self.undo_stack.append(inverse)
        del self.undo_stack[:-MAX_UNDO]

    def pop_undo(self) -> dict[str, Any] | None:
        return self.undo_stack.pop() if self.undo_stack else None
