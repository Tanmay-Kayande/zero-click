"""Turn one utterance into several single-element commands, with no LLM.

- Arithmetic: "add ten to seven, then multiply it by fifteen" -> click One, Zero, Plus, Seven, ...
  Button names are those of Windows Calculator (and most calculators): digits spelled out, Plus,
  Minus, Multiply by, Divide by, Equals, Decimal separator.
- Functions of one number act on the number before them, as the Calculator buttons do:
  "square root of eighty one" -> Eight, One, Square root; "twelve squared", "reciprocal of four",
  "negative three", "fifty percent of two hundred" -> Two, Zero, Zero, Multiply by, Five, Zero, Percent.
- Spoken numbers: "seventeen", "one seven", "twenty five", "three point five", "1,000".
- Chained steps: "click file then click save as" -> two commands.
"""

from __future__ import annotations

import re

UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
}  # fmt: skip
TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}  # fmt: skip
TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip
SCALES = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
# Operator words that are safe to press with no number spoken ("equal to", "divide"); "add", "x" or
# "over" alone more likely name some other button.
BARE_OPERATORS = {"plus", "minus", "times", "multiply", "multiplied", "divide", "divided", "equals", "equal"}
NUMBER_WORDS = set(UNITS) | set(TEENS) | set(TENS) | set(SCALES) | {"point"}
DIGIT_NAMES = ["Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]

OPERATORS = {
    "plus": "Plus", "add": "Plus",
    "minus": "Minus", "subtract": "Minus", "less": "Minus",
    "times": "Multiply by", "multiply": "Multiply by", "multiplied": "Multiply by", "x": "Multiply by",
    "over": "Divide by", "divide": "Divide by", "divided": "Divide by",
    "equals": "Equals", "equal": "Equals", "makes": "Equals",
}  # fmt: skip
# Calculator buttons that act on the number already shown. The words are the planner's own tokens:
# rewrites below turn spoken forms ("square root of x", "negative x") into "x <token>".
UNARY = {
    "_sqrt_": "Square root", "_square_": "Square", "squared": "Square", "_recip_": "Reciprocal",
    "_neg_": "Positive negative", "percent": "Percent",
}  # fmt: skip
FILLER = {
    "okay", "ok", "alright", "please", "do", "calculate", "compute", "what", "what's", "whats", "is", "the",
    "a", "it", "that", "this", "everything", "result", "answer", "and", "then", "now", "again", "so", "um",
    "uh", "to", "by", "with", "into", "from", "after", "can", "you", "click", "press", "type", "enter",
}  # fmt: skip

_NUM = r"(?:\d+(?:\.\d+)?|" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r")(?:\s+(?:\d+|"
_NUM += "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r"))*"
_CURRENT = r"(?:it|that|this|everything|the result|the answer)"
_REWRITES = [
    # functions of one number: the number goes first, then the button ("square root of nine" -> "nine _sqrt_")
    (re.compile(rf"\bsquare root (?:of )?({_NUM})\b"), r"\1 _sqrt_"),
    (re.compile(rf"\bsquare root(?: of {_CURRENT})?"), "_sqrt_"),
    (re.compile(rf"\bsquare (?:of )?({_NUM})\b"), r"\1 _square_"),
    (re.compile(rf"\bsquare {_CURRENT}\b"), "_square_"),
    (re.compile(rf"\breciprocal (?:of )?({_NUM})\b"), r"\1 _recip_"),
    (re.compile(rf"\breciprocal(?: of {_CURRENT})?"), "_recip_"),
    (re.compile(rf"\b(?:negative|negate) ({_NUM})\b"), r"\1 _neg_"),
    (re.compile(rf"\bnegate(?: {_CURRENT})?"), "_neg_"),
    # "fifty percent of two hundred" -> "two hundred times fifty percent" (Calculator's x * y %)
    (re.compile(rf"\b({_NUM}) percent of ({_NUM})\b"), r"\2 times \1 percent"),
    # "add ten to seven" -> "seven plus ten"; "add ten to it" -> "plus ten"
    (re.compile(rf"\badd ({_NUM}) to ({_NUM})\b"), r"\2 plus \1"),
    (re.compile(rf"\badd ({_NUM}) to {_CURRENT}\b"), r"plus \1"),
    (re.compile(rf"\bsubtract ({_NUM}) from ({_NUM})\b"), r"\2 minus \1"),
    (re.compile(rf"\bsubtract ({_NUM}) from {_CURRENT}\b"), r"minus \1"),
    (re.compile(rf"\bmultiply ({_NUM}) (?:by|with) ({_NUM})\b"), r"\1 times \2"),
    (re.compile(rf"\bdivide ({_NUM}) (?:by|with|into) ({_NUM})\b"), r"\1 over \2"),
    (re.compile(rf"\b(?:multiply|multiplied)(?: {_CURRENT})?(?: by| with)?\b"), "times"),
    (re.compile(rf"\b(?:divide|divided)(?: {_CURRENT})?(?: by| with| into)?\b"), "over"),
    # "equal to" is often heard as "equal two" / "equals too" (seen live); in arithmetic it always means =
    (re.compile(r"\bequals? (?:to|two|too)\b"), "equals"),
]
_SYMBOLS = [
    (re.compile(r"(?<=\d),(?=\d{3}\b)"), ""),  # 1,000 -> 1000
    (re.compile(r"\+"), " plus "),
    (re.compile(r"(?<=[\d\s])[-\u2212](?=\s*\d)"), " minus "),
    (re.compile(r"[*\u00d7]"), " times "),
    (re.compile(r"[/\u00f7]"), " over "),
    (re.compile(r"="), " equals "),
    (re.compile(r"%"), " percent "),
]
_STEP_SPLIT = re.compile(r"\s*(?:,\s*)?\b(?:and then|after that|then)\b\s*|\s*;\s*")


def _normalize(text: str) -> str:
    text = text.lower()
    for pattern, repl in _SYMBOLS:
        text = pattern.sub(repl, text)
    text = re.sub(r"[^\w'. ]+", " ", text)
    text = re.sub(r"\.(?!\d)", " ", text)  # sentence full stops, not decimal points
    return re.sub(r"\s+", " ", text).strip()


def number_digits(words: list[str]) -> str | None:
    """Spoken number words to a digit string: ['seventy', 'nine'] -> '79', ['one', 'seven'] -> '17'."""
    if not words:
        return None
    if "point" in words:
        i = words.index("point")
        whole = number_digits(words[:i]) if i else "0"
        frac = [str(UNITS[w]) if w in UNITS else w for w in words[i + 1 :]]
        if whole is None or not frac or not all(f.isdigit() for f in frac):
            return None
        return f"{whole}.{''.join(frac)}"
    if len(words) > 1 and all(w in UNITS or w.isdigit() for w in words):
        return "".join(str(UNITS[w]) if w in UNITS else w for w in words)  # digit by digit: "one seven"
    total, current = 0, 0
    for i, w in enumerate(words):
        prev = words[i - 1] if i else None
        if w.isdigit():
            if len(words) > 1:
                return None
            return w
        if w in UNITS:
            if prev in UNITS or prev in TEENS:
                return None
            current += UNITS[w]
        elif w in TEENS:
            if prev in UNITS or prev in TEENS or prev in TENS:
                return None
            current += TEENS[w]
        elif w in TENS:
            if current % 100:
                return None
            current += TENS[w]
        elif w in SCALES:
            scale = SCALES[w]
            if scale == 100:
                current = (current or 1) * 100
            else:
                total += (current or 1) * scale
                current = 0
        else:
            return None
    return str(total + current)


def arithmetic_keys(text: str) -> list[str] | None:
    """Calculator button names for an arithmetic utterance, or None if it isn't one.

    Every word must be a number, an operator or filler, and at least one number must be present.
    An Equals press is added when the utterance has an operator and ends on a number.
    """
    normalized = _normalize(text)
    for pattern, repl in _REWRITES:
        normalized = pattern.sub(repl, normalized)
    keys: list[str] = []
    pending: list[str] = []
    saw_number = saw_operator = False

    def flush() -> bool:
        nonlocal saw_number
        if not pending:
            return True
        digits = number_digits(pending)
        pending.clear()
        if digits is None:
            return False
        keys.extend("Decimal separator" if d == "." else DIGIT_NAMES[int(d)] for d in digits)
        saw_number = True
        return True

    for word in normalized.split():
        if word in NUMBER_WORDS or re.fullmatch(r"\d+(?:\.\d+)?", word):
            pending.extend([*word.replace(".", " point ").split()] if "." in word else [word])
        elif word in OPERATORS:
            if not flush():
                return None
            key = OPERATORS[word]
            if key != "Equals":
                saw_operator = True
            if keys and keys[-1] in ("Plus", "Minus", "Multiply by", "Divide by") and key != "Equals":
                keys[-1] = key  # "plus minus": the last operator wins, as on a calculator
            else:
                keys.append(key)
        elif word in UNARY:
            if not flush():
                return None
            keys.append(UNARY[word])
        elif word == "and" and pending and pending[-1] in SCALES:
            continue  # "one hundred and five" is one number
        elif word in FILLER:
            if not flush():
                return None
        else:
            return None
    if not flush():
        return None
    if not saw_number:
        operator_words = [w for w in normalized.split() if w in OPERATORS]
        if keys and all(w in BARE_OPERATORS for w in operator_words):
            return keys  # "equal to", "divide", "square root of it": buttons that act on what is shown
        return None
    if saw_operator and keys[-1] in [*DIGIT_NAMES, "Decimal separator", *UNARY.values()]:
        keys.append("Equals")
    return keys


def split_steps(text: str) -> list[str]:
    """'click file then click save as' -> ['click file', 'click save as']."""
    parts = [p.strip(" ,.") for p in _STEP_SPLIT.split(text)]
    return [p for p in parts if p]
