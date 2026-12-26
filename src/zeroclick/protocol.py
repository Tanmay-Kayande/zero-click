"""JSON-lines protocol between the server and the UIA worker process, plus shared types."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

Action = Literal[
    "auto",
    "invoke",
    "toggle",
    "turn_on",
    "turn_off",
    "select",
    "expand",
    "collapse",
    "set_value",
    "type",
    "focus",
    "click",
]
ACTIONS: tuple[str, ...] = (
    "auto",
    "invoke",
    "toggle",
    "turn_on",
    "turn_off",
    "select",
    "expand",
    "collapse",
    "set_value",
    "type",
    "focus",
    "click",
)


class WorkerError(Exception):
    """An error reported by the UIA worker, or by the client talking to it."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Request:
    id: int
    cmd: str
    args: dict[str, Any]

    def encode(self) -> bytes:
        return (json.dumps({"id": self.id, "cmd": self.cmd, "args": self.args}) + "\n").encode("utf-8")

    @staticmethod
    def decode(line: str) -> Request:
        raw = json.loads(line)
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), int) or not isinstance(raw.get("cmd"), str):
            raise WorkerError("BAD_REQUEST", "request must have integer id and string cmd")
        args = raw.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise WorkerError("BAD_REQUEST", "args must be an object")
        return Request(raw["id"], raw["cmd"], args)


def encode_ok(req_id: int, result: Any) -> str:
    return json.dumps({"id": req_id, "ok": True, "result": result}, ensure_ascii=False) + "\n"


def encode_err(req_id: int, code: str, message: str) -> str:
    return (
        json.dumps({"id": req_id, "ok": False, "error": {"code": code, "message": message}}, ensure_ascii=False) + "\n"
    )


def decode_response(line: str, expected_id: int) -> Any:
    """Return the result of a worker response, or raise WorkerError."""
    raw = json.loads(line)
    if not isinstance(raw, dict) or raw.get("id") != expected_id:
        raise WorkerError("PROTOCOL", f"unexpected response for request {expected_id}")
    if raw.get("ok"):
        return raw.get("result")
    err = raw.get("error") or {}
    raise WorkerError(str(err.get("code", "UNKNOWN")), str(err.get("message", "")))


def parse_element_id(element_id: str) -> tuple[str, int]:
    """Split an element id such as ``k3f9.s2.17`` into its snapshot key and index."""
    head, sep, tail = element_id.rpartition(".")
    if not sep or not head or not tail.isdigit():
        raise WorkerError("BAD_ELEMENT_ID", f"malformed element id {element_id!r}")
    return head, int(tail)
