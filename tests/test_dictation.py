from __future__ import annotations

import pytest

from zeroclick.dictation import VK_BACK, VK_CONTROL, VK_DELETE, VK_RETURN, VK_SHIFT, VK_Z, format_text, parse_edit


@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("Delete that.", "undo last dictation"),
        ("Scratch that!", "undo last dictation"),
        ("Delete one word.", "delete 1 word"),  # said live during dictation
        ("delete last word", "delete 1 word"),
        ("Delete the last three words.", "delete 3 words"),
        ("delete 2 words", "delete 2 words"),
        ("Delete everything.", "delete everything"),
        ("Clear all", "delete everything"),
        ("Please select all.", "select all"),
        ("Undo.", "undo"),
        ("New line.", "new line"),
        ("New paragraph", "new paragraph"),
    ],
)
def test_edit_commands(said: str, name: str) -> None:
    edit = parse_edit(said)
    assert edit is not None and edit.name == name


@pytest.mark.parametrize(
    "said",
    [
        "Can you check what is typed here and delete everything?",  # a request, not a command: typed
        "I want to type a mail.",
        "Clear this.",
        "Delete the file from the server.",
        "delete fifty words",  # over the limit
        "Hello there.",
        "",
    ],
)
def test_other_speech_is_typed(said: str) -> None:
    assert parse_edit(said) is None


def test_chords() -> None:
    three = parse_edit("delete three words")
    everything = parse_edit("delete everything")
    assert three is not None and three.chords == [(VK_CONTROL, VK_BACK)] * 3
    assert everything is not None and everything.chords[-1] == (VK_DELETE,)
    assert parse_edit("delete that").chords == [(VK_CONTROL, VK_Z)]  # type: ignore[union-attr]
    assert parse_edit("new line").chords == [(VK_SHIFT, VK_RETURN)]  # type: ignore[union-attr]


def test_inline_line_breaks() -> None:
    assert format_text("Hi Sam, new line. Thanks for the notes.") == "Hi Sam\nThanks for the notes."
    assert format_text("First point. New paragraph. second point.") == "First point.\n\nSecond point."
    assert format_text("Nothing to change here.") == "Nothing to change here."
