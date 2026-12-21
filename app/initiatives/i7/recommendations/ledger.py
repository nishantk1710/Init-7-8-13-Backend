"""The append-only approval ledger, and workflow actions applied through it.

Every call here does two things atomically: apply the pure state machine in
:mod:`workflow`, and write one immutable ledger row recording exactly what
happened. The two never happen separately -- there is no code path that
changes a recommendation's status without a corresponding ledger entry, and no
code path that writes a ledger entry without the state actually changing.

**The route is resolved once, from the recommendation's own facts.** OAR
recommendations always take ``OAR_APPROVAL_CHAIN``; ROP/Max recommendations
are routed by criticality tier through ``PolicyDocument.approval_routing``
(see :mod:`routing`). Neither this module nor the API layer branches on
``is_oar``/``criticality`` itself -- they ask :func:`routing.route_for` and
enforce whatever it returns through the same state machine.
"""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.recommendations import chain_config, routing, workflow
from app.initiatives.i7.recommendations.types import (
    ApprovalAction,
    ApprovalRole,
    LifecycleStatus,
    WorkflowError,
)
from app.models.i7_recommendation import (
    ApprovalLedgerEntry,
    CriticalityReviewDecision,
    Recommendation,
    RecommendationVersion,
)


NOT_ELIGIBLE = "NOT_ELIGIBLE"
"""``conversion_eligibility`` of an OAR material the rule says stays on OAR ordering."""

SUBMIT = "SUBMIT"
RESUBMIT = "RESUBMIT"
CRITICALITY_CHOICE = "CRIT_REVIEW"
"""The ledger action of a reviewer's choice on a criticality review (the column is 16 characters wide)."""
CHOICE_NORMAL = "NORMAL"
CHOICE_INSURANCE_MINIMUM = "INSURANCE_MINIMUM"
VALUES_SIZED = "SIZED"
VALUES_INSURANCE_MINIMUM = "INSURANCE_MINIMUM"
CRITICALITY_CHOICES = (CHOICE_NORMAL, CHOICE_INSURANCE_MINIMUM)
"""The ledger actions for entering the chain, and for entering it again after a rejection."""


LEDGER_COMMENT_MAX = 1000
"""The ``i7_approval_ledger.comment`` column length; an adjustment's summary is added to the comment."""


@dataclass(frozen=True)
class AdjustedValues:
    """What an ADJUST puts in place of the recommended values.

    ``safety_stock`` is ``None`` when the approver supplied none, which is the normal case while safety stock is
    deactivated (``PolicyDocument.safety_stock``): the recommended safety stock is then left exactly as it is --
    never set to 0 -- and only ``rop <= max_stock`` is checked. When a safety stock is supplied the previous rule
    ``safety_stock <= rop <= max_stock`` applies."""

    rop: int
    safety_stock: int | None
    max_stock: int


def _whole(value: Decimal | None) -> str:
    """A quantity for the summary: ``27`` for 27.000, ``-`` when there was none."""
    if value is None:
        return "-"
    # A quantity read from the database is a Decimal; one just assigned in this session may still be an int.
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    return str(int(number)) if number == number.to_integral_value() else format(number, "f")


def _validate_adjustment(recommendation: Recommendation, values: AdjustedValues | None) -> AdjustedValues:
    if values is None:
        raise WorkflowError("ADJUST needs the new reorder point and maximum stock")
    supplied = [values.rop, values.max_stock] + ([values.safety_stock] if values.safety_stock is not None else [])
    if min(supplied) < 0:
        raise WorkflowError("adjusted values cannot be negative")
    if values.safety_stock is not None:
        if not values.safety_stock <= values.rop <= values.max_stock:
            raise WorkflowError("adjusted values must satisfy safety stock <= reorder point <= maximum stock")
    elif not values.rop <= values.max_stock:
        raise WorkflowError("adjusted values must satisfy reorder point <= maximum stock")
    # Only the values the approver supplied are compared: a safety stock they did not give is not "unchanged".
    pairs = [
        (recommendation.recommended_rop, values.rop),
        (recommendation.recommended_max_stock, values.max_stock),
    ]
    if values.safety_stock is not None:
        pairs.append((recommendation.recommended_safety_stock, values.safety_stock))
    if all(c is not None and c == v for c, v in pairs):
        raise WorkflowError("the adjusted values are the same as the current ones; change at least one")
    return values


def _adjustment_summary(recommendation: Recommendation, values: AdjustedValues) -> str:
    safety = (
        f"Safety stock {_whole(recommendation.recommended_safety_stock)} -> {values.safety_stock}, "
        if values.safety_stock is not None
        else ""
    )
    return (
        f"[ROP {_whole(recommendation.recommended_rop)} -> {values.rop}, "
        f"{safety}"
        f"Max {_whole(recommendation.recommended_max_stock)} -> {values.max_stock}]"
    )


def _apply_adjustment(
    session: Session, recommendation: Recommendation, values: AdjustedValues, actor_id: str, comment: str
) -> None:
    """Keep the values being replaced as an immutable snapshot, then put the new ones in place.

    ``current_version`` moves on. The deltas are the new values against what SAP holds now, as they were
    for the generated ones. Adoption reads ``recommended_*``, so it checks SAP against the adjusted values.
    """
    newest_snapshot = session.execute(
        select(func.max(RecommendationVersion.version)).where(
            RecommendationVersion.recommendation_id == recommendation.recommendation_id
        )
    ).scalar()
    # recommendation_id is a label shared by regenerated rows, so a snapshot of an earlier row may already
    # hold this version number; take the next free one rather than collide.
    snapshot_version = max(recommendation.current_version, (newest_snapshot or 0) + 1)
    session.add(
        RecommendationVersion(
            recommendation_id=recommendation.recommendation_id,
            version=snapshot_version,
            recommended_safety_stock=recommendation.recommended_safety_stock,
            recommended_rop=recommendation.recommended_rop,
            recommended_max_stock=recommendation.recommended_max_stock,
            reason=comment[:500],
            changed_by=actor_id[:64],
        )
    )
    recommendation.recommended_rop = Decimal(values.rop)
    recommendation.recommended_max_stock = Decimal(values.max_stock)
    changes = [
        ("rop_delta", values.rop, recommendation.current_rop),
        ("max_stock_delta", values.max_stock, recommendation.current_max_stock),
    ]
    if values.safety_stock is not None:
        # Only when the approver gave one. Otherwise the recommended safety stock (a stored historical value, or
        # none) and its delta stay as they were; nothing is written for it and SAP's value is not touched.
        recommendation.recommended_safety_stock = Decimal(values.safety_stock)
        changes.append(("safety_stock_delta", values.safety_stock, recommendation.current_safety_stock))
    for delta, new, current in changes:
        setattr(recommendation, delta, None if current is None else Decimal(new) - current)
    recommendation.current_version = snapshot_version + 1


def is_manual_conversion(recommendation: Recommendation) -> bool:
    """A submission of this recommendation is a manual Min-Max conversion request.

    True for a material the rule put NOT_ELIGIBLE: sending it into the chain is the user overriding the
    rule's "no". The verdict itself is never changed -- only ``manually_converted``, ``requested_by`` and
    ``requested_at`` record that somebody asked.
    """
    return recommendation.conversion_eligibility == NOT_ELIGIBLE


def criticality_review_pending(recommendation: Recommendation) -> bool:
    """A CRITICALITY_REVIEW row (no values on purpose) whose reviewer has not chosen yet.

    A critical material with no usable usage history gets no ROP or Max: someone has to say whether it really is a production
    stopper. Until they choose, there is nothing to submit. (A SPARSE critical material that WAS sized carries the same flag
    but has values, and is not held back.)
    """
    return (
        recommendation.sizing_action == "CRITICALITY_REVIEW"
        and (recommendation.recommended_rop is None or recommendation.recommended_max_stock is None)
        and not recommendation.criticality_review_choice
    )


def choose_criticality_review(
    session: Session, recommendation: Recommendation, actor_id: str, choice: str, comment: str | None = None
) -> None:
    """Record the reviewer's choice on a CRITICALITY_REVIEW row, keep the decision, and write the ledger entry.

    * ``NORMAL`` -- the part is not a production stopper: its criticality is to be changed to Normal (in SAP, by the usual
      process: I07 writes nothing there) and it stays on OAR. The recommendation ends in ``DOWNGRADE_RECOMMENDED``, which is
      NOT a rejection: nothing was turned down, so it is left out of rejection counts and of the working-capital figures. The
      pending change is what the inventory team's list and export show.
    * ``INSURANCE_MINIMUM`` -- it is a production stopper: the insurance minimum offered with the review (ROP and Max from the
      policy when the row was made) becomes the recommended ROP and Max, safety stock 0, and the row is READY_FOR_REVIEW, so it
      can be submitted into the OAR approval chain like any other. Its ``values_source`` says ``INSURANCE_MINIMUM``, and so does
      the ledger entry: approvers see that these numbers were chosen, not sized.

    A comment is required for either. The decision is also written to ``i7_criticality_review_decision``, so the next pipeline run
    does not raise the review again while the material's criticality and history tier are what they were; any earlier active
    decision for the material-plant is superseded. Nothing is pre-selected.

    Refused (:class:`WorkflowError`, nothing written) unless the row is a pending criticality review in NOT_EVALUABLE.
    """
    if choice not in CRITICALITY_CHOICES:
        raise WorkflowError(f"a criticality review is answered with one of {', '.join(CRITICALITY_CHOICES)}, not {choice!r}")
    if not (comment or "").strip():
        raise WorkflowError("a criticality review needs a comment: say why the part is, or is not, a production stopper")
    if not criticality_review_pending(recommendation):
        raise WorkflowError("this recommendation is not waiting for a criticality review")
    if recommendation.status != LifecycleStatus.NOT_EVALUABLE.value:
        raise WorkflowError(f"a criticality review is answered while the recommendation is NOT_EVALUABLE, not {recommendation.status}")

    previous = recommendation.status
    now = workflow.event_timestamp()
    if choice == CHOICE_INSURANCE_MINIMUM:
        if recommendation.insurance_min_rop is None or recommendation.insurance_min_max is None:
            raise WorkflowError("no insurance minimum was offered with this review")
        rop, maximum = Decimal(recommendation.insurance_min_rop), Decimal(recommendation.insurance_min_max)
        recommendation.recommended_rop = rop
        recommendation.recommended_max_stock = maximum
        recommendation.recommended_safety_stock = Decimal(0)
        if recommendation.current_rop is not None:
            recommendation.rop_delta = rop - recommendation.current_rop
        if recommendation.current_max_stock is not None:
            recommendation.max_stock_delta = maximum - recommendation.current_max_stock
        recommendation.status = LifecycleStatus.READY_FOR_REVIEW.value
        recommendation.blocking_reason = None
        recommendation.values_source = VALUES_INSURANCE_MINIMUM
        note = (
            f"Values from the insurance-minimum choice, not sized: reorder point {rop:g}, max stock {maximum:g}. "
            "The material has no usable usage history."
        )
    else:
        recommendation.status = LifecycleStatus.DOWNGRADE_RECOMMENDED.value
        recommendation.blocking_reason = "Not a production stopper: criticality to be changed to Normal; it stays on OAR."
        note = "Not a production stopper: criticality downgrade to Normal recommended; the material stays on OAR."

    recommendation.criticality_review_choice = choice
    recommendation.criticality_review_by = actor_id
    recommendation.criticality_review_at = now
    text_comment = f"{note} {comment.strip()}".strip()[:LEDGER_COMMENT_MAX]

    # Any earlier active decision for this material-plant is replaced.
    session.execute(
        update(CriticalityReviewDecision)
        .where(
            CriticalityReviewDecision.sap_material_number == recommendation.sap_material_number,
            CriticalityReviewDecision.sap_plant_code == recommendation.sap_plant_code,
            CriticalityReviewDecision.superseded_at.is_(None),
        )
        .values(superseded_at=now, superseded_reason="REPLACED")
    )
    session.add(
        CriticalityReviewDecision(
            sap_material_number=recommendation.sap_material_number,
            sap_plant_code=recommendation.sap_plant_code,
            recommendation_id=recommendation.recommendation_id,
            choice=choice,
            decided_by=actor_id,
            decided_at=now,
            comment=comment.strip()[:1000],
            criticality=recommendation.criticality,
            history_tier=recommendation.sizing_history_tier,
            insurance_min_rop=recommendation.insurance_min_rop if choice == CHOICE_INSURANCE_MINIMUM else None,
            insurance_min_max=recommendation.insurance_min_max if choice == CHOICE_INSURANCE_MINIMUM else None,
        )
    )
    session.add(
        ApprovalLedgerEntry(
            recommendation_id=recommendation.recommendation_id,
            recommendation_version=recommendation.current_version,
            actor_id=actor_id,
            actor_role="Criticality review",
            action=CRITICALITY_CHOICE,
            previous_status=previous,
            new_status=recommendation.status,
            comment=text_comment,
            timestamp=now,
        )
    )


def _has_recommended_values(recommendation: Recommendation) -> bool:
    """The reorder point and maximum stock -- what the approver reviews. Safety stock is not required: it is
    deactivated (``PolicyDocument.safety_stock``), so a recommendation made now has none."""
    return None not in (
        recommendation.recommended_rop,
        recommendation.recommended_max_stock,
    )


def submit_for_approval(
    session: Session,
    recommendation: Recommendation,
    actor_id: str,
    policy: PolicyDocument | None = None,
) -> None:
    """Enter the approval chain. Requires READY_FOR_REVIEW -- or, for a manual conversion that was
    rejected, REJECTED (a new request).

    A NOT_ELIGIBLE material is a *manual conversion request*: ``manually_converted`` is set with who asked
    and when, and the rule's verdict is left as it was. It needs the recommended reorder point and maximum stock, because the
    approver has to see them. After a rejection it may be asked for again: the chain restarts at the first
    role, the earlier pass stays in the ledger, and a new entry (``RESUBMIT``) records the new request.
    Every other recommendation keeps REJECTED as final.
    """
    if criticality_review_pending(recommendation):
        raise WorkflowError(
            "this material needs a criticality review before anything can be submitted: choose Normal (it is not a "
            "production stopper) or the insurance minimum"
        )
    policy = policy or PolicyDocument()
    route = routing.route_for(
        recommendation.is_oar, recommendation.criticality, policy, chain_config.load_chains(session)
    )
    state = workflow.WorkflowState(
        status=LifecycleStatus(recommendation.status),
        chain_index=recommendation.chain_index,
        adjustment_count=recommendation.adjustment_count,
        route=route,
    )
    manual = is_manual_conversion(recommendation)
    reopening = manual and state.status is LifecycleStatus.REJECTED
    new_state = workflow.resubmit(state) if reopening else workflow.submit(state)
    if manual and not _has_recommended_values(recommendation):
        raise WorkflowError(
            "cannot request a Min-Max conversion without recommended reorder point and "
            "maximum stock for the approver to review"
        )
    if recommendation.is_oar and not _has_recommended_values(recommendation):
        # An ELIGIBLE verdict is a different fact from a recommendation: a material the history gate stopped (or any
        # OAR one whose estimate was blocked) is ELIGIBLE by usage or criticality yet has nothing for an approver to
        # decide on, and nothing for SAP adoption to match. READY_FOR_REVIEW already makes that unreachable; this
        # keeps it so for a row written some other way.
        raise WorkflowError(
            "cannot submit an OAR recommendation without a recommended reorder point and maximum stock "
            "for the approver to review"
        )

    now = workflow.event_timestamp()
    session.add(
        ApprovalLedgerEntry(
            recommendation_id=recommendation.recommendation_id,
            recommendation_version=recommendation.current_version,
            actor_id=actor_id,
            actor_role=route[0].value,
            action=RESUBMIT if reopening else SUBMIT,
            previous_status=state.status.value,
            new_status=new_state.status.value,
            comment=None,
            timestamp=now,
        )
    )
    recommendation.status = new_state.status.value
    recommendation.chain_index = new_state.chain_index
    if manual:
        recommendation.manually_converted = True
        recommendation.requested_by = actor_id
        recommendation.requested_at = now


def reject_before_submission(
    session: Session,
    recommendation: Recommendation,
    actor_id: str,
    comment: str | None,
    policy: PolicyDocument | None = None,
) -> None:
    """Decline a READY_FOR_REVIEW recommendation without submitting it, writing the ledger entry.

    The entry is a REJECT recorded under the route's first role -- the same role a SUBMIT is recorded
    under -- so the history reads as "declined at the point it would have been sent".
    """
    policy = policy or PolicyDocument()
    route = routing.route_for(
        recommendation.is_oar, recommendation.criticality, policy, chain_config.load_chains(session)
    )
    state = workflow.WorkflowState(
        status=LifecycleStatus(recommendation.status),
        chain_index=recommendation.chain_index,
        adjustment_count=recommendation.adjustment_count,
        route=route,
    )
    new_state = workflow.reject_unsubmitted(state, comment)

    session.add(
        ApprovalLedgerEntry(
            recommendation_id=recommendation.recommendation_id,
            recommendation_version=recommendation.current_version,
            actor_id=actor_id,
            actor_role=route[0].value,
            action=ApprovalAction.REJECT.value,
            previous_status=state.status.value,
            new_status=new_state.status.value,
            comment=comment,
            timestamp=workflow.event_timestamp(),
        )
    )
    recommendation.status = new_state.status.value
    recommendation.chain_index = new_state.chain_index


def apply_approval_action(
    session: Session,
    recommendation: Recommendation,
    actor_id: str,
    actor_role: ApprovalRole,
    action: ApprovalAction,
    comment: str | None,
    policy: PolicyDocument | None = None,
    adjusted: AdjustedValues | None = None,
) -> None:
    """Validate and apply one approval action, writing the ledger entry.

    Raises :class:`WorkflowError` before touching the database if the action is
    invalid -- an invalid action must never produce a partial write.

    ``adjusted`` is required for ADJUST (and ignored otherwise): the new values replace the recommended
    ones, the old ones are kept as a ``RecommendationVersion``, and the ledger comment carries the
    old -> new summary so the history and the notifications show what changed.
    """
    policy = policy or PolicyDocument()
    route = routing.route_for(
        recommendation.is_oar, recommendation.criticality, policy, chain_config.load_chains(session)
    )
    state = workflow.WorkflowState(
        status=LifecycleStatus(recommendation.status),
        chain_index=recommendation.chain_index,
        adjustment_count=recommendation.adjustment_count,
        route=route,
    )
    new_state = workflow.apply_action(state, action, actor_role, comment)

    if action is ApprovalAction.ADJUST:
        adjusted = _validate_adjustment(recommendation, adjusted)
        comment = f"{(comment or '').strip()} {_adjustment_summary(recommendation, adjusted)}"
        if len(comment) > LEDGER_COMMENT_MAX:
            raise WorkflowError(
                f"the comment is too long: with the adjustment summary it must fit {LEDGER_COMMENT_MAX} characters"
            )

    session.add(
        ApprovalLedgerEntry(
            recommendation_id=recommendation.recommendation_id,
            recommendation_version=recommendation.current_version,
            actor_id=actor_id,
            actor_role=actor_role.value,
            action=action.value,
            previous_status=state.status.value,
            new_status=new_state.status.value,
            comment=comment,
            timestamp=workflow.event_timestamp(),
        )
    )

    if action is ApprovalAction.ADJUST:
        _apply_adjustment(session, recommendation, adjusted, actor_id, comment)
    recommendation.status = new_state.status.value
    recommendation.chain_index = new_state.chain_index
    recommendation.adjustment_count = new_state.adjustment_count
