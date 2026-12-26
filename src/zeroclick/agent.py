"""The control layer: guard check, confirmation gate, highlight, act, verify, journal, undo."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal, Protocol

from zeroclick import reflex
from zeroclick.guard import GuardState
from zeroclick.journal import Journal
from zeroclick.policy import confirmation_reason
from zeroclick.protocol import ACTIONS, WorkerError
from zeroclick.uia_client import Uia

PIXEL_ACTIONS = frozenset({"click", "type"})


class Highlighter(Protocol):
    async def highlight(self, rect: list[int], ms: int = 800, color: str = "#22ff88") -> bool: ...


def error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}, **extra}


def effective_action(action: str, available: list[str]) -> str:
    if action != "auto":
        return action
    return next((a for a in ("invoke", "toggle", "select", "expand") if a in available), "click")


def _brief(element: dict[str, Any]) -> dict[str, Any]:
    return {k: element[k] for k in ("id", "name", "type", "aid", "actions") if k in element}


class Agent:
    def __init__(
        self,
        uia: Uia,
        guard: GuardState,
        journal: Journal,
        overlay: Highlighter | None = None,
        highlight_ms: int = 700,
        pixel_delay_s: float = 0.3,
    ) -> None:
        self.uia = uia
        self.guard = guard
        self.journal = journal
        self.overlay = overlay
        self.highlight_ms = highlight_ms
        self.pixel_delay_s = pixel_delay_s

    async def _call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        return await self.uia.call(cmd, args)

    async def _highlight(self, rect: list[int] | None, color: str = "#22ff88", ms: int | None = None) -> None:
        if self.overlay is not None and rect:
            await self.overlay.highlight(rect, ms or self.highlight_ms, color)

    async def warm_up(self) -> None:
        """Start the worker and load UIA before the first real command (the cold start costs seconds)."""
        try:
            await self._call("ping")
            await self._call("list_windows")
        except WorkerError:
            pass  # the first real call will report the problem

    # ---- tools -----------------------------------------------------------------------------
    async def list_windows(self) -> dict[str, Any]:
        try:
            return {"ok": True, "windows": await self._call("list_windows")}
        except WorkerError as exc:
            return error(exc.code, exc.message)

    async def snapshot(self, window: str | None = None, max_elements: int = 150) -> dict[str, Any]:
        try:
            snap = await self._call("snapshot", {"window": window, "max_elements": max_elements})
        except WorkerError as exc:
            return error(exc.code, exc.message)
        return {"ok": True, **snap}

    async def element_at_cursor(self) -> dict[str, Any]:
        try:
            return {"ok": True, "element": await self._call("cursor_element")}
        except WorkerError as exc:
            return error(exc.code, exc.message)

    async def element_at(self, point: tuple[int, int] | None = None) -> dict[str, Any]:
        """The element at a point, or under the cursor when point is None."""
        try:
            if point is None:
                element = await self._call("cursor_element")
            else:
                element = await self._call("element_at", {"x": point[0], "y": point[1]})
        except WorkerError as exc:
            return error(exc.code, exc.message)
        return {"ok": True, "element": element}

    async def highlight(self, element_id: str, ms: int = 1200) -> dict[str, Any]:
        try:
            info = await self._call("info", {"element_id": element_id})
        except WorkerError as exc:
            return error(exc.code, exc.message)
        await self._highlight(info.get("rect"), color="#3fa9ff", ms=ms)
        return {"ok": True, "element": _brief(info)}

    async def act(
        self,
        element_id: str,
        action: str = "auto",
        text: str | None = None,
        confirm: bool = False,
        *,
        source: str = "act",
    ) -> dict[str, Any]:
        if action not in ACTIONS:
            return error("BAD_ARGS", f"action must be one of {list(ACTIONS)}")
        blocked = self.guard.blocked_reason(time.monotonic())
        if blocked:
            code, _, message = blocked.partition(": ")
            return error(code, message)
        try:
            info = await self._call("info", {"element_id": element_id})
        except WorkerError as exc:
            return error(exc.code, exc.message)
        resolved = effective_action(action, info.get("actions") or [])
        reason = confirmation_reason(info, resolved)
        if reason and not confirm:
            self.journal.record("needs_confirmation", element=_brief(info), action=resolved, reason=reason)
            await self._highlight(info.get("rect"), color="#ffb020", ms=2000)
            return error(
                "NEEDS_CONFIRMATION",
                f"{reason}. Ask the user; only retry with confirm=true after they approve this exact action.",
                element=_brief(info),
                action=resolved,
            )
        await self._highlight(info.get("rect"))
        if resolved in PIXEL_ACTIONS:
            await asyncio.sleep(self.pixel_delay_s)  # let the user see the target before real input
            blocked = self.guard.blocked_reason(time.monotonic())
            if blocked:
                code, _, message = blocked.partition(": ")
                return error(code, message)
        logged_text = "[redacted]" if info.get("password") and text is not None else text
        started = time.perf_counter()
        try:
            result = await self._call("act", {"element_id": element_id, "action": resolved, "text": text})
        except WorkerError as exc:
            self.journal.record(
                "act_failed",
                source=source,
                element=_brief(info),
                action=resolved,
                text=logged_text,
                code=exc.code,
                message=exc.message,
            )
            return error(exc.code, exc.message, element=_brief(info))
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        if result.get("undo") and source != "undo":
            self.journal.push_undo(result["undo"])
        self.journal.record(
            "act",
            source=source,
            element=_brief(info),
            action=resolved,
            rung=result.get("rung"),
            text=logged_text,
            confirmed=bool(reason),
            ms=elapsed_ms,
        )
        return {"ok": True, "element": _brief(info), "ms": elapsed_ms, **result}

    async def do(
        self, command: str, window: str | None = None, confirm: bool = False, point: tuple[int, int] | None = None
    ) -> dict[str, Any]:
        """Fast path: parse the command, find the element by name, act. No model involved."""
        started = time.perf_counter()
        try:
            cmd = reflex.parse(command)
        except reflex.NegatedCommand as exc:
            return error("NEGATED", str(exc))
        except ValueError as exc:
            return error("BAD_ARGS", str(exc))
        try:
            if cmd.deictic:
                elements, point = await self._elements_under(point)
                resolution = self._resolve_at_point(cmd, elements, point)
            else:
                snap = await self._call("snapshot", {"window": window})
                resolution = reflex.resolve(cmd, snap["elements"])
        except WorkerError as exc:
            return error(exc.code, exc.message)
        find_ms = round((time.perf_counter() - started) * 1000)
        parsed = {"verb": cmd.verb, "target": cmd.target, "text": cmd.text}
        if resolution.status == "disabled" and resolution.best is not None:
            element = _brief(resolution.best.element)
            label = element.get("name") or element.get("aid") or "that control"
            return error("DISABLED", f"{label!r} is disabled right now", parsed=parsed, element=element)
        if resolution.status != "match" or resolution.best is None:
            options = [{**_brief(c.element), "score": round(c.score)} for c in resolution.alternatives]
            code = "AMBIGUOUS" if resolution.status == "ambiguous" else "NO_MATCH"
            message = (
                "several elements match; pick one and call act"
                if code == "AMBIGUOUS"
                else "no element matches well enough; take a snapshot and call act"
            )
            return error(code, message, parsed=parsed, candidates=options)
        target = resolution.best.element
        action = {"auto": "auto", "type": "set_value" if "set_value" in target.get("actions", []) else "type"}.get(
            cmd.verb, cmd.verb
        )
        result = await self.act(target["id"], action, cmd.text, confirm, source="do")
        result["parsed"] = parsed
        result["match_score"] = round(resolution.best.score)
        result["find_ms"] = find_ms
        result["total_ms"] = round((time.perf_counter() - started) * 1000)
        return result

    async def _elements_under(self, point: tuple[int, int] | None) -> tuple[list[dict[str, Any]], tuple[int, int]]:
        """Snapshot the window under a point (where the user pointed when they said "this"), or the cursor."""
        if point is None:
            hit = await self._call("cursor_element")
        else:
            hit = await self._call("element_at", {"x": point[0], "y": point[1]})
            hit["cursor"] = list(point)
        snap = await self._call("snapshot", {"window": hit.get("window") or None})
        x, y = hit["cursor"]
        return snap["elements"], (x, y)

    @staticmethod
    def _resolve_at_point(
        cmd: reflex.Command, elements: list[dict[str, Any]], point: tuple[int, int]
    ) -> reflex.Resolution:
        """'click this': the smallest element under the cursor that can take the verb."""
        x, y = point
        under = [e for e in elements if e["rect"][0] <= x < e["rect"][2] and e["rect"][1] <= y < e["rect"][3]]
        by_id = {e["id"]: e for e in elements}
        usable = []
        for element in under:
            target = reflex.actionable(cmd.verb, element, by_id)
            if target is not None:
                usable.append(target)
        if not usable:
            return reflex.Resolution("no_match", cmd)

        def area(e: dict[str, Any]) -> int:
            left, top, right, bottom = e["rect"]
            return int((right - left) * (bottom - top))

        best = min(usable, key=area)
        status: Literal["match", "disabled"] = "match" if best.get("enabled", True) else "disabled"
        return reflex.Resolution(status, cmd, reflex.Candidate(best, 100.0))

    async def undo(self) -> dict[str, Any]:
        inverse = self.journal.pop_undo()
        if inverse is None:
            return error("NOTHING_TO_UNDO", "no reversible action recorded (invoke and click cannot be undone here)")
        result = await self.act(
            inverse["element_id"], inverse["action"], inverse.get("text"), confirm=True, source="undo"
        )
        if not result.get("ok"):
            self.journal.push_undo(inverse)  # keep it so the user can retry
        return result

    def resume(self) -> dict[str, Any]:
        self.guard.resume()
        self.journal.record("resume")
        return {"ok": True, "stopped": False}

    def status(self, guard_active: bool) -> dict[str, Any]:
        reason = self.guard.blocked_reason(time.monotonic())
        return {
            "ok": True,
            "blocked": reason,
            "override_hooks": guard_active,
            "undo_depth": len(self.journal.undo_stack),
        }
