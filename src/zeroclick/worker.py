"""UIA worker: a separate process that owns all UI Automation calls.

UIA calls can block for seconds or deadlock on some apps (Electron in particular), so the server
talks to this process over JSON lines with per-call timeouts and restarts it when it hangs.
Run as ``python -m zeroclick.worker``. stdout carries only protocol lines; diagnostics go to stderr.
"""

from __future__ import annotations

import ctypes
import secrets
import sys
import time
from collections import OrderedDict
from ctypes import wintypes
from typing import Any

from zeroclick import wininput
from zeroclick.protocol import Request, WorkerError, encode_err, encode_ok, parse_element_id

wininput.set_dpi_aware()

import uiautomation as auto  # noqa: E402  (must load after DPI awareness is set)

MAX_SNAPSHOTS = 5
VALUE_PREVIEW = 80
GWL_STYLE, ES_MULTILINE = -16, 0x0004
WM_COMMAND, EN_CHANGE, SMTO_ABORTIFHUNG = 0x0111, 0x0300, 0x0002
NOTIFY_TIMEOUT_MS = 1000
TOGGLE_WAIT_S = 0.5  # how long a control may take to report its new state
_AVAILABILITY = {
    "invoke": "IsInvokePatternAvailableProperty",
    "toggle": "IsTogglePatternAvailableProperty",
    "select": "IsSelectionItemPatternAvailableProperty",
    "expand": "IsExpandCollapsePatternAvailableProperty",
    "set_value": "IsValuePatternAvailableProperty",
}


def is_icon_glyph(name: str) -> bool:
    """True for names made only of private-use icon-font characters (e.g. Segoe Fluent Icons)."""
    stripped = name.strip()
    return bool(stripped) and all(0xE000 <= ord(ch) <= 0xF8FF for ch in stripped)


TOGGLED: dict[Any, bool | str] = {0: False, 1: True, 2: "mixed"}  # UIA ToggleState


def set_toggle(pattern: Any, on: bool) -> str | None:
    """Put a toggle in the wanted state. Returns the action that undoes it, or None if there is none."""
    want, before = int(on), pattern.ToggleState
    for _ in range(2):  # a three-state box can need two presses
        current = pattern.ToggleState
        if current == want:
            break
        pattern.Toggle(waitTime=0)
        deadline = time.monotonic() + TOGGLE_WAIT_S
        while pattern.ToggleState == current:
            if time.monotonic() >= deadline:  # pressing again could reverse a change that is only slow
                raise WorkerError("STATE_UNCHANGED", "pressed it once, but it still reports the old state")
            time.sleep(0.02)
    if pattern.ToggleState != want:
        raise WorkerError("STATE_UNCHANGED", f"could not turn it {'on' if on else 'off'}")
    return {0: "turn_off", 1: "turn_on"}.get(before) if before != want else None


def notify_text_change(hwnd: int) -> bool | None:
    """Tell a multiline Win32 Edit's parent that its text changed.

    Windows sends EN_CHANGE when a single-line Edit's text is set, but not for a multiline one, so the app
    keeps acting on the old text. Returns None if no notification is needed, False if the app didn't take it.
    """
    if not hwnd:
        return None
    user32 = ctypes.WinDLL("user32")
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
    ]  # fmt: skip
    class_name = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, class_name, len(class_name))
    if class_name.value.casefold() != "edit" or not user32.GetWindowLongW(hwnd, GWL_STYLE) & ES_MULTILINE:
        return None
    wparam = (EN_CHANGE << 16) | (user32.GetDlgCtrlID(hwnd) & 0xFFFF)
    parent = user32.GetParent(hwnd)
    return bool(user32.SendMessageTimeoutW(parent, WM_COMMAND, wparam, hwnd, SMTO_ABORTIFHUNG, NOTIFY_TIMEOUT_MS, None))


_P = auto.PropertyId
_CACHED_PROPS = {
    "name": _P.NameProperty,
    "control_type": _P.ControlTypeProperty,
    "rect": _P.BoundingRectangleProperty,
    "offscreen": _P.IsOffscreenProperty,
    "aid": _P.AutomationIdProperty,
    "enabled": _P.IsEnabledProperty,
    "accel": _P.AcceleratorKeyProperty,
    "access": _P.AccessKeyProperty,
    "password": _P.IsPasswordProperty,
    "value": _P.ValueValueProperty,
    "toggle_state": _P.ToggleToggleStateProperty,
    **{action: getattr(_P, prop) for action, prop in _AVAILABILITY.items()},
}
_TREE_SCOPE_SUBTREE = 7
_TREE_SCOPE_CHILDREN = 2


def _cache_request() -> Any:
    from uiautomation import uiautomation as core

    ia = core._AutomationClient.instance().IUIAutomation
    request = ia.CreateCacheRequest()
    for prop in _CACHED_PROPS.values():
        request.AddProperty(prop)
    request.TreeScope = _TREE_SCOPE_SUBTREE
    request.TreeFilter = ia.RawViewCondition
    return request


def _is_minimized(hwnd: int) -> bool:
    """Win32's own answer. UIA's IsOffscreen is not enough: minimized Chrome windows report False
    (measured 2026-12-18), which made them look on screen with only their toolbar in the tree."""
    return bool(hwnd) and bool(ctypes.windll.user32.IsIconic(hwnd))


def _top_windows() -> list[dict[str, Any]]:
    """Top-level windows with title, pid, class and visibility, fetched in one cached call."""
    from uiautomation import uiautomation as core

    ia = core._AutomationClient.instance().IUIAutomation
    request = ia.CreateCacheRequest()
    for prop in (
        _P.NameProperty,
        _P.ProcessIdProperty,
        _P.ClassNameProperty,
        _P.IsOffscreenProperty,
        _P.NativeWindowHandleProperty,
    ):
        request.AddProperty(prop)
    request.TreeScope = _TREE_SCOPE_CHILDREN
    root = ia.GetRootElement().BuildUpdatedCache(request)
    children = root.GetCachedChildren()
    windows = []
    for i in range(children.Length if children else 0):
        element = children.GetElement(i)
        title = element.GetCachedPropertyValue(_P.NameProperty) or ""
        if title:
            hwnd = int(element.GetCachedPropertyValue(_P.NativeWindowHandleProperty) or 0)
            minimized = _is_minimized(hwnd)
            windows.append(
                {
                    "element": element,
                    "title": title,
                    "pid": element.GetCachedPropertyValue(_P.ProcessIdProperty),
                    "class": element.GetCachedPropertyValue(_P.ClassNameProperty) or "",
                    "hwnd": hwnd,
                    "minimized": minimized,
                    "offscreen": minimized or bool(element.GetCachedPropertyValue(_P.IsOffscreenProperty)),
                }
            )
    return windows


CHROMIUM_CLASS = "Chrome_WidgetWin_1"
COLD_MIN_ACTIONS = 10  # fewer actionable controls than this in a Chromium window: its tree is probably cold
COLD_RETRY_S = 1.5
COLD_RETRY_STEP_S = 0.25


def _dedupe_content_names(infos: list[dict[str, Any]]) -> None:
    """Chromium nests clickable Groups, so a parent and its child can get the same name from the same text.
    Keep the name on the innermost one only; otherwise "click Back" would see two equal targets and
    report it as ambiguous."""
    by_id = {info["id"]: info for info in infos}
    for info in infos:
        parent = by_id.get(info.get("parent", ""))
        if (
            parent is not None
            and info.get("name_from") == "content"
            and parent.get("name_from") == "content"
            and parent["name"] == info["name"]
        ):
            parent["name"] = ""
            del parent["name_from"]


def _actionable_count(infos: list[dict[str, Any]]) -> int:
    return sum(1 for info in infos if info.get("actions"))


CONTENT_MAX_NODES = 15  # a subtree bigger than this is a container, not one control: don't label it
CONTENT_MAX_DEPTH = 4
CONTENT_MAX_CHARS = 60


def content_label(element: Any) -> str:
    """Name an unnamed control from the text inside it, using only cached properties.

    Chromium and Electron expose many clickable divs as unnamed Groups whose label sits in child Text
    nodes. Returns "" when the subtree has no text, contains a control of its own, or is too big to
    stand for a single control.
    """
    parts: list[str] = []
    visited = 0
    queue: list[tuple[Any, int]] = [(element, 0)]
    while queue:
        node, depth = queue.pop(0)  # breadth-first: the nearest text is usually the label
        visited += 1
        if visited > CONTENT_MAX_NODES:
            return ""
        if depth > 0:
            try:
                if any(node.GetCachedPropertyValue(_CACHED_PROPS[action]) for action in _AVAILABILITY):
                    return ""  # it contains its own control (e.g. a named Button): that one is the target
                name = (node.GetCachedPropertyValue(_P.NameProperty) or "").strip()
            except Exception:
                name = ""
            if name and not is_icon_glyph(name) and name not in parts:
                parts.append(name)
        if depth < CONTENT_MAX_DEPTH:
            children = node.GetCachedChildren()
            for i in range(children.Length if children else 0):
                queue.append((children.GetElement(i), depth + 1))
    label = " ".join(parts)
    return label if len(label) <= CONTENT_MAX_CHARS else label[: CONTENT_MAX_CHARS - 3].rstrip() + "..."


def _cached_info(element: Any) -> dict[str, Any] | None:
    """Describe an element from cached properties, or None if it is not worth showing."""

    def get(key: str) -> Any:
        try:
            return element.GetCachedPropertyValue(_CACHED_PROPS[key])
        except Exception:
            return None

    rect = get("rect")
    if get("offscreen") or not rect or rect[2] <= 0 or rect[3] <= 0:
        return None
    name = get("name") or ""
    actions = [action for action in _AVAILABILITY if get(action)]
    if not actions and (not name or is_icon_glyph(name)):
        return None
    name_from_content = False
    if actions and (not name.strip() or is_icon_glyph(name)) and not get("password"):
        label = content_label(element)
        if label:
            name, name_from_content = label, True
    left, top = int(rect[0]), int(rect[1])
    type_name = auto.ControlTypeNames.get(get("control_type"), "Control")
    info: dict[str, Any] = {
        "name": name,
        "type": type_name.removesuffix("Control") or "Control",
        "rect": [left, top, left + int(rect[2]), top + int(rect[3])],
        "actions": actions,
    }
    if name_from_content:
        info["name_from"] = "content"  # not the control's own name: taken from the text inside it
    if get("aid"):
        info["aid"] = get("aid")
    accel = get("accel") or get("access")
    if accel:
        info["accel"] = accel
    if get("enabled") is False:
        info["enabled"] = False
    if "toggle" in actions and get("toggle_state") in TOGGLED:
        info["toggled"] = TOGGLED[get("toggle_state")]
    if get("password"):
        info["password"] = True  # never return its value
    elif "set_value" in actions:
        value = get("value") or ""
        if value:
            info["value"] = value[:VALUE_PREVIEW] + ("..." if len(value) > VALUE_PREVIEW else "")
    return info


class Worker:
    def __init__(self) -> None:
        self.session = secrets.token_hex(2)
        self.counter = 0
        self.snapshots: OrderedDict[str, list[Any]] = OrderedDict()

    # ---- element cache -------------------------------------------------------------------
    def _next_key(self) -> str:
        self.counter += 1
        return f"{self.session}.s{self.counter}"

    def _put(self, key: str, items: list[Any]) -> None:
        """Store controls or raw IUIAutomationElements under a snapshot key."""
        self.snapshots[key] = items
        while len(self.snapshots) > MAX_SNAPSHOTS:
            self.snapshots.popitem(last=False)

    def _store(self, controls: list[Any]) -> str:
        key = self._next_key()
        self._put(key, controls)
        return key

    def _lookup(self, element_id: str) -> Any:
        key, index = parse_element_id(element_id)
        items = self.snapshots.get(key)
        if items is None or not 0 <= index < len(items):
            raise WorkerError("STALE", f"element {element_id} is from an expired snapshot; take a new snapshot")
        control = items[index]
        if not isinstance(control, auto.Control):
            control = auto.Control.CreateControlFromElement(control)
            if control is None:
                raise WorkerError("STALE", f"element {element_id} is no longer available")
            items[index] = control
        try:
            rect = control.BoundingRectangle
            alive = rect.width() > 0 and rect.height() > 0
        except Exception:
            alive = False
        if not alive:
            raise WorkerError("STALE", f"element {element_id} is no longer on screen; take a new snapshot")
        return control

    # ---- describing elements -------------------------------------------------------------
    @staticmethod
    def _prop(control: Any, name: str) -> Any:
        prop_id = getattr(auto.PropertyId, name, None)
        if prop_id is None:
            return None
        try:
            return control.GetPropertyValue(prop_id)
        except Exception:
            return None

    def _actions(self, control: Any) -> list[str]:
        return [action for action, prop in _AVAILABILITY.items() if self._prop(control, prop)]

    def describe(self, control: Any, element_id: str) -> dict[str, Any]:
        rect = control.BoundingRectangle
        actions = self._actions(control)
        is_password = bool(self._prop(control, "IsPasswordProperty"))
        info: dict[str, Any] = {
            "id": element_id,
            "name": control.Name or "",
            "type": control.ControlTypeName.removesuffix("Control"),
            "rect": [rect.left, rect.top, rect.right, rect.bottom],
            "actions": actions,
        }
        if control.AutomationId:
            info["aid"] = control.AutomationId
        accel = control.AcceleratorKey or control.AccessKey
        if accel:
            info["accel"] = accel
        if not control.IsEnabled:
            info["enabled"] = False
        state = self._prop(control, "ToggleToggleStateProperty") if "toggle" in actions else None
        if state in TOGGLED:
            info["toggled"] = TOGGLED[state]
        if is_password:
            info["password"] = True  # never return its value
        elif "set_value" in actions:
            try:
                value = control.GetValuePattern().Value or ""
            except Exception:
                value = ""
            if value:
                info["value"] = value[:VALUE_PREVIEW] + ("..." if len(value) > VALUE_PREVIEW else "")
        return info

    # ---- commands ------------------------------------------------------------------------
    def cmd_ping(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"session": self.session}

    def cmd_list_windows(self, _: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"title": w["title"], "pid": w["pid"], "class": w["class"]} for w in _top_windows() if not w["offscreen"]
        ]

    def _find_window(self, title: str | None) -> Any:
        if not title:
            window = auto.GetForegroundControl()
            if window is None:
                raise WorkerError("NO_WINDOW", "no foreground window")
            return window
        needle = title.casefold()
        matches = [w for w in _top_windows() if needle in w["title"].casefold()]
        if not matches:
            raise WorkerError("NO_WINDOW", f"no top-level window title contains {title!r}")
        visible = [w for w in matches if not w["offscreen"]] or matches
        exact = [w for w in visible if w["title"].casefold() == needle]
        control = auto.Control.CreateControlFromElement((exact or visible)[0]["element"])
        if control is None:
            raise WorkerError("NO_WINDOW", f"window {title!r} closed")
        return control

    def cmd_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        window = self._find_window(args.get("window"))
        max_elements = int(args.get("max_elements", 150))
        max_depth = int(args.get("max_depth", 25))
        key = self._next_key()
        kept, infos, truncated = self._walk(window, key, max_elements, max_depth)
        minimized = _is_minimized(int(window.NativeWindowHandle or 0))
        chromium = window.ClassName == CHROMIUM_CLASS
        if chromium and not minimized:
            # Chromium/Electron builds its tree only after a UIA client asks, and drops it again when idle:
            # measured 4 actionable controls on the first two back-to-back reads, 130+ a few seconds later.
            deadline = time.monotonic() + COLD_RETRY_S
            while _actionable_count(infos) < COLD_MIN_ACTIONS and time.monotonic() < deadline:
                time.sleep(COLD_RETRY_STEP_S)
                kept, infos, truncated = self._walk(window, key, max_elements, max_depth)
        self._put(key, kept)
        result: dict[str, Any] = {"snapshot": key, "window": window.Name, "elements": infos}
        if truncated:
            result["truncated"] = truncated  # never truncate silently
        if minimized:
            result["minimized"] = "this window is minimized, so most of its content is not exposed; restore it first"
        elif chromium and _actionable_count(infos) < COLD_MIN_ACTIONS:
            result["sparse"] = (
                "this Chromium window still exposes almost no controls after retrying for 1.5 s; "
                "snapshot again shortly, or use vision."
            )
        return result

    @staticmethod
    def _walk(
        window: Any, key: str, max_elements: int, max_depth: int
    ) -> tuple[list[Any], list[dict[str, Any]], str | None]:
        # One cross-process call fetches the whole subtree with every property we need
        # (about 10x faster than reading properties element by element).
        root = window.Element.BuildUpdatedCache(_cache_request())
        kept: list[Any] = []
        infos: list[dict[str, Any]] = []
        truncated: str | None = None
        todo: list[tuple[Any, int, int | None]] = [(root, 0, None)]  # (element, depth, kept parent index)
        while todo:
            element, depth, parent = todo.pop()
            index = parent
            info = _cached_info(element)
            if info is not None:
                if len(kept) >= max_elements:
                    truncated = "max_elements"
                    break
                index = len(kept)
                info["id"] = f"{key}.{index}"
                if parent is not None:
                    info["parent"] = f"{key}.{parent}"
                kept.append(element)
                infos.append(info)
            if depth >= max_depth:
                continue
            children = element.GetCachedChildren()
            if children:
                for j in reversed(range(children.Length)):  # reversed so the stack pops in reading order
                    todo.append((children.GetElement(j), depth + 1, index))
        _dedupe_content_names(infos)
        return kept, infos, truncated

    def _element_from_point(self, x: int, y: int) -> dict[str, Any]:
        control = auto.ControlFromPoint(x, y)
        if control is None:
            raise WorkerError("NO_ELEMENT", f"no element at ({x}, {y})")
        key = self._store([control])
        info = self.describe(control, f"{key}.0")
        top = control.GetTopLevelControl()
        info["window"] = top.Name if top is not None else ""
        return info

    def cmd_element_at(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._element_from_point(int(args["x"]), int(args["y"]))

    def cmd_cursor_element(self, _: dict[str, Any]) -> dict[str, Any]:
        point = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
        info = self._element_from_point(point.x, point.y)
        info["cursor"] = [point.x, point.y]
        return info

    def cmd_info(self, args: dict[str, Any]) -> dict[str, Any]:
        element_id = str(args["element_id"])
        return self.describe(self._lookup(element_id), element_id)

    def cmd_act(self, args: dict[str, Any]) -> dict[str, Any]:
        element_id = str(args["element_id"])
        action = str(args.get("action", "auto"))
        text = args.get("text")
        control = self._lookup(element_id)
        available = self._actions(control)
        undo: dict[str, Any] | None = None
        changed: bool | None = None
        notified: bool | None = None

        if action == "auto":
            action = next((a for a in ("invoke", "toggle", "select", "expand") if a in available), "click")

        if action == "invoke":
            self._need(available, "invoke", element_id)
            control.GetInvokePattern().Invoke(waitTime=0)
        elif action == "toggle":
            self._need(available, "toggle", element_id)
            control.GetTogglePattern().Toggle(waitTime=0)
            undo = {"action": "toggle", "element_id": element_id}
        elif action in ("turn_on", "turn_off"):
            self._need(available, "toggle", element_id)
            pattern = control.GetTogglePattern()
            changed = pattern.ToggleState != int(action == "turn_on")
            inverse = set_toggle(pattern, action == "turn_on")
            undo = {"action": inverse, "element_id": element_id} if inverse else None
        elif action == "select":
            self._need(available, "select", element_id)
            control.GetSelectionItemPattern().Select(waitTime=0)
        elif action in ("expand", "collapse"):
            self._need(available, "expand", element_id)
            pattern = control.GetExpandCollapsePattern()
            pattern.Expand(waitTime=0) if action == "expand" else pattern.Collapse(waitTime=0)
            undo = {"action": "collapse" if action == "expand" else "expand", "element_id": element_id}
        elif action == "set_value":
            if text is None:
                raise WorkerError("BAD_ARGS", "set_value needs text")
            self._need(available, "set_value", element_id)
            pattern = control.GetValuePattern()
            if not self._prop(control, "IsPasswordProperty"):
                undo = {"action": "set_value", "element_id": element_id, "text": pattern.Value or ""}
            pattern.SetValue(str(text), waitTime=0)
            notified = notify_text_change(int(control.NativeWindowHandle or 0))
        elif action == "type":
            if text is None:
                raise WorkerError("BAD_ARGS", "type needs text")
            control.SetFocus()
            time.sleep(0.05)
            if not self._has_focus(control):
                raise WorkerError("FOCUS_FAILED", f"could not focus {element_id}; not typing into another window")
            try:
                wininput.type_text(str(text))
            except wininput.InputBlocked as exc:
                raise WorkerError("INPUT_BLOCKED", str(exc)) from exc
            self._wait_for_text(control, str(text))
        elif action == "focus":
            control.SetFocus()
        elif action == "click":
            self._pixel_click(control, element_id)
        else:
            raise WorkerError("BAD_ARGS", f"unknown action {action!r}")

        rung = "pixel" if action in ("click", "type") else "uia"
        result: dict[str, Any] = {"action": action, "rung": rung, "element_id": element_id}
        if changed is not None:
            result["changed"] = changed  # False: it was already in that state
        if notified is False:
            result["warning"] = "the text was set, but the app did not respond to the change notification"
        if undo:
            result["undo"] = undo
        try:
            result["after"] = self.describe(control, element_id)  # verify-after-act read-back
        except Exception:
            result["after"] = None  # element went away, e.g. a dialog closed
        return result

    @staticmethod
    def _need(available: list[str], action: str, element_id: str) -> None:
        if action not in available:
            raise WorkerError(
                "UNSUPPORTED", f"element {element_id} has no {action} pattern; available: {available or ['click']}"
            )

    @staticmethod
    def _wait_for_text(control: Any, text: str, timeout_s: float = 0.8) -> None:
        """Injected keys are processed asynchronously; wait until the read-back shows them."""
        tail = text.strip()[-20:]
        if not tail:
            return
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if tail in (control.GetValuePattern().Value or ""):
                    return
            except Exception:
                return  # no ValuePattern to read back; the after-read will show what it can
            time.sleep(0.03)

    @staticmethod
    def _has_focus(control: Any) -> bool:
        """True if keyboard focus is on the control or one of its descendants."""
        node = auto.GetFocusedControl()
        for _ in range(12):
            if node is None:
                return False
            if auto.ControlsAreSame(node, control):
                return True
            node = node.GetParentControl()
        return False

    def _pixel_click(self, control: Any, element_id: str) -> None:
        rect = control.BoundingRectangle
        x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        hit = auto.ControlFromPoint(x, y)
        node, same = hit, False
        for _ in range(12):  # the hit may be a child of the target
            if node is None:
                break
            if auto.ControlsAreSame(node, control):
                same = True
                break
            node = node.GetParentControl()
        if not same:
            name = hit.Name if hit is not None else "nothing"
            raise WorkerError("OCCLUDED", f"centre of {element_id} is covered by {name!r}; not clicking")
        try:
            wininput.click(x, y)
        except wininput.InputBlocked as exc:
            raise WorkerError("INPUT_BLOCKED", str(exc)) from exc

    def handle(self, req: Request) -> Any:
        handler = getattr(self, f"cmd_{req.cmd}", None)
        if handler is None:
            raise WorkerError("BAD_REQUEST", f"unknown command {req.cmd!r}")
        return handler(req.args)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    worker = Worker()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = -1
        try:
            req = Request.decode(line)
            req_id = req.id
            out = encode_ok(req_id, worker.handle(req))
        except WorkerError as exc:
            out = encode_err(req_id, exc.code, exc.message)
        except Exception as exc:  # COM errors and anything unexpected must not kill the worker
            out = encode_err(req_id, "UIA_ERROR", f"{type(exc).__name__}: {exc}")
        sys.stdout.write(out)
        sys.stdout.flush()


if __name__ == "__main__":
    main()
