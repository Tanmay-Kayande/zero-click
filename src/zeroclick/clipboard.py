"""Paste text through the clipboard, the way dictation apps do: one Ctrl+V instead of many
synthetic keystrokes, which some text fields (Windows 11 Notepad here) drop or repeat.

The previous clipboard text is restored afterwards, and the pasted text is flagged so Windows
clipboard history and cloud clipboard don't keep it.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from zeroclick import wininput

CF_UNICODETEXT = 13
HISTORY_FLAGS = (
    "ExcludeClipboardContentFromMonitorProcessing",
    "CanIncludeInClipboardHistory",
    "CanUploadToCloudClipboard",
)
GMEM_MOVEABLE = 0x0002
VK_CONTROL = 0x11
VK_V = 0x56


class ClipboardBusy(Exception):
    """Another program kept the clipboard open."""


def _api() -> tuple[ctypes.WinDLL, ctypes.WinDLL]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    return user32, kernel32


class _Open:
    def __init__(self, user32: ctypes.WinDLL, attempts: int = 10) -> None:
        self.user32, self.attempts = user32, attempts

    def __enter__(self) -> None:
        for _ in range(self.attempts):
            if self.user32.OpenClipboard(None):
                return
            time.sleep(0.02)
        raise ClipboardBusy("the clipboard is in use by another program")

    def __exit__(self, *_: object) -> None:
        self.user32.CloseClipboard()


def _alloc(kernel32: ctypes.WinDLL, data: bytes) -> int:
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        raise MemoryError("GlobalAlloc failed")
    pointer = kernel32.GlobalLock(handle)
    ctypes.memmove(pointer, data, len(data))
    kernel32.GlobalUnlock(handle)
    return int(handle)


def _formats(user32: ctypes.WinDLL) -> list[int]:
    found: list[int] = []
    fmt = 0
    while True:
        fmt = user32.EnumClipboardFormats(fmt)
        if not fmt:
            return found
        found.append(fmt)


def _read_text(user32: ctypes.WinDLL, kernel32: ctypes.WinDLL) -> str | None:
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    handle = user32.GetClipboardData(CF_UNICODETEXT)
    if not handle:
        return None
    pointer = kernel32.GlobalLock(handle)
    try:
        return ctypes.wstring_at(pointer)
    finally:
        kernel32.GlobalUnlock(handle)


def _write_text(user32: ctypes.WinDLL, kernel32: ctypes.WinDLL, text: str | None) -> None:
    """Replace the clipboard (already open) with text, excluded from history; None leaves it empty."""
    user32.EmptyClipboard()
    if text is None:
        return
    handle = _alloc(kernel32, (text + "\0").encode("utf-16-le"))
    if not user32.SetClipboardData(CF_UNICODETEXT, handle):
        kernel32.GlobalFree(handle)
        raise ClipboardBusy("SetClipboardData failed")
    for name in HISTORY_FLAGS:
        extra = _alloc(kernel32, b"\0\0\0\0")
        if not user32.SetClipboardData(user32.RegisterClipboardFormatW(name), extra):
            kernel32.GlobalFree(extra)


def paste_text(text: str, settle_s: float = 0.8) -> bool:
    """Paste text into the focused control. Returns True if the previous clipboard was fully restored;
    False when it also held other formats (rich text, an image, copied files): only its plain text comes back."""
    user32, kernel32 = _api()
    with _Open(user32):
        previous = _read_text(user32, kernel32)
        # Unicode text, the forms Windows derives from it, and history flags (ours or another app's)
        text_formats = {CF_UNICODETEXT, 1, 7, 16, *(user32.RegisterClipboardFormatW(n) for n in HISTORY_FLAGS)}
        had_other = any(f not in text_formats for f in _formats(user32))
        _write_text(user32, kernel32, text)
    events = []
    for vk, up in (
        (VK_CONTROL, 0),
        (VK_V, 0),
        (VK_V, wininput.KEYEVENTF_KEYUP),
        (VK_CONTROL, wininput.KEYEVENTF_KEYUP),
    ):
        event = wininput.INPUT(type=wininput.INPUT_KEYBOARD)
        event.u.ki = wininput.KEYBDINPUT(vk, 0, up, 0, 0)
        events.append(event)
    wininput._send(events)
    # The target reads the clipboard asynchronously after Ctrl+V. Restoring too early makes it paste the
    # previous clipboard instead: 0.1 s missed 1 in 6 in Notepad, 0.35 s and 1.0 s missed none.
    time.sleep(settle_s)
    with _Open(user32):
        _write_text(user32, kernel32, previous)
    return not had_other
