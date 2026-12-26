"""Fast path: turn a short command into (action, element) with a grammar and fuzzy matching, no LLM.

Anything this cannot resolve confidently is returned as NO_MATCH or AMBIGUOUS so a model can decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from rapidfuzz import fuzz
from rapidfuzz.utils import default_process

Verb = Literal["auto", "toggle", "turn_on", "turn_off", "select", "expand", "collapse", "type", "set_value", "focus"]
DEICTIC = frozenset({"this", "that", "it", "here", "this one", "that one", "this thing", "that thing"})
MIN_SCORE = 75.0
AMBIGUITY_MARGIN = 3.0
EXACT_BONUS = 5.0
WORD_MATCH = 88.0  # allows "setting" for "settings", but not "select" for "deselect"
UNEXPLAINED_CAP = MIN_SCORE - AMBIGUITY_MARGIN - 1  # still offered as a candidate, never acted on

_POLITE = re.compile(r"^(?:(?:please|can you|could you|now)\b\s*)+|\s+please$", re.IGNORECASE)
_ARTICLE = re.compile(r"^(?:the|a|an|on|on the)\s+", re.IGNORECASE)
_RULES: list[tuple[re.Pattern[str], Verb]] = [
    (re.compile(r"^(?:type|enter|write)\s+(?P<text>.+?)\s+(?:in|into)\s+(?P<target>.+)$", re.I), "type"),
    (re.compile(r"^set\s+(?P<target>.+?)\s+to\s+(?P<text>.+)$", re.I), "set_value"),
    (re.compile(r"^(?:check|tick|(?:turn|switch)\s+on)\s+(?P<target>.+)$", re.I), "turn_on"),
    (re.compile(r"^(?:uncheck|untick|(?:turn|switch)\s+off)\s+(?P<target>.+)$", re.I), "turn_off"),
    (re.compile(r"^(?:turn|switch)\s+(?P<target>.+)\s+on$", re.I), "turn_on"),
    (re.compile(r"^(?:turn|switch)\s+(?P<target>.+)\s+off$", re.I), "turn_off"),
    (re.compile(r"^(?:toggle|switch)\s+(?P<target>.+)$", re.I), "toggle"),
    (re.compile(r"^(?:select|choose|pick)\s+(?P<target>.+)$", re.I), "select"),
    (re.compile(r"^expand\s+(?P<target>.+)$", re.I), "expand"),
    (re.compile(r"^collapse\s+(?P<target>.+)$", re.I), "collapse"),
    (re.compile(r"^(?:focus|go\s+to)\s+(?P<target>.+)$", re.I), "focus"),
    (re.compile(r"^(?:click|press|tap|hit|open|invoke|push)\s+(?P<target>.+)$", re.I), "auto"),
]
# "don't click X". The verb is required, so a button named "Don't save" can still be pressed by its name.
_NEGATED = re.compile(
    r"^(?:don['\u2019]?t|do\s+not|never|not)\s+(?:ever\s+)?"
    r"(?:type|enter|write|set|toggle|check|uncheck|tick|untick|turn|switch|select|choose|pick|expand|collapse|"
    r"focus|go\s+to|click|press|tap|hit|open|invoke|push)\b",
    re.IGNORECASE,
)
# Words that describe a control rather than name it, and the control types they describe (None: any type).
# They count only for those types: "Copy link" must not press a Copy button.
_TYPE_WORDS: dict[str, frozenset[str] | None] = {
    "button": None,
    "icon": None,
    "link": frozenset({"Hyperlink"}),
    "tab": frozenset({"TabItem"}),
    "menu": frozenset({"MenuItem", "Menu"}),
    "item": frozenset({"MenuItem", "ListItem", "TreeItem", "DataItem"}),
    "option": frozenset({"RadioButton", "ListItem", "MenuItem"}),
    "checkbox": frozenset({"CheckBox"}),
    "check": frozenset({"CheckBox"}),
    "box": frozenset({"CheckBox", "Edit", "ComboBox", "Document"}),
    "text": frozenset({"Edit", "Document"}),
    "field": frozenset({"Edit", "ComboBox", "Document"}),
    "dropdown": frozenset({"ComboBox"}),
    "list": frozenset({"ComboBox", "List"}),
}
# Which UIA capabilities make an element a valid target for each verb.
_NEEDS: dict[Verb, frozenset[str]] = {
    "auto": frozenset({"invoke", "toggle", "select", "expand"}),
    "toggle": frozenset({"toggle"}),
    "turn_on": frozenset({"toggle"}),
    "turn_off": frozenset({"toggle"}),
    "select": frozenset({"select"}),
    "expand": frozenset({"expand"}),
    "collapse": frozenset({"expand"}),
    "set_value": frozenset({"set_value"}),
    "type": frozenset({"set_value"}),
    "focus": frozenset(),
}
_TEXT_TYPES = frozenset({"Edit", "Document", "ComboBox"})


class NegatedCommand(ValueError):
    """The user said not to do something."""


@dataclass(frozen=True)
class Command:
    verb: Verb
    target: str
    text: str | None = None

    @property
    def deictic(self) -> bool:
        return self.target.casefold() in DEICTIC


@dataclass(frozen=True)
class Candidate:
    element: dict[str, Any]
    score: float


@dataclass(frozen=True)
class Resolution:
    status: Literal["match", "ambiguous", "no_match", "disabled"]
    command: Command
    best: Candidate | None = None
    alternatives: list[Candidate] = field(default_factory=list)


def _clean_target(target: str) -> str:
    target = target.strip().strip(".!?\"'")
    while True:
        new = _ARTICLE.sub("", target)
        if new == target:
            return target
        target = new


def parse(command: str) -> Command:
    """Parse a spoken or typed command. Unrecognised phrasing is treated as 'click <command>'."""
    text = _POLITE.sub("", command.strip()).strip()
    if not text:
        raise ValueError("empty command")
    if _NEGATED.match(text):
        raise NegatedCommand("the command says not to do this, so nothing was done")
    for pattern, verb in _RULES:
        m = pattern.match(text)
        if m:
            groups = m.groupdict()
            return Command(verb, _clean_target(groups["target"]), groups.get("text"))
    return Command("auto", _clean_target(text))


def split_identifier(aid: str) -> str:
    """'num7Button' -> 'num 7 Button', 'clear_entry' -> 'clear entry'."""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[0-9])(?=[A-Za-z])|[_\-]+", " ", aid)
    return spaced.strip()


def _joined(words: list[str]) -> set[str]:
    """Each word, plus each run of 2-3 neighbours written as one ('wi', 'fi' -> also 'wifi')."""
    return {"".join(words[i : i + n]) for n in (1, 2, 3) for i in range(len(words) - n + 1)}


def _same_word(a: str, b: str) -> bool:
    if any(ch.isdigit() for ch in a + b):
        return a == b  # 100 is not nearly 1000
    return fuzz.ratio(a, b) >= WORD_MATCH


def _explained(target: str, label: str, types: set[str]) -> bool:
    """Whether every word of the target is in the label, or describes the type of control.

    token_set_ratio gives 100 when either side contains the other, so "Save as" and "Copy the whole
    disk" would otherwise be perfect matches for Save and Copy.
    """
    words = target.split()
    known = _joined(label.split())
    split_in_label = [
        {i, i + 1} for i in range(len(words) - 1) if words[i] + words[i + 1] in known
    ]  # "back space" -> Backspace
    covered = set().union(*split_in_label)
    for i, word in enumerate(words):
        if i in covered or any(_same_word(word, k) for k in known):
            continue
        if word not in _TYPE_WORDS:
            return False
        allowed = _TYPE_WORDS[word]
        if allowed is not None and not allowed & types:
            return False
    return True


def _label_score(target: str, label: str, types: set[str]) -> float:
    target, label = default_process(target), default_process(label)
    if not target or not label:
        return 0.0
    if target.replace(" ", "") == label.replace(" ", ""):  # also "wifi" for "Wi-Fi"
        return 100.0 + EXACT_BONUS
    score = float(fuzz.token_set_ratio(target, label))
    return score if _explained(target, label, types) else min(score, UNEXPLAINED_CAP)


def _score(target: str, element: dict[str, Any], types: set[str]) -> float:
    best = _label_score(target, element.get("name") or "", types)
    aid = element.get("aid")
    if aid:
        best = max(best, 0.9 * min(100.0, _label_score(target, split_identifier(aid), types)))
    return best


def _accepts(verb: Verb, element: dict[str, Any]) -> bool:
    needs = _NEEDS[verb]
    if not needs:
        return True
    if verb == "type" and element.get("type") in _TEXT_TYPES:
        return True
    return bool(needs & set(element.get("actions") or ()))


def actionable(verb: Verb, element: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The element itself, or its nearest ancestor (up to 3 levels) that can take the verb.

    It may be disabled: climbing past it would act on whatever contains it instead."""
    node: dict[str, Any] | None = element
    for _ in range(4):
        if node is None:
            return None
        if _accepts(verb, node):
            return node
        parent_id = node.get("parent")
        node = by_id.get(parent_id) if parent_id else None
    return None


def resolve(command: Command, elements: list[dict[str, Any]]) -> Resolution:
    by_id = {e["id"]: e for e in elements}
    best_by_target: dict[str, Candidate] = {}
    for element in elements:
        target = actionable(command.verb, element, by_id)
        if target is None:
            continue
        score = _score(command.target, element, {str(element.get("type")), str(target.get("type"))})
        if score <= 0:
            continue
        previous = best_by_target.get(target["id"])
        if previous is None or score > previous.score:
            best_by_target[target["id"]] = Candidate(target, score)
    ranked = sorted(best_by_target.values(), key=lambda c: c.score, reverse=True)
    disabled = next((c for c in ranked if not c.element.get("enabled", True)), None)
    ranked = [c for c in ranked if c.element.get("enabled", True)]
    if disabled and disabled.score >= MIN_SCORE and (not ranked or disabled.score > ranked[0].score):
        return Resolution("disabled", command, disabled)  # never press a weaker match in its place
    if not ranked or ranked[0].score < MIN_SCORE:
        return Resolution("no_match", command, alternatives=ranked[:3])
    best = ranked[0]
    close = [c for c in ranked[1:] if c.score >= best.score - AMBIGUITY_MARGIN]
    if close:
        return Resolution("ambiguous", command, best, [best, *close][:5])
    return Resolution("match", command, best)
