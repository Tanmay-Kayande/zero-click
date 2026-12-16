"""Voice editing while dictating (F9), Wispr Flow style.

An utterance that is only an edit command is performed as key chords instead of being typed:
  "delete that" / "scratch that" / "undo that"   -> Ctrl+Z (undo the last paste)
  "delete last word", "delete three words"       -> Ctrl+Backspace, repeated
  "delete everything" / "clear all"              -> Ctrl+A, Delete (say "undo" to get it back)
  "select all", "undo", "redo"                   -> Ctrl+A, Ctrl+Z, Ctrl+Y
  "new line", "new paragraph"                    -> Shift+Enter (once or twice)
Anything else is typed. Inside a sentence, "new line" / "new paragraph" become line breaks.
Shift+Enter, not Enter: in chat apps Enter sends the message, Shift+Enter only breaks the line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from zeroclick.steps import number_digits

VK_BACK, VK_RETURN, VK_SHIFT, VK_CONTROL, VK_DELETE = 0x08, 0x0D, 0x10, 0x11, 0x2E
VK_A, VK_Y, VK_Z = 0x41, 0x59, 0x5A
MAX_WORDS = 20

Chord = tuple[int, ...]


@dataclass(frozen=True)
class Edit:
    name: str
    chords: list[Chord]


_POLITE = re.compile(r"^(?:(?:please|okay|ok|now|and|can you|could you)\b\s*)+|\s+please$")
_DELETE_WORDS = re.compile(r"^(?:delete|remove|erase)(?: the)?(?: last)?(?: (?P<n>[\w ]+?))? words?$")
_FIXED: dict[str, Edit] = {}


def _register(edit: Edit, *phrases: str) -> None:
    for phrase in phrases:
        _FIXED[phrase] = edit


_register(Edit("undo last dictation", [(VK_CONTROL, VK_Z)]), "delete that", "scratch that", "undo that", "remove that")
_register(Edit("undo", [(VK_CONTROL, VK_Z)]), "undo")
_register(Edit("redo", [(VK_CONTROL, VK_Y)]), "redo", "redo that")
_register(Edit("select all", [(VK_CONTROL, VK_A)]), "select all", "select everything")
_register(
    Edit("delete everything", [(VK_CONTROL, VK_A), (VK_DELETE,)]),
    "delete everything",
    "delete all",
    "clear everything",
    "clear all",
    "erase everything",
)
_register(Edit("new line", [(VK_SHIFT, VK_RETURN)]), "new line", "next line", "line break")
_register(Edit("new paragraph", [(VK_SHIFT, VK_RETURN), (VK_SHIFT, VK_RETURN)]), "new paragraph")


def _normalize(text: str) -> str:
    text = re.sub(r"[^\w' ]+", " ", text.lower())
    return _POLITE.sub("", re.sub(r"\s+", " ", text).strip()).strip()


def parse_edit(text: str) -> Edit | None:
    """The edit command an utterance is, or None if it should be typed."""
    said = _normalize(text)
    if said in _FIXED:
        return _FIXED[said]
    match = _DELETE_WORDS.match(said)
    if match:
        count_words = match.group("n")
        if count_words in (None, "one", "a", "1"):
            count = 1
        else:
            digits = number_digits(count_words.split())
            if digits is None or not digits.isdigit():
                return None
            count = int(digits)
        if 1 <= count <= MAX_WORDS:
            plural = "s" if count > 1 else ""
            return Edit(f"delete {count} word{plural}", [(VK_CONTROL, VK_BACK)] * count)
    return None


# A comma before the keyword goes ("Hi Sam, new line"); a full stop stays ("Done. New paragraph").
_BREAK = re.compile(r",?\s*\bnew (line|paragraph)\b[,.;:]?\s*", re.IGNORECASE)


def format_text(text: str) -> str:
    """Turn spoken 'new line' / 'new paragraph' inside a sentence into line breaks."""
    out = _BREAK.sub(lambda m: "\n" if m.group(1).lower() == "line" else "\n\n", text)
    return re.sub(r"\n(\w)", lambda m: "\n" + m.group(1).upper(), out)
