"""The compatibility policy: may material B stand in for material A as an OAR neighbour, as far as WHAT THEY ARE goes?

THE SINGLE DEFINITION. ``gate.decide`` (exact retrieval) and ``gate.encode`` (vectorised retrieval) both come from
:func:`assess` and :func:`side_flags` here, and ``tests/i7/test_oar_compatibility.py`` holds the two paths to identical
verdicts pair by pair.

THREE OUTCOMES
--------------
``COMPATIBLE``             both identities are known and no ACTIVE rule says they differ.
``INCOMPATIBLE``           an active rule says they are different components: the candidate is removed before scoring.
``INSUFFICIENT_EVIDENCE``  at least one side has no reliable identity (LOW or unclassified). The pair is NOT rejected:
                           identity is unknown, and unknown is never a conflict. It continues to the existing
                           eligibility and identity checks exactly as before.

WHAT IS EVIDENCE OF COMPATIBILITY -- AND WHAT IS NOT
----------------------------------------------------
Only the two CLASSIFICATIONS (category, confidence, axis values). This module never reads a description, a shared
word, a dimension, a similarity score or a technical attribute. ``SCREW HEX HEAD FULL THREAD`` and ``SCREW FULL THR ROD``
share three words and are INCOMPATIBLE (screw vs threaded rod); two descriptions that share no word can be COMPATIBLE.
Technical attributes (diameter, grade...) are evidence for people: no rule here reads them, so a missing or
different attribute never rejects.

WHICH RULES APPLY (classification confidence; not ``OarConfidence``)
-------------------------------------------------------------------
=========================  ==========================  ======================================================
rule                       applies when                 active
=========================  ==========================  ======================================================
category identity          both sides HIGH or MEDIUM    whenever the gate is on (existing behaviour, v0.3+)
hard axis (taxonomy)       both HIGH, same category     only axes APPROVED in the taxonomy AND selected
cross-axis (this module)   both HIGH, same category     only rules APPROVED here AND selected
=========================  ==========================  ======================================================

A rule is approved by changing its ``status`` HERE, in a reviewed commit (it changes :func:`fingerprint` and therefore
the OAR run key). Configuration can only SELECT approved rules; it can never approve one. Nothing new is approved.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import Iterable

from app.shared.material_classification.taxonomy import APPROVED, PROPOSED, TAXONOMY, Axis, Taxonomy
from app.shared.material_classification.types import ClassificationRef, Confidence

POLICY_VERSION = "compat-1"
"""Bump on any change to the rules below or to how :func:`assess` decides."""

CATEGORY_CHECK_CONFIDENCES = frozenset({Confidence.HIGH.value, Confidence.MEDIUM.value})
"""A side takes part in the category check only with one of these confidences (and a category)."""

AXIS_CHECK_CONFIDENCES = frozenset({Confidence.HIGH.value})
"""A side takes part in axis and cross-axis checks only with one of these. MEDIUM never does."""


class Compatibility(StrEnum):
    COMPATIBLE = "COMPATIBLE"
    INCOMPATIBLE = "INCOMPATIBLE"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


# reason codes -- stable
NOT_CLASSIFIED_OR_LOW = "NOT_CLASSIFIED_OR_LOW"
SAME_CATEGORY_MEDIUM = "SAME_CATEGORY_MEDIUM"
SAME_CATEGORY_HIGH = "SAME_CATEGORY_HIGH"
CATEGORY_MISMATCH = "CATEGORY_MISMATCH"
HARD_AXIS_CONFLICT = "HARD_AXIS_CONFLICT"
CROSS_AXIS_CONFLICT = "CROSS_AXIS_CONFLICT"


@dataclass(frozen=True)
class CrossAxisRule:
    """Two values on DIFFERENT axes of one category that cannot describe the same part.

    One side states ``left_axis=left_value``, the other ``right_axis=right_value``: incompatible (in either direction).
    A side that states neither -- or states nothing on these axes -- never triggers it: missing is not a conflict.
    """

    id: str
    category: str
    left_axis: str
    left_value: str
    right_axis: str
    right_value: str
    description: str
    status: str = PROPOSED
    evidence: str = ""


RULES: tuple[CrossAxisRule, ...] = (
    CrossAxisRule(
        id="screw.hex_head_vs_socket_drive",
        category="screw",
        left_axis="screw.head", left_value="hexagon",
        right_axis="screw.drive", right_value="socket",
        description="A hex-head screw (external hexagon, spanner-driven) is not a socket screw (internal hexagon, "
                    "key-driven): different head geometry and tooling.",
        status=PROPOSED,
        evidence="Production 2026-12-02: 372 HIGH hex-head screws and 100 socket-drive screws; none states both once "
                 "a HEX beside a socket is read as the socket (taxonomy Absorbs rule). Awaiting engineering review.",
    ),
)
RULES_BY_ID: dict[str, CrossAxisRule] = {r.id: r for r in RULES}


@dataclass(frozen=True)
class Decision:
    outcome: Compatibility
    reason: str
    target_identity: str
    candidate_identity: str
    conflicts: tuple[str, ...] = ()
    """What differs: ``category: screw != threaded_rod``, ``screw.head: hexagon != countersunk``, or a rule id."""
    rules_applied: tuple[str, ...] = ()
    """Every rule that was evaluated for this pair (``category`` plus the active axes / cross-axis rules)."""
    policy_version: str = POLICY_VERSION


# ------------------------------------------------------------------------------------------- validation


def _validate(rules: tuple[CrossAxisRule, ...], taxonomy: Taxonomy) -> None:
    ids = [r.id for r in rules]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate compatibility rule id")
    for rule in rules:
        if rule.status not in (PROPOSED, APPROVED):
            raise ValueError(f"rule {rule.id}: status must be {PROPOSED!r} or {APPROVED!r}")
        category = taxonomy.categories.get(rule.category)
        if category is None:
            raise ValueError(f"rule {rule.id}: unknown category {rule.category!r}")
        for axis_id, value in ((rule.left_axis, rule.left_value), (rule.right_axis, rule.right_value)):
            axis = taxonomy.axes.get(axis_id)
            if axis is None or axis_id not in category.axes or value not in [v for v, _ in axis.values]:
                raise ValueError(f"rule {rule.id}: {axis_id}={value} is not declared by category {rule.category}")
        if rule.left_axis == rule.right_axis:
            raise ValueError(f"rule {rule.id}: a cross-axis rule needs two different axes (same-axis is a hard axis)")


_validate(RULES, TAXONOMY)


def rule_problems(rule_ids: Iterable[str], *, require_approved: bool = True) -> list[str]:
    """What is wrong with switching on ``rule_ids``. Empty if nothing."""
    unknown, not_approved = [], []
    for rule_id in sorted(set(rule_ids)):
        rule = RULES_BY_ID.get(rule_id)
        if rule is None:
            unknown.append(rule_id)
        elif require_approved and rule.status != APPROVED:
            not_approved.append(rule_id)
    problems = []
    if unknown:
        problems.append(f"unknown compatibility rule id(s): {unknown}")
    if not_approved:
        problems.append(
            f"compatibility rule(s) not approved (status 'proposed'): {not_approved}. A rule is approved in "
            "compatibility.RULES, not by configuration"
        )
    return problems


def proposed_rules() -> frozenset[str]:
    return frozenset(r.id for r in RULES if r.status == PROPOSED)


def approved_rules() -> frozenset[str]:
    return frozenset(r.id for r in RULES if r.status == APPROVED)


def fingerprint() -> str:
    """Hash of the policy: its version and every rule (including status). Goes into the OAR run key."""
    return hashlib.sha256((POLICY_VERSION + repr(RULES)).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------------------------- decision


def is_reliable(ref: ClassificationRef | None) -> bool:
    return ref is not None and ref.category is not None and ref.confidence in CATEGORY_CHECK_CONFIDENCES


def in_axis_check(ref: ClassificationRef | None) -> bool:
    return is_reliable(ref) and ref.confidence in AXIS_CHECK_CONFIDENCES


def identity(ref: ClassificationRef | None) -> str:
    """A readable identity: ``screw/HIGH screw.head=hexagon``, ``LOW``, ``unclassified``."""
    if ref is None:
        return "unclassified"
    if ref.category is None:
        return ref.confidence
    axes = " ".join(f"{a}={v}" for a, v in ref.axes)
    return f"{ref.category}/{ref.confidence}" + (f" {axes}" if axes else "")


def axis_conflict(axis: Axis, left: str, right: str) -> bool:
    """Do two values of one axis genuinely conflict? (Different families, or both specific and different.)"""
    if axis.family(left) != axis.family(right):
        return True
    return axis.is_specific(left) and axis.is_specific(right) and left != right


def _states(ref: ClassificationRef, axis_id: str, value: str) -> bool:
    return dict(ref.axes).get(axis_id) == value


def cross_axis_conflicts(
    target: ClassificationRef, candidate: ClassificationRef, rule_ids: frozenset[str]
) -> list[str]:
    """The selected cross-axis rules this same-category HIGH pair breaks (sorted ids)."""
    out = []
    for rule_id in sorted(rule_ids):
        rule = RULES_BY_ID[rule_id]
        if target.category != rule.category:
            continue
        if (_states(target, rule.left_axis, rule.left_value) and _states(candidate, rule.right_axis, rule.right_value)) or (
            _states(target, rule.right_axis, rule.right_value) and _states(candidate, rule.left_axis, rule.left_value)
        ):
            out.append(rule_id)
    return out


def assess(
    target: ClassificationRef | None,
    candidate: ClassificationRef | None,
    hard_axes: frozenset[str] = frozenset(),
    rules: frozenset[str] = frozenset(),
    taxonomy: Taxonomy = TAXONOMY,
) -> Decision:
    """The compatibility of one pair under the SELECTED hard axes and cross-axis rules.

    ``hard_axes`` / ``rules`` are applied as given: approval is enforced where they are selected (``GateConfig``), so
    this stays a pure function a shadow preview can also call.
    """
    t_id, c_id = identity(target), identity(candidate)
    if not (is_reliable(target) and is_reliable(candidate)):
        return Decision(Compatibility.INSUFFICIENT_EVIDENCE, NOT_CLASSIFIED_OR_LOW, t_id, c_id)
    applied = ["category"]
    if target.category != candidate.category:
        return Decision(Compatibility.INCOMPATIBLE, CATEGORY_MISMATCH, t_id, c_id,
                        (f"category: {target.category} != {candidate.category}",), tuple(applied))
    if not (in_axis_check(target) and in_axis_check(candidate)):
        return Decision(Compatibility.COMPATIBLE, SAME_CATEGORY_MEDIUM, t_id, c_id, (), tuple(applied))

    target_axes, candidate_axes = dict(target.axes), dict(candidate.axes)
    applied += sorted(hard_axes)
    axis_hits = []
    for axis_id in sorted(hard_axes & target_axes.keys() & candidate_axes.keys()):
        axis = taxonomy.axes.get(axis_id)
        if axis is not None and axis_conflict(axis, target_axes[axis_id], candidate_axes[axis_id]):
            axis_hits.append(f"{axis_id}: {target_axes[axis_id]} != {candidate_axes[axis_id]}")
    if axis_hits:
        return Decision(Compatibility.INCOMPATIBLE, HARD_AXIS_CONFLICT, t_id, c_id, tuple(axis_hits), tuple(applied))

    applied += sorted(r for r in rules if RULES_BY_ID[r].category == target.category)
    rule_hits = cross_axis_conflicts(target, candidate, rules)
    if rule_hits:
        return Decision(Compatibility.INCOMPATIBLE, CROSS_AXIS_CONFLICT, t_id, c_id, tuple(rule_hits), tuple(applied))
    return Decision(Compatibility.COMPATIBLE, SAME_CATEGORY_HIGH, t_id, c_id, (), tuple(applied))


def side_flags(ref: ClassificationRef | None, rules: frozenset[str]) -> dict[str, bool]:
    """For the vectorised path: per selected cross-axis rule, does this side state the rule's left / right value?

    Keys ``rule:<id>:left`` and ``rule:<id>:right``. True only for a side that takes part in the axis check and has
    the rule's category, so ``left`` on one side and ``right`` on the other is exactly :func:`cross_axis_conflicts`.
    """
    out: dict[str, bool] = {}
    for rule_id in sorted(rules):
        rule = RULES_BY_ID[rule_id]
        eligible = in_axis_check(ref) and ref.category == rule.category
        out[f"rule:{rule_id}:left"] = eligible and _states(ref, rule.left_axis, rule.left_value)
        out[f"rule:{rule_id}:right"] = eligible and _states(ref, rule.right_axis, rule.right_value)
    return out
