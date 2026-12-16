"""Fast path: turn a short command into (action, element) with a grammar and fuzzy matching, no LLM.

Anything this cannot resolve confidently is returned as NO_MATCH or AMBIGUOUS so a model can decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from rapidfuzz import fuzz
from rapidfuzz.utils import default_process

Verb = Literal["auto", "toggle", "select", "expand", "collapse", "type", "set_value", "focus"]
DEICTIC = frozenset({"this", "that", "it", "here", "this one", "that one", "this thing", "that thing"})
MIN_SCORE = 75.0
AMBIGUITY_MARGIN = 3.0
EXACT_BONUS = 5.0

_POLITE = re.compile(r"^(?:(?:please|can you|could you|now)\b\s*)+|\s+please$", re.IGNORECASE)
_ARTICLE = re.compile(r"^(?:the|a|an|on|on the)\s+", re.IGNORECASE)
_RULES: list[tuple[re.Pattern[str], Verb]] = [
    (re.compile(r"^(?:type|enter|write)\s+(?P<text>.+?)\s+(?:in|into)\s+(?P<target>.+)$", re.I), "type"),
    (re.compile(r"^set\s+(?P<target>.+?)\s+to\s+(?P<text>.+)$", re.I), "set_value"),
    (
        re.compile(r"^(?:toggle|check|uncheck|tick|untick|turn\s+on|turn\s+off|switch)\s+(?P<target>.+)$", re.I),
        "toggle",
    ),
    (re.compile(r"^(?:select|choose|pick)\s+(?P<target>.+)$", re.I), "select"),
    (re.compile(r"^expand\s+(?P<target>.+)$", re.I), "expand"),
    (re.compile(r"^collapse\s+(?P<target>.+)$", re.I), "collapse"),
    (re.compile(r"^(?:focus|go\s+to)\s+(?P<target>.+)$", re.I), "focus"),
    (re.compile(r"^(?:click|press|tap|hit|open|invoke|push)\s+(?P<target>.+)$", re.I), "auto"),
]
# Which UIA capabilities make an element a valid target for each verb.
_NEEDS: dict[Verb, frozenset[str]] = {
    "auto": frozenset({"invoke", "toggle", "select", "expand"}),
    "toggle": frozenset({"toggle"}),
    "select": frozenset({"select"}),
    "expand": frozenset({"expand"}),
    "collapse": frozenset({"expand"}),
    "set_value": frozenset({"set_value"}),
    "type": frozenset({"set_value"}),
    "focus": frozenset(),
}
_TEXT_TYPES = frozenset({"Edit", "Document", "ComboBox"})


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
    status: Literal["match", "ambiguous", "no_match"]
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


def _score(target: str, element: dict[str, Any]) -> float:
    best = 0.0
    name = element.get("name") or ""
    if name:
        best = fuzz.token_set_ratio(target, name, processor=default_process)
        if default_process(target) == default_process(name):
            best += EXACT_BONUS
    aid = element.get("aid")
    if aid:
        best = max(best, 0.9 * fuzz.token_set_ratio(target, split_identifier(aid), processor=default_process))
    return float(best)


def _accepts(verb: Verb, element: dict[str, Any]) -> bool:
    needs = _NEEDS[verb]
    if not needs:
        return True
    if verb == "type" and element.get("type") in _TEXT_TYPES:
        return True
    return bool(needs & set(element.get("actions") or ()))


def actionable(verb: Verb, element: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The element itself, or its nearest ancestor (up to 3 levels) that can take the verb."""
    node: dict[str, Any] | None = element
    for _ in range(4):
        if node is None:
            return None
        if _accepts(verb, node) and node.get("enabled", True):
            return node
        parent_id = node.get("parent")
        node = by_id.get(parent_id) if parent_id else None
    return None


def resolve(command: Command, elements: list[dict[str, Any]]) -> Resolution:
    by_id = {e["id"]: e for e in elements}
    best_by_target: dict[str, Candidate] = {}
    for element in elements:
        score = _score(command.target, element)
        if score <= 0:
            continue
        target = actionable(command.verb, element, by_id)
        if target is None:
            continue
        previous = best_by_target.get(target["id"])
        if previous is None or score > previous.score:
            best_by_target[target["id"]] = Candidate(target, score)
    ranked = sorted(best_by_target.values(), key=lambda c: c.score, reverse=True)
    if not ranked or ranked[0].score < MIN_SCORE:
        return Resolution("no_match", command, alternatives=ranked[:3])
    best = ranked[0]
    close = [c for c in ranked[1:] if c.score >= best.score - AMBIGUITY_MARGIN]
    if close:
        return Resolution("ambiguous", command, best, [best, *close][:5])
    return Resolution("match", command, best)
