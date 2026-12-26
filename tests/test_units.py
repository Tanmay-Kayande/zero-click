from __future__ import annotations

import time
from typing import Any

import pytest
import uiautomation

from tests.conftest import CALC, el
from zeroclick import reflex, worker
from zeroclick.guard import DOUBLE_TAP_S, GuardState
from zeroclick.policy import confirmation_reason
from zeroclick.protocol import Request, WorkerError, decode_response, encode_err, encode_ok, parse_element_id
from zeroclick.wininput import to_absolute, utf16_units
from zeroclick.worker import is_icon_glyph

# ---- protocol --------------------------------------------------------------------------------


def test_request_roundtrip() -> None:
    req = Request(3, "snapshot", {"window": "Calc"})
    assert Request.decode(req.encode().decode()) == req


@pytest.mark.parametrize("line", ['{"cmd": "x"}', '{"id": "1", "cmd": "x"}', '{"id": 1, "cmd": "x", "args": []}', "[]"])
def test_request_rejects_malformed(line: str) -> None:
    with pytest.raises(WorkerError) as exc:
        Request.decode(line)
    assert exc.value.code == "BAD_REQUEST"


def test_response_ok_and_error() -> None:
    assert decode_response(encode_ok(1, {"a": "ü"}), 1) == {"a": "ü"}
    with pytest.raises(WorkerError) as exc:
        decode_response(encode_err(2, "STALE", "gone"), 2)
    assert exc.value.code == "STALE"


def test_response_id_mismatch_is_protocol_error() -> None:
    with pytest.raises(WorkerError) as exc:
        decode_response(encode_ok(1, None), 2)
    assert exc.value.code == "PROTOCOL"


def test_parse_element_id() -> None:
    assert parse_element_id("a1b2.s3.17") == ("a1b2.s3", 17)
    for bad in ("17", "a.s1.", "a.s1.x", ""):
        with pytest.raises(WorkerError):
            parse_element_id(bad)


# ---- input mapping ---------------------------------------------------------------------------


def test_to_absolute_corners_and_negative_origin() -> None:
    assert to_absolute(0, 0, 0, 0, 1920, 1080) == (0, 0)
    assert to_absolute(1919, 1079, 0, 0, 1920, 1080) == (65535, 65535)
    # monitor left of the primary: virtual desktop starts at -1920
    assert to_absolute(-1920, 0, -1920, 0, 3840, 1080) == (0, 0)
    assert to_absolute(0, 0, -1920, 0, 3840, 1080)[0] == round(1920 * 65535 / 3839)


def test_to_absolute_rejects_offscreen() -> None:
    with pytest.raises(ValueError):
        to_absolute(1920, 10, 0, 0, 1920, 1080)


def test_utf16_units_surrogates() -> None:
    assert utf16_units("a") == [0x61]
    assert utf16_units("😀") == [0xD83D, 0xDE00]


def test_icon_glyph_filter() -> None:
    assert is_icon_glyph("")
    assert not is_icon_glyph("7")
    assert not is_icon_glyph("")


# ---- reflex ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "verb", "target", "payload"),
    [
        ("click the Save button", "auto", "Save button", None),
        ("please press OK", "auto", "OK", None),
        ("Seven", "auto", "Seven", None),
        ("type hello world into the search box", "type", "search box", "hello world"),
        ("set Font size to 14", "set_value", "Font size", "14"),
        ("turn on Bluetooth", "turn_on", "Bluetooth", None),
        ("select Dark", "select", "Dark", None),
        ("click this", "auto", "this", None),
    ],
)
def test_parse(text: str, verb: str, target: str, payload: str | None) -> None:
    cmd = reflex.parse(text)
    assert (cmd.verb, cmd.target, cmd.text) == (verb, target, payload)


def test_parse_empty() -> None:
    with pytest.raises(ValueError):
        reflex.parse("  please ")


def test_deictic() -> None:
    assert reflex.parse("click this").deictic
    assert not reflex.parse("click thistle").deictic


def test_resolve_child_text_maps_to_actionable_parent() -> None:
    res = reflex.resolve(reflex.parse("click 7"), CALC)
    assert res.status == "match" and res.best is not None
    assert res.best.element["name"] == "Seven"


def test_resolve_exact_name_beats_superstrings() -> None:
    res = reflex.resolve(reflex.parse("press clear"), CALC)
    assert res.status == "match" and res.best is not None
    assert res.best.element["name"] == "Clear"


def test_resolve_uses_automation_id() -> None:
    elements = [el(0, "", actions=["invoke"], aid="settingsButton")]
    res = reflex.resolve(reflex.parse("click settings"), elements)
    assert res.status == "match"


def test_resolve_respects_verb_capability() -> None:
    res = reflex.resolve(reflex.parse("toggle plus"), CALC)
    assert res.status == "no_match"  # Plus cannot toggle


def test_resolve_ambiguous_duplicates() -> None:
    elements = [el(0, "OK", actions=["invoke"]), el(1, "OK", actions=["invoke"])]
    res = reflex.resolve(reflex.parse("click OK"), elements)
    assert res.status == "ambiguous" and len(res.alternatives) == 2


def test_resolve_does_not_match_disabled() -> None:
    elements = [el(0, "Save", actions=["invoke"], enabled=False)]
    assert reflex.resolve(reflex.parse("click save"), elements).status == "disabled"


def test_resolve_no_match_low_score() -> None:
    assert reflex.resolve(reflex.parse("click zebra stripes"), CALC).status == "no_match"


def test_split_identifier() -> None:
    assert reflex.split_identifier("num7Button") == "num 7 Button"
    assert reflex.split_identifier("clear_entry") == "clear entry"


# ---- policy ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Send", "Delete", "Move to Recycle Bin and delete", "Submit order", "Reply all"])
def test_policy_flags_consequential(name: str) -> None:
    assert confirmation_reason({"name": name}, "invoke") is not None


@pytest.mark.parametrize("name", ["Seven", "Close Calculator", "Minimize", "Sender name", "Search"])
def test_policy_allows_ordinary(name: str) -> None:
    assert confirmation_reason({"name": name}, "invoke") is None


def test_policy_ignores_focus_and_expand() -> None:
    assert confirmation_reason({"name": "Delete"}, "focus") is None


def test_policy_checks_automation_id() -> None:
    assert confirmation_reason({"name": "", "aid": "btn_delete"}, "invoke") is not None


# ---- guard -----------------------------------------------------------------------------------


def test_guard_double_escape_stops_and_resume_clears() -> None:
    g = GuardState(pause_s=0)
    g.on_escape(10.0)
    assert g.blocked_reason(10.1) is None
    g.on_escape(10.0 + DOUBLE_TAP_S / 2)
    assert (g.blocked_reason(11.0) or "").startswith("STOPPED")
    g.resume()
    assert g.blocked_reason(11.0) is None


def test_guard_slow_escapes_do_not_stop() -> None:
    g = GuardState(pause_s=0)
    g.on_escape(1.0)
    g.on_escape(1.0 + DOUBLE_TAP_S + 0.1)
    assert not g.stopped


def test_guard_human_mouse_pauses() -> None:
    g = GuardState(pause_s=1.0)
    g.on_human_mouse(5.0)
    assert (g.blocked_reason(5.5) or "").startswith("PAUSED")
    assert g.blocked_reason(6.1) is None


# ---- worker: naming from content, cold Chromium trees ----------------------------------------


class _Kids:
    def __init__(self, items: list[_Node]) -> None:
        self.items = items
        self.Length = len(items)

    def GetElement(self, i: int) -> _Node:
        return self.items[i]


class _Node:
    """Stands in for a cached IUIAutomationElement."""

    def __init__(self, name: str = "", *children: _Node, **props: Any) -> None:
        self.props: dict[Any, Any] = {
            worker._CACHED_PROPS["name"]: name,
            worker._CACHED_PROPS["rect"]: (0, 0, 50, 20),
            worker._CACHED_PROPS["offscreen"]: False,
        }
        for key, value in props.items():
            self.props[worker._CACHED_PROPS[key]] = value
        self.children = list(children)

    def GetCachedPropertyValue(self, prop: Any) -> Any:
        return self.props.get(prop)

    def GetCachedChildren(self) -> _Kids | None:
        return _Kids(self.children) if self.children else None


def test_content_label_takes_nearest_text_first() -> None:
    node = _Node("", _Node("", _Node("Deep")), _Node("Inbox"), _Node("12"))
    assert worker.content_label(node) == "Inbox 12 Deep"


def test_content_label_skips_icons_duplicates_and_big_containers() -> None:
    assert worker.content_label(_Node("", _Node("\ue713"), _Node("Settings"), _Node("Settings"))) == "Settings"
    big = _Node("", *[_Node(f"item {i}") for i in range(worker.CONTENT_MAX_NODES)])
    assert worker.content_label(big) == ""
    assert worker.content_label(_Node("")) == ""


def test_content_label_truncates() -> None:
    label = worker.content_label(_Node("", _Node("word " * 40)))
    assert len(label) <= worker.CONTENT_MAX_CHARS and label.endswith("...")


def test_cached_info_names_unnamed_clickable_group_from_content() -> None:
    group = _Node("", _Node("Compose"), invoke=True)
    info = worker._cached_info(group)
    assert info is not None
    assert info["name"] == "Compose" and info["name_from"] == "content"
    named = worker._cached_info(_Node("Send", _Node("Compose"), invoke=True))
    assert named is not None and named["name"] == "Send" and "name_from" not in named


def test_cached_info_never_labels_password_fields_from_content() -> None:
    field = _Node("", _Node("hunter2"), set_value=True, password=True)
    info = worker._cached_info(field)
    assert info is not None and info["name"] == "" and info["password"]


class _Window:
    ClassName = worker.CHROMIUM_CLASS
    Name = "Electron app"
    NativeWindowHandle = 0


def _snapshot_with_reads(monkeypatch: pytest.MonkeyPatch, reads: list[int], cls: str) -> tuple[dict[str, Any], int]:
    w = worker.Worker()
    window = _Window()
    window.ClassName = cls
    calls = 0

    def fake_walk(*_: Any) -> tuple[list[Any], list[dict[str, Any]], str | None]:
        nonlocal calls
        n = reads[min(calls, len(reads) - 1)]
        calls += 1
        return [object()] * n, [{"id": f"k.{i}", "actions": ["invoke"]} for i in range(n)], None

    monkeypatch.setattr(w, "_find_window", lambda _title: window)
    monkeypatch.setattr(w, "_walk", fake_walk)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    return w.cmd_snapshot({}), calls


def test_snapshot_rereads_a_cold_chromium_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    result, calls = _snapshot_with_reads(monkeypatch, [4, 4, 130], worker.CHROMIUM_CLASS)
    assert calls == 3 and len(result["elements"]) == 130 and "sparse" not in result


def test_snapshot_flags_a_chromium_tree_that_stays_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter(range(0, 1000))
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks) * 0.25)
    result, calls = _snapshot_with_reads(monkeypatch, [2], worker.CHROMIUM_CLASS)
    assert calls > 1 and "sparse" in result


def test_snapshot_does_not_retry_other_apps(monkeypatch: pytest.MonkeyPatch) -> None:
    result, calls = _snapshot_with_reads(monkeypatch, [2], "Notepad")
    assert calls == 1 and "sparse" not in result


def test_nested_groups_named_from_the_same_text_keep_one_name() -> None:
    infos = [
        {"id": "k.0", "name": "Back", "type": "Group", "actions": ["invoke"], "name_from": "content"},
        {"id": "k.1", "name": "Back", "type": "Group", "actions": ["invoke"], "name_from": "content", "parent": "k.0"},
        {"id": "k.2", "name": "Back", "type": "Text", "actions": [], "parent": "k.1"},
    ]
    worker._dedupe_content_names(infos)
    assert infos[0]["name"] == "" and "name_from" not in infos[0]
    assert infos[1]["name"] == "Back"
    resolution = reflex.resolve(reflex.parse("click back"), infos)
    assert resolution.status == "match" and resolution.best is not None and resolution.best.element["id"] == "k.1"


def test_group_wrapping_its_own_control_is_not_named_from_content() -> None:
    # Live case (Claude app): Group > Button "Back". Naming the Group "Back" made "click back" ambiguous.
    assert worker.content_label(_Node("", _Node("Back", invoke=True))) == ""
    assert worker.content_label(_Node("", _Node("", _Node("Back")), _Node("Close", toggle=True))) == ""


def test_snapshot_of_minimized_window_says_so_and_skips_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "_is_minimized", lambda _hwnd: True)
    result, calls = _snapshot_with_reads(monkeypatch, [2], worker.CHROMIUM_CLASS)
    assert calls == 1 and "minimized" in result and "sparse" not in result


def test_find_window_prefers_a_visible_window_over_a_minimized_chrome(monkeypatch: pytest.MonkeyPatch) -> None:
    # Minimized Chrome reports IsOffscreen=False; _top_windows now marks it offscreen via IsIconic.
    windows = [
        {"element": "minimized", "title": "Inbox - Chrome", "offscreen": True, "minimized": True},
        {"element": "visible", "title": "Inbox - Chrome", "offscreen": False, "minimized": False},
    ]
    monkeypatch.setattr(worker, "_top_windows", lambda: windows)
    monkeypatch.setattr(uiautomation.Control, "CreateControlFromElement", staticmethod(lambda element: element))
    assert worker.Worker()._find_window("inbox") == "visible"
