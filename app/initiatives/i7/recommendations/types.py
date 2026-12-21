"""Phase 7 value objects: lifecycle status, conversion, workflow, adoption.

Deliberately separate from :class:`~app.initiatives.i7.contracts.enums.RecommendationStatus`.
That enum mirrors the frontend's six-value UI vocabulary (`"Pending Review"`,
`"In Approval"`, ...); it has no way to say "the service-level matrix is
unsigned" or "final approval reached, awaiting manual SAP execution" without
inventing a UI-facing meaning for a purely internal state. ``LifecycleStatus``
is the backend's own state machine; :func:`to_recommendation_status` is the one
place that projects it down to the UI vocabulary Phase 8's API will expose.

A recommendation being blocked is not an error -- it is the majority state of
this pipeline today, because the service-level matrix is unsigned. Every status
below is chosen to make *why* visible rather than collapsing every non-ready
state into one generic "blocked".
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import NamedTuple

from app.initiatives.i7.contracts.enums import RecommendationStatus

RECOMMENDATION_FORMULA_VERSION = "i07-recommendation-8"
"""Bumped to ``-8`` so an OAR recommendation is rewritten with the plain-words Reason (how much came from the material's own
usage and how much from similar materials); rows keyed on ``-7`` would otherwise be reused with the old text. ``-7``: so an OAR recommendation is rewritten with its lead time (the SAP planned delivery time, which the
feature row carries; the card used to say "Not available"). Rows keyed on ``-6`` would otherwise be reused as they are.

Earlier, bumped to ``-6`` after the own-consumption fallback was reverted: rows saved while it was on carry the
``+own-consumption`` policy id and were still the newest per material-plant, so a run keyed on ``-5`` only
reused older rows. A new version makes the next run write fresh rows under the plain policy id.

Earlier, bumped from ``-4``: OAR -> Min-Max conversion eligibility is now usage > 4
OR a CRITICAL / IMPACT / INSURANCE tier (was usage AND CRITICAL/IMPACT), and it
is evaluated for every Stage 1 OAR material-plant -- standard-path
recommendations included, not only cold-start ones. A material Stage 1 put
OUT_OF_SCOPE gets no conversion decision at all (was NOT_ELIGIBLE).

Also routing by MRP type: every OAR material-plant (ND / PD / blank) takes the
OAR path whatever its history, so ``is_oar`` now means "ordered on demand" --
SMOOTH ones included. VB / other materials are forecast, or not evaluable when
they have too little history (no similar-materials fallback).

Bumped from ``-3``: OAR -> Min-Max conversion eligibility is now an AND of
"more than 4 net issues in 6 months" and a CRITICAL/IMPACT tier, evaluated
only for Stage 1 OAR material-plants; OBSOLETE is never eligible and the I13
HOD trigger is gone. Rows stored under ``-3`` carry the old OR-rule verdict.

Bumped from ``-2``: OAR recommendations now carry the criticality tier's
service level and Z-factor, the I13 HOD trigger is no longer part of conversion
eligibility, and the reasons are written in plain language. Rows stored under
``-2`` have an empty service level and the old eligibility result, so they must
be regenerated rather than reused.

Bumped from ``-1``: the OAR builder previously granted READY_FOR_REVIEW on
similarity evidence alone, before the weighted estimate was actually
available. Recommendations produced under the old logic must not be mistaken
for ones produced under the corrected rule -- the version is part of the
idempotency key precisely so a logic fix forces regeneration rather than being
silently masked by an unchanged-inputs reuse."""
"""Identifies this phase's assembly logic, distinct from Phase 4/5's own
``FORMULA_VERSION`` constants -- a recommendation can change shape (a new
explanation rule, a new workflow) without any upstream calculation changing."""

STOCK_NO_SAFETY_STOCK_SUFFIX = "+stock-no-ss"
OAR_NO_SAFETY_STOCK_SUFFIX = "+oar-no-ss"
OAR_HISTORY_GATE_SUFFIX = "+oar-hist-gate"
"""Added to an OAR row's formula version while ``PolicyDocument.oar_require_sufficient_history`` is on, so a row
stored before the gate (which may carry similarity values for a COLD_START / NO_HISTORY material) is never reused
as if it had passed it."""

OAR_SIZING_SUFFIX = "+oar-size:"
"""Starts the identity suffix of an OAR row sized by ``oar_statistic`` or ``oar_model`` (see :func:`sizing_identity`)."""

INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
"""``blocking_reason`` of an OAR material-plant whose history is COLD_START or NO_HISTORY."""

HISTORY_STATUS_UNKNOWN = "HISTORY_STATUS_UNKNOWN"
"""``blocking_reason`` of an OAR material-plant with no history status: the gate fails closed."""

INCOMPLETE_HISTORY_WINDOW = "INCOMPLETE_HISTORY_WINDOW"
"""``blocking_reason`` of an OAR material-plant whose history window is unusable (``history_status`` MISSING_DATA): a
month inside the window is missing or incomplete, so no verdict is given. Cleared by validating the month
(``I7_DEMAND_VALIDATED_MONTHS``) or reloading the extract, then rebuilding."""


def sizing_identity(policy) -> str:
    """The suffix an OAR row carries for the sizing method that made it; empty for ``similarity``.

    ``+oar-size:<method>:<8 hex>``. The hash covers every value of ``PolicyDocument.oar_sizing`` (the model type, the shadow
    switch, the order cycle, the insurance minimum, the grids ...), so a row made under one setting is never reused under
    another and nothing already in review changes when the switch is turned. ``similarity`` has no suffix at all: its rows
    keep the identity they have today, so switching the default on changes nothing for them.
    """
    sizing = policy.oar_sizing
    if sizing.method == "similarity":
        return ""
    import hashlib

    digest = hashlib.sha256(sizing.model_dump_json().encode()).hexdigest()[:8]
    return f"{OAR_SIZING_SUFFIX}{sizing.method}:{digest}"


def recommendation_formula_version_for(is_oar: bool | None, policy) -> str:
    """The ``formula_version`` stored on (and keying the reuse of) a recommendation row.

    Per category, so switching safety stock off or on for one category re-keys only that category's rows. A global
    bump of ``RECOMMENDATION_FORMULA_VERSION`` would rewrite -- and re-explain through the AI -- the other
    category's unchanged recommendations too. With safety stock enabled for the category this is exactly
    ``RECOMMENDATION_FORMULA_VERSION``; deactivated, it carries a suffix, so a row made under one setting is never
    reused under the other and old rows keep the label they were written with."""
    if is_oar:
        version = (
            RECOMMENDATION_FORMULA_VERSION
            if policy.safety_stock.oar_enabled
            else RECOMMENDATION_FORMULA_VERSION + OAR_NO_SAFETY_STOCK_SUFFIX
        )
        sizing = sizing_identity(policy)
        if sizing:
            # Own-usage sizing has no history gate (it has Section D), so the gate suffix does not apply.
            return version + sizing
        return version + OAR_HISTORY_GATE_SUFFIX if policy.oar_require_sufficient_history else version
    return (
        RECOMMENDATION_FORMULA_VERSION
        if policy.safety_stock.stock_item_enabled
        else RECOMMENDATION_FORMULA_VERSION + STOCK_NO_SAFETY_STOCK_SUFFIX
    )


class LifecycleStatus(StrEnum):
    """The backend's own recommendation state machine."""

    NOT_EVALUABLE = "NOT_EVALUABLE"
    """A required upstream input is missing or blocked. Never promoted to
    READY_FOR_REVIEW -- an approver must not be asked to approve a number that
    was never actually computed."""

    READY_FOR_REVIEW = "READY_FOR_REVIEW"
    """Every mandatory input for this recommendation's own path was
    computable. Not yet submitted into the approval chain."""

    PENDING_APPROVAL = "PENDING_APPROVAL"
    """Submitted; awaiting one specific role's decision."""

    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"
    """An untouched row that stepped aside for another of the same material-plant (the sizing method was switched away and back).
    Nobody acted on it and nothing was deleted; it is left out of every "newest row" and of every count, and is made current again
    (its previous status restored) if the method is switched back. Not a state a person can reach and not a workflow state."""
    DOWNGRADE_RECOMMENDED = "DOWNGRADE_RECOMMENDED"
    """A reviewer decided a critical material with no usable usage history is not a production stopper: its criticality is to
    be changed to Normal (in SAP, by the usual process; I07 writes nothing there) and it stays on OAR. NOT a rejection: nothing
    was turned down, so it is left out of rejection counts and of the working-capital figures, and it is its own display status
    (``Closed``). The decision is kept in ``i7_criticality_review_decision`` so the next run does not raise the review again."""
    SENT_BACK = "SENT_BACK"
    """Returned for correction/rework. The pending role moves back one step
    (the reviewer who should re-examine the corrected value), and the
    recommendation is expected to change before the chain continues. Distinct
    from HELD -- see below."""

    HELD = "HELD"
    """Paused awaiting a later decision, with nothing about the recommendation
    expected to change. The pending role and chain position are frozen
    exactly where they were -- HOLD does not move the chain backward (unlike
    SEND_BACK) or forward (unlike APPROVE), and never advances on its own.
    Only an explicit RELEASE_HOLD by the same pending role resumes
    PENDING_APPROVAL at the same position."""

    ADJUSTED = "ADJUSTED"
    """A reviewer changed a value before continuing the chain. Never a silent
    edit -- see :mod:`workflow`."""

    SAP_EXECUTION_PENDING = "SAP_EXECUTION_PENDING"
    """Final approval reached. I07 does not call SAP; VZI executes manually."""

    SAP_EXECUTED = "SAP_EXECUTED"
    """Execution evidence recorded. Not proof of adoption -- see
    :class:`AdoptionStatus`, which reads SAP state independently."""

    ADOPTED = "ADOPTED"
    PARTIALLY_ADOPTED = "PARTIALLY_ADOPTED"
    NOT_ADOPTED = "NOT_ADOPTED"


PROTECTED_STATUSES: frozenset[LifecycleStatus] = frozenset(
    {
        LifecycleStatus.PENDING_APPROVAL,
        LifecycleStatus.HELD,
        LifecycleStatus.ADJUSTED,
        LifecycleStatus.SENT_BACK,
        LifecycleStatus.APPROVED,
        LifecycleStatus.SAP_EXECUTION_PENDING,
    }
)
"""A material-plant whose newest recommendation is in one of these states is in the approval chain, or approved
and waiting for SAP. A pipeline rerun must leave it alone: writing a fresh row would put a new READY_FOR_REVIEW
proposal on top of it (the pages and the notifications read the newest row per material-plant), so approvers would
lose sight of numbers they were deciding on, and the values would change under them.

It is released by leaving the set, not by a timer: once the change is executed in SAP and adopted
(SAP_EXECUTED, ADOPTED, PARTIALLY_ADOPTED, NOT_ADOPTED) the next run writes a new recommendation as usual. REJECTED is
not protected either -- a rejected proposal is final until someone asks for it again, and fresh data should
reach the next proposal."""


_TO_RECOMMENDATION_STATUS: dict[LifecycleStatus, RecommendationStatus] = {
    LifecycleStatus.NOT_EVALUABLE: RecommendationStatus.PENDING_REVIEW,
    LifecycleStatus.READY_FOR_REVIEW: RecommendationStatus.PENDING_REVIEW,
    LifecycleStatus.PENDING_APPROVAL: RecommendationStatus.IN_APPROVAL,
    LifecycleStatus.APPROVED: RecommendationStatus.APPROVED,
    LifecycleStatus.REJECTED: RecommendationStatus.REJECTED,
    LifecycleStatus.DOWNGRADE_RECOMMENDED: RecommendationStatus.CLOSED,
    LifecycleStatus.SUPERSEDED: RecommendationStatus.CLOSED,  # never shown: every list leaves a superseded row out
    LifecycleStatus.SENT_BACK: RecommendationStatus.RETURNED,
    LifecycleStatus.HELD: RecommendationStatus.IN_APPROVAL,
    LifecycleStatus.ADJUSTED: RecommendationStatus.IN_APPROVAL,
    LifecycleStatus.SAP_EXECUTION_PENDING: RecommendationStatus.APPROVED,
    LifecycleStatus.SAP_EXECUTED: RecommendationStatus.IMPLEMENTED,
    LifecycleStatus.ADOPTED: RecommendationStatus.IMPLEMENTED,
    LifecycleStatus.PARTIALLY_ADOPTED: RecommendationStatus.IMPLEMENTED,
    LifecycleStatus.NOT_ADOPTED: RecommendationStatus.IMPLEMENTED,
}


def to_recommendation_status(status: LifecycleStatus) -> RecommendationStatus:
    """Project the internal state machine onto the frontend's six-value enum.

    A many-to-one mapping by design: the UI does not yet distinguish
    "awaiting manual SAP execution" from "approved", and this is the seam
    Phase 8's API translates through rather than a place that invents new
    frontend states.
    """
    return _TO_RECOMMENDATION_STATUS[status]


class ApprovalRole(StrEnum):
    """Every role that can appear in any approval route.

    Order within this enum is not itself load-bearing -- a *route* (a tuple
    of these) is what defines a chain's order. ``APPROVAL_CHAIN`` remains the
    ROP/Max default chain: the one used when no criticality-specific route is
    configured (see ``ApprovalRoutingPolicy``). ``OAR_APPROVAL_CHAIN`` is the
    separate, fixed route the FRS requires for OAR conversion recommendations.
    """

    END_USER = "End User"
    ENGINEERING_MANAGER = "Engineering Manager"
    COMMERCIAL_MANAGER = "Commercial Manager"
    WAREHOUSE_SUPERVISOR = "Warehouse Supervisor"

    INVENTORY_CONTROLLER = "Inventory Controller"
    COMMERCIAL_HEAD = "Commercial Head"
    ENGINEERING_HEAD = "Engineering Head"
    PLANT_HEAD = "Plant Head"


APPROVAL_CHAIN: tuple[ApprovalRole, ...] = (
    ApprovalRole.END_USER,
    ApprovalRole.ENGINEERING_MANAGER,
    ApprovalRole.COMMERCIAL_MANAGER,
    ApprovalRole.WAREHOUSE_SUPERVISOR,
)
"""The ROP/Max default route -- used only when
``ApprovalRoutingPolicy.rop_max_route_for`` has no criticality-specific
override configured for a given tier."""

OAR_APPROVAL_CHAIN: tuple[ApprovalRole, ...] = (
    ApprovalRole.INVENTORY_CONTROLLER,
    ApprovalRole.ENGINEERING_HEAD,
    ApprovalRole.PLANT_HEAD,
    ApprovalRole.COMMERCIAL_HEAD,
)
"""The fixed, required route for OAR conversion recommendations. Every step
is human-gated; no step may be skipped or auto-advance -- enforced by the
same :mod:`workflow` state machine as the ROP/Max chain, just with this
tuple as its route."""


class ApprovalAction(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    SEND_BACK = "SEND_BACK"
    ADJUST = "ADJUST"
    HOLD = "HOLD"
    """Pause the recommendation awaiting a later decision. Does not move the
    chain position in either direction and never auto-advances -- distinct
    from SEND_BACK, which returns a step for correction/rework."""

    RELEASE_HOLD = "RELEASE_HOLD"
    """Resume a HELD recommendation at the exact position it was paused --
    the only action valid from HELD besides itself being entered."""


class ConversionTrigger(StrEnum):
    """What the eligibility verdict rests on.

    Rows written before ``i07-recommendation-4`` may still carry the retired
    ``I13_HOD_APPROVED_REQUEST``; nothing produces it any more.
    """

    CONSUMPTION_FREQUENCY = "CONSUMPTION_FREQUENCY"
    """Eligible on usage alone: more than the threshold net issues in the policy's window (12 months)."""

    PRODUCTION_IMPACT = "PRODUCTION_IMPACT"
    """Eligible on criticality alone: a qualifying tier (CRITICAL / IMPACT / INSURANCE)."""

    CONSUMPTION_AND_CRITICALITY = "CONSUMPTION_AND_CRITICALITY"
    """Eligible on both: the usage count and the criticality tier each qualified."""

    NONE = "NONE"
    """Not eligible: a gate failed (not OAR, or OBSOLETE), or neither trigger held."""

    UNKNOWN = "UNKNOWN"
    """No condition definitively failed, but at least one could not be
    determined (missing data or an unresolved policy). Distinct from NONE."""


class ConversionEligibility(StrEnum):
    ELIGIBLE = "ELIGIBLE"
    NOT_ELIGIBLE = "NOT_ELIGIBLE"
    UNKNOWN = "UNKNOWN"


class ConversionDecision(NamedTuple):
    """OAR -> Min-Max conversion eligibility for one material-plant.

    Identification and conversion are separate decisions (Solution Design,
    Stage 5A) -- a material can be OAR without ever reaching this evaluation,
    and this evaluation never reclassifies OAR status.
    """

    eligibility: ConversionEligibility
    trigger: ConversionTrigger
    consumption_count_12m: int | None
    consumption_count_threshold: int | None
    production_impact: bool | None
    """Whether the criticality condition held (CRITICAL/IMPACT). ``None`` when
    the tier is missing, unrecognised or the tier set is unresolved."""
    detail: str
    consumption_count_months: int | None = None
    """How many months ``consumption_count_12m`` was counted over -- the policy's
    ``consumption_count_months`` when the decision was made (12 at present; 6 from 2026-10-22
    to 2026-11-09). The count's name is historical; this is what a screen or an explanation
    must say, and it travels with the count so a later policy change cannot relabel a
    recommendation already made."""


class ImpactStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    NOT_EVALUABLE_MISSING_CURRENT = "NOT_EVALUABLE_MISSING_CURRENT"
    NOT_EVALUABLE_MISSING_RECOMMENDED = "NOT_EVALUABLE_MISSING_RECOMMENDED"
    NOT_EVALUABLE_COST_DATA_UNAVAILABLE = "NOT_EVALUABLE_COST_DATA_UNAVAILABLE"


class ParameterDelta(NamedTuple):
    """Current vs recommended for one stocking parameter."""

    current: Decimal | None
    recommended: Decimal | None
    delta: Decimal | None
    percent_change: Decimal | None
    """``None`` when ``current`` is zero or unknown -- a percentage of nothing
    has no meaning, and 0% would read as "no change"."""


class ExpectedImpact(NamedTuple):
    """Conservative current-vs-recommended comparison. No monetary figure
    unless cost data genuinely exists."""

    status: ImpactStatus
    safety_stock: ParameterDelta | None = None
    reorder_point: ParameterDelta | None = None
    maximum_stock: ParameterDelta | None = None
    monetary_impact: Decimal | None = None
    detail: str | None = None


class AdoptionStatus(StrEnum):
    ADOPTED = "ADOPTED"
    PARTIALLY_ADOPTED = "PARTIALLY_ADOPTED"
    NOT_ADOPTED = "NOT_ADOPTED"
    UNKNOWN = "UNKNOWN"
    """No SAP evidence exists to compare against. Never conflated with
    NOT_ADOPTED, which asserts a proven unchanged state."""


class AdoptionResult(NamedTuple):
    status: AdoptionStatus
    expected: tuple[tuple[str, str], ...]
    observed: tuple[tuple[str, str], ...]
    matched_fields: tuple[str, ...]
    mismatched_fields: tuple[str, ...]
    detail: str


class AdoptionFieldChange(NamedTuple):
    """What SAP's change history says about one tracked MARC field inside the
    monitoring window. Read from CDHDR (when) joined to CDPOS (which field, old
    and new value)."""

    sap_field: str
    """Lower-case SAP field name: ``dismm``, ``eisbe``, ``minbe`` or ``mabst``."""

    before: str | None
    """The old value of the earliest change in the window -- what SAP held
    when the window opened."""

    now: str | None
    """The new value of the latest change in the window."""

    changed_on: date | None
    """Date of the latest change. ``None`` when the extract's date could not be read."""

    changed_time: str | None
    """``HH:MM`` of the latest change, ``None`` when the extract carried no usable time."""

    changes: int
    """How many separate changes the field had in the window."""


class AdoptionFieldReport(NamedTuple):
    """One field of an adoption check, ready to show a person."""

    key: str
    """``reorder_point``, ``safety_stock``, ``maximum_stock`` or ``mrp_type``."""

    label: str
    expected: str | None
    """What the approval called for, as text: ``435``, ``VB`` or ``filled in``."""

    before: str | None
    now: str | None
    changed_on: date | None
    changed_time: str | None
    days_after: int | None
    """Whole days from the anchor (approval, else recommendation) to the change."""

    matched: bool | None
    """``None`` when SAP gave no evidence about this field at all."""

    toward: bool | None = None
    """Not the approved value, but moved from ``before`` in the recommended direction (partial adoption).
    ``None`` when the check does not judge direction."""
    direction: str | None = None
    """``up`` / ``down``: which way the recommendation asked the field to move; ``None`` for no move asked."""


class ExecutionStatus(StrEnum):
    PENDING = "PENDING"
    EXECUTED = "EXECUTED"
    FAILED = "FAILED"
    NOT_CONFIRMED = "NOT_CONFIRMED"


class ApprovalEvent(NamedTuple):
    """One immutable ledger entry."""

    recommendation_id: str
    recommendation_version: int
    actor_id: str
    actor_role: ApprovalRole
    action: ApprovalAction
    previous_status: LifecycleStatus
    new_status: LifecycleStatus
    comment: str | None
    timestamp: datetime


class WorkflowError(Exception):
    """An approval action was rejected by the state machine.

    Distinct from the domain errors in :mod:`app.initiatives.i7.errors`: this
    is a workflow-rule violation (wrong role, missing comment, skipped stage),
    not a data or configuration problem.
    """
