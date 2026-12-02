"""Result types of the material classifier.

``Classification`` is everything the engine says about one material. ``ClassificationRef`` is the small,
hashable part a consumer needs to *use* it (OAR's category gate): category, subcategory, confidence and the
subcategory-axis values. It deliberately carries no evidence -- evidence is for people, the ref is for rules.

Classification confidence is its own thing. It says how far the *classification* can be trusted. It is not
``OarConfidence``, which grades an OAR *estimate* from neighbour count and similarity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import NamedTuple


class Confidence(StrEnum):
    """How far the classification of one material can be trusted.

    HIGH    one component head, category reliable, subcategory resolved where the category has one, and no
            competing or unrecognised content word.
    MEDIUM  category clear, subcategory unknown or uncertain, nothing competes with the category.
    LOW     ambiguous, several competing component nouns, unrecognised content words next to the head, a
            multi-component description, no component found, or not a component at all. A LOW material has
            NO category: the engine never forces one.
    """

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class ItemClass(StrEnum):
    """What kind of stock item the material is, from MTART and the description. Not a component category."""

    SPARE_COMPONENT = "SPARE_COMPONENT"  # ERSA
    REPAIRABLE = "REPAIRABLE"  # ZREP -- classify the description, do not assume a whole unit
    OPERATING_SUPPLY = "OPERATING_SUPPLY"  # HIBE
    RAW_MATERIAL = "RAW_MATERIAL"  # ROH -- mining consumables; not blanket-excluded
    USED_ITEM = "USED_ITEM"  # ZUSE
    SCRAP_WASTE = "SCRAP_WASTE"  # UNBW -- mostly scrap, waste and other non-stock
    FINISHED_PRODUCT = "FINISHED_PRODUCT"  # FERT
    CONFIGURABLE = "CONFIGURABLE"  # KMAT
    SEMI_FINISHED = "SEMI_FINISHED"  # HALB
    UNKNOWN_CUSTOM = "UNKNOWN_CUSTOM"  # ZMPX and any other custom type
    UNKNOWN = "UNKNOWN"  # no MTART
    PLACEHOLDER = "PLACEHOLDER"  # "DELETED MATERIAL - DO NOT USE" and similar


class ClassificationRef(NamedTuple):
    """What a rule needs from a classification. ``category`` is ``None`` unless confidence is HIGH or MEDIUM."""

    category: str | None
    subcategory: str | None
    confidence: str
    axes: tuple[tuple[str, str], ...] = ()
    """``(axis_id, value)`` pairs. Only populated for HIGH: a subcategory value is trusted only then."""


@dataclass(frozen=True)
class Classification:
    material_number: str | None
    normalised_description: str
    material_type: str | None
    item_class: ItemClass
    category: str | None
    """Category key (``bearing``). ``None`` for LOW, always."""
    subcategory: str | None
    """Display name of the subcategory on the category's primary axis (``Ball Bearing``), or ``None``."""
    axes: tuple[tuple[str, str], ...]
    """Every axis value found, ``(axis_id, value)``. Empty unless the classification is HIGH."""
    confidence: Confidence
    reason: str
    """A short stable code for why this confidence (``SINGLE_HEAD_RESOLVED``, ``AMBIGUOUS_COMPONENTS``...)."""
    evidence: tuple[str, ...]
    """Human-readable lines: what was matched and which rule decided."""
    component_terms: tuple[str, ...]
    """The component words detected, in order."""
    tentative_category: str | None
    """The one category a LOW result leans towards, for reviewers. NEVER used by any rule."""
    competing_categories: tuple[str, ...]
    ambiguous: bool
    unresolved_words: tuple[str, ...]
    """Unrecognised content words in the name phrase."""
    multi_component: bool
    truncated: bool
    classifier_version: str
    attributes: tuple = ()
    """``attributes.Attribute`` values (diameter, grade, material...) with KNOWN / MISSING / AMBIGUOUS status, for the
    classified category -- or, for LOW, the tentative one. Evidence for people and future rules; no rule reads them,
    so a missing or conflicting attribute can never reject a candidate. Recomputed from the description, not stored."""
    extra: dict = field(default_factory=dict, compare=False)

    def ref(self) -> ClassificationRef:
        reliable = self.confidence in (Confidence.HIGH, Confidence.MEDIUM) and self.category is not None
        return ClassificationRef(
            category=self.category if reliable else None,
            subcategory=self.subcategory if reliable else None,
            confidence=self.confidence.value,
            axes=self.axes if self.confidence is Confidence.HIGH else (),
        )
