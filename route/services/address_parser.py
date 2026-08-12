"""
Parse OPIS truck-stop addresses into a highway + exit lookup key.

OPIS addresses are highway-exit descriptions, e.g.
    "I-44, EXIT 283 & US-69"      -> highways [I44, US69], exit "283"
    "I-29 & I-80, EXIT 3"          -> highways [I29, I80], exit "3"
    "US-46"                        -> highways [US46],      exit None

Interstates are listed first in ``highways`` because they are the most
reliable match against the OSM exit index.
"""

import re
from dataclasses import dataclass, field

_EXIT_RE = re.compile(r"EXIT\s*#?\s*(\d+[A-Za-z]?)", re.IGNORECASE)
# A highway token: 1-3 letters, a hyphen, then a number (optionally suffixed).
_HWY_RE = re.compile(r"\b([A-Za-z]{1,3})-(\d+[A-Za-z]?)\b")


@dataclass
class ParsedAddress:
    highways: list[str] = field(default_factory=list)  # canonical, interstates first
    exit: str | None = None


def parse_address(address: str) -> ParsedAddress:
    if not address:
        return ParsedAddress()

    exit_match = _EXIT_RE.search(address)
    exit_ref = exit_match.group(1).upper() if exit_match else None

    # Remove the EXIT clause so its number can't be misread as a highway.
    without_exit = _EXIT_RE.sub(" ", address)

    seen: list[str] = []
    for prefix, number in _HWY_RE.findall(without_exit):
        canon = f"{prefix.upper()}{number.upper()}"
        if canon not in seen:
            seen.append(canon)

    # Interstates (I##) first -- they match the motorway exit index best.
    interstates = [h for h in seen if h.startswith("I") and h[1:].isdigit()]
    others = [h for h in seen if h not in interstates]
    return ParsedAddress(highways=interstates + others, exit=exit_ref)
