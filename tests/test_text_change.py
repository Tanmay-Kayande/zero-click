"""Found in Character Map: text set in a multiline Edit never reached the app. Uses real, hidden Win32 controls."""

from __future__ import annotations

import ctypes
from collections.abc import Iterator
from ctypes import wintypes

import pytest

from zeroclick.worker import notify_text_change

WM_SETTEXT, WM_COMMAND, EN_CHANGE = 0x000C, 0x0111, 0x0300
WS_CHILD, ES_MULTILINE, GWLP_WNDPROC = 0x40000000, 0x0004, -4
EDIT_ID = 132

user32 = ctypes.WinDLL("user32")
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, *[ctypes.c_int] * 4,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]  # fmt: skip
user32.SetWindowLongPtrW.restype = ctypes.c_void_p
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
user32.CallWindowProcW.restype = LRESULT
user32.CallWindowProcW.argtypes = [
    ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
]  # fmt: skip
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR]
user32.DestroyWindow.argtypes = [wintypes.HWND]


class Form:
    """A hidden parent window that counts the EN_CHANGE notifications from its edit control."""

    def __init__(self) -> None:
        self.changes: list[int] = []
        self.hwnd = user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 200, 100, None, None, None, None)
        self._proc = WNDPROC(self._on_message)  # keep a reference: Windows calls it later
        address = ctypes.cast(self._proc, ctypes.c_void_p)
        self._old = user32.SetWindowLongPtrW(self.hwnd, GWLP_WNDPROC, address)

    def _on_message(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == WM_COMMAND and wparam >> 16 == EN_CHANGE:
            self.changes.append(wparam & 0xFFFF)
        return int(user32.CallWindowProcW(self._old, hwnd, message, wparam, lparam))

    def edit(self, style: int = 0) -> int:
        hwnd = user32.CreateWindowExW(0, "EDIT", None, WS_CHILD | style, 0, 0, 100, 20, self.hwnd, EDIT_ID, None, None)
        assert hwnd
        return int(hwnd)


@pytest.fixture
def form() -> Iterator[Form]:
    f = Form()
    yield f
    user32.DestroyWindow(f.hwnd)


def test_multiline_edit_is_notified_because_windows_does_not(form: Form) -> None:
    edit = form.edit(ES_MULTILINE)
    user32.SendMessageW(edit, WM_SETTEXT, 0, "euro sign")
    assert form.changes == []  # the documented Windows behaviour this works around
    assert notify_text_change(edit) is True
    assert form.changes == [EDIT_ID]


def test_single_line_edit_is_not_notified_twice(form: Form) -> None:
    edit = form.edit()
    user32.SendMessageW(edit, WM_SETTEXT, 0, "euro sign")
    assert notify_text_change(edit) is None
    assert form.changes == [EDIT_ID]


def test_other_controls_are_left_alone(form: Form) -> None:
    assert notify_text_change(form.hwnd) is None  # not an Edit
    assert notify_text_change(0) is None  # no window of its own (WinUI, Chromium)
    assert form.changes == []
