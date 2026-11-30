"""The category / subcategory-axis gate: one pure function of two classifications.

This is the SINGLE definition of the rule. OAR's exact path calls :func:`decide` per pair; OAR's vectorised path
encodes the same facts into integer arrays (:func:`encode`) and compares them with numpy. A test checks the two
agree pair by pair, so the rule cannot drift between the retrieval paths.

THE RULE
--------
A candidate is rejected only when BOTH classifications are reliable (HIGH or MEDIUM), and either

* their categories differ                                                    -> ``CATEGORY_MISMATCH``; or
* they have the same category, both are HIGH, both carry a value on the same axis, the axis is configured as a
  hard rule, and the two values genuinely conflict                          -> ``SUBCATEGORY_AXIS_MISMATCH``.

Anything else passes. In particular a LOW classification NEVER blocks (its category is ``None`` anyway), an unknown
axis value never blocks, and a soft or unapproved axis never blocks.

Two values on an axis conflict when they are in different families, or are both specific and different. A generic
value (``roller``) is compatible with every one of its own kinds (``tapered_roller``), so ``ROLLER BEARING`` is
never rejected against ``TAPERED ROLLER BEARING``; ``BALL BEARING`` is rejected against both. Light's technology
(LED) and form (flood) are separate axes, so they are never compared with each other.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.shared.material_classification.taxonomy import TAXONOMY, Axis, Taxonomy
from app.shared.material_classification.types import ClassificationRef, Confidence

_RELIABLE = frozenset({Confidence.HIGH.value, Confidence.MEDIUM.value})


class GateOutcome(StrEnum):
    PASS = "PASS"
    CATEGORY_MISMATCH = "CATEGORY_MISMATCH"
    SUBCATEGORY_AXIS_MISMATCH = "SUBCATEGORY_AXIS_MISMATCH"


@dataclass(frozen=True)
class GateConfig:
    """Whether the gate is applied, and which axes may reject.

    ``hard_axes`` is explicit so that approving an axis (or withdrawing one) is a configuration change. The default
    is every axis the taxonomy proposes as hard; none of them is business-approved yet, which is why ``enabled`` is
    off unless ``OAR_CATEGORY_GATE_ENABLED`` says otherwise.
    """

    enabled: bool = False
    hard_axes: frozenset[str] = frozenset()

    @classmethod
    def from_settings(cls, enabled: bool, hard_axes: str = "", taxonomy: Taxonomy = TAXONOMY) -> "GateConfig":
        chosen = frozenset(a.strip() for a in hard_axes.split(",") if a.strip()) if hard_axes.strip() else taxonomy.hard_axes()
        unknown = chosen - set(taxonomy.axes)
        if unknown:
            raise ValueError(f"unknown subcategory axis id(s) in OAR_CATEGORY_GATE_HARD_AXES: {sorted(unknown)}")
        return cls(enabled=enabled, hard_axes=chosen)


def is_reliable(ref: ClassificationRef | None) -> bool:
    return ref is not None and ref.category is not None and ref.confidence in _RELIABLE


def axis_conflict(axis: Axis, left: str, right: str) -> bool:
    """Do two values of one axis genuinely conflict?"""
    if axis.family(left) != axis.family(right):
        return True
    return axis.is_specific(left) and axis.is_specific(right) and left != right


def conflicting_axes(
    target: ClassificationRef, candidate: ClassificationRef, hard_axes: frozenset[str], taxonomy: Taxonomy = TAXONOMY
) -> list[str]:
    """The hard axes on which two same-category HIGH classifications genuinely conflict (sorted)."""
    if not (target.confidence == Confidence.HIGH.value and candidate.confidence == Confidence.HIGH.value):
        return []
    target_axes, candidate_axes = dict(target.axes), dict(candidate.axes)
    out = []
    for axis_id in sorted(hard_axes & target_axes.keys() & candidate_axes.keys()):
        axis = taxonomy.axes.get(axis_id)
        if axis is not None and axis_conflict(axis, target_axes[axis_id], candidate_axes[axis_id]):
            out.append(axis_id)
    return out


def decide(
    target: ClassificationRef | None,
    candidate: ClassificationRef | None,
    hard_axes: frozenset[str],
    taxonomy: Taxonomy = TAXONOMY,
) -> GateOutcome:
    if not (is_reliable(target) and is_reliable(candidate)):
        return GateOutcome.PASS
    if target.category != candidate.category:
        return GateOutcome.CATEGORY_MISMATCH
    if conflicting_axes(target, candidate, hard_axes, taxonomy):
        return GateOutcome.SUBCATEGORY_AXIS_MISMATCH
    return GateOutcome.PASS


def encode(ref: ClassificationRef | None, hard_axes: frozenset[str], taxonomy: Taxonomy = TAXONOMY) -> dict[str, str | None]:
    """The facts :func:`decide` reads, as plain strings, for the vectorised path.

    Keys: ``category`` (``None`` unless reliable); for each hard axis ``a``: ``family:a`` (the value's family) and
    ``specific:a`` (the value, only when it is specific). Axis keys are ``None`` unless the classification is HIGH.
    Comparing them as ``known on both sides and different`` reproduces :func:`decide` exactly.
    """
    out: dict[str, str | None] = {"category": ref.category if is_reliable(ref) else None}
    axes = dict(ref.axes) if is_reliable(ref) and ref.confidence == Confidence.HIGH.value else {}
    for axis_id in sorted(hard_axes):
        axis = taxonomy.axes.get(axis_id)
        value = axes.get(axis_id)
        if axis is None or value is None:
            out[f"family:{axis_id}"] = None
            out[f"specific:{axis_id}"] = None
        else:
            out[f"family:{axis_id}"] = axis.family(value)
            out[f"specific:{axis_id}"] = value if axis.is_specific(value) else None
    return out
