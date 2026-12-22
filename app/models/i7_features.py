"""I07 feature store.

    i7_staged_*  ->  feature builder  ->  i7_material_feature  ->  Phase 4

One row per material-plant. That grain is load-bearing: MRP type lives on MARC,
so a material can be OAR at one plant and planned at another, and collapsing to
material level would force an answer that does not exist.

**Stored, not derived on read.** ADI and CV-squared are cheap individually but
the pipeline reads them for tens of thousands of material-plants at a time, and
a recommendation must be able to show the exact figures it was built from months
later. Recomputing on every read would give neither.

**Every unavailable value is NULL with a status beside it.** ADI is undefined
when a material has no non-zero demand; CV-squared needs at least two non-zero
observations to have a standard deviation at all. Both are common. Storing 0 for
either would be a lie that classifies as SMOOTH -- the most confident,
lowest-safety-stock class -- so the column stays NULL and a status column says
why.

Portable constructs only; no ``JSONB``, no ``ARRAY``.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Date,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

QUANTITY = Numeric(18, 3)
STATISTIC = Numeric(18, 6)
"""Wider scale than a quantity: ADI and CV-squared are ratios, and rounding one
to three places can move it across a classification cutoff."""


class FeatureBuildRun(Base):
    """One execution of the feature builder."""

    __tablename__ = "i7_feature_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    status: Mapped[str] = mapped_column(String(32), index=True)

    features_built: Mapped[int] = mapped_column(Integer, default=0)

    policy_id: Mapped[str] = mapped_column(String(64))
    policy_version: Mapped[int] = mapped_column(Integer)
    """Which policy produced these features. The ADI and CV-squared cutoffs, the
    history gate and the OAR rule all come from it, so a feature row cannot be
    interpreted without knowing which version was in force."""

    consumption_movement_types: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """Carried through from staging. The set is unconfirmed, so which definition
    of demand produced these numbers has to travel with them."""

    staging_run_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    """The staging run these features were built from -- one run, resolved once
    and pinned, never "whatever is latest" re-derived per query.

    This is the column that makes the build answerable rather than merely
    plausible. Before it existed the builder read every staged row regardless of
    which run wrote it or whether that run succeeded, so a half-written run and a
    complete one were indistinguishable once the rows were in the table.

    Nullable only for runs recorded before this column existed: their provenance
    is genuinely unknown, and NULL says so. Every new run sets it.
    """

    source_fingerprint: Mapped[str | None] = mapped_column(String(512), nullable=True)
    """Carried through from the staging run, so the raw-layer load behind these
    features is answerable without joining back through staging."""

    window_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """USABLE / MISSING_DATA / NO_COMPLETE_MONTH / NO_SOURCE_DATA -- whether the demand window this build read is
    made only of verified complete months (:mod:`app.initiatives.i7.features.consumption_window`). NULL for a run
    recorded before the window existed: its features are over the extract's own window."""

    window_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    window_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    """First and last month of the window: the latest verified complete month, and 24 calendar months back (fewer
    when the delivery is shorter). Forecasting reads the same pair back, so it cannot window differently."""

    history_window_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The window length ``history_status`` / ``data_sufficiency`` were judged over in this run
    (``I7_HISTORY_WINDOW_MONTHS``): 24 now, ``0`` the explicit all-time setting, ``None`` a run built before the setting
    existed (its status is the whole-extract one for an OAR row). Read it before comparing statuses across runs."""

    window_missing_months: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """``YYYY-MM`` list of months *inside* the window that are MISSING_DATA. Any makes the window unusable."""

    window_trailing_months: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """``YYYY-MM`` list of staged months after the window's end that are incomplete and so not read."""

    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<FeatureBuildRun {self.id} status={self.status} built={self.features_built}>"


class MaterialFeature(Base):
    """Demand features, classification, routing and OAR scope for one
    material-plant."""

    __tablename__ = "i7_material_feature"
    __table_args__ = (
        UniqueConstraint(
            "sap_material_number", "sap_plant_code", name="uq_i7_material_feature_key"
        ),
        # Phase 4 selects by routing decision ("every intermittent material-plant
        # at this plant") far more often than by key.
        Index("ix_i7_material_feature_class", "demand_class", "sap_plant_code"),
        Index("ix_i7_material_feature_oar", "oar_scope", "sap_plant_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    sap_material_number: Mapped[str] = mapped_column(String(40), index=True)
    sap_plant_code: Mapped[str] = mapped_column(String(8), index=True)

    # --- History ------------------------------------------------------
    total_periods: Mapped[int] = mapped_column(Integer, default=0)
    """``n`` -- every month in the observed span, zeros included."""

    non_zero_periods: Mapped[int] = mapped_column(Integer, default=0)
    """``n_nz`` -- months with demand. Feeds ADI/CV-squared only; NOT the SOP
    3.1.1 consumption trigger -- see ``consumption_count_12m``."""

    consumption_count_12m: Mapped[int] = mapped_column(Integer, default=0)
    """MSEG issue transactions minus reversal transactions, trailing 12 months
    ending at the extract's own last staged month (:func:`observation_window`).
    A transaction-level event count, not a count of non-zero *months* --
    distinct from ``non_zero_periods``, which continues to feed ADI/CV-squared
    only. This is what the SOP 3.1.1 "more than four consumptions in the
    trailing twelve months" trigger reads."""

    first_period: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_period: Mapped[date | None] = mapped_column(Date, nullable=True)

    history_months: Mapped[int] = mapped_column(Integer, default=0)
    history_status: Mapped[str] = mapped_column(String(32), index=True)

    window_history_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """The history gate over the demand window: SUFFICIENT / COLD_START / NO_HISTORY, or MISSING_DATA when a month
    of the window is missing or incomplete. Set for material-plants the window applies to (everything outside OAR
    scope); NULL for OAR material-plants and for rows built before the window existed.

    ``history_status`` above is NOT this. It stays the gate over the extract's whole history, because OAR reads
    it -- a donor is a material-plant with ``history_status = 'SUFFICIENT'`` -- and the window must not change who
    can lend a value. This column is what decides whether the material-plant is classified and forecast."""
    """SUFFICIENT / COLD_START / NO_HISTORY. A gating decision, not an error."""

    data_sufficiency: Mapped[str] = mapped_column(String(32))
    """How the available history compares with what the confidence thresholds
    ask for. The extract holds at most 13 months against a HIGH bar of 24, so
    this is mostly LIMITED -- recorded rather than worked around."""

    required_history_months: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # --- Demand statistics --------------------------------------------
    total_demand: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)

    mean_demand_all_periods: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    """D_avg over ALL periods including zeros.

    Distinct from ``mean_non_zero_demand`` and not interchangeable with it. This
    one feeds the Phase 5 safety-stock formula; the other feeds CV-squared. The
    Formula Reference is explicit that sigma_D includes zeros while CV-squared
    excludes them, so both are stored separately."""

    std_dev_demand_all_periods: Mapped[Decimal | None] = mapped_column(
        STATISTIC, nullable=True
    )
    """sigma_D, zeros included. A Phase 5 input; no safety stock is computed here."""

    mean_non_zero_demand: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    """mu_nz -- CV-squared's denominator."""

    std_dev_non_zero_demand: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    """sigma_nz -- CV-squared's numerator."""

    # --- Classification ------------------------------------------------
    adi: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    """``n / n_nz``. NULL when n_nz is 0 -- undefined, never 0."""

    adi_status: Mapped[str] = mapped_column(String(64))
    """Wider than the other status columns: INSUFFICIENT_NON_ZERO_OBSERVATIONS
    is 34 characters."""

    cv_squared: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    """``(sigma_nz / mu_nz)^2``. NULL when fewer than two non-zero observations
    exist, or when mu_nz is 0."""

    cv_squared_status: Mapped[str] = mapped_column(String(64))

    demand_class: Mapped[str] = mapped_column(String(32), default="UNCLASSIFIED")
    """SMOOTH / ERRATIC / INTERMITTENT / LUMPY / UNCLASSIFIED."""

    # --- Routing --------------------------------------------------------
    baseline_model: Mapped[str | None] = mapped_column(String(32), nullable=True)
    challenger_model: Mapped[str | None] = mapped_column(String(32), nullable=True)
    routing_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """No champion is recorded. Champion selection needs Phase 4 backtesting."""

    # --- OAR scope -------------------------------------------------------
    oar_scope: Mapped[str] = mapped_column(String(32), index=True)
    """IN_SCOPE / OUT_OF_SCOPE / UNKNOWN, at material-plant grain."""

    oar_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """Which predicate decided it, so an UNKNOWN can be explained."""

    oar_rollup_status: Mapped[str] = mapped_column(String(32), default="NOT_CONFIGURED")
    """Material-level roll-up is an unresolved team-lead decision. Stays
    NOT_CONFIGURED rather than defaulting to the likely answer."""

    # --- Attribute availability -------------------------------------------
    criticality: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """NULL means unknown. Never defaulted to NORMAL: criticality drives the
    service level, and a guess there produces a plausible wrong safety stock."""

    mrp_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    material_status: Mapped[str | None] = mapped_column(String(8), nullable=True)

    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    """MBEW moving average price (MOVING_PRICE), carried through from staging.
    Phase 5 reads unit price for economic-order-quantity and value-based
    filtering; stored here too so the feature store carries the full set of
    per-material-plant inputs rather than leaving price as a Phase-5-only read."""

    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    """Always NULL today: MBEW's extract carries no currency column. Left
    unset rather than assumed -- see StagedMaterial.currency's docstring."""

    has_unit_price: Mapped[bool] = mapped_column(default=False)

    has_criticality: Mapped[bool] = mapped_column(default=False)
    has_mrp_type: Mapped[bool] = mapped_column(default=False)
    has_material_status: Mapped[bool] = mapped_column(default=False)
    has_consumption: Mapped[bool] = mapped_column(default=False)
    has_lead_time: Mapped[bool] = mapped_column(default=False)
    """Whether any PO line for this material-plant yielded a usable duration.
    Phase 3 records availability only; the statistics are Phase 5's."""

    purchase_order_count: Mapped[int] = mapped_column(Integer, default=0)
    """PO lines with both dates present. Unfiltered -- the 1-730 day window is
    Phase 5 policy."""

    # --- MRP parameters (MARC, carried through from staging) --------------
    current_safety_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    """EISBE, as currently maintained in SAP. The Phase 7 benchmark compares a
    recommendation against this, not against zero."""

    current_reorder_point: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    """MINBE, as currently maintained in SAP."""

    current_maximum_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    """MABST, as currently maintained in SAP."""

    planned_delivery_time_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """PLIFZ. The MARC-PLIFZ interim lead-time fallback reads this same value --
    see :mod:`app.initiatives.i7.features.lead_time_provider`."""

    # --- Lead-time source (feature-selection level; see lead_time_provider) -
    lead_time_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """I11_PROGRAM / PLANNED_DELIVERY_TIME / CALCULATED -- which source answered
    :func:`app.initiatives.i7.features.lead_time_provider.resolve_lead_time`.
    Not Phase 5's PO-statistics method (ACTUAL_STATISTICAL etc.) -- a different,
    coarser axis: who supplied the figure, not how it was computed from POs."""

    lead_time_days: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    """The resolved lead time in days, from whichever source
    ``lead_time_source`` names. NULL when neither source has an answer."""

    # --- OAR own-usage inputs (Phase 1 of the OAR sizing methods; docs/i07_oar_sizing_methods.md) -----
    # Filled for OAR-scope material-plants only; NULL everywhere else. Separate columns on purpose: ``demand_class``,
    # ``adi``, ``history_status`` and the statistics above keep their meaning for stock items and for the similarity
    # path, so nothing that reads them changes.
    oar_history_tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """RICH / SPARSE / NONE / TOO_NEW / MISSING_DATA, from ``history_status`` and the effective window."""

    oar_age_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """Where the start of the own-usage window came from: ERSDA / FIRST_MOVEMENT / ASSUMED (at least window-old)."""

    oar_window_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    oar_window_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The effective window: months since the material-plant existed, capped at the 24-month window."""

    oar_demand_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    oar_issue_events: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Net issue transactions in the effective window (issues minus reversals, floored at 0)."""

    oar_total_qty: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    oar_mean_monthly_qty: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_std_monthly_qty: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_mean_nonzero_qty: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_std_nonzero_qty: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_adi: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_cv_squared: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_demand_pattern: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """The Syntetos-Boylan class over the effective window, whatever the history gate said (``demand_class`` is
    UNCLASSIFIED for every COLD_START row)."""

    oar_mean_issue_size: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_p75_issue_size: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_max_issue_size: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_issue_size_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    """ISSUE_LINES (single issues, p75 and max available) or MONTHLY_AVERAGE (monthly net quantity / issue count)."""

    oar_lead_time_days: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)
    oar_lead_time_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    """PLIFZ / PO_MEDIAN / POLICY_DEFAULT, or NONE when no source answered (the row is then not evaluable)."""
    oar_sigma_lead_time_days: Mapped[Decimal | None] = mapped_column(STATISTIC, nullable=True)

    # --- Stock position (MARD, summed across storage locations) -----------
    current_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    """Assumed primary stock-position figure: unrestricted-use stock (LABST),
    summed across a material-plant's storage locations. No document in this
    repository defines a stock-position formula -- this is a documented
    assumption (unrestricted-use only), not a discovered rule. NULL when the
    material-plant has no staged MARD rows, never 0."""

    quality_inspection_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    blocked_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    stock_in_transfer: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    restricted_use_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    returns_stock: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)
    """Kept separate from ``current_stock`` rather than merged into it -- see
    ``current_stock``'s docstring."""

    has_stock_data: Mapped[bool] = mapped_column(default=False)
    """Whether any MARD row was staged for this material-plant."""

    storage_location_count: Mapped[int] = mapped_column(Integer, default=0)
    """How many storage locations contributed to the summed figures above."""

    # --- Provenance --------------------------------------------------------
    feature_run_id: Mapped[int] = mapped_column(Integer, index=True)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<MaterialFeature {self.sap_material_number}/{self.sap_plant_code} "
            f"class={self.demand_class} oar={self.oar_scope}>"
        )


class DecliningDemandEvaluation(Base):
    """One material-plant's declining-demand evaluation, for one feature run.

    Written by the feature build (never by forecasting) when
    ``I7_DECLINING_DEMAND_MODE`` is ``shadow`` or ``active``; read by
    forecasting to route flagged material-plants to the TSB path. One row per
    (feature run, material, plant): a new feature run writes a fresh set, so a
    flag can never outlive the data that produced it -- if demand resumes, the
    next run's row says so and the old row is simply history.

    Only material-plants with sufficient history are evaluated (the rest go to
    OAR). The statuses and the rule are in
    :mod:`app.initiatives.i7.features.declining`.
    """

    __tablename__ = "i7_declining_demand_evaluation"
    __table_args__ = (
        UniqueConstraint(
            "feature_run_id",
            "sap_material_number",
            "sap_plant_code",
            name="uq_i7_declining_eval_key",
        ),
        Index("ix_i7_declining_eval_run_status", "feature_run_id", "status"),
        Index("ix_i7_declining_eval_material_plant", "sap_material_number", "sap_plant_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    feature_run_id: Mapped[int] = mapped_column(Integer)
    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))

    status: Mapped[str] = mapped_column(String(32))
    """A :class:`~app.initiatives.i7.features.declining.DecliningStatus` value."""

    reason: Mapped[str] = mapped_column(String(255))
    rule_version: Mapped[str] = mapped_column(String(32))

    window_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    window_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    """First and last of the complete months evaluated. Not the extract's latest
    staged month: that one is treated as incomplete."""

    months_evaluated: Mapped[int] = mapped_column(Integer, default=0)
    nonzero_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    early_nonzero: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recent_nonzero: Mapped[int | None] = mapped_column(Integer, nullable=True)
    early_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    recent_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    decline_pct: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    latest_months_zero: Mapped[bool | None] = mapped_column(nullable=True)

    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<DecliningDemandEvaluation run={self.feature_run_id} "
            f"{self.sap_material_number}/{self.sap_plant_code} {self.status}>"
        )
