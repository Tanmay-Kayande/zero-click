"""Physical input injection with SendInput (last-resort rung of the targeting ladder)."""

from __future__ import annotations

import contextlib
import ctypes
import sys
from ctypes import wintypes

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D
VK_TAB = 0x09
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class InputBlocked(Exception):
    """SendInput inserted fewer events than requested (often UIPI: the target is elevated)."""


def to_absolute(x: int, y: int, vx: int, vy: int, vw: int, vh: int) -> tuple[int, int]:
    """Map a physical virtual-desktop pixel to SendInput's 0..65535 absolute range."""
    if vw <= 1 or vh <= 1:
        raise ValueError("virtual screen size must be greater than 1")
    if not (vx <= x < vx + vw and vy <= y < vy + vh):
        raise ValueError(f"point ({x}, {y}) is outside the virtual screen")
    ax = round((x - vx) * 65535 / (vw - 1))
    ay = round((y - vy) * 65535 / (vh - 1))
    return ax, ay


def utf16_units(text: str) -> list[int]:
    """UTF-16 code units for KEYEVENTF_UNICODE (characters outside the BMP become surrogate pairs)."""
    data = text.encode("utf-16-le")
    return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


def _user32() -> ctypes.WinDLL:
    if sys.platform != "win32":
        raise OSError("Windows only")
    return ctypes.WinDLL("user32", use_last_error=True)


def _send(inputs: list[INPUT]) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    user32 = _user32()
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise InputBlocked(
            f"SendInput inserted {sent} of {len(inputs)} events; the target may be elevated (UIPI) or input is blocked"
        )


def click(x: int, y: int) -> None:
    """Left-click at a physical virtual-desktop pixel."""
    user32 = _user32()
    vx, vy = user32.GetSystemMetrics(SM_XVIRTUALSCREEN), user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw, vh = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN), user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    ax, ay = to_absolute(x, y, vx, vy, vw, vh)
    base = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    events = []
    for flags in (MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP):
        inp = INPUT(type=INPUT_MOUSE)
        inp.u.mi = MOUSEINPUT(ax, ay, 0, base | flags, 0, 0)
        events.append(inp)
    _send(events)


def type_text(text: str) -> None:
    """Type text into the focused control using Unicode key events (no keyboard-layout issues)."""
    events: list[INPUT] = []
    for ch in text:
        if ch == "\n":
            codes: list[tuple[int, int, int]] = [(VK_RETURN, 0, 0)]
        elif ch == "\t":
            codes = [(VK_TAB, 0, 0)]
        else:
            codes = [(0, unit, KEYEVENTF_UNICODE) for unit in utf16_units(ch)]
        for vk, scan, flags in codes:
            for up in (0, KEYEVENTF_KEYUP):
                inp = INPUT(type=INPUT_KEYBOARD)
                inp.u.ki = KEYBDINPUT(vk, scan, flags | up, 0, 0)
                events.append(inp)
    if events:
        _send(events)


def press_chords(chords: list[tuple[int, ...]], gap_s: float = 0.04) -> None:
    """Press key chords one after another, e.g. [(VK_CONTROL, VK_A), (VK_DELETE,)]. Each chord is one
    SendInput call (modifiers down, key, all up in reverse) with a short gap, since some text fields drop
    fast synthetic input."""
    import time

    for i, chord in enumerate(chords):
        events: list[INPUT] = []
        for vk, up in [*((vk, 0) for vk in chord), *((vk, KEYEVENTF_KEYUP) for vk in reversed(chord))]:
            event = INPUT(type=INPUT_KEYBOARD)
            event.u.ki = KEYBDINPUT(vk, 0, up, 0, 0)
            events.append(event)
        _send(events)
        if i < len(chords) - 1:
            time.sleep(gap_s)


def set_dpi_aware() -> None:
    """Use physical pixels everywhere (per-monitor DPI awareness v2), so UIA rects and clicks agree."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(AttributeError, OSError):
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
