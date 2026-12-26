"""The live smoke test used to pass on minimized windows that exposed only their title bar."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

_spec = importlib.util.spec_from_file_location("smoke", Path(__file__).parents[1] / "scripts" / "smoke.py")
assert _spec is not None and _spec.loader is not None
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)


def snap(actionable: int, **extra: Any) -> dict[str, Any]:
    return {"ok": True, "elements": [{"actions": ["invoke"]}] * actionable + [{"actions": []}], **extra}


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        ({"ok": False, "error": {"code": "NO_WINDOW"}}, "NO_WINDOW"),
        (snap(50, minimized="this window is minimized"), "minimized"),
        (snap(50, sparse="exposes almost no controls"), "almost no controls"),
        (snap(3), "only 3 actionable"),
    ],
)
def test_unreadable_window_is_a_problem(snapshot: dict[str, Any], reason: str) -> None:
    assert reason in smoke.snapshot_problem(snapshot)


def test_readable_window_is_fine() -> None:
    assert smoke.snapshot_problem(snap(10)) is None
