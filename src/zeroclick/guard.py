"""Human override: Esc pressed twice stops the agent; physical mouse use pauses it.

Low-level hooks see every input event; events the agent injected itself carry the INJECTED flag and
are ignored, so only the human's input counts.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from ctypes import wintypes

log = logging.getLogger(__name__)

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_KEYUP = 0x0101
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
VK_ESCAPE = 0x1B
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01
DOUBLE_TAP_S = 0.45
LRESULT = ctypes.c_ssize_t


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class GuardState:
    """Pure state machine, separated from the hooks so it can be tested."""

    def __init__(self, pause_s: float = 1.0) -> None:
        self.pause_s = pause_s
        self.stopped = False
        self._last_esc = 0.0
        self.last_human_mouse = 0.0
        self.mouse_history: deque[tuple[float, int, int]] = deque(maxlen=4000)  # (monotonic t, x, y)

    def on_escape(self, now: float) -> None:
        if now - self._last_esc <= DOUBLE_TAP_S:
            self.stopped = True
            log.warning("double Esc: agent stopped")
        self._last_esc = now

    def on_human_mouse(self, now: float, x: int | None = None, y: int | None = None) -> None:
        self.last_human_mouse = now
        if x is not None and y is not None:
            self.mouse_history.append((now, x, y))

    def position_at(self, t: float) -> tuple[int, int] | None:
        """Where the human's pointer was at monotonic time t (the latest sample at or before t)."""
        for ts, x, y in reversed(self.mouse_history):
            if ts <= t:
                return x, y
        return None

    def blocked_reason(self, now: float) -> str | None:
        if self.stopped:
            return "STOPPED: the user pressed Esc twice; call resume when they say so"
        if now - self.last_human_mouse < self.pause_s:
            return "PAUSED: the user is using the mouse; retry in a moment"
        return None

    def resume(self) -> None:
        self.stopped = False


class Guard:
    def __init__(
        self, state: GuardState | None = None, hotkeys: dict[int, Callable[[bool], None]] | None = None
    ) -> None:
        """hotkeys maps a virtual-key code to a callback(pressed); those keys are swallowed."""
        self.state = state or GuardState()
        self.hotkeys = hotkeys or {}
        self._held: set[int] = set()
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._procs: list[object] = []  # keep callbacks alive
        self.active = False

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), name="zeroclick-guard", daemon=True)
        self._thread.start()
        ready.wait(timeout=2.0)

    def _run(self, ready: threading.Event) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self._thread_id = kernel32.GetCurrentThreadId()
        state = self.state

        hotkeys, held = self.hotkeys, self._held

        def keyboard(code: int, wparam: int, lparam: int) -> int:
            if code >= 0:
                info = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                human = not info.flags & LLKHF_INJECTED
                down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                if down and info.vkCode == VK_ESCAPE and human:
                    state.on_escape(time.monotonic())
                callback = hotkeys.get(info.vkCode) if human else None
                if callback is not None:
                    if down and info.vkCode not in held:  # ignore auto-repeat while held
                        held.add(info.vkCode)
                        callback(True)
                    elif wparam in (WM_KEYUP, WM_SYSKEYUP):
                        held.discard(info.vkCode)
                        callback(False)
                    return 1  # swallow: push-to-talk keys never reach the focused app
            return int(user32.CallNextHookEx(None, code, wparam, lparam))

        def mouse(code: int, wparam: int, lparam: int) -> int:
            if code >= 0:
                info = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if not info.flags & LLMHF_INJECTED:
                    state.on_human_mouse(time.monotonic(), info.pt.x, info.pt.y)
            return int(user32.CallNextHookEx(None, code, wparam, lparam))

        kb_proc, ms_proc = HOOKPROC(keyboard), HOOKPROC(mouse)
        self._procs = [kb_proc, ms_proc]
        module = kernel32.GetModuleHandleW(None)
        hooks = [
            user32.SetWindowsHookExW(WH_KEYBOARD_LL, kb_proc, module, 0),
            user32.SetWindowsHookExW(WH_MOUSE_LL, ms_proc, module, 0),
        ]
        self.active = all(hooks)
        if not self.active:
            log.error("could not install input hooks (error %s); human override is OFF", ctypes.get_last_error())
        ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for hook in hooks:
            if hook:
                user32.UnhookWindowsHookEx(hook)

    def stop(self) -> None:
        if self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
