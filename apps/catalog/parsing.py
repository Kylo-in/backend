# apps/catalog/parsing.py
#
# Amount parsing shared by the catalog write path (clean_values stores
# numeric bounds at save time) and the suggest_from_catalog tool (visitor
# constraint parsing). ONE parser, so what saves is exactly what filters.
#
# Handles Indian + western units: "40 lakhs", "1.2 cr", "₹45,00,000",
# "500k", "2m". Absolute floats out; [] when nothing parseable.

import re

AMOUNT_RE = re.compile(
    r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<unit>crores?|crs?|lakhs?|lacs?|lakh|l\b|k\b|thousand|millions?|mn\b|m\b|billions?|bn\b)?",
    re.IGNORECASE,
)
UNIT_MULT = {
    "crore": 1e7, "crores": 1e7, "cr": 1e7, "crs": 1e7,
    "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "l": 1e5,
    "k": 1e3, "thousand": 1e3,
    "m": 1e6, "mn": 1e6, "million": 1e6, "millions": 1e6,
    "bn": 1e9, "billion": 1e9, "billions": 1e9,
}


def find_amounts(text: str) -> list:
    """All amounts in `text`, in order, as (raw_number, multiplier_or_None)."""
    out = []
    for m in AMOUNT_RE.finditer(text or ""):
        try:
            n = float(m.group("num").replace(",", ""))
        except ValueError:
            continue
        unit = (m.group("unit") or "").lower()
        out.append((n, UNIT_MULT.get(unit)))
    return out


def parse_amounts(text: str) -> list:
    """All amounts found in `text`, in order, as absolute floats.

    A unitless number followed by a unit-bearing one inherits its multiplier
    ("40-60 lakhs" → 40 lakhs, 60 lakhs)."""
    found = find_amounts(text)
    out = []
    for i, (n, mult) in enumerate(found):
        if mult is None:
            # inherit the next explicit unit in the phrase, if any
            mult = next((m for _, m in found[i + 1:] if m is not None), 1)
        out.append(n * mult)
    return out


def parse_bound(text: str):
    """A single range bound ("40L", "₹1.2 Cr") → float, or None when the
    string carries no recognizable amount."""
    amounts = parse_amounts(text)
    return amounts[0] if amounts else None
