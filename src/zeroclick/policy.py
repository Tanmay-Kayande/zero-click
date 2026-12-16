"""Deterministic confirmation gate: decided in code from the target element, not by the model."""

from __future__ import annotations

import re
from typing import Any

_CONSEQUENTIAL = re.compile(
    r"\b(send|delete|remove|erase|discard|post|publish|submit|pay|purchase|buy|checkout|check out|order|"
    r"transfer|uninstall|format|empty|reset|sign out|log out|share|reply all|forward|accept|decline|"
    r"permanently|wipe|overwrite|replace all)\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_KEYS = re.compile(r"^(?:shift\+)?del(?:ete)?$", re.IGNORECASE)
_SAFE_PREFIXES = re.compile(r"^(?:minimi[sz]e|maximi[sz]e|restore|close)\b", re.IGNORECASE)


def confirmation_reason(element: dict[str, Any], action: str, window: str | None = None) -> str | None:
    """Return why this action needs the user's confirmation, or None if it may run directly."""
    if action in ("focus", "expand", "collapse"):
        return None
    name = str(element.get("name") or "")
    aid = str(element.get("aid") or "")
    accel = str(element.get("accel") or "")
    if _SAFE_PREFIXES.match(name):
        return None
    for label in (name, aid.replace("_", " ")):
        m = _CONSEQUENTIAL.search(label)
        if m:
            return f"'{name or aid}' looks consequential ({m.group(1).lower()})"
    if _DESTRUCTIVE_KEYS.match(accel):
        return f"'{name or aid}' is bound to {accel}"
    return None
