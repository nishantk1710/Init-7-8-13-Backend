"""Recommendation list, detail and calculation-trace endpoints.

Read-only. Every value returned is read from ``i7_recommendation`` exactly as
Phase 7 wrote it -- no ADI, CV-squared, forecast or safety-stock formula is
recalculated here. Filtering and pagination happen in SQL; the full table is
never loaded into Python to be filtered or sliced in memory.
"""

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import Select, and_, case, exists, func, not_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.i7.actor import Actor, get_i7_actor
from app.api.i7.deps import get_session, load_latest_recommendation
from app.initiatives.i7.kpi_formulas.resolved import load_active
from app.initiatives.i7.kpi_formulas.sql import excess_condition_sql, excess_value_sql
from app.initiatives.i7.kpi_formulas.stock_to_oar import eligible_for_oar, oar_release_positive, stock_item_row
from app.initiatives.i7.kpi_formulas.working_capital import counted_in_working_capital, why_not_counted, working_capital_impact
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7 import consumption_summary
from app.initiatives.i7.recommendations import chain_config, oar_exclusions, routing
from app.initiatives.i7.smooth_demand import SMOOTH_DEMAND_CLASS
from app.initiatives.i7.stockout_risk.counts import stockout_risk_counts
from app.initiatives.i7.recommendations.consumption_history import monthly_consumption_history
from app.initiatives.i7.reporting import recommendations_export
from app.initiatives.i7.reporting.recommendations_export import counted_label
from app.models.i7_features import DecliningDemandEvaluation
from app.models.i7_forecast import Forecast, ForecastBacktestPath, ForecastRun
from app.models.i7_oar import OarDonorExclusion, OarNeighbour
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, SapAdoptionResult, not_superseded
from app.models.i7_staging import StagedMaterial, StagedMaterialPlant
from app.shared.search_words import search_words
from app.schemas.i7.consumption import ConsumptionWindowInfo
from app.schemas.i7.errors import ApiError, bad_request
from app.schemas.i7.recommendations import (
    CircuitCount,
    ConsumptionHistoryEntry,
    CriticalityCount,
    ExcludedSimilarMaterial,
    ExcludeSimilarMaterialRequest,
    RestoreSimilarMaterialRequest,
    ForecastHistoryAggregatePoint,
    ForecastHistoryAggregateResponse,
    ForecastHistoryPoint,
    ForecastHistoryResponse,
    PlantCount,
    RecommendationDetail,
    RecommendationListResponse,
    RecommendationSummary,
    RecommendationSummaryStats,
    RecommendationTrace,
    RiskCount,
    SimilarMaterial,
    SimilarMaterialsChangeResponse,
    SimilarMaterialsResponse,
    StatusCount,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["i7-recommendations"])

ValueChange = Literal["released", "tied_up", "released_stock_oar", "released_overlap", "released_oar_only"]
"""The Overview's Value Change filter (Stock item only).

* ``released`` / ``tied_up`` -- the stock recommendation's own value change releases / ties up capital. Unchanged.
* ``released_stock_oar`` -- Release Value (Stock + Stock item to OAR): each stock item counted once. An eligible-to-convert
  one at its release if converted to OAR, every other at its Stock item release.
* ``released_oar_only`` -- Release Value (Stock item to OAR only): only the stock items eligible to convert to OAR, each at
  the release its conversion would give (reorder point to 0).
* ``released_overlap`` -- Release Up (Overlap): the Stock item release PLUS the release if converted to OAR for those
  eligible, so a material in both counts twice (the card says how many).

The three new ones need the Min-Max -> OAR run to say which materials are eligible; see ``kpi_formulas.stock_to_oar``."""

#: How each of the new views values its population in the Working Capital figure (see working_capital_impact).
STOCK_TO_OAR_MODE: dict[str, Literal["replace", "add"]] = {"released_stock_oar": "replace", "released_overlap": "add", "released_oar_only": "replace"}

MAX_PAGE_SIZE = 200
"""A safe upper bound: the frontend renders a table, not a bulk export. A
client that genuinely needs the full 45k+ rows should page through them."""

# Whitelisted API sort field -> ORM column. Never accept a raw column name
# from the query string -- that is how a sort parameter becomes a SQL
# injection vector or an accidental information leak through error messages.
# The list's Value change column, in SQL, so the list can be ordered by it across every page. The same rule as
# ``schemas.working_capital_impact``: ``unit_price * (current_rop - recommended_rop)``, positive releases capital
# (the reorder point goes down), and NULL where it could not be worked out (blocked, impact not AVAILABLE, price or a
# reorder point missing). Sorted descending, the biggest release comes first, then the rest, and NULLs last.
VALUE_CHANGE = case(
    (
        and_(
            Recommendation.status != "NOT_EVALUABLE",
            Recommendation.impact_status == "AVAILABLE",
            Recommendation.unit_price.is_not(None),
            Recommendation.current_rop.is_not(None),
            Recommendation.recommended_rop.is_not(None),
        ),
        Recommendation.unit_price * (Recommendation.current_rop - Recommendation.recommended_rop),
    ),
    else_=None,
)

# Where a row sits in the value-change order: decreases (value released) first, then increases (value tied up),
# then no change, then rows with no figure. Within a group, the biggest amount first (VALUE_CHANGE_SIZE).
VALUE_CHANGE_GROUP = case(
    (VALUE_CHANGE > 0, 0),
    (VALUE_CHANGE < 0, 1),
    (VALUE_CHANGE == 0, 2),
    else_=3,
)
VALUE_CHANGE_SIZE = case((VALUE_CHANGE < 0, -VALUE_CHANGE), else_=VALUE_CHANGE)

SORT_FIELDS: dict[str, "object"] = {
    "value_change": VALUE_CHANGE,
    "generated_at": Recommendation.generated_at,
    "status": Recommendation.status,
    "material": Recommendation.sap_material_number,
    "plant": Recommendation.sap_plant_code,
    "demand_class": Recommendation.demand_class,
    "confidence": Recommendation.confidence,
}


# The backend statuses whose display reduction on the frontend (services/i7-api.ts STATUS_MAP) is
# "Pending Review", "In Approval" or "Returned" -- the states where a recommendation still needs
# a decision, and so where its criticality counts as a stockout risk.
OPEN_STATUSES = ("NOT_EVALUABLE", "READY_FOR_REVIEW", "PENDING_APPROVAL", "HELD", "SENT_BACK", "ADJUSTED")

# The display status the table shows -> the backend statuses behind it. Mirrors STATUS_MAP on the
# frontend, so a filter on "In Approval" finds exactly the rows the table labels "In Approval".
STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "Pending Review": ("NOT_EVALUABLE", "READY_FOR_REVIEW"),
    "In Approval": ("PENDING_APPROVAL", "HELD", "ADJUSTED"),
    "Returned": ("SENT_BACK",),
    "Approved": ("APPROVED", "SAP_EXECUTION_PENDING"),
    "Rejected": ("REJECTED",),
    "Implemented": ("SAP_EXECUTED", "ADOPTED", "PARTIALLY_ADOPTED", "NOT_ADOPTED"),
}

# The criticality tier -> the display level, mirroring CRITICALITY_MAP on the frontend. NORMAL,
# OBSOLETE, an unrecognised tier and no tier at all are all "Low".
CRITICALITY_TIERS: dict[str, str] = {
    "Critical": "CRITICAL",
    "High": "IMPACT",
    "Medium": "INSURANCE",
    "Dormant": "DORMANT",
    "Capital": "CAPITAL",
}


def _risk_case():
    """Stockout risk, derived the way the frontend's deriveRisk() does: only a recommendation still
    awaiting a decision can be at risk, and then only by its criticality tier."""
    return case(
        (Recommendation.status.not_in(OPEN_STATUSES), "low"),
        (Recommendation.criticality.is_(None), "low"),
        (Recommendation.criticality == "CRITICAL", "critical"),
        (Recommendation.criticality == "IMPACT", "high"),
        (Recommendation.criticality == "INSURANCE", "medium"),
        else_="low",
    )


def _actionable():
    """A recommendation with something to adopt in SAP.

    * **OAR** -- only when it is eligible for the Min-Max conversion (and a value was calculated):
      the conversion is the one change an OAR recommendation proposes, so a not-eligible or
      undecided one has nothing to adopt.
    * **Stock item** (anything not OAR) -- only when the reorder point or the maximum stock is
      recommended and differs from SAP's current value. A recommended value against a current one
      SAP leaves blank is a change. Safety stock is not recommended, so a change to it alone does
      not make a recommendation actionable, and it never enters SAP adoption tracking.

    One definition for the Recommendations list (``actionable=true``) and for every SAP adoption
    count, so the two always count the same material-plants.
    """

    def changes(recommended, current):
        return and_(recommended.is_not(None), or_(current.is_(None), recommended != current))

    has_value = or_(
        Recommendation.recommended_rop.is_not(None),
        Recommendation.recommended_max_stock.is_not(None),
    )
    not_oar = or_(~Recommendation.is_oar, Recommendation.is_oar.is_(None))
    return or_(
        and_(Recommendation.is_oar, Recommendation.conversion_eligibility == "ELIGIBLE", has_value),
        and_(
            not_oar,
            or_(
                changes(Recommendation.recommended_rop, Recommendation.current_rop),
                changes(Recommendation.recommended_max_stock, Recommendation.current_max_stock),
            ),
        ),
    )


def _not_smooth():
    """A SMOOTH material-plant is not recommended -- its current SAP values stand (see
    app.initiatives.i7.smooth_demand) -- so a SMOOTH row written before that rule is not listed
    or counted. Kept out of ``_apply_filters``, which adoption tracking shares: a SMOOTH
    recommendation already approved or adopted stays visible there."""
    # An OAR recommendation is never one of those: OAR materials are sized from similar
    # materials whatever their demand class, so a SMOOTH OAR row is a real recommendation.
    return or_(
        Recommendation.is_oar,
        Recommendation.demand_class.is_(None),
        Recommendation.demand_class != SMOOTH_DEMAND_CLASS,
    )


PRE_WORKFLOW_STATUSES = ("NOT_EVALUABLE", "READY_FOR_REVIEW")
"""Statuses of a recommendation nobody has acted on. A row in any other status is in (or through) the approval chain."""

HISTORY_VISIBLE_STATUSES = ("SUFFICIENT", "NO_HISTORY", "MISSING_DATA")
"""``history_status`` values whose OAR rows the application lists. COLD_START is not one of them. MISSING_DATA (the history
window is unusable) is listed, as NOT_EVALUABLE with its reason: hiding it would hide a data problem that blocks every row."""


def _own_usage_row():
    """An OAR row made by ``oar_statistic`` or ``oar_model``. Its visibility follows its history TIER (below), not the
    similarity path's ``history_status`` rule, which would hide every COLD_START material -- exactly the sparse materials
    that method sizes. A row with no method (stored before the sizing methods existed) is a ``similarity`` row."""
    # ``is_not(None)`` first: ``NULL IN (...)`` is NULL, and a NULL inside the ``not_`` of ``history_visible`` would drop rows
    # that must stay (every row stored before the sizing methods existed has no method).
    return and_(
        Recommendation.sizing_method_used.is_not(None),
        Recommendation.sizing_method_used.in_(("oar_statistic", "oar_model")),
    )


def history_visible():
    """The application's visibility rule for OAR rows by Phase 3 history -- separate from whether a recommendation was
    made and from the conversion verdict.

    * SUFFICIENT -- listed.
    * NO_HISTORY -- listed (as NOT_EVALUABLE with its reason), whatever its conversion verdict.
    * MISSING_DATA -- listed (as NOT_EVALUABLE, ``INCOMPLETE_HISTORY_WINDOW``): the history window is unusable, which is a data
      problem to show, not a material to hide.
    * COLD_START, any other value, or no history status at all -- not listed, whatever its conversion verdict. A missing
      status fails closed.

    It hides a row only while nobody has acted on it (``PRE_WORKFLOW_STATUSES``). A row already submitted, approved or
    adopted keeps showing, so an approver still sees what they are deciding and the adoption and history screens still
    find it; nothing already in the workflow is rewritten. Not OAR rows are never hidden by it.

    Deliberately not tied to ``PolicyDocument.oar_require_sufficient_history``: who the application shows is a business
    rule of its own, and switching the recommendation gate off does not put COLD_START back in the list.
    """
    hidden = and_(
        # Two terms, not an ``IS TRUE`` test on is_oar: SQL Server has no ``IS 1``. A NULL is_oar makes this term false, so
        # ``not_`` below keeps the row.
        Recommendation.is_oar.is_not(None),
        Recommendation.is_oar,
        Recommendation.status.in_(PRE_WORKFLOW_STATUSES),
        not_(_own_usage_row()),
        or_(
            Recommendation.history_status.is_(None),
            Recommendation.history_status.not_in(HISTORY_VISIBLE_STATUSES),
        ),
    )
    # An own-usage row is hidden only when it has nothing to show and nobody needs to act on it: a NOT_ELIGIBLE material with no
    # usable history (NONE or TOO_NEW). It comes back by itself once the history grows. A sized row, a MISSING_DATA one (a data
    # problem to show) and EVERY ELIGIBLE one are listed: an eligible material that cannot be sized yet shows as NOT_EVALUABLE with
    # its reason rather than vanishing (and the "Eligible, no consumption history" filter finds the ones with no history at all).
    hidden_own_usage = and_(
        Recommendation.is_oar.is_not(None),
        Recommendation.is_oar,
        Recommendation.status.in_(PRE_WORKFLOW_STATUSES),
        _own_usage_row(),
        Recommendation.sizing_history_tier.is_not(None),
        Recommendation.sizing_history_tier.in_(("NONE", "TOO_NEW")),
        Recommendation.conversion_eligibility.is_not(None),
        Recommendation.conversion_eligibility == "NOT_ELIGIBLE",
    )
    return not_(or_(hidden, hidden_own_usage))


def _listed_in_app(*, include_cold_start: bool = False):
    """Every row the application lists: not a SMOOTH recommendation (``_not_smooth``) and not hidden by history
    (``history_visible``). The one predicate the list, its export and summary, the Overview and the quarterly report
    figures and lists all apply, so they cannot disagree about which materials exist.

    ``include_cold_start`` is for the Overview's Stock Item to OAR value views only. Converting a stock item to OAR
    releases the capital held at the reorder point SAP already has, which needs no demand history, so a cold-start
    material that is eligible to convert counts there as it does on the Min-Max to OAR page. Every other view
    (Stock item, OAR to Stock item, the reports) still leaves cold start out."""
    if include_cold_start:
        return and_(_not_smooth(), history_visible())
    return and_(_not_smooth(), history_visible(), _not_cold_start())


def _not_cold_start():
    """Cold-start materials (Phase 3 ``history_status`` COLD_START) are never listed or counted, in any workflow
    status, so the list, its export and summary, the Overview, working capital and the quarterly figures all leave them
    out.

    Decided on ``history_status`` alone. ``demand_class`` UNCLASSIFIED is NOT a test for it: Phase 3 gives that class to
    every material without enough history to classify, NO_HISTORY ones included, and a NO_HISTORY material is listed
    (as NOT_EVALUABLE, or with values when its criticality makes it eligible -- see ``history_visible``). A row with no
    history status is left to ``history_visible``, which hides an OAR one and keeps any other."""
    return or_(
        Recommendation.history_status.is_(None),
        Recommendation.history_status != "COLD_START",
        # An own-usage row has its own rule (``history_visible``): SPARSE materials are COLD_START and are sized.
        _own_usage_row(),
    )


def _apply_filters(
    statement: Select,
    *,
    status: str | None,
    plant: str | None,
    material: str | None,
    demand_class: str | None,
    is_oar: bool | None,
    confidence: str | None,
    criticality: str | None,
    generated_from: datetime | None,
    generated_to: datetime | None,
    demand_type: Literal["oar", "declining", "normal", "stock_item"] | None = None,
    search: str | None = None,
    criticality_level: str | None = None,
    status_group: str | None = None,
    risk: str | None = None,
    conversion_eligibility: str | None = None,
    consumption_above_threshold: bool | None = None,
    actionable: bool | None = None,
    has_recommended: bool | None = None,
    adopted_in_sap: bool | None = None,
    value_change: ValueChange | None = None,
    keep_oar_eligible: bool = False,
) -> Select:
    """Every filter here maps to a real, persisted column or a keyed lookup.
    Nothing that would require loading rows into Python to evaluate.

    ``demand_type`` splits the catalogue three ways with no overlap: ``oar``
    (sized from similar materials), ``declining`` (not OAR, and flagged by the
    declining-demand rule in the feature run this recommendation was built
    from) and ``normal`` (everything else). OAR is decided first, so a
    material is never in two.

    ``stock_item`` is ``declining`` and ``normal`` together: everything that is not OAR.
    """
    if status is not None:
        statement = statement.where(Recommendation.status == status)
    if plant is not None:
        statement = statement.where(Recommendation.sap_plant_code == plant)
    if material is not None:
        statement = statement.where(Recommendation.sap_material_number == material)
    if demand_class is not None:
        statement = statement.where(Recommendation.demand_class == demand_class)
    if is_oar is not None:
        statement = statement.where(Recommendation.is_oar == is_oar)
    if confidence is not None:
        statement = statement.where(Recommendation.confidence == confidence)
    if conversion_eligibility is not None:
        statement = statement.where(Recommendation.conversion_eligibility == conversion_eligibility)
    if actionable:
        statement = statement.where(_actionable())
    if adopted_in_sap:
        # Converted: the SAP reconciliation found SAP holding the recommended values (for an OAR material, Min-Max ordering with a
        # minimum and maximum filled in). Approval is not conversion, and a recommendation with no SAP change evidence is not in it.
        statement = statement.where(
            Recommendation.recommendation_id.in_(
                select(SapAdoptionResult.recommendation_id).where(SapAdoptionResult.status == "ADOPTED")
            )
        )
    if has_recommended:
        statement = statement.where(
            or_(
                Recommendation.recommended_rop.is_not(None),
                Recommendation.recommended_safety_stock.is_not(None),
                Recommendation.recommended_max_stock.is_not(None),
            )
        )
    if value_change == "released":
        # The Value change column's own figure (VALUE_CHANGE): positive = the reorder point goes down and capital is
        # released. A row with no figure (NULL) matches neither direction.
        statement = statement.where(VALUE_CHANGE > 0)
    elif value_change == "tied_up":
        statement = statement.where(VALUE_CHANGE < 0)
    elif value_change in STOCK_TO_OAR_MODE:
        # Stock item to OAR views: stock items only. "Eligible" = the newest Min-Max -> OAR run says Convert to OAR (any
        # confidence) and its newest conversion request was not rejected. The same population every card of the Overview
        # then reads, so the working capital, excess, stockout, plant cards and adoption counts speak about the same materials.
        eligible = eligible_for_oar()
        if value_change == "released_oar_only":
            # Only the eligible ones whose conversion would release capital; their own Stock item release is not in it.
            wanted = and_(eligible, oar_release_positive())
        elif value_change == "released_stock_oar":
            # Each material once: an eligible one if converting it would release capital, any other if its own change releases.
            wanted = or_(and_(eligible, oar_release_positive()), and_(not_(eligible), VALUE_CHANGE > 0))
        else:
            # Everything the existing release view has, plus the eligible ones whose conversion would release.
            wanted = or_(VALUE_CHANGE > 0, and_(eligible, oar_release_positive()))
        statement = statement.where(stock_item_row(), wanted)
    if consumption_above_threshold:
        # Issued more than the policy's own count in the policy's trailing window (12 months) -- the threshold
        # stored on the row, not a literal, so it follows the policy. A row with no count (never
        # evaluated) cannot be shown to pass, so the comparison to NULL leaves it out; zero
        # consumption fails for any non-negative threshold.
        statement = statement.where(
            Recommendation.consumption_count_12m > Recommendation.consumption_count_threshold
        )
    if criticality is not None:
        statement = statement.where(Recommendation.criticality == criticality)
    if generated_from is not None:
        statement = statement.where(Recommendation.generated_at >= generated_from)
    if generated_to is not None:
        statement = statement.where(Recommendation.generated_at < generated_to)
    words = search_words(search)
    if words:
        # Free text over the whole catalogue. Every word must be found, in any order, in the
        # material number (stored with its leading zeros, so "8000005029" is found inside it)
        # or in the description; a word may be in either, so "8000005029 plug" works too.
        by_words = select(StagedMaterial.sap_material_number).where(
            and_(
                *(
                    or_(
                        StagedMaterial.sap_material_number.icontains(word, autoescape=True),
                        StagedMaterial.description.icontains(word, autoescape=True),
                    )
                    for word in words
                )
            )
        )
        statement = statement.where(
            or_(
                and_(*(Recommendation.sap_material_number.icontains(word, autoescape=True) for word in words)),
                Recommendation.sap_material_number.in_(by_words),
            )
        )
    if criticality_level is not None:
        if criticality_level == "Low":
            statement = statement.where(
                or_(
                    Recommendation.criticality.is_(None),
                    Recommendation.criticality.not_in(tuple(CRITICALITY_TIERS.values())),
                )
            )
        else:
            statement = statement.where(Recommendation.criticality == CRITICALITY_TIERS[criticality_level])
    if status_group is not None:
        if status_group == "Pending Review":
            # The frontend shows any status it does not recognise as Pending Review too.
            others = tuple(raw for name, raws in STATUS_GROUPS.items() if name != status_group for raw in raws)
            statement = statement.where(Recommendation.status.not_in(others))
        else:
            statement = statement.where(Recommendation.status.in_(STATUS_GROUPS[status_group]))
    if risk is not None:
        # The same CASE the summary groups by. "high" is the merged tier the pages show --
        # critical and high together -- so a High filter agrees with the High badge on every row;
        # "critical" still asks for the CRITICAL tier alone.
        risk_case = _risk_case()
        statement = statement.where(risk_case.in_(("critical", "high")) if risk == "high" else risk_case == risk)
    if demand_type is not None:
        # The boolean column itself: SQL Server has no "IS 1" (see tests/i7/test_overview_real_counts.py).
        not_oar = or_(~Recommendation.is_oar, Recommendation.is_oar.is_(None))
        if demand_type == "oar":
            statement = statement.where(Recommendation.is_oar)
        elif demand_type == "stock_item":
            statement = statement.where(not_oar)
        elif demand_type == "declining":
            statement = statement.where(not_oar, _flagged_declining())
        else:
            statement = statement.where(not_oar, ~_flagged_declining())
    stock_item_population = is_oar is False or demand_type in ("stock_item", "declining", "normal")
    if stock_item_population and not keep_oar_eligible and value_change not in STOCK_TO_OAR_MODE:
        # A material eligible to convert to OAR is not a Stock item recommendation: its value would be released twice (once
        # as a Stock item change, once as the conversion). Its recommended ROP and Max stock are still calculated and stored
        # -- the Min-Max -> OAR page shows them as the alternative -- it is only left out of the Stock item lists and
        # figures. Rejecting the conversion makes it not eligible, so it comes back. The Stock Item to OAR views above
        # are the one place that reads these materials, so they are not narrowed here. ``keep_oar_eligible`` is for the one
        # figure that does not depend on recommendations at all -- High Stockout Risk (stock against consumption and lead
        # time) -- which keeps counting them as it always did.
        statement = statement.where(not_(eligible_for_oar()))
    return statement


def _flagged_declining():
    """This recommendation's material-plant was flagged DECLINING_DEMAND in the
    feature run the recommendation was built from -- read from the evaluation the
    feature build stored, never re-derived here."""
    return exists().where(
        DecliningDemandEvaluation.feature_run_id == Recommendation.feature_run_id,
        DecliningDemandEvaluation.sap_material_number == Recommendation.sap_material_number,
        DecliningDemandEvaluation.sap_plant_code == Recommendation.sap_plant_code,
        DecliningDemandEvaluation.status == "DECLINING_DEMAND",
    )


def _declining_keys_for(session: Session, rows) -> set[tuple[str, str, int]]:
    """``(material, plant, feature_run_id)`` of the page's rows that were flagged.

    One query for the whole page. A database that does not have the evaluation
    table yet (the migration is applied on purpose) simply has no flags, rather
    than failing the list."""
    if not rows:
        return set()
    try:
        # A savepoint, not session.rollback(): this also runs inside a write (a final quarterly report saving its
        # material lists), and a failed read here must undo only itself, never the caller's unsaved work.
        with session.begin_nested():
            found = session.execute(
                select(
                    DecliningDemandEvaluation.sap_material_number,
                    DecliningDemandEvaluation.sap_plant_code,
                    DecliningDemandEvaluation.feature_run_id,
                ).where(
                    DecliningDemandEvaluation.status == "DECLINING_DEMAND",
                    DecliningDemandEvaluation.sap_material_number.in_({row.sap_material_number for row in rows}),
                    DecliningDemandEvaluation.feature_run_id.in_({row.feature_run_id for row in rows}),
                )
            ).all()
    except SQLAlchemyError:
        return set()
    return {(material, plant, run) for material, plant, run in found}


def _demand_type(row, declining_keys: set[tuple[str, str, int]]) -> str:
    """OAR, DECLINING or NORMAL -- the same split the ``type`` filter makes."""
    if row.is_oar:
        return "OAR"
    if (row.sap_material_number, row.sap_plant_code, row.feature_run_id) in declining_keys:
        return "DECLINING"
    return "NORMAL"


def _display_fields_for(session: Session, materials: set[str]) -> dict[str, tuple[str | None, str | None]]:
    """``material -> (description, currency)`` from staging, for one page of rows.

    Neither value is stored on the recommendation row. The description is
    display-only and feeds no calculation, so it is read from
    ``i7_staged_material`` (staged from MAKT, English preferred) rather than
    snapshotted onto every recommendation -- that would be right for
    ``unit_price``, where the value in force at generation time is itself the
    fact being recorded, but a description has no such property. The currency
    travels with the price SAP gave (WAERS, staged alongside the unit price on
    ``i7_staged_material_plant``), so it is read from the same place rather than
    stored a second time. A price is a plant's, so a material's currency is
    shown only when every plant that states one agrees.

    Two ``IN`` queries over the page's materials, never a lookup per row and
    never one query per field. A 200-row page costs two extra queries rather
    than 200. A material absent from staging, or carrying no value for a field,
    maps to ``None`` -- never to a placeholder derived from the material number.
    """
    if not materials:
        return {}
    rows = session.execute(
        select(StagedMaterial.sap_material_number, StagedMaterial.description).where(
            StagedMaterial.sap_material_number.in_(materials)
        )
    ).all()
    # The currency belongs to the plant's price (StagedMaterialPlant), not the material: it is
    # shown only when every plant that states one agrees, never the first one found.
    currencies: dict[str, set[str]] = {}
    for material, currency in session.execute(
        select(StagedMaterialPlant.sap_material_number, StagedMaterialPlant.currency)
        .where(
            StagedMaterialPlant.sap_material_number.in_(materials),
            StagedMaterialPlant.currency.is_not(None),
            StagedMaterialPlant.unit_price.is_not(None),
        )
        .distinct()
    ).all():
        currencies.setdefault(material, set()).add(currency)
    return {
        material: (
            description,
            next(iter(currencies[material])) if len(currencies.get(material, ())) == 1 else None,
        )
        for material, description in rows
    }


def _rejection_reasons_for(session: Session, rows: list[Recommendation]) -> dict[str, str | None]:
    """``recommendation_id -> the comment of its newest REJECT`` in the approval ledger, for the REJECTED rows.

    One ``IN`` query for the whole page, and none at all when nothing on it is rejected. A row rejected before
    anyone wrote a comment maps to ``None``. The ledger is read as written -- never edited -- so a request
    that was rejected, asked for again and rejected once more shows the latest reason, and the earlier one
    stays in ``GET .../approval-history``.
    """
    rejected = {row.recommendation_id for row in rows if row.status == "REJECTED"}
    if not rejected:
        return {}
    reasons: dict[str, str | None] = {}
    for recommendation_id, comment in session.execute(
        select(ApprovalLedgerEntry.recommendation_id, ApprovalLedgerEntry.comment)
        .where(ApprovalLedgerEntry.recommendation_id.in_(rejected), ApprovalLedgerEntry.action == "REJECT")
        .order_by(ApprovalLedgerEntry.timestamp, ApprovalLedgerEntry.id)
    ).all():
        reasons[recommendation_id] = comment
    return reasons


def _current_sap_stock_for(
    session: Session, keys: set[tuple[str, str]]
) -> dict[tuple[str, str], tuple[Decimal | None, Decimal | None, Decimal | None]]:
    """``(material, plant) -> (reorder point, safety stock, max stock)`` as SAP holds them now.

    Read from ``i7_staged_material_plant`` (MARC), not from the neighbour's own I07
    calculation: the similar-materials list shows what is set in SAP today. A neighbour with
    no staged row, or with a value SAP leaves blank, maps to ``None`` -- never to 0.
    """
    if not keys:
        return {}
    rows = session.execute(
        select(
            StagedMaterialPlant.sap_material_number,
            StagedMaterialPlant.sap_plant_code,
            StagedMaterialPlant.current_reorder_point,
            StagedMaterialPlant.current_safety_stock,
            StagedMaterialPlant.current_maximum_stock,
        ).where(StagedMaterialPlant.sap_material_number.in_({material for material, _ in keys}))
    ).all()
    return {
        (material, plant): (rop, safety, maximum)
        for material, plant, rop, safety, maximum in rows
        if (material, plant) in keys
    }


def _latest_only(statement: Select) -> Select:
    """Restrict to the newest ``Recommendation`` row per material-plant.

    A material-plant can have more than one row -- the pipeline regenerating
    under new upstream run ids legitimately produces a second row for the
    same material_number/plant_code (see app/models/i7_recommendation.py's
    uq_i7_recommendation_inputs). Every list/aggregate endpoint here reports
    one figure per material-plant, not one per pipeline run, so counting or
    listing without this filter overstates totals by however many times a
    material-plant has been recomputed -- the same "newest wins" rule
    app/api/i7/deps.py::load_latest_recommendation already applies to the
    single-item endpoint.
    """
    # The highest id per material-plant. ``id`` is an auto-increment, so a later run's row
    # always has a higher id -- the same answer as ranking by ``generated_at DESC, id DESC``
    # (what this used to do with row_number(), which the database planned badly: the
    # unfiltered list took ~55 s and the OAR / Normal filters did not finish in 150 s on
    # the real table). The summary endpoint below has used this form since 2026-09-22.
    latest_ids = (
        select(func.max(Recommendation.id))
        .where(not_superseded())
        .group_by(Recommendation.sap_material_number, Recommendation.sap_plant_code)
    )
    return statement.where(Recommendation.id.in_(latest_ids))


def _latest_in_window(statement: Select, generated_from: datetime | None, generated_to: datetime | None) -> Select:
    """Restrict to the newest ``Recommendation`` row per material-plant generated INSIDE the ``generated_at`` window --
    the quarterly report's rule (``reporting.kpi_definitions.newest_in_period_ids``). Unlike :func:`_latest_only`, a
    row generated after the window does not push a material-plant out of it, so a closed quarter's tables stay put.

    With both bounds (a report quarter) it is that rule exactly, including the recommendations carried forward into
    the quarter (in approval or waiting for SAP, so not regenerated by its run): the report's tables list the same
    material-plants its figures count."""
    if generated_from is not None and generated_to is not None:
        # Imported here: kpi_definitions imports this module.
        from app.initiatives.i7.reporting.kpi_definitions import newest_in_period_ids

        return statement.where(Recommendation.id.in_(newest_in_period_ids(generated_from, generated_to)))
    window = []
    if generated_from is not None:
        window.append(Recommendation.generated_at >= generated_from)
    if generated_to is not None:
        window.append(Recommendation.generated_at < generated_to)
    latest_ids = (
        select(func.max(Recommendation.id))
        .where(not_superseded(), *window)
        .group_by(Recommendation.sap_material_number, Recommendation.sap_plant_code)
    )
    return statement.where(Recommendation.id.in_(latest_ids))


def summaries_for(session: Session, rows: list[Recommendation]) -> list[RecommendationSummary]:
    """The list rows exactly as ``GET /recommendations`` returns them, in ``rows``' order. Also what a final quarterly
    report saves for its material lists, so a saved row and a live one have one shape."""
    # One shared PolicyDocument for the whole page, not one per row -- the
    # policy lookup routing.route_for() does is pure/in-memory (no DB call),
    # so this stays zero extra query cost per the module's own docstring.
    policy = PolicyDocument()
    chains = chain_config.load_chains(session)

    # One batched staging lookup for the whole page -- see _display_fields_for.
    display_fields = _display_fields_for(session, {row.sap_material_number for row in rows})
    declining_keys = _declining_keys_for(session, rows)
    rejection_reasons = _rejection_reasons_for(session, rows)
    consumption = _consumption_12m_for(session, rows)
    return [
        RecommendationSummary.from_model(
            row,
            tuple(role.value for role in routing.route_for(row.is_oar, row.criticality, policy, chains)),
            description=display_fields.get(row.sap_material_number, (None, None))[0],
            currency=display_fields.get(row.sap_material_number, (None, None))[1],
            demand_type=_demand_type(row, declining_keys),
            rejection_reason=rejection_reasons.get(row.recommendation_id),
            consumption_12m=consumption.get((row.sap_material_number, row.sap_plant_code)),
        )
        for row in rows
    ]


def _consumption_12m_for(
    session: Session, rows: list[Recommendation], months: int = consumption_summary.WINDOW_MONTHS
) -> dict[tuple[str, str], ConsumptionWindowInfo]:
    """The Consumption (12M) figures of every row of the page, in one staging query. Empty when there is no usable
    consumption window, so each row says the figures are not available instead of showing a zero."""
    if not rows:
        return {}
    try:
        window_end = consumption_summary.recommendation_window_end(session)
        if window_end is None:
            return {}
        keys = {(row.sap_material_number, row.sap_plant_code) for row in rows}
        return {
            key: ConsumptionWindowInfo.from_window(window)
            for key, window in consumption_summary.window_consumption_for(
                session, keys, window_end=window_end, months=months
            ).items()
        }
    except SQLAlchemyError:
        # The column is a nicety on the list: staged consumption that cannot be read must not take the list down. The
        # rows then say "Not available", the same as when there is no usable consumption window.
        logger.warning("Consumption (12 Month) could not be read; the list is returned without it", exc_info=True)
        return {}


def _portfolio_currency(session: Session) -> str | None:
    """The one currency every priced material is in, or ``None``.

    A portfolio total in mixed currencies has no single true symbol, so it
    reports none rather than the first one found.
    """
    found = session.execute(
        select(StagedMaterialPlant.currency)
        .where(StagedMaterialPlant.currency.is_not(None), StagedMaterialPlant.unit_price.is_not(None))
        .distinct()
        .limit(2)
    ).scalars().all()
    return found[0] if len(found) == 1 else None


@router.get(
    "/recommendations",
    response_model=RecommendationListResponse,
    summary="List I07 recommendations",
    description="Database-paginated, database-filtered. Supports the "
    "persisted fields status, plant, material, demand_class, is_oar, "
    "confidence, criticality and a generated_at date range; a field with no "
    "backing column is not offered as a filter (see docs/i07_api.md).",
)
def list_recommendations(
    session: Annotated[Session, Depends(get_session)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    sort: Annotated[str, Query()] = "generated_at",
    sort_desc: Annotated[
        bool,
        Query(description="Descending order on `sort` (e.g. newest-first on generated_at)."),
    ] = False,
    status: str | None = None,
    plant: str | None = None,
    material: str | None = None,
    demand_class: str | None = None,
    is_oar: bool | None = None,
    confidence: str | None = None,
    criticality: str | None = None,
    generated_from: Annotated[
        datetime | None,
        Query(description="Inclusive lower bound on generated_at -- e.g. a report period's start."),
    ] = None,
    generated_to: Annotated[
        datetime | None,
        Query(description="Exclusive upper bound on generated_at -- e.g. a report period's end, plus one day."),
    ] = None,
    search: Annotated[
        str | None,
        Query(description="Words of a material number or description, matched across every recommendation. Every word must be found, in any order."),
    ] = None,
    criticality_level: Annotated[
        Literal["Critical", "High", "Medium", "Low", "Dormant", "Capital"] | None,
        Query(description="The display level: CRITICAL / IMPACT / INSURANCE; Low is NORMAL, OBSOLETE or no tier."),
    ] = None,
    status_group: Annotated[
        Literal["Pending Review", "In Approval", "Returned", "Approved", "Rejected", "Implemented"] | None,
        Query(description="The status as the table shows it; several backend statuses make up one."),
    ] = None,
    risk: Annotated[
        Literal["critical", "high", "medium", "low"] | None,
        Query(
            description="Stockout risk as the table shows it, derived from status and criticality tier. "
            "'high' includes the critical tier (the pages show them as one High tier); "
            "'critical' selects the critical tier alone."
        ),
    ] = None,
    demand_type: Annotated[
        Literal["oar", "declining", "normal", "stock_item"] | None,
        Query(
            alias="type",
            description="oar: sized from similar materials. declining: not OAR and flagged by the declining-demand rule. normal: everything else. The three never overlap. stock_item: declining and normal together, i.e. everything that is not OAR.",
        ),
    ] = None,
    conversion_eligibility: Annotated[
        Literal["ELIGIBLE", "NOT_ELIGIBLE", "UNKNOWN"] | None,
        Query(description="The OAR -> Min-Max conversion decision. A recommendation with no decision (not OAR) matches none."),
    ] = None,
    consumption_above_threshold: Annotated[
        bool | None,
        Query(
            description="true: only recommendations issued more than the policy's consumption-count "
            "threshold in the policy's trailing window, 12 months (this also drops zero-consumption materials). A "
            "recommendation with no count yet is left out."
        ),
    ] = None,
    actionable: Annotated[
        bool | None,
        Query(
            description="true: only recommendations with something to adopt in SAP -- an OAR one "
            "eligible for the Min-Max conversion, or a stock item whose reorder point, safety stock "
            "or maximum stock differs from SAP's current value. The same set the SAP adoption "
            "counts cover."
        ),
    ] = None,
    has_recommended: Annotated[
        bool | None,
        Query(
            description="true: only recommendations with at least one recommended value (reorder point, "
            "safety stock or maximum stock) -- leaves out those where nothing could be computed."
        ),
    ] = None,
    adopted_in_sap: Annotated[
        bool | None,
        Query(
            description="true: only recommendations SAP now matches (the reconciliation's ADOPTED result) -- for an OAR material, "
            "converted to Min-Max ordering. One with no SAP change evidence yet is left out."
        ),
    ] = None,
    value_change: Annotated[
        ValueChange | None,
        Query(
            description="released: only recommendations whose Value change releases working capital (unit price x "
            "(current ROP - recommended ROP) > 0). tied_up: only those that tie more up (< 0). One with no figure "
            "matches neither. Applied in SQL, so it covers every page. Pair with sort=value_change&sort_desc=true "
            "for the largest amount first."
        ),
    ] = None,
    latest_in_period: Annotated[
        bool,
        Query(
            description="true: the newest recommendation of each material-plant generated WITHIN generated_from / "
            "generated_to (the quarterly report's rule), instead of the newest overall -- a row generated after the "
            "period does not remove a material-plant from it."
        ),
    ] = False,
) -> RecommendationListResponse:
    if sort not in SORT_FIELDS:
        raise bad_request(
            "INVALID_SORT_FIELD",
            f"'{sort}' is not a sortable field.",
            allowed=list(SORT_FIELDS),
        )

    # Narrow first: filter, count, sort and page on the id alone. A recommendation row carries
    # long text columns (rationale, factors, trace); counting and sorting thousands of those
    # wide rows to return one page of 50 is what made this endpoint take minutes. Only the
    # page's own rows are loaded in full, below.
    # A report quarter (both bounds, latest_in_period): the quarter's population decides membership, including the
    # recommendations carried forward into it, which were generated before it -- so the bounds are not also applied
    # as a plain generated_at filter here (that would drop exactly those rows).
    report_quarter = latest_in_period and generated_from is not None and generated_to is not None
    filtered = (
        _apply_filters(
            select(Recommendation.id),
            status=status,
            plant=plant,
            material=material,
            demand_class=demand_class,
            is_oar=is_oar,
            confidence=confidence,
            criticality=criticality,
            generated_from=None if report_quarter else generated_from,
            generated_to=None if report_quarter else generated_to,
            demand_type=demand_type,
            search=search,
            criticality_level=criticality_level,
            status_group=status_group,
            risk=risk,
            conversion_eligibility=conversion_eligibility,
            consumption_above_threshold=consumption_above_threshold,
            actionable=actionable,
            has_recommended=has_recommended,
            adopted_in_sap=adopted_in_sap,
            value_change=value_change,
        ).where(_listed_in_app(include_cold_start=value_change in STOCK_TO_OAR_MODE))
    )
    base = (
        _latest_in_window(filtered, generated_from, generated_to)
        if latest_in_period
        else _latest_only(filtered)
    )

    total = session.execute(
        select(func.count()).select_from(base.subquery())
    ).scalar_one()

    # A secondary, always-present tiebreaker column keeps ordering
    # deterministic when the sort field has duplicate values -- otherwise two
    # rows with the same status could swap position between page 1 and page 2.
    # The tiebreaker follows the same direction as the primary sort so a
    # descending page and an ascending page never interleave the same tied
    # group differently.
    sort_column = SORT_FIELDS[sort]
    if sort == "value_change":
        # Decreases first, biggest first; then increases, biggest first; then no change; then no figure.
        # ``sort_desc`` is the direction the table asks for; ascending is the exact reverse.
        order = (
            (VALUE_CHANGE_GROUP, VALUE_CHANGE_SIZE.desc(), Recommendation.id.desc())
            if sort_desc
            else (VALUE_CHANGE_GROUP.desc(), VALUE_CHANGE_SIZE, Recommendation.id)
        )
    else:
        order = (sort_column.desc(), Recommendation.id.desc()) if sort_desc else (sort_column, Recommendation.id)
    page_ids = session.execute(
        base.order_by(*order).offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    loaded = (
        {row.id: row for row in session.execute(select(Recommendation).where(Recommendation.id.in_(page_ids))).scalars()}
        if page_ids
        else {}
    )
    rows = [loaded[row_id] for row_id in page_ids if row_id in loaded]

    return RecommendationListResponse(
        items=summaries_for(session, rows),
        total=total,
        page=page,
        page_size=page_size,
    )


EXPORT_CHUNK_SIZE = 500
_CRITICALITY_LEVELS = {tier: level for level, tier in CRITICALITY_TIERS.items()}
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get(
    "/recommendations/export",
    summary="Export the recommendations the list would show, as an Excel workbook",
    description="Takes the same filters as the list endpoint and returns every matching recommendation "
    "(no paging) as an .xlsx workbook, newest first, one row per material-plant: material, SAP's current "
    "reorder point / safety stock / max stock, the recommended three, the criticality, whether the Overview's "
    "Working Capital card counts it (Yes, or No with the reason) and the reason. With "
    "no filters it is every recommendation that has at least one recommended value. Registered before "
    "/{recommendation_id} so 'export' is never read as an id.",
    response_class=Response,
)
def export_recommendations(
    session: Annotated[Session, Depends(get_session)],
    status: str | None = None,
    plant: str | None = None,
    material: str | None = None,
    demand_class: str | None = None,
    is_oar: bool | None = None,
    confidence: str | None = None,
    criticality: str | None = None,
    generated_from: datetime | None = None,
    generated_to: datetime | None = None,
    search: str | None = None,
    criticality_level: Literal["Critical", "High", "Medium", "Low", "Dormant", "Capital"] | None = None,
    status_group: Literal["Pending Review", "In Approval", "Returned", "Approved", "Rejected", "Implemented"] | None = None,
    risk: Literal["critical", "high", "medium", "low"] | None = None,
    demand_type: Annotated[Literal["oar", "declining", "normal", "stock_item"] | None, Query(alias="type")] = None,
    conversion_eligibility: Literal["ELIGIBLE", "NOT_ELIGIBLE", "UNKNOWN"] | None = None,
    consumption_above_threshold: bool | None = None,
    actionable: bool | None = None,
    has_recommended: bool | None = None,
    adopted_in_sap: bool | None = None,
    value_change: ValueChange | None = None,
    consumption_months: Annotated[
        Literal[6, 12, 24],
        Query(description="The window of the Consumption column in the file, in months (6, 12 or 24)."),
    ] = 12,
) -> Response:
    # The same narrowing as the list, so the file is exactly the rows the table's filters select
    # (all pages of them), in the table's default order: newest first.
    base = _latest_only(
        _apply_filters(
            select(Recommendation.id),
            status=status,
            plant=plant,
            material=material,
            demand_class=demand_class,
            is_oar=is_oar,
            confidence=confidence,
            criticality=criticality,
            generated_from=generated_from,
            generated_to=generated_to,
            demand_type=demand_type,
            search=search,
            criticality_level=criticality_level,
            status_group=status_group,
            risk=risk,
            conversion_eligibility=conversion_eligibility,
            consumption_above_threshold=consumption_above_threshold,
            actionable=actionable,
            has_recommended=has_recommended,
            adopted_in_sap=adopted_in_sap,
            value_change=value_change,
        ).where(_listed_in_app(include_cold_start=value_change in STOCK_TO_OAR_MODE))
    )
    ids = session.execute(base.order_by(Recommendation.generated_at.desc(), Recommendation.id.desc())).scalars().all()
    # The Stock item view gets the Stock item layout; the OAR view (and an unfiltered export, which can hold both
    # kinds) gets the conversion layout, which adds Conversion Eligibility and Confidence.
    stock_item_only = demand_type in STOCK_ITEM_VIEW_TYPES or is_oar is False
    columns = recommendations_export.STOCK_ITEM_COLUMNS if stock_item_only else recommendations_export.OAR_COLUMNS
    columns = recommendations_export.with_consumption_window(columns, consumption_months)

    workbook = recommendations_export.build_recommendations_workbook(
        export_rows_for(session, ids, consumption_months), columns
    )
    view = "stock-item" if stock_item_only else ("oar-to-stock-item" if demand_type == "oar" or is_oar else "all")
    return Response(
        content=workbook.getvalue(),
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="i7-recommendations-{view}-{date.today().isoformat()}.xlsx"'},
    )


def export_rows_for(session: Session, ids: list[int], consumption_months: int = 12):
    """The Excel export's rows for the recommendations ``ids``, in that order, keyed by column name -- the
    Recommendations page's export and the quarterly report's Recommendations sheets share them."""
    counted_rule = counted_in_working_capital(load_active(session))
    # Rows carry long text (the reason), so they are loaded a chunk at a time, never all at once.
    for start in range(0, len(ids), EXPORT_CHUNK_SIZE):
        chunk_ids = ids[start : start + EXPORT_CHUNK_SIZE]
        loaded = {
            row.id: row
            for row in session.execute(select(Recommendation).where(Recommendation.id.in_(chunk_ids))).scalars()
        }
        descriptions = _display_fields_for(session, {row.sap_material_number for row in loaded.values()})
        # Whether the Working Capital card counts each row (the card's own rule) and the Value change the list
        # shows (VALUE_CHANGE), both evaluated in SQL so the file and the page cannot disagree.
        counted: dict[int, bool] = {}
        value_changes: dict[int, Decimal | None] = {}
        for row_id, flag, value_change in session.execute(
            select(Recommendation.id, case((counted_rule, 1), else_=0), VALUE_CHANGE).where(
                Recommendation.id.in_(chunk_ids)
            )
        ):
            counted[row_id] = bool(flag)
            value_changes[row_id] = value_change
        plant_fields = {
            (material_number, plant_code): (currency, mrp_type)
            for material_number, plant_code, currency, mrp_type in session.execute(
                select(
                    StagedMaterialPlant.sap_material_number,
                    StagedMaterialPlant.sap_plant_code,
                    StagedMaterialPlant.currency,
                    StagedMaterialPlant.mrp_type,
                ).where(StagedMaterialPlant.sap_material_number.in_(sorted({row.sap_material_number for row in loaded.values()})))
            )
        }
        consumption = _consumption_12m_for(session, list(loaded.values()), consumption_months)
        for row_id in chunk_ids:
            row = loaded.get(row_id)
            if row is None:
                continue
            currency, mrp_type = plant_fields.get((row.sap_material_number, row.sap_plant_code), (None, None))
            why_not = None
            if not counted.get(row_id, False):
                why_not = why_not_counted(
                    unit_price=row.unit_price,
                    currency=currency,
                    current_rop=row.current_rop,
                    recommended_rop=row.recommended_rop,
                    conversion_eligibility=row.conversion_eligibility,
                    status=row.status,
                    manually_converted=row.manually_converted,
                )
            yield export_row(
                row,
                description=descriptions.get(row.sap_material_number, (None, None))[0],
                mrp_type=mrp_type,
                currency=currency,
                value_change=value_changes.get(row_id),
                counted=counted_label(counted.get(row_id, False), why_not),
                consumption=(
                    found.quantity if (found := consumption.get((row.sap_material_number, row.sap_plant_code))) else None
                ),
                consumption_unit=(
                    found.unit_of_measure if (found := consumption.get((row.sap_material_number, row.sap_plant_code))) else None
                ),
                consumption_months=consumption_months,
            )


#: The Recommendations page ``type`` values whose rows are all stock items (the Stock item view and its demand groups).
STOCK_ITEM_VIEW_TYPES = frozenset({"stock_item", "normal", "declining"})


def export_reason(row: Recommendation) -> str | None:
    """The Reason cell: what the page shows as the recommendation's reason.

    A stock item: its rationale (the written one, or the recorded factors when there is none). An OAR material: the
    review panel's "Move from OAR to Min-Max" Reason -- the conversion verdict's explanation, then the rationale.
    """
    rationale = row.rationale_text or row.factors_text
    if not row.is_oar:
        return rationale
    parts = [part.strip() for part in (row.conversion_detail, rationale) if part and part.strip()]
    return "\n".join(parts) or None


def export_row(
    row: Recommendation,
    *,
    description: str | None,
    mrp_type: str | None,
    currency: str | None,
    value_change: Decimal | None,
    counted: str,
    consumption: Decimal | None = None,
    consumption_unit: str | None = None,
    consumption_months: int = 12,
) -> dict[str, object]:
    """One Excel row, keyed by ``recommendations_export`` column name. A quantity with no value stays None."""
    columns = recommendations_export
    return {
        columns.MATERIAL: row.sap_material_number,
        columns.DESCRIPTION: description,
        columns.PLANT: row.sap_plant_code,
        columns.MRP_TYPE: mrp_type,
        columns.CRITICALITY: _CRITICALITY_LEVELS.get(row.criticality or "", "Low"),
        # Units used in the latest 12 months (net of reversals), the page's Consumption (12 Month) column; None when
        # there is no usable consumption window.
        columns.consumption_column(consumption_months): consumption,
        columns.CONSUMPTION_UNIT: consumption_unit,
        columns.RECOMMENDATION_TYPE: columns.TYPE_OAR_TO_STOCK_ITEM if row.is_oar else columns.TYPE_STOCK_ITEM,
        # Only an OAR material has a conversion verdict and a confidence; a stock item leaves both empty.
        columns.CONVERSION_ELIGIBILITY: columns.eligibility_label(row.conversion_eligibility) if row.is_oar else None,
        columns.CONFIDENCE: columns.confidence_label(row.confidence) if row.is_oar else None,
        columns.CURRENT_ROP: row.current_rop,
        columns.CURRENT_MAX: row.current_max_stock,
        columns.RECOMMENDED_ROP: row.recommended_rop,
        columns.RECOMMENDED_MAX: row.recommended_max_stock,
        columns.UNIT_PRICE: row.unit_price,
        columns.CURRENCY: currency,
        # value_change is the list's figure (positive = released); the cell shows the change in stock value.
        columns.VALUE_CHANGE: columns.value_change_cell(value_change),
        columns.VALUE_CHANGE_TYPE: columns.value_change_type(value_change),
        columns.REASON: export_reason(row),
        columns.COUNTED: counted,
    }


@router.get(
    "/recommendations/summary",
    response_model=RecommendationSummaryStats,
    summary="Portfolio-wide recommendation aggregates",
    description="COUNT/SUM aggregates over every recommendation matching the "
    "same filters as the list endpoint (status, plant, material, "
    "demand_class, is_oar, confidence, criticality) -- for dashboards/KPI "
    "cards that need a whole-portfolio figure, not one page of rows. "
    "Registered before /{recommendation_id} so 'summary' is never read as an "
    "id.",
)
def get_recommendation_summary(
    session: Annotated[Session, Depends(get_session)],
    status: str | None = None,
    plant: str | None = None,
    material: str | None = None,
    demand_class: str | None = None,
    is_oar: bool | None = None,
    confidence: str | None = None,
    criticality: str | None = None,
    criticality_level: Annotated[
        Literal["Low", "Medium", "High", "Critical"] | None,
        Query(description="The page's display level; Low is every material that is not CRITICAL, IMPACT or INSURANCE."),
    ] = None,
    value_change: Annotated[
        ValueChange | None,
        Query(
            description="released / tied_up: only recommendations whose Value change releases working capital "
            "(ROP goes down) or ties more up (ROP goes up) -- the same filter the list takes."
        ),
    ] = None,
) -> RecommendationSummaryStats:
    # Performance (2026-09-22): _latest_only(base) wraps a row_number() OVER
    # (...) window function computed across the WHOLE table. Reusing the
    # `base` Select object across ~12 separate aggregate queries below does
    # NOT share that computation between them -- each session.execute() call
    # re-plans and re-runs the window function from scratch, independently.
    # Measured on the real 113k-row table: ~2.2s per re-run x 12+ queries =
    # this endpoint took over 60s.
    #
    # Fix: GROUP BY sap_material_number, sap_plant_code, MAX(id) is the same
    # "latest row per material-plant" answer as the row_number() rank (id is
    # autoincrement, so MAX(id) agrees with _latest_only's
    # generated_at DESC, id DESC ordering), computed as ONE subquery kept in
    # SQL and reused across every aggregate below via a JOIN -- never
    # materialised into a Python list (an id.in_([...]) over 113k ids was
    # tried first and hit Postgres's 65535-bind-parameter limit outright).
    # Measured: ~0.3s once, join cost is then part of each aggregate's own
    # (already fast) query plan -- roughly a 10x+ reduction, and no
    # parameter-count ceiling to hit as the table grows.
    latest_per_material_plant = (
        select(func.max(Recommendation.id).label("id"))
        .where(not_superseded())
        .group_by(Recommendation.sap_material_number, Recommendation.sap_plant_code)
        .subquery()
    )

    def _scope(statement: Select, *, keep_oar_eligible: bool = False) -> Select:
        return _apply_filters(
            statement.join(
                latest_per_material_plant,
                latest_per_material_plant.c.id == Recommendation.id,
            ),
            status=status,
            plant=plant,
            material=material,
            demand_class=demand_class,
            is_oar=is_oar,
            confidence=confidence,
            criticality=criticality,
            criticality_level=criticality_level,
            value_change=value_change,
            generated_from=None,
            generated_to=None,
            keep_oar_eligible=keep_oar_eligible,
        ).where(_listed_in_app(include_cold_start=value_change in STOCK_TO_OAR_MODE))

    base = _scope(select(Recommendation))

    total = session.execute(select(func.count()).select_from(base.subquery())).scalar_one()

    by_status = session.execute(
        base.with_only_columns(Recommendation.status, func.count())
        .group_by(Recommendation.status)
    ).all()

    by_criticality = session.execute(
        base.with_only_columns(Recommendation.criticality, func.count())
        .group_by(Recommendation.criticality)
    ).all()

    by_circuit = session.execute(
        base.with_only_columns(Recommendation.circuit, func.count())
        .group_by(Recommendation.circuit)
    ).all()

    # Mirrors the frontend's own deriveRisk() (services/i7-api.ts) exactly, in
    # SQL, over the whole filtered set rather than one fetched page -- see
    # RiskCount's docstring. OPEN_STATUSES here must stay the exact backend-
    # status set whose STATUS_MAP display reduction is "Pending Review" /
    # "In Approval" / "Returned" on the frontend.
    risk_case = _risk_case()
    # Grouped over a subquery column, not the CASE itself: SQL Server binds the
    # CASE's literals as fresh parameters in GROUP BY and then refuses to treat
    # the two copies as the same expression.
    risk_rows = base.with_only_columns(risk_case.label("risk")).subquery()
    by_risk = session.execute(
        select(risk_rows.c.risk, func.count()).group_by(risk_rows.c.risk)
    ).all()

    # Ordered by plant code so a filter dropdown built from this is stable
    # between requests rather than reordering as counts shift.
    by_plant = session.execute(
        base.with_only_columns(Recommendation.sap_plant_code, func.count())
        .group_by(Recommendation.sap_plant_code)
        .order_by(Recommendation.sap_plant_code)
    ).all()

    oar_count = session.execute(
        select(func.count()).select_from(
            base.where(Recommendation.is_oar).subquery()
        )
    ).scalar_one()
    normal_count = session.execute(
        select(func.count()).select_from(
            base.where(~Recommendation.is_oar).subquery()
        )
    ).scalar_one()

    status_counts = {row[0]: row[1] for row in by_status}
    awaiting_approval_count = status_counts.get("PENDING_APPROVAL", 0) + status_counts.get(
        "HELD", 0
    )
    ready_for_review_count = status_counts.get("READY_FOR_REVIEW", 0)
    # The same rule the Recommendations list's ``actionable=true`` and every SAP adoption count use, so the Pipeline's Ready for Review
    # figure and the list under it count the same material-plants. The total above stays available beside it.
    ready_for_review_actionable_count = session.execute(
        select(func.count()).select_from(
            base.where(Recommendation.status == "READY_FOR_REVIEW", _actionable()).subquery()
        )
    ).scalar_one()
    not_evaluable_count = status_counts.get("NOT_EVALUABLE", 0)

    net_value_row = session.execute(
        base.with_only_columns(
            func.sum(
                Recommendation.unit_price
                * (Recommendation.current_safety_stock - Recommendation.recommended_safety_stock)
            )
        ).where(
            Recommendation.unit_price.isnot(None),
            Recommendation.current_safety_stock.isnot(None),
            Recommendation.recommended_safety_stock.isnot(None),
        )
    ).scalar()

    # The Overview's Working Capital Impact: the reorder point, not the safety stock. Same sign and
    # the same "priced, current and recommended all present" rule as above, so a row missing any of
    # the three is left out of the sum rather than read as zero.
    #
    # The formula is the saved one when somebody edited it (Inventory Planning > KPI formulas), else the
    # rule above. A formula that cannot be worked out for a row (a missing input, a division by zero)
    # gives NULL, which SUM leaves out -- the same "left out, not read as zero" as the IS NOT NULL list.
    #
    # One shared calculation with the Quarterly Report (kpi_formulas.working_capital): MBEW price and
    # currency, ZAR (and NAD at 1:1) only, stated in ZAR with how many material-plants it covers.
    formulas = load_active(session)
    stock_to_oar = STOCK_TO_OAR_MODE.get(value_change or "")
    if stock_to_oar is None and is_oar is None:
        # "All" (OAR + Stock item together): a stock item that is eligible to convert to OAR is counted once, as a Convert to
        # OAR material -- at the release its conversion would give -- not as a Stock item. A Stock item or OAR request keeps
        # its own calculation.
        stock_to_oar = "replace"
    capital = working_capital_impact(session, base, formulas, stock_to_oar=stock_to_oar)
    net_rop_value_row = capital.amount

    # --- High Stockout Risk: stock on hand < average daily consumption x lead time --
    # Every Fast and Slow moving material-plant in the usage table, recommended or not, with the
    # usage read as of the configured anchor date -- see app.initiatives.i7.stockout_risk for the
    # rule and for how a missing or invalid figure is Insufficient Data, not safe.
    #
    # Its population is the usage table, not the recommendations, so a Stock item filter must not shrink it by the
    # materials that can convert to OAR: they keep counting here as they always did.
    stockout_risk = stockout_risk_counts(
        session,
        _scope(select(Recommendation), keep_oar_eligible=True),
        plant=plant,
        material=material,
        demand_class=demand_class,
        criticality=criticality,
        criticality_level=criticality_level,
        status=status,
        is_oar=is_oar,
        confidence=confidence,
        formulas=formulas,
    )

    # --- Excess Inventory Candidates: current Max Stock > recommended ------
    # I07-derived proxy (2026-09-22): by default any positive gap counts, no minimum
    # margin -- see RecommendationSummaryStats.excess_inventory_candidates_count. The condition and the
    # value are the saved formulas when somebody edited them; a comparison that is unknown (a missing
    # level) is not true, so the row is not a candidate.
    excess_base = base.where(excess_condition_sql(formulas))
    excess_inventory_count = session.execute(
        select(func.count()).select_from(excess_base.subquery())
    ).scalar_one()
    excess_value = excess_value_sql(formulas)
    excess_opportunity_row = session.execute(
        excess_base.with_only_columns(func.sum(excess_value)).where(excess_value.is_not(None))
    ).scalar()

    return RecommendationSummaryStats(
        total=total,
        by_status=[StatusCount(status=s, count=c) for s, c in by_status],
        by_criticality=[CriticalityCount(criticality=cr, count=c) for cr, c in by_criticality],
        by_circuit=[CircuitCount(circuit=ci, count=c) for ci, c in by_circuit],
        by_risk=[RiskCount(risk=r, count=c) for r, c in by_risk],
        by_plant=[PlantCount(plant=p, count=c) for p, c in by_plant],
        oar_count=oar_count,
        normal_count=normal_count,
        awaiting_approval_count=awaiting_approval_count,
        ready_for_review_count=ready_for_review_count,
        ready_for_review_actionable_count=ready_for_review_actionable_count,
        not_evaluable_count=not_evaluable_count,
        currency=_portfolio_currency(session),
        net_safety_stock_value_impact=net_value_row,
        net_rop_value_impact=net_rop_value_row,
        working_capital_currency=capital.currency,
        working_capital_included_count=capital.included_count,
        working_capital_excluded_count=capital.excluded_count,
        working_capital_overlap_count=capital.overlap_count,
        critical_stockout_risk_count=stockout_risk.at_risk,
        stockout_risk_evaluated_count=stockout_risk.evaluated,
        stockout_risk_insufficient_data_count=stockout_risk.insufficient_data,
        stockout_risk_as_of=stockout_risk.as_of,
        excess_inventory_candidates_count=excess_inventory_count,
        excess_inventory_opportunity=excess_opportunity_row,
    )


@router.get(
    "/recommendations/{recommendation_id}",
    response_model=RecommendationDetail,
    summary="Get one recommendation",
    responses={404: {"description": "Recommendation not found"}},
)
def get_recommendation(
    recommendation_id: str, session: Annotated[Session, Depends(get_session)]
) -> RecommendationDetail:
    row = load_latest_recommendation(session, recommendation_id)
    # Complete, netted and floored monthly series (see the service for the rules); the
    # staged rows read directly gave only the months with movements.
    history = monthly_consumption_history(session, row.sap_material_number, row.sap_plant_code)
    # The issue transactions of each month, for the chart's Issues row: one query over the same months.
    key = (row.sap_material_number, row.sap_plant_code)
    issues = (
        consumption_summary.monthly_issue_counts(
            consumption_summary.fetch_staged_months(session, [key], up_to=history[-1][0]).get(key, ())
        )
        if history
        else {}
    )
    consumption_history = tuple(
        ConsumptionHistoryEntry(period=period, quantity=quantity, issue_count=issues.get(period, 0))
        for period, quantity in history
    )
    display_fields = _display_fields_for(session, {row.sap_material_number}).get(
        row.sap_material_number, (None, None)
    )
    return RecommendationDetail.from_model(
        row,
        consumption_history=consumption_history,
        description=display_fields[0],
        currency=display_fields[1],
        rejection_reason=_rejection_reasons_for(session, [row]).get(row.recommendation_id),
    )


@router.get(
    "/recommendations/{recommendation_id}/trace",
    response_model=RecommendationTrace,
    summary="Get the calculation trace",
    description="The Phase 7 explanation trace exactly as generated -- never "
    "recomputed. For a blocked recommendation this shows where and why "
    "calculation stopped; for an OAR recommendation with similarity evidence "
    "but no weighted estimate, the neighbour count, confidence and estimate "
    "blocking reason are preserved rather than discarded.",
    responses={404: {"description": "Recommendation not found"}},
)
def get_recommendation_trace(
    recommendation_id: str, session: Annotated[Session, Depends(get_session)]
) -> RecommendationTrace:
    row = load_latest_recommendation(session, recommendation_id)
    return RecommendationTrace.from_model(row)


@router.get(
    "/recommendations/{recommendation_id}/forecast-history",
    response_model=ForecastHistoryResponse,
    summary="Champion model's predicted-vs-actual history",
    description="Real rolling-origin predictions from the CHAMPION model's "
    "own backtest (i7_forecast_backtest_path, added 2026-09-22), for the "
    "Forecast vs Actual Demand chart -- never a client-side approximation. "
    "points is empty, never fabricated, when no forecast run since the "
    "table shipped has produced paths for this material-plant.",
    responses={404: {"description": "Recommendation not found"}},
)
def get_recommendation_forecast_history(
    recommendation_id: str, session: Annotated[Session, Depends(get_session)]
) -> ForecastHistoryResponse:
    row = load_latest_recommendation(session, recommendation_id)

    latest_run_with_paths = session.execute(
        select(ForecastBacktestPath.forecast_run_id)
        .where(
            ForecastBacktestPath.sap_material_number == row.sap_material_number,
            ForecastBacktestPath.sap_plant_code == row.sap_plant_code,
        )
        .order_by(ForecastBacktestPath.forecast_run_id.desc())
        .limit(1)
    ).scalar_one_or_none()

    if latest_run_with_paths is None:
        return ForecastHistoryResponse(
            sap_material_number=row.sap_material_number,
            sap_plant_code=row.sap_plant_code,
            model_name=None,
            points=(),
        )

    path_rows = session.execute(
        select(
            ForecastBacktestPath.model_name,
            ForecastBacktestPath.forecast_period,
            ForecastBacktestPath.predicted,
            ForecastBacktestPath.actual,
        )
        .where(
            ForecastBacktestPath.sap_material_number == row.sap_material_number,
            ForecastBacktestPath.sap_plant_code == row.sap_plant_code,
            ForecastBacktestPath.forecast_run_id == latest_run_with_paths,
        )
        .order_by(ForecastBacktestPath.forecast_period)
    ).all()

    return ForecastHistoryResponse(
        sap_material_number=row.sap_material_number,
        sap_plant_code=row.sap_plant_code,
        model_name=path_rows[0].model_name if path_rows else None,
        points=tuple(
            ForecastHistoryPoint(
                forecast_period=r.forecast_period, predicted=r.predicted, actual=r.actual
            )
            for r in path_rows
        ),
    )


SIMILAR_MATERIALS_LIMIT = 10
"""How many neighbours the detail shows -- the engine's usual top_k."""


@router.get(
    "/recommendations/{recommendation_id}/similar-materials",
    response_model=SimilarMaterialsResponse,
    summary="The most similar materials an OAR recommendation was sized from",
    description="The neighbours the OAR similarity engine stored for this "
    "recommendation's own run (i7_oar_neighbour), best first, up to ten -- never "
    "re-ranked or recomputed. neighbours is empty, never fabricated, when the "
    "recommendation has no OAR run or the run kept no neighbours.",
    responses={404: {"description": "Recommendation not found"}},
)
def get_recommendation_similar_materials(
    recommendation_id: str, session: Annotated[Session, Depends(get_session)]
) -> SimilarMaterialsResponse:
    return _similar_materials_response(session, load_latest_recommendation(session, recommendation_id))


def _similar_materials_response(session: Session, row: Recommendation) -> SimilarMaterialsResponse:
    neighbours: list[OarNeighbour] = []
    if row.oar_run_id is not None:
        neighbours = list(
            session.execute(
                select(OarNeighbour)
                .where(
                    OarNeighbour.oar_run_id == row.oar_run_id,
                    OarNeighbour.sap_material_number == row.sap_material_number,
                    OarNeighbour.sap_plant_code == row.sap_plant_code,
                )
                .order_by(OarNeighbour.rank)
                .limit(SIMILAR_MATERIALS_LIMIT)
            ).scalars()
        )

    removed = list(
        session.execute(
            select(OarDonorExclusion)
            .where(
                OarDonorExclusion.sap_material_number == row.sap_material_number,
                OarDonorExclusion.sap_plant_code == row.sap_plant_code,
                OarDonorExclusion.active_slot == OarDonorExclusion.ACTIVE_SLOT,
            )
            .order_by(OarDonorExclusion.id.desc())
        ).scalars()
    )
    # The run stores every top-K similar material, including any a user removed; the removed ones are shown
    # apart, below, and the rest are numbered 1..n in the order the run ranked them.
    removed_keys = {(e.donor_material, e.donor_plant) for e in removed}
    neighbours = [n for n in neighbours if (n.neighbour_material, n.neighbour_plant) not in removed_keys]
    descriptions = _display_fields_for(
        session, {n.neighbour_material for n in neighbours} | {e.donor_material for e in removed}
    )
    current_stock = _current_sap_stock_for(session, {(n.neighbour_material, n.neighbour_plant) for n in neighbours})
    no_stock = (None, None, None)
    blocked = oar_exclusions.edit_block_reason(row)
    return SimilarMaterialsResponse(
        sap_material_number=row.sap_material_number,
        sap_plant_code=row.sap_plant_code,
        excluded=tuple(
            ExcludedSimilarMaterial(
                material=e.donor_material,
                plant=e.donor_plant,
                description=descriptions.get(e.donor_material, (None, None))[0],
                similarity=e.donor_similarity,
                rank=e.donor_rank,
                reason=e.reason,
                excluded_by=e.created_by,
                excluded_at=e.created_at,
            )
            for e in removed
        ),
        can_edit=blocked is None,
        edit_blocked_reason=blocked,
        minimum_neighbours=PolicyDocument().similarity.minimum_neighbours,
        neighbours=tuple(
            SimilarMaterial(
                rank=position,
                material=n.neighbour_material,
                plant=n.neighbour_plant,
                description=descriptions.get(n.neighbour_material, (None, None))[0],
                similarity=n.combined_similarity,
                criticality=n.criticality,
                history_months=n.history_months,
                safety_stock=n.safety_stock,
                rop=n.rop,
                max_stock=n.max_stock,
                current_rop=current_stock.get((n.neighbour_material, n.neighbour_plant), no_stock)[0],
                current_safety_stock=current_stock.get((n.neighbour_material, n.neighbour_plant), no_stock)[1],
                current_max_stock=current_stock.get((n.neighbour_material, n.neighbour_plant), no_stock)[2],
                contributed=n.inventory_eligible,
            )
            for position, n in enumerate(neighbours, start=1)
        ),
    )


def _change_response(session: Session, row: Recommendation) -> SimilarMaterialsChangeResponse:
    session.refresh(row)
    return SimilarMaterialsChangeResponse(
        recommendation_id=row.recommendation_id,
        status=row.status,
        current_version=row.current_version,
        oar_estimate_status=row.oar_estimate_status,
        oar_neighbour_count=row.oar_neighbour_count,
        recommended_safety_stock=row.recommended_safety_stock,
        recommended_rop=row.recommended_rop,
        recommended_max_stock=row.recommended_max_stock,
        similar_materials=_similar_materials_response(session, row),
    )


def _refused(exc: oar_exclusions.OarExclusionError) -> ApiError:
    return ApiError(exc.status_code, exc.code, exc.message, exc.details)


_EXCLUSION_ERRORS = {
    404: {"description": "Recommendation, similar material or exclusion not found"},
    409: {
        "description": "Not editable in this approval state, would leave too few similar materials, "
        "already excluded, or the OAR run was made under a different policy"
    },
}


@router.post(
    "/recommendations/{recommendation_id}/similar-materials/exclusions",
    response_model=SimilarMaterialsChangeResponse,
    summary="Remove a similar material from this recommendation's material",
    description="Stops one similar material being counted for THIS material and plant, now and in every "
    "later OAR run. Nothing takes its place: the recommendation's reorder point, safety stock and max "
    "stock are recalculated by the unchanged estimator from the similar materials that remain. Only "
    "while the recommendation is READY_FOR_REVIEW or SENT_BACK (409 otherwise). Refused with 409, saving "
    "nothing, if fewer than the required number would remain. The user is taken from the request "
    "identity, not the body; see app/api/i7/actor.py for what that does and does not prove.",
    responses=_EXCLUSION_ERRORS,
)
def exclude_similar_material(
    recommendation_id: str,
    body: ExcludeSimilarMaterialRequest,
    session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(get_i7_actor)],
) -> SimilarMaterialsChangeResponse:
    row = load_latest_recommendation(session, recommendation_id)
    try:
        oar_exclusions.exclude_donor(
            session,
            row,
            body.donor_material,
            body.donor_plant,
            actor_id=actor.id,
            reason=body.reason,
        )
    except oar_exclusions.OarExclusionError as exc:
        raise _refused(exc) from exc
    return _change_response(session, row)


@router.post(
    "/recommendations/{recommendation_id}/similar-materials/exclusions/restore",
    response_model=SimilarMaterialsChangeResponse,
    summary="Restore a similar material that was removed",
    description="Counts the similar material again, at the rank and score the run gave it, and recalculates "
    "the figures from every similar material that is not removed. A POST, not a DELETE: the API has no "
    "DELETE by design, and the exclusion record is kept anyway, marked restored with who and when. Same "
    "approval states and same refusals as removing.",
    responses=_EXCLUSION_ERRORS,
)
def restore_similar_material(
    recommendation_id: str,
    body: RestoreSimilarMaterialRequest,
    session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(get_i7_actor)],
) -> SimilarMaterialsChangeResponse:
    row = load_latest_recommendation(session, recommendation_id)
    try:
        oar_exclusions.restore_donor(session, row, body.donor_material, body.donor_plant, actor_id=actor.id)
    except oar_exclusions.OarExclusionError as exc:
        raise _refused(exc) from exc
    return _change_response(session, row)


@router.get(
    "/forecast-vs-actual",
    response_model=ForecastHistoryAggregateResponse,
    summary="Portfolio Forecast vs Actual Demand, from the champion backtests",
    description="For the Overview's Forecast vs Actual Demand chart: per month, the "
    "SUM of the champion models' one-step-ahead predictions and of what was "
    "actually used, across every material-plant that has a persisted backtest "
    "path in the latest succeeded forecast run (optionally one plant). Real model "
    "output, never a client-side approximation. Material-plants with no backtest "
    "-- cold start, and those on the declining-demand TSB path, which is not "
    "backtested by design -- are not in the sums; materials_in_scope_count against "
    "materials_with_history_count says how many. Quantities are summed in each "
    "material's own unit of measure.",
)
def get_forecast_vs_actual(
    session: Annotated[Session, Depends(get_session)],
    plant: Annotated[str | None, Query(description="One SAP plant code; omit for every plant.")] = None,
    months: Annotated[int, Query(ge=1, le=60, description="How many of the latest months to return.")] = 12,
) -> ForecastHistoryAggregateResponse:
    run_id = session.execute(
        select(func.max(ForecastRun.id)).where(ForecastRun.status == "succeeded")
    ).scalar()
    if run_id is None:
        return ForecastHistoryAggregateResponse(
            materials_with_history_count=0, materials_in_scope_count=0, points=()
        )

    plant_path = (ForecastBacktestPath.sap_plant_code == plant,) if plant else ()
    plant_forecast = (Forecast.sap_plant_code == plant,) if plant else ()

    # One-step-ahead only: each material-plant then has one path row per month, so
    # a month's sum adds each material once. Later horizon steps predict the same
    # month again and would count it several times.
    path_filter = (
        ForecastBacktestPath.forecast_run_id == run_id,
        ForecastBacktestPath.horizon_step == 1,
        *plant_path,
    )

    latest_period = session.execute(
        select(func.max(ForecastBacktestPath.forecast_period)).where(*path_filter)
    ).scalar()

    points: tuple[ForecastHistoryAggregatePoint, ...] = ()
    if latest_period is not None:
        first_month = (latest_period.year * 12 + latest_period.month - 1) - (months - 1)
        cutoff = date(first_month // 12, first_month % 12 + 1, 1)
        rows = session.execute(
            select(
                ForecastBacktestPath.forecast_period,
                func.sum(ForecastBacktestPath.predicted),
                func.sum(ForecastBacktestPath.actual),
                func.count(),
            )
            .where(*path_filter, ForecastBacktestPath.forecast_period >= cutoff)
            .group_by(ForecastBacktestPath.forecast_period)
            .order_by(ForecastBacktestPath.forecast_period)
        ).all()
        points = tuple(
            ForecastHistoryAggregatePoint(
                forecast_period=period, predicted=predicted, actual=actual, material_count=count
            )
            for period, predicted, actual, count in rows
        )

    with_history = session.execute(
        select(func.count()).select_from(
            select(ForecastBacktestPath.sap_material_number, ForecastBacktestPath.sap_plant_code)
            .where(*path_filter)
            .distinct()
            .subquery()
        )
    ).scalar_one()

    in_scope = session.execute(
        select(func.count()).where(
            Forecast.forecast_run_id == run_id,
            Forecast.is_champion,  # the column itself: SQL Server has no `IS 1`
            Forecast.forecast_status == "SUCCESS",
            *plant_forecast,
        )
    ).scalar_one()

    return ForecastHistoryAggregateResponse(
        materials_with_history_count=with_history,
        materials_in_scope_count=in_scope,
        points=points,
    )
