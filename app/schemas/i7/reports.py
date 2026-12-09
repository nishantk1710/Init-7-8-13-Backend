"""I07 Quarterly Deep-Dive Report -- response schema.

This module defines only the *shape* of the report; no business logic lives
here. Every section mirrors a real, confirmed data source (``i7_material_feature``,
``i7_forecast``, ``i7_recommendation``, ``i7_approval_ledger``, ``i7_sap_adoption``)
-- nothing here invents a KPI the underlying tables cannot actually produce.

``AvailabilityStatus`` is the one recurring discipline: a metric that can be
genuinely unavailable (unconfigured policy, unstaged SAP adoption data, zero
populated rows) always carries an explicit status alongside its value, never
a bare ``0``/``False``/``None`` with no accompanying explanation. A ``None``
value paired with ``AVAILABLE`` is a real, correctly-computed absence (e.g. no
row in scope had all three fields needed for an aggregate); a ``None`` value
paired with anything else means the metric was never attempted or the
underlying policy/data does not exist yet -- the two must never be confused.

Section 12 (`Current/I11 Baseline vs I07 Recommendation`) implements a
corrected product decision (2026-09-21): I07's own currently-persisted values
-- ``current_safety_stock`` / ``current_rop`` / ``current_max_stock`` on
``i7_recommendation``, and MARC-PLIFZ lead time -- stand in for the I11
baseline for this report. This is a deliberate substitution, not a claim that
these columns originate from a system called "I11"; see
``BaselineComparisonRow`` below for the full rationale. The report must not
wait for ``I11LeadTimeProvider`` or a separate I11 dataset.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

# --------------------------------------------------------------------------
# API-facing request/response shapes (list/generate/status), added alongside
# the report body above. These carry no business logic of their own -- every
# field is read straight off ``QuarterlyReportRecord``
# (``app/models/i7_reporting.py``) or ``QuarterlyReportSummary``
# (``app/initiatives/i7/reporting/repository.py``).
# --------------------------------------------------------------------------


class GenerationStatus(StrEnum):
    """Mirrors ``QuarterlyReportRecord.status`` exactly -- the same four
    values, never relabeled. RUNNING is reserved for a future async
    implementation (see ``app/api/i7/reports.py``'s module docstring); the
    current synchronous generator only ever persists PENDING transiently
    in-memory before writing COMPLETED or FAILED."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class QuarterlyReportListItem(BaseModel):
    """One row of the quarterly-report list -- summary only, no
    ``report_json`` (mirrors ``QuarterlyReportSummary``, never the full
    report body)."""

    model_config = ConfigDict(frozen=True)

    report_id: int
    quarter: str
    status: GenerationStatus
    report_version: str
    generated_at: datetime
    period_start: date
    period_end: date

    @classmethod
    def from_summary(cls, summary) -> "QuarterlyReportListItem":
        return cls(
            report_id=summary.id,
            quarter=summary.quarter,
            status=GenerationStatus(summary.status),
            report_version=summary.report_version,
            generated_at=summary.generated_at,
            period_start=summary.period_start,
            period_end=summary.period_end,
        )


class QuarterlyReportListResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[QuarterlyReportListItem]
    total: int


class QuarterPeriod(BaseModel):
    """One report quarter on the pipeline cycle (``reporting/period.py``, built from the quarterly run settings)."""

    model_config = ConfigDict(frozen=True)

    quarter: str
    period_start: date
    period_end: date
    closed: bool
    """The quarter's last day has passed, so its report can be final."""


class QuarterPeriodsResponse(BaseModel):
    """The quarters a client may offer, newest first, plus the two it most often needs by name. The client never
    computes a quarter itself, so changing ``I7_PIPELINE_QUARTERLY_MONTHS`` / ``_DAY`` moves the UI with the backend."""

    model_config = ConfigDict(frozen=True)

    current: str
    latest_closed: str
    items: list[QuarterPeriod]


class GenerateReportRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    quarter: str | None = None
    """E.g. ``"Q3 2026"`` -- validated against ``resolve_quarter``'s
    format at the route, not here (keeps the parsing rule in one place). ``None``
    (the field omitted entirely, or an empty JSON body) means "the latest
    closed quarter" -- resolved server-side via
    ``app.initiatives.i7.reporting.period.latest_closed_quarter`` so a caller
    (a human, or an external scheduler) never has to compute a quarter
    itself."""


class GenerationStatusResponse(BaseModel):
    """The generation lifecycle for one quarter -- for a frontend polling
    loop, even though generation is synchronous today (see
    ``app/api/i7/reports.py``'s module docstring: this shape stays stable if
    generation later becomes asynchronous)."""

    model_config = ConfigDict(frozen=True)

    quarter: str
    status: GenerationStatus
    report_id: int | None = None
    generated_at: datetime | None = None
    error: str | None = None
    """Populated only when ``status`` is FAILED -- mirrors
    ``QuarterlyReportRecord.error``."""


class AvailabilityStatus(StrEnum):
    """Attached to every metric that can genuinely be missing, alongside its
    value -- never collapsed into a bare 0/False/None. See module docstring."""

    AVAILABLE = "AVAILABLE"
    NOT_AVAILABLE = "NOT_AVAILABLE"
    """Data was looked for and there is none (e.g. zero populated rows for a
    column that exists), as distinct from a policy never having been set."""

    NOT_CONFIGURED = "NOT_CONFIGURED"
    """A business policy this metric depends on (service level, max-stock
    strategy) has not been decided -- a pending decision, not a data gap."""

    UNKNOWN = "UNKNOWN"
    """The underlying tracking mechanism has not been staged/wired up at all
    (e.g. SAP change-document adoption tracking -- 0 rows, ever, today)."""

    NOT_EVALUABLE = "NOT_EVALUABLE"
    """The record's own lifecycle status prevented any value from being
    computed in the first place -- distinct from "computed and null"."""


# --------------------------------------------------------------------------
# 1. Metadata
# --------------------------------------------------------------------------


class ReportMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    quarter: str
    """E.g. ``"Q3 2026"`` -- a human label, not used for any date math."""

    period_start: date
    period_end: date
    generated_at: datetime
    report_version: str

    feature_run_id: int | None = None
    forecast_run_id: int | None = None
    inventory_run_id: int | None = None
    oar_run_id: int | None = None
    """The specific pipeline run ids this report's figures were drawn from,
    when the report is tied to one build. ``None`` when the report aggregates
    across whatever rows exist in the period rather than a single named run
    -- never fabricated to look more precise than the query actually was."""


# --------------------------------------------------------------------------
# 2. Executive Summary
# --------------------------------------------------------------------------


class ExecutiveSummary(BaseModel):
    """Only metrics the audit confirmed are actually computable from real
    data -- no invented KPI (e.g. no "inventory turns" or "cost savings"
    figure with nothing backing it)."""

    model_config = ConfigDict(frozen=True)

    total_material_plants: int
    classified_percentage: Decimal | None
    """Share of ``i7_material_feature`` rows with a real (non-UNCLASSIFIED)
    demand_class. ``None`` only if ``total_material_plants`` is 0."""

    total_recommendations: int
    ready_for_review_count: int
    pending_approval_count: int
    pending_approval_percentage: Decimal | None
    """``pending_approval_count / total_recommendations * 100``. ``None``
    only if ``total_recommendations`` is 0 -- never a fabricated 0%."""

    not_evaluable_count: int
    oar_count: int
    approval_ledger_entries: int


# --------------------------------------------------------------------------
# 2b. Management Summary -- mockup KPIs with no defined business rule today
# --------------------------------------------------------------------------


class UndefinedManagementMetric(BaseModel):
    """One management-facing KPI a business stakeholder has asked for (a
    stockout-risk severity tier, an excess-inventory rule, a working-capital
    currency figure, a monthly risk trend) that has no defined business rule
    or computation anywhere in I07 today -- confirmed by a full source-tree
    audit, not merely unimplemented. Each such KPI is reported explicitly as
    ``NOT_CONFIGURED`` with a factual reason, rather than silently omitted or
    approximated by a proxy metric (e.g. demand-pattern classification is a
    genuinely different concept from stockout-risk severity and must never
    stand in for it)."""

    model_config = ConfigDict(frozen=True)

    status: AvailabilityStatus = AvailabilityStatus.NOT_CONFIGURED
    reason: str


class ManagementSummary(BaseModel):
    """The mockup's KPI-row/distribution concepts that are not yet backed by
    any I07 business rule. Every field here is ``UndefinedManagementMetric``
    -- there is no numeric value anywhere in this section, by design, until
    the business defines the underlying rule (stockout-risk severity tiers,
    an excess-inventory threshold, a working-capital cost-of-capital/holding
    formula with a resolved currency, or a monthly historical snapshot
    mechanism)."""

    model_config = ConfigDict(frozen=True)

    critical_stockout_risk: UndefinedManagementMetric
    excess_inventory_candidates: UndefinedManagementMetric
    working_capital_impact: UndefinedManagementMetric
    stockout_risk_distribution: UndefinedManagementMetric
    stockout_risk_trend: UndefinedManagementMetric


# --------------------------------------------------------------------------
# 3. Scope & Data Quality
# --------------------------------------------------------------------------


class HistoryStatusCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    history_status: str
    count: int


class ScopeAndDataQuality(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_records: int
    classified_count: int
    classified_percentage: Decimal | None
    unclassified_count: int
    unclassified_percentage: Decimal | None
    history_status_breakdown: list[HistoryStatusCount]
    criticality_populated_count: int
    criticality_populated_percentage: Decimal | None
    lead_time_populated_count: int
    lead_time_populated_percentage: Decimal | None


# --------------------------------------------------------------------------
# 4. Demand Classification
# --------------------------------------------------------------------------


class DemandClassCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    demand_class: str
    count: int
    percentage: Decimal | None


class DemandClassification(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int
    by_class: list[DemandClassCount]
    """One row per ``SMOOTH``/``ERRATIC``/``INTERMITTENT``/``LUMPY``/
    ``UNCLASSIFIED`` value actually present in ``i7_material_feature``."""


# --------------------------------------------------------------------------
# 5. Forecasting
# --------------------------------------------------------------------------


class ForecastAccuracyMetric(BaseModel):
    """One aggregated accuracy/economics figure across ``i7_forecast`` rows
    that have it populated. Paired counts make the aggregate's coverage
    explicit -- a mean over 3 populated rows out of 16,005 reads very
    differently from a mean over all of them."""

    model_config = ConfigDict(frozen=True)

    status: AvailabilityStatus
    value: Decimal | None = None
    populated_count: int
    total_count: int


class ChampionChallengerCounts(BaseModel):
    model_config = ConfigDict(frozen=True)

    champion_count: int
    challenger_count: int
    baseline_count: int


class ForecastingSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_forecasts: int
    mean_absolute_error: ForecastAccuracyMetric
    pinball_loss: ForecastAccuracyMetric
    bias_percentage: ForecastAccuracyMetric
    fill_rate: ForecastAccuracyMetric
    holding_cost: ForecastAccuracyMetric
    champion_challenger: ChampionChallengerCounts
    mape_status: AvailabilityStatus
    """Always ``NOT_AVAILABLE`` -- no MAPE column or computation exists
    anywhere in the I07 pipeline (confirmed by source-tree search). Reported
    as an explicit status, never as a fabricated number or a silently
    omitted field."""


# --------------------------------------------------------------------------
# 6. Safety Stock
# --------------------------------------------------------------------------


class PopulationCount(BaseModel):
    """Populated/missing split for one column over a fixed denominator
    (typically all ``i7_recommendation`` rows in scope)."""

    model_config = ConfigDict(frozen=True)

    populated_count: int
    missing_count: int
    total_count: int
    percentage_populated: Decimal | None


class SafetyStockSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    current: PopulationCount
    recommended: PopulationCount
    both_available_count: int
    """Rows where both ``current_safety_stock`` and ``recommended_safety_stock``
    are populated -- the only rows a delta can be computed over."""

    mean_delta: Decimal | None
    """``recommended - current``, averaged over ``both_available_count`` rows
    only. ``None`` when that count is 0 (the confirmed current state: 0 rows
    have a populated ``current_safety_stock`` at all)."""

    service_level_status: AvailabilityStatus
    """Always ``NOT_CONFIGURED`` in production today -- the Criticality x
    Service Level matrix (``ServiceLevelPolicy``) is an explicitly unresolved
    business-policy decision, not a code defect. Never a fabricated
    percentage or Z-factor."""


# --------------------------------------------------------------------------
# 7. Reorder Point
# --------------------------------------------------------------------------


class ReorderPointSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    current: PopulationCount
    recommended: PopulationCount
    both_available_count: int
    mean_delta: Decimal | None
    """``recommended - current``, averaged over ``both_available_count`` rows
    only. ``None`` when that count is 0."""

    current_sap_value_reused_note: str = (
        "For SMOOTH/ERRATIC-demand materials, I07's inventory service reuses "
        "the current MARC reorder point as-is rather than calculating a new "
        "one (a confirmed 2026-09-22 product decision -- see "
        "app/initiatives/i7/inventory/service.py's _apply_current_sap_baseline). "
        "For that subset, 'Recommended' equals 'Current' by construction, so a "
        "small Mean Delta above reflects agreement I07 built in, not "
        "independent validation of the SAP value. This report's own "
        "i7_recommendation rows do not carry which subset that was for, so "
        "the affected count cannot be broken out here without a second query "
        "against i7_inventory_calculation -- out of scope for this section."
    )
    """Disclosure, not a computed metric: see the field's own text. Present so
    a reader of Mean Delta above is not misled into treating it as
    independent evidence I07's ROP recommendation was checked against SAP,
    when for part of the row set it is definitionally identical to SAP."""


# --------------------------------------------------------------------------
# 8. Max Stock
# --------------------------------------------------------------------------


class MaxStockSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    current: PopulationCount
    recommended: PopulationCount
    both_available_count: int
    mean_delta: Decimal | None

    strategy_labeled_count: int
    """Rows carrying ``max_stock_strategy = 'review_period'`` -- includes
    both the small number that actually resolved a value and the larger
    dev/test fixture set that did not (see the two fields below)."""

    strategy_production_resolved_count: int
    """Of the labeled rows, the number that genuinely resolved a max-stock
    value through the production path -- the real, small figure."""

    strategy_unresolved_fixture_count: int
    """Of the labeled rows, the number left unresolved by
    ``policy/unresolved.py`` -- dev/test fixture artifacts, not a production
    default. Kept separate so ``strategy_labeled_count`` is never read as
    "1,192 real production results" on its own."""

    strategy_policy_status: AvailabilityStatus
    """Always ``NOT_CONFIGURED`` in production today -- ``MAX_STOCK_STRATEGY``
    is an explicitly unresolved business-policy decision."""

    current_sap_value_reused_note: str = (
        "For SMOOTH/ERRATIC-demand materials, I07's inventory service reuses "
        "the current MARC maximum stock as-is rather than calculating a new "
        "one (the same 2026-09-22 product decision as Reorder Point's -- see "
        "app/initiatives/i7/inventory/service.py's _apply_current_sap_baseline). "
        "'Recommended' equals 'Current' by construction for that subset."
    )
    """Same disclosure as ``ReorderPointSection.current_sap_value_reused_note``,
    for the same reason -- Max Stock goes through the identical reuse path."""


# --------------------------------------------------------------------------
# 9. OAR / Min-Max
# --------------------------------------------------------------------------


class ConversionEligibilityCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    conversion_eligibility: str | None
    """``None`` groups rows where the field itself is NULL (distinct from the
    literal string ``"UNKNOWN"``, which is also a real, counted value)."""

    count: int


class OarSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    is_oar_true_count: int
    is_oar_false_count: int
    is_oar_null_count: int
    conversion_eligibility_breakdown: list[ConversionEligibilityCount]


# --------------------------------------------------------------------------
# 9b. Material Criticality
# --------------------------------------------------------------------------


class CriticalityTierCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    criticality: str | None
    """The exact ZMM065 tier value, verbatim (``CRITICAL``/``IMPACT``/
    ``INSURANCE``/``NORMAL``/``OBSOLETE``) -- never collapsed into an invented
    A/B/C or Critical/Important/Standard 3-bucket grouping, since no such
    grouping is defined anywhere in policy or code (see
    ``app/core/criticality.py``'s own docstring: the five tiers are nominal,
    not an ordinal ranking that folds cleanly into three buckets).
    ``None`` groups rows where ``criticality`` itself is NULL -- the large
    majority on this extract, see ``populated_percentage`` below."""

    count: int


class MaterialCriticalitySection(BaseModel):
    """Real distribution of ``i7_recommendation.criticality`` for rows
    generated in this quarter -- the same column, and the same quarter scope,
    every other section in this report uses. Not sourced from the portfolio-
    wide (all-time) ``/recommendations/summary`` endpoint's ``by_criticality``,
    which would misrepresent a Q3 report with an all-time distribution."""

    model_config = ConfigDict(frozen=True)

    total: int
    by_tier: list[CriticalityTierCount]
    populated_count: int
    populated_percentage: Decimal | None
    """Coverage caveat: criticality is staged from MARA (joined to MARC),
    reaching a documented ~1.7% of material-plants overall (see
    ``docs/i07_staging.md``) -- this percentage is surfaced alongside the
    distribution so a reader never mistakes a sparse sample for the full
    catalogue's criticality mix."""


# --------------------------------------------------------------------------
# 10. Recommendations
# --------------------------------------------------------------------------


class RecommendationStatusCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    """The exact backend ``LifecycleStatus`` value, verbatim -- e.g.
    ``NOT_EVALUABLE`` is never relabeled ``"rejected"`` or any other
    reinterpreted term."""

    count: int


class RecommendationsSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int
    by_status: list[RecommendationStatusCount]


# --------------------------------------------------------------------------
# 11. Approval
# --------------------------------------------------------------------------


class ApprovalSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    ledger_entry_count: int
    distinct_recommendations_in_approval: int
    pending_count: int
    approved_count: int
    rejected_count: int


# --------------------------------------------------------------------------
# 12. Current/I11 Baseline vs I07 Recommendation
# --------------------------------------------------------------------------


class BaselineComparisonRow(BaseModel):
    """One metric's baseline-vs-I07 comparison, computed by the reusable
    ``BaselineComparisonService`` (``app.initiatives.i7.reporting.baseline_comparison``)
    over ``i7_recommendation`` rows in scope. This same shape is used for all
    four rows of Section 12 (Safety Stock, ROP, Max Stock, Lead Time) --
    there is exactly one model here, not four near-duplicate ones.

    The "baseline" is, by explicit 2026-09-21 product decision, I07's own
    already-persisted current-state columns (``current_safety_stock`` /
    ``current_rop`` / ``current_max_stock``) and MARC-PLIFZ lead time --
    standing in for I11 because no separate I11 dataset or working
    ``I11LeadTimeProvider`` exists yet. It is *not* a literal I11 system
    output, and this substitution is confined to this report; it does not
    change what ``I11LeadTimeProvider`` returns or how any other part of the
    application treats I11.
    """

    model_config = ConfigDict(frozen=True)

    metric: str
    """``"Safety Stock"`` / ``"ROP"`` / ``"Max Stock"`` / ``"Lead Time"``."""

    baseline_value: Decimal | None
    """Aggregate (mean) baseline value over rows where the baseline column is
    populated. ``None`` when zero rows have it populated -- never 0."""

    recommendation_value: Decimal | None
    """Aggregate (mean) I07 value over rows where the I07 column is
    populated. ``None`` when zero rows have it populated -- never 0."""

    delta: Decimal | None
    """``recommendation_value - baseline_value``, computed only over rows
    where BOTH sides are available for that same row (see
    ``both_available_count``) -- never derived from the two aggregates above,
    which may be computed over different, non-overlapping row sets. ``None``
    when ``both_available_count`` is 0."""

    delta_percentage: Decimal | None
    """``delta / baseline_value * 100`` for the same both-available rows,
    averaged, guarding divide-by-zero explicitly. ``None`` when
    ``both_available_count`` is 0 or every contributing baseline value is 0."""

    both_available_count: int
    """Rows where baseline AND I07 value are both populated -- the only rows
    a delta is computed over."""

    baseline_missing_count: int
    """Rows where the baseline side is missing (I07 side may or may not be
    present) -- counted separately from ``recommendation_missing_count`` per
    the reporting requirement, not collapsed into one "missing" bucket."""

    recommendation_missing_count: int
    """Rows where the I07 side is missing (baseline side may or may not be
    present)."""

    not_evaluable_count: int
    """Rows whose recommendation ``status`` is ``NOT_EVALUABLE`` -- the
    record's lifecycle prevented any value being computed at all, distinct
    from "computed but null". Counted once per row, not double-counted
    against the missing buckets above."""

    availability_status: AvailabilityStatus
    """``AVAILABLE`` when ``both_available_count`` > 0, ``NOT_AVAILABLE``
    when it is 0 -- e.g. the confirmed current Safety Stock state (0 rows
    have ``current_safety_stock`` populated), which still appears as a full
    row in this table rather than being omitted."""

    self_referential: bool = False
    """``True`` only for the Lead Time row: the baseline and I07-recommendation
    columns are the SAME persisted column (``Recommendation.lead_time_days``,
    MARC-PLIFZ), because I07 has no separately-calculated lead time to compare
    against (see ``app/initiatives/i7/inventory/lead_time.py``). A ``True``
    row's ``delta``/``delta_percentage`` are non-informative by construction
    -- they measure agreement with itself, not I07 validating against an
    independent source -- and a reader must be told this explicitly rather
    than reading a near-zero delta as evidence of anything."""


class BaselineComparisonSection(BaseModel):
    """Section 12 of the report. Always exactly four rows, one per metric,
    even when a row's ``availability_status`` is ``NOT_AVAILABLE`` -- the
    row is never dropped for having no comparable data."""

    model_config = ConfigDict(frozen=True)

    baseline_lead_time_source: str = "MARC-PLIFZ"
    """Named explicitly per the product requirement -- the baseline lead
    time for this report is unconditionally MARC-PLIFZ, regardless of
    whether ``I11LeadTimeProvider`` becomes non-stub later."""

    i07_lead_time_source: str | None = None
    """The ``lead_time_method`` / ``lead_time_source`` value I07 itself
    recorded for the rows behind the Lead Time row below, when uniform
    across scope (e.g. ``"PLANNED_FALLBACK"``); ``None`` when no lead-time
    value was recorded for any row in scope, or when sources are mixed and
    no single value can be named without misrepresenting the data."""

    rows: list[BaselineComparisonRow]
    """Exactly four entries: Safety Stock, ROP, Max Stock, Lead Time --
    always in that order."""


# --------------------------------------------------------------------------
# 13. SAP Adoption
# --------------------------------------------------------------------------


class SapAdoptionSection(BaseModel):
    """FR-9 CDHDR/CDPOS-based SAP change-document adoption tracking -- an
    entirely separate concept from Section 12's baseline comparison; the two
    must never be conflated."""

    model_config = ConfigDict(frozen=True)

    status: AvailabilityStatus
    """Always ``UNKNOWN`` today -- ``i7_sap_adoption`` has 0 rows and
    ``NoSapStateAvailable.current_state`` always returns ``None``. Never
    reported as ``"0% adoption"``, which would falsely claim a measured
    result of zero rather than "never measured"."""

    reason: str
    """Human-readable explanation (CDHDR/CDPOS change documents are not yet
    staged), for a management reader."""


# --------------------------------------------------------------------------
# 14. Limitations / Dependencies
# --------------------------------------------------------------------------


class LimitationsSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[str]
    """Plain-language summaries for a management reader (e.g. "Safety stock
    service-level policy has not yet been set by the business" rather than
    "ServiceLevelPolicy is unresolved in policy/unresolved.py")."""


# --------------------------------------------------------------------------
# Top-level report
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# 17. Source activity -- what happened in the quarter, from the staged SAP data
# --------------------------------------------------------------------------


class SourceMonthStatus(StrEnum):
    """Whether a calendar month of source data can be reported, and why not.

    Three different reasons a month can have no consumption rows, never
    collapsed into a bare zero.
    """

    AVAILABLE = "AVAILABLE"
    """Consumption rows exist for the month; the counts are real."""

    NO_ACTIVITY = "NO_ACTIVITY"
    """The staged data covers this month (it lies between the first and the last month
    with any consumption) and holds none in it: a confirmed zero. The counts are 0."""

    NOT_COVERED = "NOT_COVERED"
    """The month lies outside the months the staged data covers -- before the first or
    after the last -- so it was not delivered or not yet ingested. NOT zero: the counts
    are ``None``."""

    NO_SOURCE_DATA = "NO_SOURCE_DATA"
    """No consumption has been staged at all, so nothing can be said about any month."""


class SourceActivityMonth(BaseModel):
    """One calendar month of the report's period, from ``i7_staged_consumption``."""

    model_config = ConfigDict(frozen=True)

    month: date
    """First day of the month."""
    status: SourceMonthStatus

    material_plants_with_movements: int | None
    """Material-plants with at least one issue or reversal that month. ``None`` unless
    the month is AVAILABLE or NO_ACTIVITY (0)."""
    material_plants_with_demand: int | None
    """Material-plants whose issues outweighed their reversals that month (net quantity
    above zero) -- the same "demand is not negative" rule the models apply."""
    materials_with_movements: int | None
    """Distinct materials behind ``material_plants_with_movements``."""
    issue_transactions: int | None
    """Goods-issue movement rows (types 201/261), counted by staging."""
    reversal_transactions: int | None
    """Reversal movement rows (types 202/262), counted by staging."""


class SourceActivityTotals(BaseModel):
    """The whole period, over the months that are reported."""

    model_config = ConfigDict(frozen=True)

    material_plants_with_movements: int
    material_plants_with_demand_in_any_month: int
    materials_with_movements: int
    issue_transactions: int
    reversal_transactions: int
    months_available: int
    months_no_activity: int
    months_not_covered: int


class SourceActivitySection(BaseModel):
    """Consumption activity by calendar month for the report's period, read from the staged
    SAP data -- independent of when I07 generated its outputs.

    Which month a movement happened in is the **source-data period**. When I07 created a
    recommendation is the **output-generation time**, and the other sections of this report
    still count by that. The two are never mixed: a quarter in which nothing was generated can
    still have a full set of source months.

    Quantity totals are deliberately not reported (see ``quantity_note``).
    """

    model_config = ConfigDict(frozen=True)

    months: list[SourceActivityMonth]
    totals: SourceActivityTotals

    staged_data_first_month: date | None
    staged_data_last_month: date | None
    """The first and last month in the whole staged consumption data: the evidence behind
    NO_ACTIVITY (inside) versus NOT_COVERED (outside). ``None`` when nothing is staged."""

    quantity_status: AvailabilityStatus
    quantity_note: str
    """Why no consumption quantity is given. Counts are used instead: a transaction count does
    not depend on a unit of measure or on how a quantity was read."""

    latest_recommendation_generated_at: datetime | None
    """When I07's most recent recommendations were generated, from any period. Shown beside
    the recommendation counts so a reader can see a current-state snapshot is not a record of
    this period. ``None`` when there are none."""
    recommendations_generated_in_period: int
    """How many of those were generated inside this period -- the same number as the
    Recommendations section, repeated here so the two kinds of date sit side by side."""
    output_note: str


# --------------------------------------------------------------------------
# 18. Quarter management view (report version 1.2)
#
# Everything the management reader sees first: the period and how much of it has happened, the activity
# month by month, the KPI cards, the position, the status distribution, the forecast by month and what the
# data does and does not cover. One section, built once by the service from the same functions, so the page,
# the PDF and the Excel export read the same figures.
#
# Every metric says what KIND of figure it is (MetricKind). The four are never mixed under one label: an event
# in the period is not a status today, and neither is a measurement on a date.
# --------------------------------------------------------------------------


class MetricKind(StrEnum):
    EVENT = "EVENT"
    """Something that happened during the period and is counted by when it happened (a recommendation
    generated, an approval decision). Additive across months."""
    STATUS_AS_OF = "STATUS_AS_OF"
    """How things stand on a date (recommendations awaiting a decision *now*). Not additive, and not an event."""
    MEASUREMENT = "MEASUREMENT"
    """A reading taken on a date (stock against lead-time need as of the last usage build). Never summed across
    months."""
    AGGREGATE = "AGGREGATE"
    """A sum or average over the period's observations (forecast and actual demand)."""


class PeriodStatus(StrEnum):
    COMPLETE = "COMPLETE"
    IN_PROGRESS = "IN_PROGRESS"


class PeriodMonth(BaseModel):
    model_config = ConfigDict(frozen=True)

    month: date
    """First day of the month."""
    label: str
    """E.g. ``"Oct 2026"``."""
    state: str
    """``ended``, ``in_progress`` (the month containing the cutoff) or ``not_started``."""
    has_consumption_data: bool
    """Whether the staged SAP consumption covers this month at all."""
    usable: bool
    """Has started, and the staged data covers it: a month the report can say something about."""


class PeriodInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: PeriodStatus
    cutoff: date
    """The last day the report can speak for: the period's end, or today for a period still running."""
    months: list[PeriodMonth]
    note: str


class ActivityRow(BaseModel):
    """One metric across the quarter's three months, with its total."""

    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    unit: str
    kind: MetricKind
    months: list[int | Decimal | None]
    """One value per month of the period, in order. ``None`` is "not available for that month" (not started,
    not covered, not tracked) -- never 0, which is a real count of nothing."""
    quarter_total: int | Decimal | None
    """The sum of the months that have a value, ``None`` when none has."""
    status: AvailabilityStatus
    reconciles: bool | None = None
    """For an additive count: whether the months add up to the same figure counted over the whole period in one
    query. ``None`` when there is nothing to compare."""
    note: str | None = None


class MonthlyActivity(BaseModel):
    model_config = ConfigDict(frozen=True)

    months: list[PeriodMonth]
    rows: list[ActivityRow]


class KpiCard(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    title: str
    unit: str
    value: Decimal | None
    status: AvailabilityStatus
    explanation: str
    """One plain sentence on what the number means."""
    kind: MetricKind
    measured_on: date | None
    """The date the figure was measured, for a measurement or a status as of; ``None`` for an event total."""
    period_label: str
    """What the figure covers, e.g. ``"Oct 2026 – Dec 2026"`` or ``"as of 31 May 2026"``."""
    denominator: int | None = None
    denominator_label: str | None = None
    basis: str = "current_calculation"
    """``current_calculation`` (worked out when the report was generated) or ``snapshot`` (a saved month-end)."""
    unavailable_reason: str | None = None
    note: str | None = None


class StockoutPosition(BaseModel):
    """Fast / Slow moving material-plants judged against their lead-time need, as of the usage build date."""

    model_config = ConfigDict(frozen=True)

    at_risk: int
    evaluated: int
    insufficient_data: int
    as_of: date | None
    """``None``: the usage has not been built, so the counts mean "not computed"."""
    stale: bool
    """The usage was last built too long before the report's cutoff to speak for the period (or for a
    quarter-end). The counts are kept for the record but are not shown as the period's position."""
    stale_note: str | None = None


class PositionFigures(BaseModel):
    model_config = ConfigDict(frozen=True)

    population: int
    """The newest recommendation of each material-plant generated in the period: what the figures below count."""
    stockout: StockoutPosition
    excess_count: int
    excess_opportunity: Decimal | None
    net_rop_value_impact: Decimal | None
    """SUM(unit_price x (current - recommended ROP)): positive releases working capital. ``None`` (never 0) when no
    recommendation has a price and both reorder points. An estimate of the recommendations' effect, not a saving
    that has been realised."""
    priced_count: int
    """How many of the population that figure is over: the material-plants the working capital impact includes."""
    currency: str | None = None
    working_capital_currency: str | None = None
    """The currency ``net_rop_value_impact`` is stated in (ZAR); ``currency`` is the portfolio's price currency, which
    the excess opportunity still uses."""
    working_capital_excluded_count: int = 0
    """Material-plants of the population left out of ``net_rop_value_impact``: other or missing currency, no valid
    price, or no reorder point."""
    # --- The same working capital figure, split between stock items and OAR material-plants. The two add up to
    # ``net_rop_value_impact``. ``None`` amount is "no row included" (or a report saved before the split), never 0.
    working_capital_split: bool = False
    """True when the split figures below were worked out for this position. A month-end snapshot saved before they existed
    reads False, and the report works them out now instead of showing them as missing."""
    working_capital_split_is_current: bool = False
    """True when the split was worked out now and laid over a saved month-end snapshot that lacked it."""
    working_capital_stock: Decimal | None = None
    working_capital_stock_count: int = 0
    working_capital_oar: Decimal | None = None
    working_capital_oar_count: int = 0
    # --- What the working capital impact would be if every eligible material-plant were adopted (the Overview's own figure:
    # adopted or not). ``None`` is "no row included" or a report saved before this existed.
    working_capital_potential: Decimal | None = None
    working_capital_potential_count: int = 0
    # The same, over OAR material-plants only: what the report's "if all eligible are adopted" card shows.
    working_capital_oar_potential: Decimal | None = None
    working_capital_oar_potential_count: int = 0
    # --- Stock items converted to OAR: the capital their reorder point holds, released (``stock_to_oar_release``). What SAP
    # has adopted, and what it would be if every eligible one were adopted. A month-end snapshot saved before these existed
    # reads ``working_capital_stock_to_oar_known`` False, and the report works them out now.
    working_capital_stock_to_oar_known: bool = False
    working_capital_stock_to_oar_is_current: bool = False
    working_capital_stock_to_oar: Decimal | None = None
    working_capital_stock_to_oar_count: int = 0
    working_capital_stock_to_oar_potential: Decimal | None = None
    working_capital_stock_to_oar_potential_count: int = 0

    # --- Stock held, valued in ZAR over the same population ------------------------------------------------
    # Stock on hand is as loaded when the figures were worked out (``inventory_stock_as_of``): it is month-end only
    # inside a saved month-end snapshot. ``None`` is "not measured", never 0; all default to None so a snapshot saved
    # before they existed still reads.
    inventory_value: Decimal | None = None
    """Unrestricted-use stock on hand x MBEW price, in ZAR, over the population's material-plants that have a valid
    price and a complete stock figure."""
    inventory_priced_count: int = 0
    """How many material-plants ``inventory_value`` is over."""
    safety_stock_value: Decimal | None = None
    """The safety stock SAP holds (not the recommended one) x MBEW price, in ZAR."""
    safety_stock_priced_count: int = 0
    below_reorder_count: int | None = None
    """Material-plants whose stock on hand is below the reorder point SAP holds. A reorder point of 0 is "not
    maintained" and cannot be judged."""
    below_reorder_judged: int = 0
    """How many material-plants ``below_reorder_count`` is out of: a stock figure and a reorder point above 0."""
    inventory_stock_as_of: date | None = None
    """When the stock on hand behind these three figures was loaded."""
    inventory_unavailable_reason: str | None = None
    """Why the three are ``None`` (no stock load, or one too far from the report's cutoff)."""
    recommendation_reference_date: date | None = None
    """The newest ``generated_at`` in the population: the date of the SAP values stored on the recommendations."""


class PlantPosition(BaseModel):
    """The position figures for one plant (``None`` is every plant): what the Overview's two by-plant charts draw."""

    model_config = ConfigDict(frozen=True)

    plant: str | None
    figures: PositionFigures


class StatusCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    count: int
    percentage: Decimal | None


class StatusDistribution(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: MetricKind = MetricKind.STATUS_AS_OF
    basis: str
    """Says which status this is: the current one of each recommendation generated in the period."""
    measured_on: date
    total: int
    rows: list[StatusCount]


class ForecastActualMonth(BaseModel):
    model_config = ConfigDict(frozen=True)

    month: date
    forecast: Decimal | None
    actual: Decimal | None
    material_count: int


class ForecastActualAccuracy(BaseModel):
    """Aggregated from the observations themselves, with the project's own metric definitions (mean absolute error,
    bias as a fraction of actual demand) -- never an average of monthly percentages."""

    model_config = ConfigDict(frozen=True)

    observations: int
    mean_absolute_error: Decimal | None
    bias_percentage: Decimal | None


class ForecastActualSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: AvailabilityStatus
    months: list[ForecastActualMonth]
    forecast_total: Decimal | None
    actual_total: Decimal | None
    accuracy: ForecastActualAccuracy | None
    forecast_run_id: int | None
    note: str


class WorkflowStages(BaseModel):
    """Where the period's recommendations stand today, by stage. Approval and SAP adoption are separate processes: the
    stages are exclusive and add up to ``total``, and nothing here says a recommendation was adopted in SAP -- only the
    change evidence in the adoption counts does."""

    model_config = ConfigDict(frozen=True)

    total: int
    """Recommendation records generated in the period."""
    not_submitted: int
    """Not yet in the approval chain: ready for review, or never computed (nothing to approve)."""
    awaiting_approval: int
    """Waiting for an approver's decision (pending approval, or held)."""
    adjusted_in_chain: int
    """A reviewer changed a value and the chain has not decided again."""
    approved_awaiting_sap: int
    """Approved; no SAP execution evidence is recorded yet."""
    implemented_in_sap: int
    """Execution evidence recorded, or SAP change evidence checked (adopted, partially or not): the approval has been
    acted on, whether or not SAP ended up matching it."""
    rejected_or_sent_back: int
    other: int = 0
    """Any status this mapping does not know, so the stages always add up to ``total``."""


class AdoptionQuarter(BaseModel):
    """SAP adoption of the period's recommendations that have something to adopt: an OAR one eligible for the
    Min-Max conversion, or a stock item whose reorder point, safety stock or max stock changes -- the Overview's
    own rule, so the chart and the Adopted card read the same here as there."""

    model_config = ConfigDict(frozen=True)

    status: AvailabilityStatus
    confirmed_adoptions: int | None
    pending_approvals: int
    """Recommendations generated in the period still awaiting a decision, as of the date the report was generated."""
    reason: str
    tracked: int | None = None
    """How many recommendations have a change to adopt (the newest of each material-plant in the period)."""
    adopted: int | None = None
    partially_adopted: int | None = None
    not_adopted: int | None = None
    pending: int | None = None
    """No SAP change evidence yet, whether or not the recommendation was approved: the four counts add up to
    ``tracked``. Pending is not "not adopted", and it is not "awaiting approval" -- see ``stages``."""
    adoption_rate: Decimal | None = None
    """A share between 0 and 1, by the Overview's own adoption-rate formula (the one in force on the Calculation page; by
    default adopted and partially adopted out of those with SAP change evidence). ``None`` until at least one has
    evidence: with none, a rate would be a measured 0% that was never measured."""
    stages: WorkflowStages | None = None


class MonthCoverage(BaseModel):
    model_config = ConfigDict(frozen=True)

    month: date
    label: str
    consumption_status: SourceMonthStatus
    recommendations_generated: int


class CoverageItem(BaseModel):
    """One source the figures rest on, with a plain status and the reason when it is not Available."""

    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    value: str | None = None
    """The date or count it stands for, as text; ``None`` when there is none."""
    status: str
    """``Available``, ``Stale``, ``Not available``, ``Not covered`` or ``Insufficient history``."""
    detail: str | None = None


class DataCoverage(BaseModel):
    model_config = ConfigDict(frozen=True)

    latest_consumption_date: date | None
    """The last goods issue in the stockout usage table; ``None`` when it has not been built."""
    latest_consumption_month: date | None
    """The last month with staged consumption."""
    latest_stock_loaded_at: datetime | None
    """When the staged stock on hand was last loaded -- the nearest thing to a stock measurement date."""
    stockout_usage_as_of: date | None
    months: list[MonthCoverage]
    eligible_recommendations: int
    eligible_material_plants: int
    basis: str
    """Whether the figures are from saved monthly snapshots or current calculations."""
    warnings: list[str]
    items: list[CoverageItem] = []
    """Each important source with a status and why, for the page, the PDF and the Excel to show alike. Empty on a report made before they existed."""


class TrendMonth(BaseModel):
    """One month of the trend, from its saved snapshot. ``None`` is "not measured", never 0."""

    model_config = ConfigDict(frozen=True)

    month: date
    label: str
    state: str
    """``MISSING`` (no snapshot was captured), ``OPEN`` (a rolling reading of a month still running) or ``FINAL``."""
    measured_on: date | None
    month_end_valid: bool
    stockout_valid: bool
    """The stockout reading is current enough for this month. When it is not, the stockout fields below are ``None``."""
    population: int | None = None
    stockout_at_risk: int | None = None
    stockout_evaluated: int | None = None
    stockout_insufficient: int | None = None
    excess_count: int | None = None
    excess_opportunity: Decimal | None = None
    net_rop_value_impact: Decimal | None = None
    """The estimated working-capital impact of the recommendations on the measurement date -- an estimate, not a saving."""
    net_rop_change_from_previous: Decimal | None = None
    """How that estimate moved since the previous month; ``None`` unless both months have one, made with the same calculation."""
    currency: str | None = None
    inventory_value: Decimal | None = None
    """Stock held, in ZAR, as measured with that snapshot; ``None`` for a snapshot taken before it was captured."""
    safety_stock_value: Decimal | None = None
    below_reorder_count: int | None = None
    revision: int | None = None
    calc_version: str | None = None
    note: str | None = None


class StockLevelMean(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    aggregation: str
    """How the figures are aggregated: ``mean`` over the records that have both a current and a recommended value."""
    records: int
    current: Decimal | None
    recommended: Decimal | None


class QuarterEnd(BaseModel):
    """The quarter-end position: the last month's snapshot, only when it is valid -- never an earlier month relabelled."""

    model_config = ConfigDict(frozen=True)

    status: AvailabilityStatus
    month: date
    label: str
    snapshot_state: str
    measured_on: date | None
    reason: str | None = None
    population: int | None = None
    stock_levels: list[StockLevelMean] = []
    latest_available_month: date | None = None
    latest_available_label: str | None = None
    latest_available_measured_on: date | None = None


class QuarterTrends(BaseModel):
    model_config = ConfigDict(frozen=True)

    months: list[TrendMonth]
    quarter_end: QuarterEnd
    notes: list[str]


class PerformanceMonth(BaseModel):
    """One month of the performance trends. ``None`` is "no figure for this month", never 0: a month that has not started,
    one before the history began, or one with no month-end snapshot."""

    model_config = ConfigDict(frozen=True)

    month: date
    label: str
    state: str
    """``ended``, ``in_progress`` or ``not_started``."""
    records_generated: int | None = None
    """Recommendation records generated in the month (runs, not materials)."""
    material_plants_generated: int | None = None
    """Distinct material-plants with a recommendation generated in the month."""
    submitted: int | None = None
    approved: int | None = None
    rejected: int | None = None
    sent_back: int | None = None
    """Approval events from the dated approval history, counted in the month they happened -- never from today's status."""
    excess_state: str = "MISSING"
    """``MONTH_END`` (a final snapshot valid for the month's end), ``ROLLING`` (a month still running, or a snapshot taken too long after
    its end: kept out of the trend) or ``MISSING`` (no snapshot was captured)."""
    excess_count: int | None = None
    excess_opportunity: Decimal | None = None
    currency: str | None = None


class PerformanceTrends(BaseModel):
    """The last few months' recommendation volume, approval activity and excess inventory, each from its own honest source."""

    model_config = ConfigDict(frozen=True)

    months: list[PerformanceMonth]
    recommendation_history_from: date | None = None
    """The first month any recommendation was generated; earlier months have no figure."""
    approval_history_from: date | None = None
    """The first month an approval event was recorded; earlier months have no figure."""
    notes: list[str] = []


class QuarterManagement(BaseModel):
    """The management view of one period. Report version 1.2."""

    model_config = ConfigDict(frozen=True)

    period: PeriodInfo
    monthly_activity: MonthlyActivity
    kpis: list[KpiCard]
    position: PositionFigures
    plant_positions: list[PlantPosition] = []
    """Every plant, then each plant the Overview offers (1300, 1500) -- the same figures as ``position`` for the
    first entry. Added so the report can draw the Overview's stockout-by-plant and excess-by-plant charts."""
    status_distribution: StatusDistribution
    forecast_actual: ForecastActualSection
    adoption: AdoptionQuarter
    data_coverage: DataCoverage
    trends: QuarterTrends | None = None
    """Monthly figures from saved snapshots, and the quarter-end position. ``None`` on a report made before snapshots."""
    position_basis: str = "current_calculation"
    """``snapshot`` when ``position`` and ``plant_positions`` are the valid quarter-end snapshot's; otherwise
    ``current_calculation`` over the period's recommendations."""
    performance: PerformanceTrends | None = None
    """The last months' recommendation, approval and excess trends. ``None`` on a report made before they existed."""
    definitions: list[str]
    """What each kind of figure on the page means, so a card's number is never read as another kind."""


class QuarterlyReport(BaseModel):
    """The I07 Quarterly Deep-Dive Report -- the complete response of the
    report-generation API and the payload the quarterly CLI writes.

    Composed of the sections above, each independently pure data -- no
    cross-section computation happens at this level; every aggregate value
    was computed once, upstream, by the reporting service."""

    model_config = ConfigDict(frozen=True)

    metadata: ReportMetadata
    executive_summary: ExecutiveSummary
    management_summary: ManagementSummary
    scope_and_data_quality: ScopeAndDataQuality
    demand_classification: DemandClassification
    forecasting: ForecastingSection
    safety_stock: SafetyStockSection
    reorder_point: ReorderPointSection
    max_stock: MaxStockSection
    material_criticality: MaterialCriticalitySection
    oar: OarSection
    recommendations: RecommendationsSection
    approval: ApprovalSection
    baseline_comparison: BaselineComparisonSection
    sap_adoption: SapAdoptionSection
    limitations: LimitationsSection
    source_activity: SourceActivitySection | None = None
    """Added in report version 1.1. ``None`` on a report stored before then, which still
    validates -- so an older quarter simply has no source-activity section until regenerated."""
    management: QuarterManagement | None = None
    """Added in report version 1.2: the period's activity by month, KPI cards, position, status distribution,
    forecast by month and data coverage. ``None`` on a report stored before then, which still validates; the
    page then offers to regenerate it rather than show the old, sample-based charts as if they were this."""

    @classmethod
    def from_report_json(cls, report_json: str) -> "QuarterlyReport":
        """Deserialize the ``Text`` column written by ``save_report``
        (``app/initiatives/i7/reporting/repository.py``) back into a
        validated model -- the one place that round-trip happens, so the API
        layer never hand-parses the JSON itself."""
        return cls.model_validate_json(report_json)
