"""Heuristic transport-mode inference from carrier name + event description."""

from __future__ import annotations

import re

# Ordered: first matching mode wins. Entries are regex patterns so short/ambiguous
# words (van, porto, nave, rail, train, air, volo) match whole words only.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "plane",
        re.compile(r"\b(?:flight|airport|aeroporto|air|by air|aircraft|aereo|volo)\b"),
    ),
    (
        "ship",
        re.compile(r"\b(?:vessel|port of|seaport|by sea|nave|porto|maritime)\b"),
    ),
    (
        "train",
        re.compile(r"\b(?:rail|train|treno)\b|ferroviar"),
    ),
    (
        "truck",
        re.compile(
            r"\b(?:out for delivery|courier|van|truck|road|in consegna|camion|su strada|delivery vehicle)\b"
        ),
    ),
]


def infer_transport_mode(carrier: str | None, description: str | None) -> str:
    """Return one of: plane, ship, train, truck, parcel (default)."""
    haystack = f"{carrier or ''} {description or ''}".lower()
    for mode, pattern in _PATTERNS:
        if pattern.search(haystack):
            return mode
    return "parcel"
