"""Technical attributes read from a description: facts with evidence, never a reason to reject.

Each attribute carries a STATUS, because a missing value and a conflicting value are different things:

    KNOWN      the description states exactly one value (``M12`` -> diameter M12).
    MISSING    the description states nothing about it. The commonest case: in production only 29% of fastener
               descriptions give a metric diameter and 11% a grade.
    AMBIGUOUS  the description states two different values, or a value too damaged to read (``GR. 8`` cut off at
               SAP's 40 characters may be 8.8 or 8.0). Never guessed.

``source`` is ``explicit`` when the words say it, ``implied`` when an inventory convention does (a threaded rod and
a SET SCREW are fully threaded by definition).

NOTHING HERE CAN REJECT A CANDIDATE. No rule in the gate reads these values; an attribute-based compatibility rule
would be a separate, explicitly approved rule (see docs/i07_material_classification.md). Which attributes apply is
domain-aware: a washer has no length and no thread coverage; a bearing gets none of these.

Deterministic, regex only, no fuzzy matching: the same description always gives the same attributes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class AttributeStatus(StrEnum):
    KNOWN = "KNOWN"
    MISSING = "MISSING"
    AMBIGUOUS = "AMBIGUOUS"


EXPLICIT = "explicit"
IMPLIED = "implied"


@dataclass(frozen=True)
class Attribute:
    name: str
    status: AttributeStatus
    value: str | None = None
    evidence: tuple[str, ...] = ()
    """The description text each value was read from."""
    source: str = EXPLICIT


DIAMETER = "diameter"
LENGTH = "length"
GRADE = "grade"
MATERIAL = "material"
COATING = "coating"
STANDARD = "standard"
THREAD_COVERAGE = "thread_coverage"

_THREADED = (DIAMETER, LENGTH, GRADE, MATERIAL, COATING, STANDARD, THREAD_COVERAGE)
APPLICABLE: dict[str, tuple[str, ...]] = {
    "screw": _THREADED,
    "bolt": _THREADED,
    "stud": _THREADED,
    "threaded_rod": _THREADED,
    "nut": (DIAMETER, GRADE, MATERIAL, COATING, STANDARD),
    "washer": (DIAMETER, MATERIAL, COATING, STANDARD),
}
"""Category -> the attributes that mean something for it. A category not listed gets none (yet)."""

FULL_THREAD_BY_DEFINITION = frozenset({"threaded_rod"})

_METRIC = re.compile(r"(?<![A-Z0-9.])M\s?(\d{1,2}(?:[.,]\d)?)(?=\s?[X*]|[\s,\-)/]|$)")
"""``M20X160MM``, ``M 22X115``, ``M8*16``, ``-M12 X 30``. Not ``M12EB21`` (a part number) and not the M of ``50MM``."""
_IMPERIAL = re.compile(r"(?<![\d/])(\d{1,2}/\d{1,2})\s?(?:\"|''|IN\b|INCH|UNC|UNF|BSW)")
_LENGTH = re.compile(r"(?<![A-Z0-9.])M\s?\d{1,2}(?:[.,]\d)?\s?[X*]\s?(\d{1,4}(?:[.,]\d+)?)\s?(?:MM)?(?![\d.])")
_LENGTH_WORD = re.compile(r"\b(?:LG|LENGTH)\.?\s?(\d{2,4})\s?MM\b")
_GRADE = re.compile(r"(?<!\d)(?<!\d\.)(4\.6|4\.8|5\.6|5\.8|6\.8|8\.8|10\.9|12\.9)(?!\d|\s?(?:MM\b|X))")
"""A property class: ``8.8``, ``GR.4.8``, ``GR12.9``. Not ``4.8X85MM`` (a dimension) and not the tail of ``1.4.8``."""
_GRADE_DAMAGED = re.compile(r"\bGR(?:ADE)?\.?\s?(\d{1,2})\.?\s*$|\bGR(?:ADE)?\.?\s*$")
"""``GR. 8.`` or ``GR.`` at the very end: SAP's 40-character cut removed the rest. Not readable."""
_STANDARD = re.compile(r"\b(DIN|ISO)\s?(\d{3,5})\b")
_MATERIALS = (
    ("stainless_steel", re.compile(r"STAINLESS|\bS/S\b|\bSS\s?3\d\d|\bSS\b|\bA[24](?:-\d{2,3})?\b|\b304L?\b|\b316L?\b")),
    ("brass", re.compile(r"\bBRASS\b")),
    ("nylon", re.compile(r"\bNYLON\b")),
    ("mild_steel", re.compile(r"\bMILD\s+STEEL\b|\bM/S\b")),
)
_COATINGS = (
    ("hot_dip_galvanised", re.compile(r"\bHDG\b|\bHD\s+GALV|\bHOT[\s\-]+DIP")),
    ("electro_galvanised", re.compile(r"\bE\.?\s?GALV|\bELECTRO[\s\-]?GALV|\bZINC[\s\-]+PLATED|\bBZP\b")),
    ("galvanised", re.compile(r"\bGALV")),
)
_FULL = re.compile(r"\bFULL(?:Y)?[\s\-]+THR(?:EAD(?:ED)?)?\b")
_PART = re.compile(r"\b(?:PART|HALF|PARTIAL(?:LY)?)[\s\-]+THR(?:EAD(?:ED)?)?\b")
_SET_SCREW = re.compile(r"\bSET\s+SCREW")


def _single(name: str, values: list[tuple[str, str]]) -> Attribute:
    distinct = list(dict.fromkeys(v for v, _ in values))
    evidence = tuple(dict.fromkeys(e for _, e in values))
    if not distinct:
        return Attribute(name, AttributeStatus.MISSING)
    if len(distinct) > 1:
        return Attribute(name, AttributeStatus.AMBIGUOUS, None, evidence)
    return Attribute(name, AttributeStatus.KNOWN, distinct[0], evidence)


def _diameter(text: str) -> Attribute:
    found = [(f"M{m.group(1).replace(',', '.')}", m.group(0).strip()) for m in _METRIC.finditer(text)]
    found += [(f'{m.group(1)}"', m.group(0).strip()) for m in _IMPERIAL.finditer(text)]
    return _single(DIAMETER, found)


def _length(text: str, truncated: bool) -> Attribute:
    found, cut = [], []
    for m in _LENGTH.finditer(text):
        found.append((f"{m.group(1).replace(',', '.')}mm", m.group(0).strip()))
        if truncated and m.end() >= len(text.rstrip()):
            cut.append(m.group(0).strip())  # M10 X 100 at the 40-character limit may have been M10 X 1000MM
    found += [(f"{m.group(1)}mm", m.group(0).strip()) for m in _LENGTH_WORD.finditer(text)]
    if cut:
        return Attribute(LENGTH, AttributeStatus.AMBIGUOUS, None, tuple(cut))
    return _single(LENGTH, found)


def _grade(text: str) -> Attribute:
    found = [(m.group(1), m.group(0).strip()) for m in _GRADE.finditer(text)]
    if found:
        return _single(GRADE, found)
    damaged = _GRADE_DAMAGED.search(text)
    if damaged:
        return Attribute(GRADE, AttributeStatus.AMBIGUOUS, None, (damaged.group(0).strip(),))
    return Attribute(GRADE, AttributeStatus.MISSING)


def _first_of(name: str, table, text: str, *, exclusive: bool) -> Attribute:
    found = [(value, m.group(0).strip()) for value, pattern in table for m in [pattern.search(text)] if m]
    if exclusive and found:
        found = found[:1]  # the table is ordered most specific first: HDG GALV is hot-dip, not two coatings
    return _single(name, found)


def _standard(text: str) -> Attribute:
    return _single(STANDARD, [(f"{m.group(1)}{m.group(2)}", m.group(0)) for m in _STANDARD.finditer(text)])


def _thread_coverage(text: str, category: str) -> Attribute:
    found = [("full", m.group(0)) for m in _FULL.finditer(text)] + [("part", m.group(0)) for m in _PART.finditer(text)]
    if found:
        return _single(THREAD_COVERAGE, found)
    if category in FULL_THREAD_BY_DEFINITION:
        return Attribute(THREAD_COVERAGE, AttributeStatus.KNOWN, "full", ("threaded rod",), IMPLIED)
    if category == "screw" and _SET_SCREW.search(text):
        return Attribute(THREAD_COVERAGE, AttributeStatus.KNOWN, "full", ("SET SCREW",), IMPLIED)
    return Attribute(THREAD_COVERAGE, AttributeStatus.MISSING)


def extract(text: str, category: str | None, *, truncated: bool = False) -> tuple[Attribute, ...]:
    """The attributes of a description, for ``category`` (the classified or tentative one).

    ``text`` is the cleaned, upper-cased text before any part-number marker -- so a part number such as
    ``PN:AF00100318`` cannot be read as a size. ``truncated``: the raw description reached SAP's 40-character
    limit, so a number at its very end may be incomplete.
    """
    names = APPLICABLE.get(category or "", ())
    if not names:
        return ()
    readers = {
        DIAMETER: lambda: _diameter(text),
        LENGTH: lambda: _length(text, truncated),
        GRADE: lambda: _grade(text),
        MATERIAL: lambda: _first_of(MATERIAL, _MATERIALS, text, exclusive=False),
        COATING: lambda: _first_of(COATING, _COATINGS, text, exclusive=True),
        STANDARD: lambda: _standard(text),
        THREAD_COVERAGE: lambda: _thread_coverage(text, category or ""),
    }
    return tuple(readers[name]() for name in names)
