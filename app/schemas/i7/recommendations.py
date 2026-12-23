"""Recommendation API schemas.

Grouped to mirror ``app.models.i7_recommendation.Recommendation`` field for
field -- nothing here is invented. Where the conceptual shape in the Phase 8
brief names a field the model does not have, the group omits it rather than
fabricating a value, and ``docs/i07_api.md`` records the gap explicitly.

``circuit``/``unit_price``/lead-time days+variance/``service_level``/
``z_factor`` are Phase 5 values the recommendation builder already read (into
``calculation_trace`` as text) but never exposed as typed fields -- they are
now persisted columns, read verbatim, never recomputed. ADI and CV-squared
remain genuinely absent: they are Phase 3 feature-store fields with no
equivalent read anywhere in the recommendation pipeline. Working-capital
monetary impact and a "stockout risk" concept are also genuinely absent --
``ExpectedImpact.monetary_impact`` is hardcoded ``None`` because no I07
document or table supplies an annual holding-cost rate, and no risk model
exists in this codebase at all; inventing either would be exactly the kind of
unconfirmed business value this module refuses to guess.
"""

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.initiatives.i7.kpi_formulas.currency import zar_currency_for
from app.schemas.i7.consumption import ConsumptionWindowInfo
from app.models.i7_recommendation import Recommendation as RecommendationModel


class StockParameters(BaseModel):
    model_config = ConfigDict(frozen=True)

    safety_stock: Decimal | None = None
    rop: Decimal | None = None
    max_stock: Decimal | None = None


class ConsumptionHistoryEntry(BaseModel):
    """One staged month of real consumption for this material-plant.

    Read straight from ``i7_staged_consumption`` -- the same table Phase 3's
    feature engineering reads to derive ADI/CV-squared/forecast_rate --
    never recomputed or densified with invented zero-months. Zero-demand
    months are not stored there (see StagedConsumption's own docstring), so a
    gap in ``period`` here is a genuine absence of a movement that month, not
    a missing row."""

    model_config = ConfigDict(frozen=True)

    period: date
    quantity: Decimal
    issue_count: int = 0
    """Issue transactions minus reversals that month, floored at zero, for the chart's Issues row."""


class ForecastHistoryPoint(BaseModel):
    """One rolling-origin prediction from the CHAMPION model's own backtest,
    for the "Forecast vs Actual Demand" chart -- real model output, read from
    ``i7_forecast_backtest_path`` (added 2026-09-22), never a client-side
    approximation computed from raw consumption alone."""

    model_config = ConfigDict(frozen=True)

    forecast_period: date
    """The month this prediction was FOR -- what the chart's x-axis uses."""

    predicted: Decimal
    actual: Decimal


class ForecastHistoryResponse(BaseModel):
    """The champion model's predicted/actual history for one
    material-plant's most recent forecast run that has any persisted paths.

    ``points`` is empty, never fabricated, when no forecast run since
    2026-09-22 has produced paths for this material-plant (either it predates
    the table, or its backtest never produced a scoreable path -- see
    ForecastBacktestPath's own docstring on why history cannot be
    retroactively reconstructed)."""

    model_config = ConfigDict(frozen=True)

    sap_material_number: str
    sap_plant_code: str
    model_name: str | None
    """The champion model these points came from, or None when points is
    empty."""

    points: tuple[ForecastHistoryPoint, ...]


class SimilarMaterial(BaseModel):
    """One of the neighbours an OAR (cold-start) recommendation was sized from,
    read from ``i7_oar_neighbour`` exactly as the similarity engine stored it."""

    model_config = ConfigDict(frozen=True)

    rank: int
    material: str
    plant: str
    description: str | None
    """From ``i7_staged_material``; None when staging has no description."""
    similarity: Decimal | None
    """The combined similarity score (0..1) the neighbour was ranked by."""
    criticality: str | None
    history_months: int | None
    safety_stock: int | None
    rop: int | None
    max_stock: int | None
    current_rop: Decimal | None = None
    current_safety_stock: Decimal | None = None
    current_max_stock: Decimal | None = None
    """The reorder point, safety stock and max stock SAP holds for this neighbour now
    (``i7_staged_material_plant``, from MARC). ``None`` when staging has no row for it or SAP
    leaves the field blank. ``rop``/``safety_stock``/``max_stock`` above are I07's own
    calculation for the neighbour -- a different thing, kept because they are what fed the
    estimate."""
    contributed: bool
    """Whether this neighbour's stock values fed the weighted estimate
    (``inventory_eligible``) -- a neighbour can be similar yet lend nothing."""


class ExcludedSimilarMaterial(BaseModel):
    """A similar material a user removed from this recommendation's material, and who did it.

    Not a neighbour that failed the similarity rules: those never appear in the list at all. This one
    was eligible and ranked, and a person decided not to use it for this material only."""

    model_config = ConfigDict(frozen=True)

    material: str
    plant: str
    description: str | None
    similarity: Decimal | None
    """The score it had when it was removed."""
    rank: int | None
    reason: str | None
    excluded_by: str
    excluded_at: datetime | None


class SimilarMaterialsResponse(BaseModel):
    """The most similar materials behind one OAR recommendation, best first.

    ``neighbours`` is empty, never fabricated, for a recommendation that was not
    sized from similarity (no OAR run) or whose run kept no neighbours."""

    model_config = ConfigDict(frozen=True)

    sap_material_number: str
    sap_plant_code: str
    neighbours: tuple[SimilarMaterial, ...]
    excluded: tuple[ExcludedSimilarMaterial, ...] = ()
    """Similar materials a user removed for this material, newest first."""
    can_edit: bool = False
    """Whether a similar material may be removed or restored now (not yet submitted, or sent back)."""
    edit_blocked_reason: str | None = None
    minimum_neighbours: int | None = None
    """How many similar materials the estimate needs; removing one that would leave fewer is refused."""


class ExcludeSimilarMaterialRequest(BaseModel):
    """Remove one similar material. The user is the authenticated actor, never a field here."""

    model_config = ConfigDict(extra="forbid")

    donor_material: str = Field(min_length=1, max_length=40)
    donor_plant: str = Field(min_length=1, max_length=8)
    reason: str | None = Field(default=None, max_length=500)


class RestoreSimilarMaterialRequest(BaseModel):
    """Make a removed similar material eligible again. The user is the authenticated actor."""

    model_config = ConfigDict(extra="forbid")

    donor_material: str = Field(min_length=1, max_length=40)
    donor_plant: str = Field(min_length=1, max_length=8)


class SimilarMaterialsChangeResponse(BaseModel):
    """The recommendation after a similar material was removed or restored, freshly calculated."""

    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    status: str
    current_version: int
    oar_estimate_status: str | None
    oar_neighbour_count: int | None
    recommended_safety_stock: Decimal | None
    recommended_rop: Decimal | None
    recommended_max_stock: Decimal | None
    similar_materials: SimilarMaterialsResponse


class ForecastHistoryAggregatePoint(BaseModel):
    """One period's SUMMED predicted/actual across every in-scope
    material-plant that has a persisted champion path for that period --
    real model output, aggregated, never recomputed or blended with the
    flat forecast_rate fallback."""

    model_config = ConfigDict(frozen=True)

    forecast_period: date
    predicted: Decimal
    actual: Decimal
    material_count: int
    """How many distinct material-plants contributed to this period's sum --
    varies period to period since not every material's history covers the
    same span."""


class ForecastHistoryAggregateResponse(BaseModel):
    """Portfolio-wide (optionally filtered, same filters as the list/summary
    endpoints) real backtest history, summed per period across every
    material-plant that has one -- for the Overview page's Forecast vs
    Actual chart, which shows many materials at once and cannot call the
    per-recommendation endpoint once per row.

    ``points`` is empty when NO in-scope material-plant has any persisted
    backtest path yet -- never fabricated as a flat line here; the caller
    (frontend) falls back to its own flat-line-of-forecast_rate display in
    that case, exactly as it already does per-material."""

    model_config = ConfigDict(frozen=True)

    materials_with_history_count: int
    """How many distinct material-plants (within the current filter scope)
    contributed at least one point -- always <= materials_in_scope_count."""

    materials_in_scope_count: int
    """Total material-plants matching the current filters, regardless of
    whether they have persisted history -- the denominator for an honest
    "N of M materials have real history" caption."""

    points: tuple[ForecastHistoryAggregatePoint, ...]


class DemandInfo(BaseModel):
    """Demand classification and forecast, as far as the recommendation row
    carries it. ADI and CV-squared are Phase 3 feature-store fields, not
    persisted on the recommendation -- see the trace endpoint, which reads
    them from the same upstream row the recommendation was built from."""

    model_config = ConfigDict(frozen=True)

    demand_class: str | None = None
    history_status: str | None = None
    model: str | None = None
    forecast_rate: Decimal | None = None
    consumption_history: tuple[ConsumptionHistoryEntry, ...] = ()
    """The staged monthly series behind this recommendation's forecast --
    populated only on the detail endpoint (a per-material query), empty on
    the list endpoint. Empty, never fabricated, for a material with no
    staged consumption rows at all (e.g. every OAR/cold-start material)."""


class LeadTimeInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    method: str | None = None
    """``PLANNED_FALLBACK`` today -- lead time comes from MARC-PLIFZ
    unconditionally by business decision, not from PO history. Older stored
    values may still read ``ACTUAL_STATISTICAL`` / ``ACTUAL_WARNING``, which
    is why both remain valid values here. ``None`` when no lead-time analysis
    was recorded for this recommendation."""

    days: Decimal | None = None
    """``i7_inventory_calculation.lt_avg_days`` -- Phase 5's own lead-time
    figure, read as-is, never recomputed here. ``None`` on the OAR/cold-start
    path, which never reaches Phase 5 (see ``inventory/service.py``'s
    ``DEFERRED_TO_OAR``)."""

    variance_days: Decimal | None = None
    """``i7_inventory_calculation.sigma_lt_days``. Same availability rule as
    ``days``."""


class CriticalityInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    value: str | None = None
    """The ZMM065 tier, or ``None`` -- never defaulted to NORMAL."""


class ServiceLevelInfo(BaseModel):
    """The signed service level and its derived Z-factor, read verbatim from
    Phase 5's own ``inventory.service_level.resolve()`` result -- never
    recomputed here. Both are ``None`` while the Criticality x Service Level
    matrix is unsigned (``NOT_EVALUABLE_SERVICE_LEVEL_UNSET``), which is the
    honest current state on this extract, and also ``None`` on the OAR/
    cold-start path, which never reaches Phase 5 at all."""

    model_config = ConfigDict(frozen=True)

    service_level: Decimal | None = None
    z_factor: Decimal | None = None


class OarInfo(BaseModel):
    """OAR similarity and estimate status, kept distinct on purpose.

    ``similarity_status`` answers "did Phase 6 find neighbours?";
    ``estimate_status`` answers "could those neighbours' values be weighted
    into a number?". A recommendation can have similarity AVAILABLE and an
    estimate that is NOT_EVALUABLE_SERVICE_LEVEL_UNSET at the same time -- that
    combination is the majority state on the current extract, and it must
    never be read as a single generic "failed".

    ``demand_class`` is FR-2's demand pattern, carried here alongside the
    conversion fields per the FRS: "the FR-2 demand class as a confidence
    signal" on the OAR-to-Min-Max conversion suggestion, and "the ADI / CV
    squared class is shown as a supporting regularity and confidence signal,
    not the trigger." It is a display value only -- the same
    ``MaterialFeature.demand_class`` already carried on ``DemandInfo``, not a
    separate score, and it plays no part in ``conversion_eligibility`` or
    ``conversion_trigger``. Commonly ``"UNCLASSIFIED"`` on the OAR/cold-start
    path -- FR-2 classification only runs once ``history_status`` reaches
    SUFFICIENT (see ``features/builder.py``), which OAR materials by
    definition have not -- but this is the real, unmodified FR-2 result, not
    a fabricated placeholder; it is exposed as-is, never coerced to ``None``
    or to a real demand pattern.

    ``consumption_count_12m`` / ``consumption_count_threshold`` /
    ``production_impact`` are the conversion conditions' own structured
    evidence -- the same values ``conversion_detail`` already describes in
    prose, exposed as fields a client can read/filter/sort on without parsing
    free text. ``production_impact`` is whether the criticality condition
    (CRITICAL/IMPACT) held, ``None`` when it could not be determined, never a
    silent ``False``. ``i13_hod_approved`` is retired -- the HOD trigger is no
    longer part of the rule -- and is ``None`` on every current recommendation;
    it is kept only so older rows still serialise.
    """

    model_config = ConfigDict(frozen=True)

    is_oar: bool | None = None
    similarity_status: str | None = None
    estimate_status: str | None = None
    neighbour_count: int | None = None
    best_similarity: Decimal | None = None
    confidence: str | None = None
    conversion_eligibility: str | None = None
    conversion_trigger: str | None = None
    conversion_detail: str | None = None
    demand_class: str | None = None
    consumption_count_12m: int | None = None
    consumption_count_months: int | None = None
    """The window ``consumption_count_12m`` was counted over, in months. The field's name is
    historical; this is the number a screen must label it with. ``None`` for a recommendation
    made before the window was recorded."""
    consumption_count_threshold: int | None = None
    production_impact: bool | None = None
    i13_hod_approved: bool | None = None


class SizingKeyValue(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    value: str


class CalculationTable(BaseModel):
    model_config = ConfigDict(frozen=True)

    headers: list[str]
    rows: list[list[str]]


class CalculationStep(BaseModel):
    """One line of the step-by-step walkthrough: title, then (when there is one) formula, the numbers put in, the result, a note and a table."""

    model_config = ConfigDict(frozen=True)

    title: str
    formula: str | None = None
    numbers: str | None = None
    result: str | None = None
    note: str | None = None
    table: CalculationTable | None = None


class SizingCalculation(BaseModel):
    """The deterministic walkthrough of a row's reorder point and max (built from its stored trace; never AI), plus the raw trace for "Technical details"."""

    model_config = ConfigDict(frozen=True)

    steps: list[CalculationStep]
    technical: list[SizingKeyValue] = []


class ShadowResult(BaseModel):
    """What a method that was not selected would have said (trace only; never a recommended value)."""

    model_config = ConfigDict(frozen=True)

    method: str
    status: str | None = None
    rop: float | None = None
    max_stock: float | None = None
    note: str | None = None


class SizingInfo(BaseModel):
    """How an OAR recommendation's ROP and Max were sized (see ``docs/i07_oar_sizing_methods.md``).

    ``method_requested`` is the switch when the row was made; ``method_used`` the one that answered (the fallback chain can end
    lower). ``show_donors`` is true only for ``similarity`` rows: the similar-materials list belongs to them alone.
    """

    model_config = ConfigDict(frozen=True)

    method_requested: str
    method_used: str
    model_type: str | None = None
    model_version: str | None = None
    fallback_chain: list[str] = []
    history_tier: str | None = None
    demand_pattern: str | None = None
    lead_time_source: str | None = None
    review_flags: list[str] = []
    reason: str | None = None
    key_values: list[SizingKeyValue] = []
    shadow: list[ShadowResult] = []
    show_donors: bool = True
    history_months: int | None = None
    """The months of the material's own usage the sizing read (the 24-month window); ``None`` for a similarity row."""
    calculation: SizingCalculation | None = None


class RationaleInfo(BaseModel):
    """One paragraph explaining this recommendation, plus its provenance.

    ``text`` is never a source of truth for any calculated value -- it only
    explains SS/ROP/Max/OAR facts Phase 3/4/5/6 already computed. ``source``
    distinguishes a real model call (``AI_GENERATED``) from the deterministic
    template (``DETERMINISTIC_FALLBACK``, also used when
    ``LLM_PROVIDER=stub`` -- the stub always answers but never consulted a
    real model, so its output is never labelled AI_GENERATED). No API key,
    credential, or raw prompt reaches this schema.
    """

    model_config = ConfigDict(frozen=True)

    text: str | None = None
    source: str | None = None
    """``AI_GENERATED`` / ``DETERMINISTIC_FALLBACK`` / ``None`` (no
    recommendation has been generated with rationale support yet)."""


class ImpactInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    """``AVAILABLE`` / ``NOT_EVALUABLE_MISSING_CURRENT`` /
    ``NOT_EVALUABLE_MISSING_RECOMMENDED`` /
    ``NOT_EVALUABLE_COST_DATA_UNAVAILABLE``."""

    safety_stock_delta: Decimal | None = None
    rop_delta: Decimal | None = None
    max_stock_delta: Decimal | None = None


def _with_value_tied_up(row: RecommendationModel, currency: str | None) -> str | None:
    """The stored reason, ending (for a sized OAR row whose figure can be stated) with the stock value it ties up or releases.

    Added when the detail is read, not stored, because the price's currency is not known when the reason is written.
    """
    text = row.rationale_text
    if not text or not row.is_oar or row.recommended_rop is None:
        return text
    from app.initiatives.i7.recommendations.oar_reason import tied_up_sentence

    sentence = tied_up_sentence(row.unit_price, row.current_rop, row.recommended_rop, currency)
    return f"{text}\n{sentence}" if sentence else text


def working_capital_impact(row: RecommendationModel) -> Decimal | None:
    """The row's Value change: ``unit_price * (current_rop - recommended_rop)``.

    The same rule, and the same sign, as the Overview's Working Capital Impact card
    (``net_rop_value_impact`` in ``GET /recommendations/summary``, which sums this per row in SQL):
    positive releases working capital (the recommended reorder point is lower), negative ties more up.

    ``None`` -- never 0 -- when the impact could not be calculated: the recommendation is blocked
    (``NOT_EVALUABLE``), its impact is not ``AVAILABLE``, or the price or either reorder point is
    missing. A genuine 0 means the reorder point does not change. A caller that read ``None`` as 0
    would claim "no change" for a figure that was never worked out.
    """
    if row.status == "NOT_EVALUABLE" or row.impact_status != "AVAILABLE":
        return None
    if row.unit_price is None or row.current_rop is None or row.recommended_rop is None:
        return None
    return row.unit_price * (row.current_rop - row.recommended_rop)


class GovernanceInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    policy_id: str
    policy_version: int
    formula_version: str
    feature_run_id: int | None = None
    forecast_run_id: int | None = None
    inventory_run_id: int | None = None
    oar_run_id: int | None = None


class RecommendationSummary(BaseModel):
    """One row of the list endpoint -- enough to render a table AND its
    value/ROP change columns without a second request per row. ``current``/
    ``recommended``/``impact`` add no query cost: the list endpoint already
    runs ``select(Recommendation)`` (the full ORM row) per app/api/i7/
    recommendations.py, so these are columns already in hand, read verbatim
    -- never a second lookup, never recomputed."""

    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    material: str
    description: str | None = None
    """MAKT.MAKTX, joined from ``i7_staged_material`` at read time rather than
    stored on the recommendation row.

    Display-only -- it feeds no calculation -- so there is no reason to snapshot
    it beside the recommendation the way ``unit_price`` is snapshotted, where the
    value in force at generation time is itself the fact being recorded. Joining
    keeps one source of truth and picks up SAP description changes for free.

    ``None`` when MAKT has no row for the material: absent, never a placeholder
    derived from the material number."""
    plant: str
    status: str
    is_oar: bool | None
    demand_type: str = "NORMAL"
    """OAR (sized from similar materials), DECLINING (not OAR, and flagged by the
    declining-demand rule in the feature run this recommendation was built from) or
    NORMAL. The three never overlap; this is the split the ``type`` filter makes."""
    demand_class: str | None
    criticality: str | None
    confidence: str | None
    conversion_eligibility: str | None = None
    """ELIGIBLE / NOT_ELIGIBLE / UNKNOWN for an OAR row -- whether it could move to Min-Max
    ordering; ``None`` for a row that has no conversion decision. Read verbatim from the
    recommendation row, so the table can show it without a detail request per row."""
    history_status: str | None = None
    """Phase 3's SUFFICIENT / COLD_START / NO_HISTORY for the material-plant, read verbatim from the row. Independent
    of ``conversion_eligibility`` and of whether a recommendation was made."""
    blocking_reason: str | None = None
    """Why a NOT_EVALUABLE row has no recommended values (``INSUFFICIENT_HISTORY``, ``NO_SIMILAR_MATERIALS_FOUND`` ...),
    so the table can say so without a detail request per row. ``None`` for a row that is not blocked."""
    generated_at: datetime
    updated_at: datetime
    """When this row last changed -- a submit/hold/approve/reject action
    updates the existing row in place (see the Phase-7-cleanup note in
    docs/i07_recommendations.md), so this is the correct "waiting since"
    anchor for a pipeline/stuck-detection view, not ``generated_at`` (which
    only reflects when the recommendation was first calculated)."""
    chain_index: int
    """Index into ``route`` (below) of the role whose decision is next
    pending. Meaningless once status leaves PENDING_APPROVAL/SENT_BACK/HELD,
    exactly as WorkflowState.pending_role documents."""
    route: list[str]
    """The resolved approval route for this recommendation (routing.route_for
    -- OAR_APPROVAL_CHAIN for OAR conversions, otherwise a criticality-tier
    lookup through the configured ApprovalRoutingPolicy). Computed here, once,
    server-side -- a criticality-tier route is configuration, not a fixed
    constant, so deriving it a second time client-side from raw criticality
    would silently drift from whatever policy is actually active. Paired with
    chain_index this is enough for a pipeline table to show pending-role and
    step-N-of-M progress for every row in one list fetch, without the
    per-recommendation GET .../workflow-state call that exists for a single
    detail view, not a table of hundreds of rows."""
    current: StockParameters
    recommended: StockParameters
    impact: ImpactInfo
    unit_price: Decimal | None = None
    """Carried on the list so a row can show its price without a second (detail) request --
    the same reasoning as ``current``/``recommended``/``impact`` above."""
    working_capital_impact: Decimal | None = None
    """The Value-change column, worked out here (see :func:`working_capital_impact`) so the row and the
    Working Capital Impact card cannot disagree. ``None`` means it could not be calculated, not 0."""
    currency: str | None = None
    """ISO code ``unit_price`` is in, as SAP's valuation data states it (MBEW
    WAERS). ``None`` when SAP supplies no currency -- a client must not assume
    one."""
    working_capital_currency: str | None = None
    """``"ZAR"`` when ``working_capital_impact`` is stated in ZAR (the price is in ZAR, or NAD at 1:1); ``None``
    when there is no figure or the price's currency cannot be stated in ZAR."""
    manually_converted: bool = False
    """A user asked to convert this NOT_ELIGIBLE OAR material to Min-Max ordering. ``conversion_eligibility``
    still holds the rule's verdict; this says the verdict was overridden by a request."""
    requested_by: str | None = None
    requested_at: datetime | None = None
    rejection_reason: str | None = None
    """The comment of the newest REJECT in the approval ledger, for a REJECTED row; ``None`` otherwise."""
    sizing_method_used: str | None = None
    """``similarity`` / ``oar_statistic`` / ``oar_model`` for an OAR row (``None`` on a stock item and on a row stored before the
    sizing methods; those were made by ``similarity``)."""
    sizing_review_flags: list[str] = []
    consumption_12m: ConsumptionWindowInfo | None = None
    """How much and how often the material-plant was used in the latest 12 months, for the list's Consumption
    column (``i7.consumption_summary``). ``None`` when no usable consumption window exists."""

    @classmethod
    def from_model(
        cls,
        row: RecommendationModel,
        route: tuple[str, ...],
        description: str | None = None,
        currency: str | None = None,
        demand_type: str = "NORMAL",
        rejection_reason: str | None = None,
        consumption_12m: ConsumptionWindowInfo | None = None,
    ) -> "RecommendationSummary":
        impact = working_capital_impact(row)
        return cls(
            recommendation_id=row.recommendation_id,
            material=row.sap_material_number,
            description=description,
            plant=row.sap_plant_code,
            status=row.status,
            is_oar=row.is_oar,
            demand_type=demand_type,
            demand_class=row.demand_class,
            criticality=row.criticality,
            confidence=row.confidence,
            conversion_eligibility=row.conversion_eligibility,
            history_status=row.history_status,
            blocking_reason=row.blocking_reason,
            generated_at=row.generated_at,
            updated_at=row.updated_at,
            chain_index=row.chain_index,
            route=list(route),
            unit_price=row.unit_price,
            working_capital_impact=impact,
            currency=currency,
            working_capital_currency=zar_currency_for(currency) if impact is not None else None,
            manually_converted=bool(row.manually_converted),
            requested_by=row.requested_by,
            requested_at=row.requested_at,
            rejection_reason=rejection_reason if row.status == "REJECTED" else None,
            sizing_method_used=row.sizing_method_used,
            sizing_review_flags=[f for f in (row.sizing_review_flags or "").split(";") if f],
            current=StockParameters(
                safety_stock=row.current_safety_stock,
                rop=row.current_rop,
                max_stock=row.current_max_stock,
            ),
            recommended=StockParameters(
                safety_stock=row.recommended_safety_stock,
                rop=row.recommended_rop,
                max_stock=row.recommended_max_stock,
            ),
            impact=ImpactInfo(
                status=row.impact_status,
                safety_stock_delta=row.safety_stock_delta,
                rop_delta=row.rop_delta,
                max_stock_delta=row.max_stock_delta,
            ),
            consumption_12m=consumption_12m,
        )


class RecommendationListResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[RecommendationSummary]
    total: int
    page: int
    page_size: int


class StatusCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    count: int


class CriticalityCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    criticality: str | None
    """``None`` groups every row with no criticality recorded -- never
    collapsed into a real tier. See ``RecommendationSummary.from_model``: the
    same field, here counted rather than read per-row."""

    count: int


class CircuitCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    circuit: str | None
    """``None`` groups every row with no circuit recorded (see
    ``RecommendationDetail.circuit``'s own docstring: genuinely absent on the
    OAR/cold-start path, not merely unpopulated)."""

    count: int


class RiskCount(BaseModel):
    """Portfolio-wide count for one of the frontend's UI-only risk tiers --
    there is no "stockout risk" concept in the I07 domain itself (see
    RecommendationDetail's ImpactInfo docstring); this mirrors the frontend's
    own deriveRisk() (services/i7-api.ts) exactly, in SQL, over the whole
    (optionally filtered) set rather than one fetched page: a criticality tier
    only counts as elevated risk while the recommendation's status is still
    "open" (not yet finally decided), and CRITICAL/IMPACT/INSURANCE map to
    critical/high/medium respectively -- everything else (NORMAL/OBSOLETE/no
    criticality at all/not open) is "low", never fabricated as a middle
    tier."""

    model_config = ConfigDict(frozen=True)

    risk: str
    """``critical`` / ``high`` / ``medium`` / ``low`` -- lowercase, matching
    the frontend's own RiskLevel literal union."""

    count: int


class PlantCount(BaseModel):
    """Portfolio-wide count per SAP plant code.

    Exists so a plant filter can offer exactly the plants the data actually
    contains. The frontend's own PLANTS list (lib/shared-data/plants.ts) is
    app-side scenario master data keyed on invented ids (PLANT-GBG, PLANT-BMM,
    PLANT-SKZ) that no SAP field supplies -- a live plant filter built from it
    can never match a real row, whose plant is a SAP WERKS code (1300, 1500,
    3000, ...). This aggregate is the honest source for that dropdown."""

    model_config = ConfigDict(frozen=True)

    plant: str
    count: int


class RecommendationSummaryStats(BaseModel):
    """Portfolio-wide aggregates, computed in SQL over every recommendation
    matching the given filters -- never paginated, and never recomputed
    client-side. Exists because the dashboard/KPI screens need counts across
    the whole (filtered) set, not one page of it; every number here is a
    ``COUNT``/``SUM`` over columns the list/detail endpoints already expose,
    not a new business calculation.
    """

    model_config = ConfigDict(frozen=True)

    total: int
    by_status: list[StatusCount]
    by_criticality: list[CriticalityCount]
    by_circuit: list[CircuitCount]
    by_risk: list[RiskCount]
    by_plant: list[PlantCount]
    oar_count: int
    normal_count: int
    awaiting_approval_count: int
    """Rows whose status is PENDING_APPROVAL or HELD -- submitted and not yet
    finally decided. Matches the same statuses the workflow considers "in the
    chain" (see ``app.initiatives.i7.recommendations.workflow``)."""

    ready_for_review_count: int
    """Every computed recommendation not yet sent for approval -- the total, whether or not it proposes a change in SAP."""
    ready_for_review_actionable_count: int = 0
    """The part of ``ready_for_review_count`` with something to adopt in SAP (the ``actionable`` rule): a stock item with a recommended
    value that differs from SAP's, or an OAR material eligible for the Min-Max conversion. The rest propose no change. Added beside the
    total, never in place of it."""
    not_evaluable_count: int
    currency: str | None = None
    """ISO code of every money figure below, when all priced materials share
    one currency (MBEW WAERS). ``None`` when nothing is priced or currencies
    differ -- then no single symbol is true for a portfolio total."""
    net_safety_stock_value_impact: Decimal | None
    """SUM(unit_price * (current_safety_stock - recommended_safety_stock))
    over rows where both stock values and unit_price are present -- positive
    means the portfolio's recommended changes would net RELEASE working
    capital (recommended safety stock is lower), negative means they would
    net TIE UP more. ``None`` when no row in scope has all three values
    available (this extract's actual state today, since unit_price and
    computed safety stock rarely coincide on the same row) -- never
    defaulted to 0, which would silently claim "no impact" instead of "not
    computable yet\"."""

    critical_stockout_risk_count: int
    """High Stockout Risk: COUNT of Fast and Slow moving material-plants whose stock
    on hand (SUM(i7_staged_stock.unrestricted_use_stock) across storage locations) is
    below average daily consumption x lead time. Average daily consumption is the net
    quantity issued in the 90 days ending on ``stockout_risk_as_of``, divided by 90;
    lead time is the feature store's resolved ``lead_time_days`` (planned delivery time
    until Initiative 11 supplies one), so a material-plant needs no recommendation to be
    counted. Non-moving material-plants
    (last issue over 730 days before ``stockout_risk_as_of``, or never) are not part
    of it. 0 with a null ``stockout_risk_as_of`` means "not computed", not "none"."""

    stockout_risk_evaluated_count: int = 0
    """Material-plants that could be judged: the at-risk ones plus the Fast / Slow ones
    that are not. The percentage on the card is ``critical_stockout_risk_count`` over
    this."""

    stockout_risk_insufficient_data_count: int = 0
    """Fast or Slow material-plants whose consumption, stock on hand or lead time is missing
    or invalid (no lead time or a lead time of zero or less, no stock or a negative or partly
    blank one), plus recommended ones in a plant with no movement data. Never counted as
    at risk or as safe."""

    stockout_risk_as_of: date | None = None
    """The date the consumption and the Fast / Slow bands were read as of -- the card
    shows it as "As of ...". ``None`` when the usage table has not been built."""

    excess_inventory_candidates_count: int
    """COUNT of material-plants where ``current_max_stock >
    recommended_max_stock`` (both present, any positive gap, no minimum
    margin). An I07-derived proxy, not a Vedanta-confirmed KPI definition."""

    net_rop_value_impact: Decimal | None = None
    """SUM(unit_price * (current_rop - recommended_rop)) over rows where unit_price and both reorder
    points are present -- the Overview's Working Capital Impact. Same sign as
    ``net_safety_stock_value_impact`` (positive releases working capital, negative ties up more) but
    on the reorder point, which already includes the safety stock. ``None`` when no in-scope row has
    all three values, never defaulted to 0.

    Stated in ZAR (``working_capital_currency``) from MBEW's price and ``WAERS``: ZAR counts as is, NAD at 1:1,
    and a material-plant in any other currency, with no stated currency or with a placeholder price is left out
    (``working_capital_excluded_count``)."""

    working_capital_currency: str | None = None
    working_capital_overlap_count: int = 0
    """Only on the Overview's Release Up (Overlap) view: material-plants counted twice in the amount, once for their Stock
    item release and once for their release if converted to OAR. 0 on every other view."""
    working_capital_included_count: int = 0
    """Material-plants the figure above is over."""
    working_capital_excluded_count: int = 0
    """Material-plants of the same population left out of it."""

    excess_inventory_opportunity: Decimal | None
    """SUM(unit_price * (current_max_stock - recommended_max_stock)) over
    rows in the excess-inventory count above where unit_price is also
    present -- the same "current vs recommended, priced" pattern as
    ``net_safety_stock_value_impact``, applied to Max Stock instead of
    Safety Stock. ``None`` when no in-scope row has all three values
    available, never defaulted to 0."""


class RecommendationDetail(BaseModel):
    """The complete recommendation, as persisted."""

    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    material: str
    description: str | None = None
    """MAKT.MAKTX, joined from ``i7_staged_material`` at read time -- see
    :attr:`RecommendationSummary.description`."""
    plant: str
    circuit: str | None = None
    """Phase 5's own circuit assignment. ``None`` on the OAR/cold-start path
    -- no SAP field currently supplies circuit at all (see
    ``oar/repository.py``'s hardcoded ``NULL AS circuit``), so this is
    genuinely absent there, not merely unpopulated."""
    unit_price: Decimal | None = None
    """Feature-store (Phase 3) field, available on both the normal and OAR
    path regardless of history status."""
    working_capital_impact: Decimal | None = None
    """Same figure as :attr:`RecommendationSummary.working_capital_impact`; ``None`` means not calculable."""
    currency: str | None = None
    """ISO code ``unit_price`` is in (MBEW WAERS); ``None`` when SAP supplies none."""
    working_capital_currency: str | None = None
    """See :attr:`RecommendationSummary.working_capital_currency`."""
    manually_converted: bool = False
    requested_by: str | None = None
    requested_at: datetime | None = None
    """The manual Min-Max conversion request, if any -- see :attr:`RecommendationSummary.manually_converted`."""
    rejection_reason: str | None = None
    sizing_method_used: str | None = None
    sizing_review_flags: list[str] = []
    sizing: SizingInfo | None = None
    """How the ROP and Max were sized (OAR rows; ``None`` for a stock item)."""

    current: StockParameters
    recommended: StockParameters

    demand: DemandInfo
    lead_time: LeadTimeInfo
    criticality: CriticalityInfo
    service_level: ServiceLevelInfo
    oar: OarInfo
    impact: ImpactInfo
    rationale: RationaleInfo
    governance: GovernanceInfo

    status: str
    blocking_reason: str | None = None
    safety_stock_method: str | None = None
    max_stock_strategy: str | None = None

    chain_index: int
    adjustment_count: int
    current_version: int

    generated_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(
        cls,
        row: RecommendationModel,
        consumption_history: tuple[ConsumptionHistoryEntry, ...] = (),
        description: str | None = None,
        currency: str | None = None,
        rejection_reason: str | None = None,
    ) -> "RecommendationDetail":
        from app.initiatives.i7.recommendations import sizing_view

        impact = working_capital_impact(row)
        sizing_block = sizing_view.sizing_info(row)
        return cls(
            recommendation_id=row.recommendation_id,
            material=row.sap_material_number,
            description=description,
            plant=row.sap_plant_code,
            circuit=row.circuit,
            unit_price=row.unit_price,
            working_capital_impact=impact,
            currency=currency,
            working_capital_currency=zar_currency_for(currency) if impact is not None else None,
            manually_converted=bool(row.manually_converted),
            requested_by=row.requested_by,
            requested_at=row.requested_at,
            rejection_reason=rejection_reason if row.status == "REJECTED" else None,
            sizing_method_used=row.sizing_method_used,
            sizing_review_flags=[f for f in (row.sizing_review_flags or "").split(";") if f],
            sizing=SizingInfo(**sizing_block) if sizing_block is not None else None,
            current=StockParameters(
                safety_stock=row.current_safety_stock,
                rop=row.current_rop,
                max_stock=row.current_max_stock,
            ),
            recommended=StockParameters(
                safety_stock=row.recommended_safety_stock,
                rop=row.recommended_rop,
                max_stock=row.recommended_max_stock,
            ),
            demand=DemandInfo(
                demand_class=row.demand_class,
                history_status=row.history_status,
                model=row.baseline_model,
                forecast_rate=row.forecast_rate,
                consumption_history=consumption_history,
            ),
            lead_time=LeadTimeInfo(
                method=row.lead_time_method,
                days=row.lead_time_days,
                variance_days=row.lead_time_variance_days,
            ),
            criticality=CriticalityInfo(value=row.criticality),
            service_level=ServiceLevelInfo(
                service_level=row.service_level,
                z_factor=row.z_factor,
            ),
            oar=OarInfo(
                is_oar=row.is_oar,
                similarity_status=row.oar_similarity_status,
                estimate_status=row.oar_estimate_status,
                neighbour_count=row.oar_neighbour_count,
                best_similarity=row.oar_best_similarity,
                confidence=row.confidence,
                conversion_eligibility=row.conversion_eligibility,
                conversion_trigger=row.conversion_trigger,
                conversion_detail=row.conversion_detail,
                demand_class=row.demand_class,
                consumption_count_12m=row.consumption_count_12m,
                consumption_count_months=row.consumption_count_months,
                consumption_count_threshold=row.consumption_count_threshold,
                production_impact=row.production_impact,
                i13_hod_approved=row.i13_hod_approved,
            ),
            impact=ImpactInfo(
                status=row.impact_status,
                safety_stock_delta=row.safety_stock_delta,
                rop_delta=row.rop_delta,
                max_stock_delta=row.max_stock_delta,
            ),
            rationale=RationaleInfo(
                text=_with_value_tied_up(row, currency),
                source=row.rationale_source,
            ),
            governance=GovernanceInfo(
                policy_id=row.policy_id,
                policy_version=row.policy_version,
                formula_version=row.formula_version,
                feature_run_id=row.feature_run_id,
                forecast_run_id=row.forecast_run_id,
                inventory_run_id=row.inventory_run_id,
                oar_run_id=row.oar_run_id,
            ),
            status=row.status,
            blocking_reason=row.blocking_reason,
            safety_stock_method=row.safety_stock_method,
            max_stock_strategy=row.max_stock_strategy,
            chain_index=row.chain_index,
            adjustment_count=row.adjustment_count,
            current_version=row.current_version,
            generated_at=row.generated_at,
            updated_at=row.updated_at,
        )


class TraceEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    value: str


class RecommendationTrace(BaseModel):
    """The Phase 7 calculation trace, verbatim -- never recomputed here."""

    model_config = ConfigDict(frozen=True)

    recommendation_id: str
    status: str
    blocking_reason: str | None = None
    factors: list[str]
    entries: list[TraceEntry]

    @classmethod
    def from_model(cls, row: RecommendationModel) -> "RecommendationTrace":
        entries = _parse_trace_entries(row.calculation_trace)
        factors = row.factors_text.split("\n") if row.factors_text else []
        return cls(
            recommendation_id=row.recommendation_id,
            status=row.status,
            blocking_reason=row.blocking_reason,
            factors=factors,
            entries=entries,
        )


def _parse_trace_entries(raw: str | None) -> list[TraceEntry]:
    """Split Phase 7's ``key=value;key=value`` trace text into entries.

    A naive ``split(";")`` breaks when a value's own free text -- most often
    ``blocking_reason``, which is written into the trace verbatim -- contains a
    semicolon of its own; the tail of that value would silently be dropped
    into what looks like the next entry. Each segment is instead required to
    start a *new* recognisable ``key=`` before it is treated as a new entry;
    otherwise it is folded back into the previous entry's value, so free text
    within a value is never truncated.
    """
    if not raw:
        return []

    entries: list[TraceEntry] = []
    for chunk in raw.split(";"):
        if "=" in chunk and (not entries or _looks_like_key(chunk.split("=", 1)[0])):
            label, value = chunk.split("=", 1)
            entries.append(TraceEntry(label=label, value=value))
        elif entries:
            # Continuation of the previous entry's value -- the semicolon that
            # split it apart belonged to the value's own text, not the trace
            # format.
            previous = entries[-1]
            entries[-1] = TraceEntry(label=previous.label, value=f"{previous.value};{chunk}")
    return entries


def _looks_like_key(candidate: str) -> bool:
    """A Phase 7 trace key is a short identifier (``lambda``, ``rop_status``),
    never free text -- used to tell a genuine new entry from a value's own
    semicolon-separated clause."""
    return bool(candidate) and len(candidate) <= 40 and " " not in candidate
