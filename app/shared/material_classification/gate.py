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

from app.shared.material_classification.taxonomy import APPROVED, HARD, TAXONOMY, Axis, Taxonomy
from app.shared.material_classification.types import ClassificationRef, Confidence

CATEGORY_CHECK_CONFIDENCES = frozenset({Confidence.HIGH.value, Confidence.MEDIUM.value})
"""A side takes part in the category check only if its confidence is one of these (and it has a category)."""

AXIS_CHECK_CONFIDENCES = frozenset({Confidence.HIGH.value})
"""A side takes part in the hard-axis check only if its confidence is one of these. MEDIUM never does."""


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

    def __post_init__(self) -> None:
        object.__setattr__(self, "hard_axes", frozenset(self.hard_axes))
        if self.enabled:
            problems = axis_problems(self.hard_axes, require_approved=not self.is_preview)
            if problems:
                raise ValueError("invalid category-gate hard axes: " + "; ".join(problems))

    @classmethod
    def from_settings(cls, enabled: bool, hard_axes: str = "") -> "GateConfig":
        """Build the gate from ``OAR_CATEGORY_GATE_ENABLED`` and ``OAR_CATEGORY_GATE_HARD_AXES`` (a comma list).

        Disabled: nothing is read. Enabled: a blank list means no axis; every named axis must be known, exclusive and
        APPROVED in the taxonomy, or this raises ``ValueError`` saying which and why.
        """
        if not enabled:
            return cls(enabled=False)
        chosen = frozenset(a.strip() for a in hard_axes.split(",") if a.strip())
        return cls(enabled=True, hard_axes=chosen)

    @classmethod
    def preview(cls, axes: Iterable[str] | None = None) -> "GateConfig":
        """A SHADOW-ONLY configuration that applies axes without requiring their approval.

        ``axes`` defaults to every axis the taxonomy proposes as hard. They must still exist and be exclusive. The
        result is flagged ``is_preview`` and :meth:`ensure_approved` refuses it, so it can size a proposal in the
        shadow report but can never take part in generating a recommendation.
        """
        chosen = TAXONOMY.hard_axes() if axes is None else frozenset(axes)
        return cls(enabled=True, hard_axes=chosen, is_preview=True)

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
        if problems:
            raise ValueError("invalid category-gate hard axes: " + "; ".join(problems))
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
    """Do two values of one axis genuinely conflict?"""
    if axis.family(left) != axis.family(right):
        return True
    return axis.is_specific(left) and axis.is_specific(right) and left != right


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


def explain(
    target: ClassificationRef | None,
    candidate: ClassificationRef | None,
    hard_axes: frozenset[str],
    taxonomy: Taxonomy = TAXONOMY,
) -> tuple[GateOutcome, PassReason | None]:
    """The decision and, for a pass, why. ``(outcome, None)`` for a rejection."""
    checks = checks_for(target, candidate)
    if not checks.category:
        return GateOutcome.PASS, PassReason.NOT_CLASSIFIED_OR_LOW
    if target.category != candidate.category:
        return GateOutcome.CATEGORY_MISMATCH, None
    if not checks.axes:
        return GateOutcome.PASS, PassReason.SAME_CATEGORY_MEDIUM
    if conflicting_axes(target, candidate, hard_axes, taxonomy):
        return GateOutcome.SUBCATEGORY_AXIS_MISMATCH, None
    return GateOutcome.PASS, PassReason.SAME_CATEGORY_HIGH


def decide(
    target: ClassificationRef | None,
    candidate: ClassificationRef | None,
    hard_axes: frozenset[str],
    taxonomy: Taxonomy = TAXONOMY,
) -> GateOutcome:
    return explain(target, candidate, hard_axes, taxonomy)[0]


def encode(ref: ClassificationRef | None, hard_axes: frozenset[str], taxonomy: Taxonomy = TAXONOMY) -> dict[str, str | None]:
    """The facts :func:`decide` reads, as plain strings, for the vectorised path.

    Keys: ``category`` (``None`` unless the side takes part in the category check); for each enabled axis ``a``:
    ``family:a`` (the value's family) and ``specific:a`` (the value, only when it is specific). Axis keys are
    ``None`` unless the side takes part in the axis check. Comparing them as ``known on both sides and different``
    reproduces :func:`decide` exactly, because both read ``CATEGORY_CHECK_CONFIDENCES`` and ``AXIS_CHECK_CONFIDENCES``.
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
    return out
