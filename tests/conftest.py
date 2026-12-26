from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from zeroclick.agent import Agent
from zeroclick.guard import GuardState
from zeroclick.journal import Journal
from zeroclick.protocol import WorkerError


def el(i: int, name: str, type_: str = "Button", actions: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    rect = extra.pop("rect", [10 * i, 0, 10 * i + 10, 10])
    return {"id": f"t.s1.{i}", "name": name, "type": type_, "rect": rect, "actions": actions or [], **extra}


CALC = [
    el(0, "Calculator", "Window", rect=[0, 0, 400, 600]),
    el(1, "Clear entry", actions=["invoke"], aid="clearEntryButton", parent="t.s1.0"),
    el(2, "Clear", actions=["invoke"], aid="clearButton", parent="t.s1.0"),
    el(3, "Clear all memory", actions=["invoke"], aid="ClearMemoryButton", parent="t.s1.0"),
    el(4, "Seven", actions=["invoke"], aid="num7Button", parent="t.s1.0", rect=[100, 100, 150, 150]),
    el(5, "7", "Text", parent="t.s1.4", rect=[110, 110, 140, 140]),
    el(6, "Plus", actions=["invoke"], aid="plusButton", parent="t.s1.0"),
    el(7, "Dark mode", "CheckBox", actions=["toggle"], parent="t.s1.0"),
    el(8, "Search", "Edit", actions=["set_value"], parent="t.s1.0", value="old"),
    el(9, "Password", "Edit", actions=["set_value"], parent="t.s1.0", password=True),
    el(10, "Send", actions=["invoke"], parent="t.s1.0"),
]


class FakeUia:
    def __init__(self, elements: list[dict[str, Any]] | None = None, cursor: tuple[int, int] = (120, 120)) -> None:
        self.elements = copy.deepcopy(elements or CALC)
        self.cursor = cursor
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def _get(self, element_id: str) -> dict[str, Any]:
        for e in self.elements:
            if e["id"] == element_id:
                return e
        raise WorkerError("STALE", f"element {element_id} gone")

    async def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        self.calls.append((cmd, args))
        if cmd == "list_windows":
            return [{"title": "Calculator", "pid": 1, "class": "X"}]
        if cmd == "snapshot":
            return {"snapshot": "t.s1", "window": "Calculator", "elements": copy.deepcopy(self.elements)}
        if cmd == "info":
            return copy.deepcopy(self._get(args["element_id"]))
        if cmd == "element_at":
            x, y = args["x"], args["y"]
            hits = [e for e in self.elements if e["rect"][0] <= x < e["rect"][2] and e["rect"][1] <= y < e["rect"][3]]
            if not hits:
                raise WorkerError("NO_ELEMENT", f"no element at ({x}, {y})")
            smallest = min(hits, key=lambda e: (e["rect"][2] - e["rect"][0]) * (e["rect"][3] - e["rect"][1]))
            return {**copy.deepcopy(smallest), "window": "Calculator"}
        if cmd == "cursor_element":
            return {**copy.deepcopy(self.elements[5]), "window": "Calculator", "cursor": list(self.cursor)}
        if cmd == "act":
            target = self._get(args["element_id"])
            result: dict[str, Any] = {"action": args["action"], "rung": "uia", "element_id": target["id"]}
            if args["action"] == "toggle":
                result["undo"] = {"action": "toggle", "element_id": target["id"]}
            if args["action"] in ("turn_on", "turn_off"):
                want = args["action"] == "turn_on"
                result["changed"] = target.get("toggled", False) != want
                if result["changed"]:
                    result["undo"] = {"action": "turn_off" if want else "turn_on", "element_id": target["id"]}
                target["toggled"] = want
            if args["action"] == "set_value":
                if not target.get("password"):
                    result["undo"] = {
                        "action": "set_value",
                        "element_id": target["id"],
                        "text": target.get("value", ""),
                    }
                target["value"] = args["text"]
            return result
        raise WorkerError("BAD_REQUEST", cmd)

    async def close(self) -> None:
        self.closed = True


class FakeOverlay:
    def __init__(self) -> None:
        self.rects: list[list[int]] = []

    async def highlight(self, rect: list[int], ms: int = 800, color: str = "#22ff88") -> bool:
        self.rects.append(rect)
        return True


@pytest.fixture
def fake_uia() -> FakeUia:
    return FakeUia()


@pytest.fixture
def agent(fake_uia: FakeUia, tmp_path: Path) -> Agent:
    return Agent(fake_uia, GuardState(pause_s=0.0), Journal(tmp_path / "audit.jsonl"), FakeOverlay(), pixel_delay_s=0)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
