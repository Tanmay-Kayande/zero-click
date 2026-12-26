"""Live smoke test: spawn the MCP server over stdio and run real tasks on this desktop.

Usage: uv run python scripts/smoke.py
Needs Calculator and Notepad installed. It types only into a NEW, empty Notepad tab and
refuses to write if that tab is not empty; Explorer and VS Code are snapshotted read-only, so they must be
open and not minimized. Exits with 1 if any check fails.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from typing import Any

from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters

MIN_ACTIONABLE = 10  # fewer means only the title bar was readable

results: list[tuple[str, bool, str]] = []


async def call(client: Client, tool: str, args: dict[str, Any] | None = None, retries: int = 6) -> dict[str, Any]:
    for _ in range(retries):
        res = await client.call_tool(tool, args or {})
        data = res.structured_content or {}
        if data.get("error", {}).get("code") == "PAUSED":
            await asyncio.sleep(1.2)  # the user is using the mouse
            continue
        return data
    return data


def record(name: str, ok: bool, detail: str) -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


async def calculator(client: Client) -> None:
    subprocess.Popen(["cmd", "/c", "start", "", "calc.exe"])
    await asyncio.sleep(3)
    timings = []
    for command in ("press clear", "click 7", "click plus", "click 8", "click equals"):
        r = await call(client, "do", {"command": command, "window": "Calculator"})
        if not r.get("ok"):
            record("calculator", False, f"{command!r} -> {r.get('error')}")
            return
        timings.append(r["total_ms"])
    snap = await call(client, "snapshot", {"window": "Calculator", "max_elements": 40})
    display = next((e["name"] for e in snap.get("elements", []) if e.get("aid") == "CalculatorResults"), "?")
    record("calculator 7+8", display.endswith("15"), f"display={display!r}; per-command ms={timings}")


async def notepad(client: Client) -> None:
    subprocess.Popen(["notepad.exe"])
    await asyncio.sleep(3)
    r = await call(client, "do", {"command": "click Add New Tab", "window": "Notepad"})
    if not r.get("ok"):
        record("notepad new tab", False, str(r.get("error")))
        return
    await asyncio.sleep(1)
    snap = await call(client, "snapshot", {"window": "Notepad"})
    editor = next(
        (e for e in snap.get("elements", []) if e["type"] in ("Document", "Edit") and "set_value" in e["actions"]), None
    )
    if editor is None:
        record("notepad editor", False, "no editable text area found")
        return
    if editor.get("value"):
        record("notepad safety", False, "new tab is not empty; refusing to type")
        return
    text = f"hello from zeroclick {time.strftime('%H:%M:%S')}"
    r = await call(client, "act", {"element_id": editor["id"], "action": "set_value", "text": text})
    after = (r.get("after") or {}).get("value", "")
    record(
        "notepad set_value",
        bool(r.get("ok")) and after.startswith("hello from zeroclick"),
        f"after={after!r} ms={r.get('ms')}",
    )
    u = await call(client, "undo")
    after_undo = (u.get("after") or {}).get("value", "")  # the worker omits empty values
    record("notepad undo", bool(u.get("ok")) and after_undo == "", f"after undo={after_undo!r}")


def snapshot_problem(snap: dict[str, Any]) -> str | None:
    """Why a snapshot does not show the window's real content, or None if it does."""
    if not snap.get("ok"):
        return str(snap.get("error"))
    if snap.get("minimized") or snap.get("sparse"):
        return str(snap.get("minimized") or snap.get("sparse"))
    actionable = sum(1 for e in snap["elements"] if e["actions"])
    return f"only {actionable} actionable elements" if actionable < MIN_ACTIONABLE else None


async def read_only(client: Client, title: str) -> None:
    started = time.perf_counter()
    snap = await call(client, "snapshot", {"window": title, "max_elements": 150})
    ms = round((time.perf_counter() - started) * 1000)
    problem = snapshot_problem(snap)
    if problem:
        record(f"snapshot {title}", False, f"{problem} ({ms} ms)")
        return
    elements = snap["elements"]
    actionable = sum(1 for e in elements if e["actions"])
    record(
        f"snapshot {title}",
        True,
        f"{len(elements)} elements, {actionable} actionable, truncated={snap.get('truncated')}, {ms} ms",
    )


async def main() -> None:
    params = StdioServerParameters(command=sys.executable, args=["-m", "zeroclick.server"])
    async with Client(params) as client:
        tools = sorted(t.name for t in (await client.list_tools()).tools)
        record("list tools", len(tools) >= 9, ", ".join(tools))
        status = await call(client, "status")
        record("override hooks", bool(status.get("override_hooks")), str(status))
        await calculator(client)
        await notepad(client)
        cur = await call(client, "element_at_cursor")
        element = cur.get("element") or {}
        record("element at cursor", bool(cur.get("ok")), f"type={element.get('type')} actions={element.get('actions')}")
        await read_only(client, "File Explorer")
        await read_only(client, "Visual Studio Code")
    passed = sum(ok for _, ok, _ in results)
    print(f"\n{passed}/{len(results)} checks passed")
    if passed < len(results):
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
