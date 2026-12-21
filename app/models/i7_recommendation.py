"""I07 recommendation, approval and adoption persistence.

Five tables:

* ``i7_recommendation``           the current state of one material-plant's proposal
* ``i7_recommendation_version``   an immutable snapshot, written on every ADJUST
* ``i7_approval_ledger``          append-only audit trail of every workflow action
* ``i7_sap_execution_evidence``   manual VZI execution evidence (never a SAP call)
* ``i7_sap_adoption``             read-only reconciliation result

**The recommendation row is mutable; the ledger is not.** A recommendation's
``status`` and ``chain_index`` change as it moves through approval -- that is
the whole point of a workflow table. Every *event* that produced a state change
is instead written once to the ledger and never touched again, which is what
makes "what actually happened, in order" reconstructable even after the
recommendation itself has moved on.

Portable constructs only: no ``JSONB``, no ``ARRAY``, matching every earlier
phase.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

QUANTITY = Numeric(18, 6)


class Recommendation(Base):
    """The current state of one material-plant's stocking recommendation."""

    __tablename__ = "i7_recommendation"
    __table_args__ = (
        UniqueConstraint(
            "sap_material_number",
            "sap_plant_code",
            "feature_run_id",
            "forecast_run_id",
            "inventory_run_id",
            "oar_run_id",
            "policy_id",
            "policy_version",
            "formula_version",
            name="uq_i7_recommendation_inputs",
        ),
        Index("ix_i7_recommendation_status", "status"),
        Index("ix_i7_recommendation_material_plant", "sap_material_number", "sap_plant_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recommendation_id: Mapped[str] = mapped_column(String(64), index=True)
    """A stable, human-readable identity for one material-plant's *current*
    proposal -- not a database-unique key. The uniqueness that actually
    matters is the upstream-input tuple below: rerunning the pipeline with new
    Phase 3/4/5/6 runs produces a new row with the *same* recommendation_id,
    which is correct (it is still "the recommendation for this material-plant"),
    and it is the caller's job to read the newest one when more than one
    exists rather than the database's job to forbid it."""

    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))

    # --- Provenance: which upstream runs produced this row --------------
    feature_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    forecast_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    oar_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    policy_id: Mapped[str] = mapped_column(String(64))
    policy_version: Mapped[int] = mapped_column(Integer)
    formula_version: Mapped[str] = mapped_column(String(64))

    # --- Path and classification ------------------------------------------
    is_oar: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    demand_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    history_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    criticality: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # --- Current vs recommended -------------------------------------------
    current_safety_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    current_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    current_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    recommended_safety_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    recommended_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    recommended_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)

    # --- Demand and inventory method metadata --------------------------------
    baseline_model: Mapped[str | None] = mapped_column(String(32), nullable=True)
    forecast_rate: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    lead_time_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    safety_stock_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    max_stock_strategy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # --- Detail-API completeness: values Phase 5 already computed and this
    # module already read (into calculation_trace, as text) but never gave a
    # typed column -- exposed as-is here, never recalculated. NULL exactly
    # where Phase 5 itself reports NULL (e.g. service_level/z_factor/circuit
    # while the service-level matrix is unsigned), never defaulted. ---------
    circuit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    lead_time_days: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    lead_time_variance_days: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    service_level: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    z_factor: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)

    # --- OAR-specific ------------------------------------------------------
    oar_neighbour_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    oar_best_similarity: Mapped[Decimal | None] = mapped_column(Numeric(9, 6), nullable=True)

    oar_similarity_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """``AVAILABLE`` / ``NOT_AVAILABLE``. Whether Phase 6 found >=1 eligible
    neighbour -- distinct from whether the recommendation itself is
    reviewable. A material can have available similarity evidence and still
    be NOT_EVALUABLE because no neighbour could lend a Phase 5 value."""

    oar_estimate_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    """Phase 6's own ``EstimateStatus`` value, preserved even when the
    recommendation is blocked -- the similarity work is never discarded."""

    # --- Conversion eligibility -------------------------------------------
    conversion_eligibility: Mapped[str | None] = mapped_column(String(16), nullable=True)
    conversion_trigger: Mapped[str | None] = mapped_column(String(32), nullable=True)
    conversion_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)

    consumption_count_12m: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """SOP 3.1.1 indicator 1's own count, MSEG issue transactions minus
    reversals, over the trailing ``consumption_count_months`` months (6 since
    2026-10-22, 12 before; the column keeps its historical name). Structured, not
    just embedded in ``conversion_detail`` -- a client can read/filter/sort on it
    without parsing free text."""

    consumption_count_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """How many months the count above covers, as the policy said when this
    recommendation was made. NULL for a recommendation made before this column
    existed: its window was not recorded, and is not guessed."""

    consumption_count_threshold: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The threshold the count above was compared against (policy-configured,
    not hardcoded -- see ``ConversionTriggerPolicy.consumption_count_threshold``)."""

    production_impact: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    """Whether the criticality condition held (CRITICAL/IMPACT). ``NULL`` means
    undetermined (tier set not configured, or criticality missing or
    unrecognised), never a silent ``False``."""

    i13_hod_approved: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    """Retired: the I13 HOD trigger is no longer part of conversion eligibility,
    so rows from ``i07-recommendation-4`` onward leave this ``NULL``. Kept so
    older rows still read back; dropping it needs a migration."""

    # --- Blocking / quality -------------------------------------------------
    blocking_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    factors_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Rendered factors, one per line -- the same content as
    ``RecommendationFactor`` tuples, kept as text per the no-JSONB rule."""

    calculation_trace: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- Rationale (Part 20) -------------------------------------------------
    rationale_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    """One paragraph explaining this recommendation to an approver -- either
    AI-generated (see ``recommendations/rationale.py``) or the deterministic
    fallback built from ``factors_text``'s own facts. Never a source of truth
    for any calculated value; see ``rationale_source``."""

    rationale_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """``AI_GENERATED`` or ``DETERMINISTIC_FALLBACK``. ``NULL`` only for rows
    persisted before this column existed. The stub LLM provider
    (``LLM_PROVIDER=stub``, the default) always counts as
    DETERMINISTIC_FALLBACK -- it never consulted a real model."""

    # --- Expected impact ----------------------------------------------------
    impact_status: Mapped[str] = mapped_column(String(48))
    safety_stock_delta: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    rop_delta: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    max_stock_delta: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)

    # --- Manual Min-Max conversion request ----------------------------------------
    # --- How the proposed ROP and Max were sized (docs/i07_oar_sizing_methods.md) -----------------------------------
    # OAR rows only. NULL on a stock item, and on an OAR row stored before the sizing methods existed (which was made by
    # ``similarity``).
    sizing_method_requested: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """``I7_OAR_SIZING_METHOD`` when the row was made."""
    sizing_method_used: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """The method that actually answered: ``similarity``, ``oar_statistic`` or ``oar_model`` (the fallback chain can end below
    the one requested)."""
    sizing_model_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """``ses`` / ``sba`` / ``lightgbm`` when a model answered."""
    sizing_model_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """The artifact a model answered from (LightGBM); NULL for SES and SBA, which have no artifact."""
    sizing_fallback_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    """Every step down the fallback chain, in order, ``;``-separated."""
    sizing_history_tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sizing_demand_pattern: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sizing_lead_time_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sizing_review_flags: Mapped[str | None] = mapped_column(String(200), nullable=True)
    """``;``-separated review flags (``MAX_ABOVE_12M_USAGE``, ``CRITICALITY_REVIEW``, ``MODEL_DIVERGES_FROM_STATISTIC``)."""
    sizing_action: Mapped[str | None] = mapped_column(String(24), nullable=True)
    """``CRITICALITY_REVIEW`` when a reviewer has to decide about the material's criticality."""

    insurance_min_rop: Mapped[int | None] = mapped_column(Integer, nullable=True)
    insurance_min_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The insurance minimum offered to the reviewer of a CRITICALITY_REVIEW row (policy values when it was made)."""
    superseded_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """For a SUPERSEDED row: the id of the row that took its place as the newest of the material-plant."""
    status_before_supersede: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """For a SUPERSEDED row: the status it had, restored if it is made current again (switching the sizing method back)."""
    values_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    """Where the recommended ROP and Max came from: ``SIZED`` (a sizing method worked them out) or ``INSURANCE_MINIMUM`` (a reviewer
    chose the insurance minimum for a critical material with no usable history, so they were NOT sized). NULL on a row with no values
    and on rows stored before the sizing methods. Approvers see it on the card and in the ledger."""
    criticality_review_choice: Mapped[str | None] = mapped_column(String(24), nullable=True)
    """``NORMAL`` or ``INSURANCE_MINIMUM``: the reviewer's choice. A CRITICALITY_REVIEW row cannot be submitted without one."""
    criticality_review_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    criticality_review_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    manually_converted: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    """True once a user asked to convert a NOT_ELIGIBLE OAR material to Min-Max ordering. It is a separate
    fact from ``conversion_eligibility``, which stays the rule's own verdict: the two together say "the rule
    said no, and somebody asked anyway". Set when the recommendation is submitted (see
    ``ledger.submit_for_approval``); never cleared, so a rejected request stays visible as one."""

    requested_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """Who made the most recent manual conversion request. An earlier request (before a rejection and a
    resubmission) is in the approval ledger, which is never overwritten."""

    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    """When the most recent manual conversion request was made."""

    # --- Workflow state -----------------------------------------------------
    status: Mapped[str] = mapped_column(String(32), index=True)
    chain_index: Mapped[int] = mapped_column(Integer, default=0)
    adjustment_count: Mapped[int] = mapped_column(Integer, default=0)
    current_version: Mapped[int] = mapped_column(Integer, default=1)

    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<Recommendation {self.recommendation_id} "
            f"{self.sap_material_number}/{self.sap_plant_code} status={self.status}>"
        )


class RecommendationVersion(Base):
    """An immutable snapshot, written whenever ADJUST changes a value.

    The current row above is the live state; each row here is a point-in-time
    copy of the values that were true before an adjustment replaced them, so an
    approver three steps later can see exactly what changed and when.
    """

    __tablename__ = "i7_recommendation_version"
    __table_args__ = (
        UniqueConstraint(
            "recommendation_id", "version", name="uq_i7_recommendation_version_key"
        ),
        Index("ix_i7_recommendation_version_rec", "recommendation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    recommendation_id: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[int] = mapped_column(Integer)

    recommended_safety_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    recommended_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    recommended_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)

    reason: Mapped[str] = mapped_column(String(500))
    changed_by: Mapped[str] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ApprovalLedgerEntry(Base):
    """One immutable approval action. Never updated, never deleted."""

    __tablename__ = "i7_approval_ledger"
    __table_args__ = (
        Index("ix_i7_approval_ledger_rec", "recommendation_id", "timestamp"),
        Index("ix_i7_approval_ledger_actor", "actor_id"),
        Index("ix_i7_approval_ledger_action", "action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    recommendation_id: Mapped[str] = mapped_column(String(64), index=True)
    recommendation_version: Mapped[int] = mapped_column(Integer)

    actor_id: Mapped[str] = mapped_column(String(64))
    actor_role: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(16))

    previous_status: Mapped[str] = mapped_column(String(32))
    new_status: Mapped[str] = mapped_column(String(32))

    comment: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    def __repr__(self) -> str:
        return f"<ApprovalLedgerEntry {self.recommendation_id} {self.action} by {self.actor_role}>"


class SapExecutionEvidence(Base):
    """Manual VZI SAP execution evidence. I07 never calls SAP; this table only
    records what a human reports happened outside the system."""

    __tablename__ = "i7_sap_execution_evidence"
    __table_args__ = (Index("ix_i7_sap_execution_evidence_rec", "recommendation_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    recommendation_id: Mapped[str] = mapped_column(String(64), index=True)

    approved_safety_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    approved_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    approved_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)

    executed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_timestamp: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sap_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_status: Mapped[str] = mapped_column(String(16), index=True)
    evidence_comment: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SapAdoptionResult(Base):
    """One read-only adoption reconciliation result."""

    __tablename__ = "i7_sap_adoption"
    __table_args__ = (Index("ix_i7_sap_adoption_rec", "recommendation_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    recommendation_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)

    expected_fields: Mapped[str | None] = mapped_column(String(500), nullable=True)
    observed_fields: Mapped[str | None] = mapped_column(String(500), nullable=True)
    matched_fields: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mismatched_fields: Mapped[str | None] = mapped_column(String(255), nullable=True)
    detail: Mapped[str | None] = mapped_column(String(500), nullable=True)

    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    adopted_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    """The day full adoption was first DETECTED: the first nightly check that found SAP's current MARC values equal to the
    approved ones. There is no exact SAP change time (no change history is read). Only for an ADOPTED result; ``None``
    otherwise, and for an adoption recorded before the current-value check existed. It is what places a confirmed
    adoption in a month: ``evaluated_at`` is when the check last ran."""

    # --- Tracking summary (the current-value check, app/initiatives/i7/adoption_tracking) ------------------------------
    # All nullable: rows written before this check existed stay valid and are read as recommendation rows.
    subject_type: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    """``STOCK_ITEM``, ``OAR_TO_STOCK`` or ``STOCK_TO_OAR``. ``None`` on a row written before the current-value check."""
    request_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """For ``STOCK_TO_OAR``: the ``i7_reverse_conversion_request`` id (``recommendation_id`` is then ``REV-<id>``)."""
    sap_material_number: Mapped[str | None] = mapped_column(String(40), nullable=True)
    sap_plant_code: Mapped[str | None] = mapped_column(String(8), nullable=True)

    window_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    """The handover day (final approval to ``SAP_EXECUTION_PENDING``): tracking starts here."""
    window_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    """``window_start`` + the policy's monitoring window (7 days): the last day a change counts."""
    first_partial_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    """The first check that found partial adoption."""
    last_observed_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    """What the latest check saw. ``status`` keeps the BEST seen in the window, so a later reversal does not downgrade it."""
    finalised_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    """The day the result became final; no further checks after it."""
    outcome_note: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """``ALREADY_SATISFIED`` (SAP held the approved values when the recommendation was made: no change was needed),
    ``NO_MARC_ROW`` or ``AWAITING_REFRESH`` (the window is over, but no MARC refresh after it is on record yet)."""
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    marc_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    """The completion time of the MARC refresh the latest check read (``odata_refresh_completion``)."""

    # The baseline -- SAP's values when the recommendation was generated -- captured once at the first check after the
    # handover and never overwritten; and the approved targets, captured at the same time.
    baseline_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    baseline_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    baseline_mrp_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    approved_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    approved_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    target_mrp_types: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """The MRP types that count as the target, comma separated (``VB,VM`` or ``ND,PD``); ``None`` for a stock item."""


class SapAdoptionCheck(Base):
    """One nightly adoption observation -- append-only history, one row per tracked item per day.

    The summary is ``SapAdoptionResult``; this keeps every day's reading, so a value that is changed and then reverted
    stays visible even though the summary keeps the best status seen. Unique on (``tracking_key``, ``check_date``): a
    second run on the same day writes nothing.
    """

    __tablename__ = "i7_sap_adoption_check"
    __table_args__ = (UniqueConstraint("tracking_key", "check_date", name="uq_i7_sap_adoption_check_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tracking_key: Mapped[str] = mapped_column(String(64), index=True)
    """The summary's ``recommendation_id``: a recommendation id, or ``REV-<request id>`` for Stock item to OAR."""
    subject_type: Mapped[str] = mapped_column(String(16))
    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))

    check_date: Mapped[date] = mapped_column(Date)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    marc_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    """The MARC refresh the reading came from; ``None`` when no refresh completion was on record."""

    current_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    current_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    current_mrp_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    marc_row_found: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))

    baseline_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    baseline_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    baseline_mrp_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    approved_rop: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    approved_max_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    target_mrp_types: Mapped[str | None] = mapped_column(String(32), nullable=True)

    observed_status: Mapped[str] = mapped_column(String(20))
    """What this reading alone says: ADOPTED, PARTIALLY_ADOPTED, NOT_ADOPTED or UNKNOWN (no MARC row)."""
    detail: Mapped[str | None] = mapped_column(String(500), nullable=True)


SUPERSEDED_STATUS = "SUPERSEDED"
"""The status of a row that was replaced as the newest of its material-plant WITHOUT being acted on or deleted: switching the
OAR sizing method away and back leaves the other method's untouched row on top of the one now selected, and that row steps aside
(see ``recommendations.service._resurface``). Never shown, never counted, never protected; a reader that picks "the newest row of
a material-plant" by highest id MUST leave it out (:func:`not_superseded`)."""


def not_superseded():
    """The condition every "newest row per material-plant" query adds: the row is not SUPERSEDED."""
    return Recommendation.status != SUPERSEDED_STATUS


class CriticalityReviewDecision(Base):
    """A reviewer's answer to a criticality review, kept so the next run does not ask the same question again.

    A critical material with no usable usage history gets no sized values; someone decides whether it really is a production
    stopper. That decision lives here, per material-plant, not on a recommendation row, because every pipeline run writes new rows.
    It holds while the facts it was made on hold: the material's criticality (ZMM065) and its history tier. When either changes
    the decision is superseded and, if the material still needs one, the review is raised again.

    ``NORMAL`` is also the pending criticality change the inventory team acts on in SAP: the list and export read the active
    ``NORMAL`` decisions. One active (``superseded_at IS NULL``) decision per material-plant.
    """

    __tablename__ = "i7_criticality_review_decision"
    __table_args__ = (Index("ix_i7_criticality_review_decision_key", "sap_material_number", "sap_plant_code", "superseded_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))
    recommendation_id: Mapped[str] = mapped_column(String(64))
    choice: Mapped[str] = mapped_column(String(24))
    """``NORMAL`` or ``INSURANCE_MINIMUM``."""
    decided_by: Mapped[str] = mapped_column(String(64))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    comment: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    criticality: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """The material-plant's criticality when it was decided. A different one now supersedes the decision."""
    history_tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """Its history tier when it was decided. A different one now supersedes the decision."""
    insurance_min_rop: Mapped[int | None] = mapped_column(Integer, nullable=True)
    insurance_min_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """For ``INSURANCE_MINIMUM``: the values chosen."""
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
