"""The category / subcategory-axis gate: one pure function of two classifications.

This is the SINGLE definition of the rule. OAR's exact path calls :func:`decide` per pair; OAR's vectorised path
encodes the same facts into integer arrays (:func:`encode`) and compares them with numpy. Both read the same two
constants below (``CATEGORY_CHECK_CONFIDENCES`` and ``AXIS_CHECK_CONFIDENCES``), and a test checks the two agree
pair by pair, so the rule cannot drift between the retrieval paths.

THE RULE: WHAT EACH CONFIDENCE TAKES PART IN
--------------------------------------------
Classification confidence (HIGH / MEDIUM / LOW) decides how far a pair is checked. It is not ``OarConfidence``.

=========  =========  ==============  ==================================
target     candidate  category check  hard-axis check
=========  =========  ==============  ==================================
LOW        any        no              no
any        LOW        no              no
MEDIUM     MEDIUM     yes             no
MEDIUM     HIGH       yes             no
HIGH       MEDIUM     yes             no
HIGH       HIGH       yes             yes, APPROVED axes only
=========  =========  ==============  ==================================

A missing classification behaves as LOW. A LOW classification has no category, so it is never forced into one.

* Category check: both reliable and the categories differ -> ``CATEGORY_MISMATCH``.
* Hard-axis check: the same category, both HIGH, both carry a value on the same APPROVED hard axis, and the two
  values genuinely conflict -> ``SUBCATEGORY_AXIS_MISMATCH``. A missing value on either side never rejects, and an
  axis that is not approved never rejects.

WHAT "APPROVED" MEANS
---------------------
An axis may reject only if the TAXONOMY says so: ``Axis.status == 'approved'`` and ``Axis.enforcement == 'hard'``.
That is the source of truth, and it is versioned with the taxonomy. ``OAR_CATEGORY_GATE_HARD_AXES`` only SELECTS which
approved axes are switched on; it cannot approve one. Blank means none, so the gate is category-only. Nothing is
approved today.

A :class:`GateConfig` that is enabled validates its axes when it is BUILT (so ``GateConfig(...)`` cannot be used to
get round the check), and :meth:`GateConfig.ensure_approved` checks again at the start of an OAR run. The ONLY way to
apply unapproved axes is :meth:`GateConfig.preview`, which the shadow report uses to size a proposal; a preview is
flagged, and ``ensure_approved`` refuses it, so it can never generate a recommendation.

Two values on an axis conflict when they are in different families, or are both specific and different. A generic
value (``roller``) is compatible with every one of its own kinds (``tapered_roller``), so ``ROLLER BEARING`` is
never rejected against ``TAPERED ROLLER BEARING``; ``BALL BEARING`` is rejected against both. Light's technology
(LED) and form (flood) are separate axes, so they are never compared with each other.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import Iterable, NamedTuple

from app.shared.material_classification import compatibility
from app.shared.material_classification.compatibility import (
    AXIS_CHECK_CONFIDENCES,
    CATEGORY_CHECK_CONFIDENCES,
    Compatibility,
)
from app.shared.material_classification.taxonomy import APPROVED, HARD, TAXONOMY, Axis, Taxonomy
from app.shared.material_classification.types import ClassificationRef

# The confidence table, the axis comparison and the cross-axis rules live in ``compatibility`` (the single policy);
# this module turns a compatibility decision into a gate outcome and selects -- never approves -- what is active.
__all__ = ["AXIS_CHECK_CONFIDENCES", "CATEGORY_CHECK_CONFIDENCES"]


class GateOutcome(StrEnum):
    PASS = "PASS"
    CATEGORY_MISMATCH = "CATEGORY_MISMATCH"
    SUBCATEGORY_AXIS_MISMATCH = "SUBCATEGORY_AXIS_MISMATCH"


class PassReason(StrEnum):
    """Why a pair passed. Not a rejection reason: used by the shadow report to show who was protected and who was not."""

    NOT_CLASSIFIED_OR_LOW = "NOT_CLASSIFIED_OR_LOW"
    """At least one side has no reliable category (LOW or unclassified), so nothing was checked."""
    SAME_CATEGORY_MEDIUM = "SAME_CATEGORY_MEDIUM"
    """Same category, and at least one side is MEDIUM: only the category is compared, no hard axis."""
    SAME_CATEGORY_HIGH = "SAME_CATEGORY_HIGH"
    """Both HIGH and the same category, and no approved hard axis conflicts (including when none is approved)."""


class PairChecks(NamedTuple):
    category: bool
    axes: bool


def axis_problems(axes: Iterable[str], taxonomy: Taxonomy = TAXONOMY, *, require_approved: bool = True) -> list[str]:
    """What is wrong with using ``axes`` as hard-rejection axes, one sentence per kind of problem. Empty if nothing.

    Checked in order, and each axis is reported once, under the first problem it has: unknown; not exclusive (its
    ``enforcement`` is not ``hard``); not approved (its ``status`` is not ``approved``). ``require_approved=False`` is for
    the shadow preview only, which may inspect a proposal.
    """
    unknown, not_exclusive, not_approved = [], [], []
    for axis_id in sorted(set(axes)):
        axis = taxonomy.axes.get(axis_id)
        if axis is None:
            unknown.append(axis_id)
        elif axis.enforcement != HARD:
            not_exclusive.append(axis_id)
        elif require_approved and axis.status != APPROVED:
            not_approved.append(axis_id)
    problems = []
    if unknown:
        problems.append(f"unknown subcategory axis id(s): {unknown}")
    if not_exclusive:
        problems.append(
            f"not exclusive hard axes (their taxonomy enforcement is not 'hard', so they can never reject): {not_exclusive}"
        )
    if not_approved:
        problems.append(
            f"not approved (their taxonomy status is 'proposed'): {not_approved}. An axis is approved in the taxonomy "
            "(Axis.status), not by configuration; OAR_CATEGORY_GATE_HARD_AXES can only select among approved axes"
        )
    return problems


@dataclass(frozen=True)
class GateConfig:
    """Whether the gate is applied, and which APPROVED axes it applies.

    ``hard_axes`` is the list of axes switched on. Every one must be approved in the taxonomy, and an ENABLED config
    refuses to be built otherwise. A disabled config applies nothing, so its axes are never read. It is empty by
    default: with the gate on and no axis listed the gate is category-only.

    ``is_preview`` is set ONLY by :meth:`preview`: a config that applies unapproved axes so the shadow report can show
    their effect. It is refused by :meth:`ensure_approved`, which every real OAR run calls.
    """

    enabled: bool = False
    hard_axes: frozenset[str] = frozenset()
    is_preview: bool = False
    rules: frozenset[str] = frozenset()
    """Cross-axis compatibility rules switched on (``compatibility.RULES`` ids). Same contract as ``hard_axes``: every
    one must be APPROVED in ``compatibility.RULES`` unless this is a preview. Empty by default; none is approved."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "hard_axes", frozenset(self.hard_axes))
        object.__setattr__(self, "rules", frozenset(self.rules))
        if self.enabled:
            problems = axis_problems(self.hard_axes, require_approved=not self.is_preview)
            problems += compatibility.rule_problems(self.rules, require_approved=not self.is_preview)
            if problems:
                raise ValueError("invalid category-gate configuration: " + "; ".join(problems))

    @classmethod
    def from_settings(cls, enabled: bool, hard_axes: str = "", rules: str = "") -> "GateConfig":
        """Build the gate from ``OAR_CATEGORY_GATE_ENABLED`` and ``OAR_CATEGORY_GATE_HARD_AXES`` (a comma list), plus
        ``rules``, a comma list of cross-axis compatibility rule ids (no setting feeds it yet: none is approved).

        Disabled: nothing is read. Enabled: a blank list means none; every named axis / rule must be known and
        APPROVED, or this raises ``ValueError`` saying which and why.
        """
        if not enabled:
            return cls(enabled=False)
        chosen = frozenset(a.strip() for a in hard_axes.split(",") if a.strip())
        chosen_rules = frozenset(r.strip() for r in rules.split(",") if r.strip())
        return cls(enabled=True, hard_axes=chosen, rules=chosen_rules)

    @classmethod
    def preview(cls, axes: Iterable[str] | None = None, rules: Iterable[str] | None = None) -> "GateConfig":
        """A SHADOW-ONLY configuration that applies axes and rules without requiring their approval.

        ``axes`` defaults to every axis the taxonomy proposes as hard; ``rules`` to every proposed cross-axis rule.
        They must still exist. The result is flagged ``is_preview`` and :meth:`ensure_approved` refuses it, so it can
        size a proposal in the shadow report but can never take part in generating a recommendation.
        """
        chosen = TAXONOMY.hard_axes() if axes is None else frozenset(axes)
        chosen_rules = compatibility.proposed_rules() | compatibility.approved_rules() if rules is None else frozenset(rules)
        return cls(enabled=True, hard_axes=chosen, is_preview=True, rules=chosen_rules)

    def ensure_approved(self, taxonomy: Taxonomy = TAXONOMY) -> "GateConfig":
        """Re-check, at the point of use, that this config may drive a real OAR run. Returns ``self``.

        Raises ``ValueError`` for a preview, or for any axis that is not (still) known, exclusive and approved. This
        is what makes a config built some other way (or whose taxonomy changed) unable to reach a recommendation.
        """
        if not self.enabled:
            return self
        if self.is_preview:
            raise ValueError(
                "a PREVIEW category-gate configuration applies unapproved axes and can only be used by the shadow "
                "report; it cannot generate recommendations"
            )
        problems = axis_problems(self.hard_axes, taxonomy, require_approved=True)
        problems += compatibility.rule_problems(self.rules, require_approved=True)
        if problems:
            raise ValueError("invalid category-gate configuration: " + "; ".join(problems))
        return self

    def identity_hash(self, *, classifier_version: str | None = None, fingerprint: str | None = None) -> str:
        """A stable 12-hex-digit identity of WHAT this gate applies: the classifier/taxonomy version, the data
        fingerprint, and the sorted list of enabled axes. Different axes, a different classifier or taxonomy version,
        or edited taxonomy data give a different value. It goes into the OAR run key when the gate is on.

        ``classifier_version`` and ``fingerprint`` default to the code's own and are read at call time; they are
        parameters so a test can show that a different version gives a different key.
        """
        from app.shared.material_classification import version

        material = "|".join(
            [
                classifier_version if classifier_version is not None else version.CLASSIFIER_VERSION,
                fingerprint if fingerprint is not None else version.fingerprint(),
                ",".join(sorted(self.hard_axes)),
                compatibility.fingerprint(),
                ",".join(sorted(self.rules)),
            ]
        )
        return hashlib.sha256(material.encode()).hexdigest()[:12]


def is_reliable(ref: ClassificationRef | None) -> bool:
    """Does this side take part in the category check?"""
    return ref is not None and ref.category is not None and ref.confidence in CATEGORY_CHECK_CONFIDENCES


def checks_for(target: ClassificationRef | None, candidate: ClassificationRef | None) -> PairChecks:
    """Which checks a pair is subject to, from the two confidences alone. The decision table in this module's
    docstring, as code."""
    category = is_reliable(target) and is_reliable(candidate)
    axes = (
        category
        and target.confidence in AXIS_CHECK_CONFIDENCES
        and candidate.confidence in AXIS_CHECK_CONFIDENCES
    )
    return PairChecks(category=category, axes=axes)


def axis_conflict(axis: Axis, left: str, right: str) -> bool:
    """Do two values of one axis genuinely conflict? (``compatibility.axis_conflict``.)"""
    return compatibility.axis_conflict(axis, left, right)


def conflicting_axes(
    target: ClassificationRef, candidate: ClassificationRef, hard_axes: frozenset[str], taxonomy: Taxonomy = TAXONOMY
) -> list[str]:
    """The given axes on which two same-category HIGH classifications genuinely conflict (sorted).

    A pure function of the axes it is handed: the gate passes only approved ones (see :class:`GateConfig`).
    """
    if not checks_for(target, candidate).axes:
        return []
    target_axes, candidate_axes = dict(target.axes), dict(candidate.axes)
    out = []
    for axis_id in sorted(hard_axes & target_axes.keys() & candidate_axes.keys()):
        axis = taxonomy.axes.get(axis_id)
        if axis is not None and axis_conflict(axis, target_axes[axis_id], candidate_axes[axis_id]):
            out.append(axis_id)
    return out


_PASS_REASON = {
    compatibility.NOT_CLASSIFIED_OR_LOW: PassReason.NOT_CLASSIFIED_OR_LOW,
    compatibility.SAME_CATEGORY_MEDIUM: PassReason.SAME_CATEGORY_MEDIUM,
    compatibility.SAME_CATEGORY_HIGH: PassReason.SAME_CATEGORY_HIGH,
}
_REJECTION = {
    compatibility.CATEGORY_MISMATCH: GateOutcome.CATEGORY_MISMATCH,
    compatibility.HARD_AXIS_CONFLICT: GateOutcome.SUBCATEGORY_AXIS_MISMATCH,
    compatibility.CROSS_AXIS_CONFLICT: GateOutcome.SUBCATEGORY_AXIS_MISMATCH,  # a subcategory-level rule
}


def explain(
    target: ClassificationRef | None,
    candidate: ClassificationRef | None,
    hard_axes: frozenset[str],
    taxonomy: Taxonomy = TAXONOMY,
    rules: frozenset[str] = frozenset(),
) -> tuple[GateOutcome, PassReason | None]:
    """The gate outcome and, for a pass, why. ``(outcome, None)`` for a rejection.

    ``compatibility.assess`` decides. ``INSUFFICIENT_EVIDENCE`` and ``COMPATIBLE`` both PASS: an unknown identity is
    never a reason to reject."""
    decision = compatibility.assess(target, candidate, hard_axes, rules, taxonomy)
    if decision.outcome is Compatibility.INCOMPATIBLE:
        return _REJECTION[decision.reason], None
    return GateOutcome.PASS, _PASS_REASON[decision.reason]


def decide(
    target: ClassificationRef | None,
    candidate: ClassificationRef | None,
    hard_axes: frozenset[str],
    taxonomy: Taxonomy = TAXONOMY,
    rules: frozenset[str] = frozenset(),
) -> GateOutcome:
    return explain(target, candidate, hard_axes, taxonomy, rules)[0]


def encode(
    ref: ClassificationRef | None,
    hard_axes: frozenset[str],
    taxonomy: Taxonomy = TAXONOMY,
    rules: frozenset[str] = frozenset(),
) -> dict[str, str | None]:
    """The facts :func:`decide` reads, as plain strings, for the vectorised path.

    Keys: ``category`` (``None`` unless the side takes part in the category check); for each enabled axis ``a``:
    ``family:a`` (the value's family) and ``specific:a`` (the value, only when it is specific). Axis keys are
    ``None`` unless the side takes part in the axis check. Comparing them as ``known on both sides and different``
    reproduces :func:`decide` exactly, because both read ``CATEGORY_CHECK_CONFIDENCES`` and ``AXIS_CHECK_CONFIDENCES``.

    For each enabled cross-axis rule: ``rule:<id>:left`` / ``rule:<id>:right`` -- ``"1"`` when this side states that
    value (``compatibility.side_flags``), else ``None``. A pair conflicts when one side has ``left`` and the other
    ``right``.
    """
    out: dict[str, str | None] = {"category": ref.category if is_reliable(ref) else None}
    in_axis_check = is_reliable(ref) and ref.confidence in AXIS_CHECK_CONFIDENCES
    axes = dict(ref.axes) if in_axis_check else {}
    for axis_id in sorted(hard_axes):
        axis = taxonomy.axes.get(axis_id)
        value = axes.get(axis_id)
        if axis is None or value is None:
            out[f"family:{axis_id}"] = None
            out[f"specific:{axis_id}"] = None
        else:
            out[f"family:{axis_id}"] = axis.family(value)
            out[f"specific:{axis_id}"] = value if axis.is_specific(value) else None
    for key, present in compatibility.side_flags(ref, rules).items():
        out[key] = "1" if present else None
    return out
