"""Click-through highlight overlay, run as its own process (``python -m zeroclick.overlay``).

Reads JSON lines on stdin: {"rect": [l, t, r, b], "ms": 800, "color": "#22ff88", "label": "..."}.
The window is topmost, never takes focus or clicks, and is excluded from screen capture so the
agent never sees its own drawings.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import queue
import signal
import sys
import threading
import tkinter as tk
from typing import Any

from zeroclick import wininput

log = logging.getLogger(__name__)

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
KEY_COLOR = "#ff00fe"  # rendered fully transparent
BORDER = 4


def _make_click_through(root: tk.Tk) -> None:
    user32 = ctypes.windll.user32
    hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    if not user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
        log.warning("SetWindowDisplayAffinity failed; the overlay may appear in screenshots")


def run_overlay() -> None:
    # Ctrl+C in the console reaches this child too; the parent closes it, so ignore it here.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    wininput.set_dpi_aware()
    commands: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def reader() -> None:
        for line in sys.stdin:
            try:
                commands.put(json.loads(line))
            except json.JSONDecodeError:
                continue
        commands.put(None)

    threading.Thread(target=reader, daemon=True).start()
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=KEY_COLOR)
    root.attributes("-transparentcolor", KEY_COLOR)
    canvas = tk.Canvas(root, bg=KEY_COLOR, highlightthickness=0, bd=0)
    canvas.pack(fill="both", expand=True)
    root.withdraw()
    root.update_idletasks()
    _make_click_through(root)
    hide_job: list[str | None] = [None]

    def show(cmd: dict[str, Any]) -> None:
        left, top, right, bottom = (int(v) for v in cmd["rect"])
        pad = BORDER + 2
        width, height = right - left + 2 * pad, bottom - top + 2 * pad
        root.geometry(f"{width}x{height}+{left - pad}+{top - pad}")
        canvas.delete("all")
        color = str(cmd.get("color", "#22ff88"))
        canvas.create_rectangle(
            BORDER // 2, BORDER // 2, width - BORDER // 2, height - BORDER // 2, outline=color, width=BORDER
        )
        root.deiconify()
        root.attributes("-topmost", True)
        _make_click_through(root)  # Tk can reset extended styles when the window is re-shown
        if hide_job[0]:
            root.after_cancel(hide_job[0])
        hide_job[0] = root.after(int(cmd.get("ms", 800)), root.withdraw)

    def poll() -> None:
        try:
            while True:
                cmd = commands.get_nowait()
                if cmd is None:
                    root.destroy()
                    return
                if "rect" in cmd:
                    show(cmd)
        except queue.Empty:
            pass
        except (KeyError, TypeError, ValueError):
            log.warning("bad overlay command ignored")
        root.after(15, poll)

    root.after(15, poll)
    root.mainloop()


class OverlayClient:
    """Fire-and-forget highlights; the overlay failing must never block an action."""

    def __init__(self, python: str = sys.executable) -> None:
        self._python = python
        self._proc: asyncio.subprocess.Process | None = None

    async def start(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            self._proc = await asyncio.create_subprocess_exec(
                self._python,
                "-m",
                "zeroclick.overlay",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=None,
            )
        return self._proc

    async def highlight(self, rect: list[int], ms: int = 800, color: str = "#22ff88") -> bool:
        try:
            proc = await self.start()
            assert proc.stdin is not None

            proc.stdin.write((json.dumps({"rect": rect, "ms": ms, "color": color}) + "\n").encode())
            await proc.stdin.drain()
            return True
        except (OSError, ConnectionResetError, BrokenPipeError):
            log.exception("overlay unavailable")
            self._proc = None
            return False

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.kill()
            await self._proc.wait()
        self._proc = None


if __name__ == "__main__":
    run_overlay()
