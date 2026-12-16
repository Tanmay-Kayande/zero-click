from __future__ import annotations

import pytest

from tests.conftest import CALC, el
from zeroclick import reflex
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
        ("turn on Bluetooth", "toggle", "Bluetooth", None),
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


def test_resolve_skips_disabled() -> None:
    elements = [el(0, "Save", actions=["invoke"], enabled=False)]
    assert reflex.resolve(reflex.parse("click save"), elements).status == "no_match"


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
