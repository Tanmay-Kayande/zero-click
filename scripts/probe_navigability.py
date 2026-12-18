"""Experiment: how navigable is each open window through UI Automation alone?

Read-only. Walks each window's full raw UIA tree (no element cap) in one cached call and scores it:
actionable controls, how many of those carry a usable name or AutomationId (the rest would need
vision), icon-glyph-only names, and timing. Each window is probed in its own subprocess with a timeout,
so a hung app cannot stall the run.

Usage:
  uv run python scripts/probe_navigability.py                 # every visible top-level window
  uv run python scripts/probe_navigability.py --app Paint     # launch one app, probe it, close it
  uv run python scripts/probe_navigability.py --app all       # every app in APPS, one at a time
  uv run python scripts/probe_navigability.py --json out.json # save the raw numbers
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import Counter
from typing import Any

TIMEOUT_S = 20.0
WAIT_FOR_WINDOW_S = 30.0
SETTLE_S = 3.0  # let the app finish drawing before reading its tree
WM_CLOSE = 0x0010


def _start(target: str, *args: str) -> list[str]:
    return ["cmd", "/c", "start", "", target, *args]


# --app NAME: launched one at a time, probed, then closed (only if its window is new).
APPS: dict[str, list[str]] = {
    "Calculator": _start("calc.exe"),
    "Settings": _start("ms-settings:display"),
    "File Explorer": ["explorer.exe", "C:\\"],
    "Paint": _start("mspaint.exe"),
    "Control Panel": ["control.exe"],
    "Terminal": _start("wt.exe"),
    "Photos": _start("ms-photos:"),
    "Clock": _start("ms-clock:"),
    "Store": _start("ms-windows-store:"),
    "Word": _start("winword.exe"),
    "Word document": _start("winword.exe", "/w"),  # blank document: ribbon and canvas, not the start screen
    "Excel": _start("excel.exe"),
    "PowerPoint": _start("powerpnt.exe"),
}


def probe_one(hwnd: int) -> dict[str, Any]:
    """Runs in a child process: score one window's full UIA tree."""
    import uiautomation as auto

    from zeroclick.worker import _AVAILABILITY, _CACHED_PROPS, _cache_request, content_label, is_icon_glyph

    control = auto.ControlFromHandle(hwnd)
    if control is None:
        return {"error": "no element for handle"}
    out: dict[str, Any] = {"title": control.Name, "class": control.ClassName}
    for attempt in ("first", "second"):  # Chromium builds its tree only after a client asks
        t0 = time.perf_counter()
        root = control.Element.BuildUpdatedCache(_cache_request())
        out[f"ms_{attempt}"] = round((time.perf_counter() - t0) * 1000)
    total = visible = actionable = named_act = aid_only_act = unnamed_act = icon_names = content_named = wrappers = 0

    def wraps_named_control(node: Any) -> bool:
        """An unnamed clickable that only wraps a named clickable is a duplicate, not a gap."""
        queue = [(node, 0)]
        while queue:
            n, d = queue.pop(0)
            if d > 0 and any(n.GetCachedPropertyValue(_CACHED_PROPS[a]) for a in _AVAILABILITY):
                nm = (n.GetCachedPropertyValue(_CACHED_PROPS["name"]) or "").strip()
                if (nm and not is_icon_glyph(nm)) or n.GetCachedPropertyValue(_CACHED_PROPS["aid"]):
                    return True
            kids = n.GetCachedChildren() if d < 4 else None
            if kids:
                queue.extend((kids.GetElement(i), d + 1) for i in range(kids.Length))
        return False

    max_depth = 0
    types: Counter[str] = Counter()
    unnamed_types: Counter[str] = Counter()
    actions: Counter[str] = Counter()
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        el, depth = stack.pop()
        total += 1
        max_depth = max(max_depth, depth)

        def get(key: str, el: Any = el) -> Any:
            try:
                return el.GetCachedPropertyValue(_CACHED_PROPS[key])
            except Exception:
                return None

        rect = get("rect")
        on_screen = not get("offscreen") and rect and rect[2] > 0 and rect[3] > 0
        if on_screen:
            visible += 1
            name = (get("name") or "").strip()
            type_name = auto.ControlTypeNames.get(get("control_type"), "Control").removesuffix("Control")
            types[type_name] += 1
            acts = [a for a in _AVAILABILITY if get(a)]
            if name and is_icon_glyph(name):
                icon_names += 1
            if acts:
                actionable += 1
                actions.update(acts)
                if name and not is_icon_glyph(name):
                    named_act += 1
                elif get("aid"):
                    aid_only_act += 1
                elif wraps_named_control(el):
                    wrappers += 1
                else:
                    unnamed_act += 1
                    if content_label(el):  # zeroclick now names these from their inner text
                        content_named += 1
                    unnamed_types[type_name] += 1
        children = el.GetCachedChildren()
        if children:
            for j in range(children.Length):
                stack.append((children.GetElement(j), depth + 1))
    addressable = named_act + aid_only_act
    real = actionable - wrappers  # wrappers are reachable through the named control inside them
    out.update(
        total=total,
        visible=visible,
        actionable=actionable,
        named_actionable=named_act,
        aid_only_actionable=aid_only_act,
        unnamed_actionable=unnamed_act,
        wrappers=wrappers,
        addressable_pct=round(100 * addressable / real) if real else 0,
        content_named=content_named,
        addressable_pct_with_content=round(100 * (addressable + content_named) / real) if real else 0,
        icon_glyph_names=icon_names,
        max_depth=max_depth,
        actions=dict(actions),
        top_types=dict(types.most_common(6)),
        unnamed_types=dict(unnamed_types.most_common(4)),
    )
    return out


def grade(r: dict[str, Any]) -> str:
    if "error" in r:
        return "FAIL"
    if r["actionable"] < 3:
        return "POOR (no usable tree: needs vision)"
    if r["addressable_pct"] >= 90:
        return "GOOD"
    if r["addressable_pct"] >= 60:
        return "PARTIAL"
    return "POOR"


def list_windows(include_minimized: bool = False, quiet: bool = False) -> list[dict[str, Any]]:
    from zeroclick.worker import _top_windows

    rows: dict[int, dict[str, Any]] = {}
    for w in _top_windows():
        if w["offscreen"] and not include_minimized:  # minimized: tree is mostly empty, scoring would mislead
            if not quiet:
                print(f"skipped (minimized) {w['title'][:60]}", flush=True)
            continue
        try:
            hwnd = int(w["element"].CurrentNativeWindowHandle or 0)
        except Exception:
            continue
        if hwnd:
            rows[hwnd] = {"title": w["title"], "pid": w["pid"], "class": w["class"], "hwnd": hwnd}
    return list(rows.values())


def run_child(hwnd: int) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [sys.executable, __file__, "--one", str(hwnd)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return {"error": f"timed out after {TIMEOUT_S:.0f}s (app hung or tree huge)"}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"error": (proc.stderr.strip().splitlines() or ["child failed"])[-1][:200]}
    result: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    return result


def report(r: dict[str, Any]) -> None:
    print(
        f"{r['grade'][:7]:8} {r['title'][:45]:46} "
        + (
            r["error"]
            if "error" in r
            else f"act {r['actionable']:4}  addr {r['addressable_pct']:3}%  unnamed {r['unnamed_actionable']:3}  "
            f"wrappers {r['wrappers']:3}  "
            f"-> {r['addressable_pct_with_content']:3}% with content names  "
            f"total {r['total']:5}  {r['ms_first']}/{r['ms_second']} ms  unnamed types {r['unnamed_types']}"
        ),
        flush=True,
    )


def _close_window(hwnd: int) -> bool:
    """Ask a window to close (WM_CLOSE, like clicking X) and wait up to 5 s for it to go."""
    import ctypes

    user32 = ctypes.windll.user32
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    for _ in range(25):
        time.sleep(0.2)
        if not user32.IsWindow(hwnd):
            return True
    return False


def probe_app(name: str) -> dict[str, Any]:
    """Launch one app, probe its new window, close that window. Never closes a window that existed before."""
    before_windows = list_windows(include_minimized=True, quiet=True)
    before = {w["hwnd"] for w in before_windows}
    before_pids = _running_pids()
    # DEVNULL so the app doesn't inherit (and hold open) this script's output pipe
    subprocess.Popen(APPS[name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + WAIT_FOR_WINDOW_S
    new: list[dict[str, Any]] = []
    while time.monotonic() < deadline and not new:
        time.sleep(0.5)
        new = [w for w in list_windows(quiet=True) if w["hwnd"] not in before]
    if not new:
        return {"app": name, "title": name, "grade": "FAIL", "error": "no new window (opened into an existing one?)"}
    time.sleep(SETTLE_S)
    w = new[0]
    r = {"app": name, **w, **run_child(w["hwnd"])}
    r["grade"] = grade(r)
    leftovers = [
        x
        for x in list_windows(include_minimized=True, quiet=True)
        if x["hwnd"] not in before and x["pid"] == w["pid"]  # same process only: never a window the user opened
    ]
    r["closed"] = all(_close_window(x["hwnd"]) for x in leftovers)
    # Office keeps its process alive after the last window closes. Stop it, but only if this run started it.
    if r["closed"] and w["pid"] not in before_pids:
        time.sleep(1.0)
        if w["pid"] in _running_pids():
            subprocess.run(["taskkill", "/PID", str(w["pid"]), "/F"], capture_output=True, check=False)
            r["process_stopped"] = True
    return r


def _running_pids() -> set[int]:
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, check=False).stdout
    return {int(line.split('","')[1]) for line in out.splitlines() if line.count('","') >= 2}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--one", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--app", action="append", choices=[*APPS, "all"], help="launch, probe, close (repeatable)")
    parser.add_argument("--json", help="write raw results to this file")
    args = parser.parse_args()
    if args.one is not None:
        print(json.dumps(probe_one(args.one)))
        return

    results = []
    if args.app:
        for name in APPS if "all" in args.app else args.app:
            r = probe_app(name)
            results.append(r)
            report(r)
            if not r.get("closed", True):
                print(f"   ! {name} did not close (unsaved-changes prompt?); close it yourself", flush=True)
    else:
        for w in list_windows():
            r = {**w, **run_child(w["hwnd"])}
            r["grade"] = grade(r)
            results.append(r)
            report(r)
    if args.json:
        from zeroclick.bench import environment

        data = {
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "command": "python scripts/probe_navigability.py " + " ".join(sys.argv[1:]),
            "environment": environment(),
            "metric": "addressable_pct: actionable controls with a usable name or AutomationId, as a share of "
            "actionable controls minus unnamed wrappers around an already named control",
            "results": results,
        }
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, default=str)
        print(f"wrote {args.json}")


if __name__ == "__main__":
    main()
