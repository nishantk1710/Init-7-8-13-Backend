"""Builds the feature store from Phase 2 staging.

    i7_staged_*  ->  builder  ->  i7_material_feature

Reads the staging layer only -- never ``raw_*``. Everything it does per
material-plant is delegated: statistics to :mod:`statistics`, gating and
classification to :mod:`classification`, scope to :mod:`oar_scope`. This module
is orchestration and persistence.

**Consumption is loaded once, grouped in SQL.** 45,409 material-plants each
needing their own series query would be 45,409 round trips. One ordered scan of
the ~13.7k staged consumption rows, grouped in Python as it streams, is a single
pass -- and the staged consumption table is small precisely because Phase 2
aggregated the 233k movements to months already.

**Densification happens here, not in storage.** Staging holds only months that
had movements; ADI counts total periods, so a gap must become an explicit zero
before any statistic is computed. The series is densified over the *extract's*
observation window -- see :func:`_densify` for why the window is the extract's
and not each material's own first-to-last movement.
"""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Iterator

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.upsert import safe_batch_size, upsert
from app.initiatives.i7.contracts import (
    ConsumptionObservation,
    ConsumptionSeries,
    MaterialIdentity,
    MaterialPlantKey,
    PlantIdentity,
)
from app.initiatives.i7.features.classification import (
    DataSufficiency,
    HistoryStatus,
    assess_history,
    classify_demand,
    missing_window_assessment,
    route_models,
)
from app.initiatives.i7.features.consumption_window import ConsumptionWindow, resolve_window_for_run
from app.initiatives.i7.features.declining import DecliningEvaluation, evaluate_dense_series
from app.initiatives.i7.features.lead_time_provider import resolve_lead_time
from app.initiatives.i7.features import oar_window
from app.initiatives.i7.features.oar_scope import assess_oar_scope
from app.initiatives.i7.features.statistics import demand_statistics
from app.initiatives.i7.policy import PolicyDocument
from app.models.i7_features import DecliningDemandEvaluation, FeatureBuildRun, MaterialFeature
from app.shared.material_scope.vzi_internal import is_vzi_internal, vzi_internal_condition, vzi_internal_materials
from app.models.i7_staging import StagedConsumption, StagedIssueLine, StagingRun

logger = logging.getLogger(__name__)

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"

@dataclass
class FeatureBuildResult:
    run_id: int | None = None
    status: str = STATUS_SUCCEEDED
    features: int = 0
    history_status_counts: dict[str, int] = field(default_factory=dict)
    demand_class_counts: dict[str, int] = field(default_factory=dict)
    oar_scope_counts: dict[str, int] = field(default_factory=dict)
    window: ConsumptionWindow | None = None
    """The demand window this build read (:mod:`app.initiatives.i7.features.consumption_window`)."""
    window_history_status_counts: dict[str, int] = field(default_factory=dict)
    """The history gate over the window, for the material-plants it applies to (everything outside OAR scope)."""
    error: str | None = None
    declining_mode: str = "off"
    declining_status_counts: dict[str, int] = field(default_factory=dict)
    declining_rows: list[dict[str, Any]] = field(default_factory=list, repr=False)
    """The evaluations this build computed, written after the features. Empty
    unless ``I7_DECLINING_DEMAND_MODE`` is shadow or active."""


def _next_month(period: date) -> date:
    if period.month == 12:
        return date(period.year + 1, 1, 1)
    return date(period.year, period.month + 1, 1)


def _densify(
    rows: list[tuple[date, Decimal, str | None]],
    key: MaterialPlantKey,
    window: tuple[date, date],
) -> ConsumptionSeries:
    """Fill the observation window with explicit zeros where no demand occurred.

    The series spans the **extract's** window, not the material's own first-to-last
    movement. The Formula Reference defines ``n`` as "total periods (months)" and
    gates on ``total_history_months`` -- both properties of the observation
    window, not of where a particular material happens to have movements.

    Using a per-material window understates ADI, because a material whose first
    movement is late loses its leading zero-demand months from ``n`` while
    keeping every one of its ``n_nz``. Measured on this extract: 3,495 of 4,269
    material-plants started late, one example moving ADI from 1.500 to 1.625.
    Those leading months are real evidence of *no demand*, which is exactly what
    an intermittency measure needs to see.

    The window is the extract's, so a month outside it is still history nobody
    recorded and is never invented.
    """
    by_period = {period: (quantity, unit) for period, quantity, unit in rows}
    unit = next((unit for _, _, unit in rows if unit), None)

    observations: list[ConsumptionObservation] = []
    period, last = window
    while period <= last:
        quantity, row_unit = by_period.get(period, (Decimal(0), unit))
        observations.append(
            ConsumptionObservation(
                period=period,
                # Netting can drive a month negative when a reversal posts after
                # the issue it cancels. Demand is not negative; floor at zero.
                quantity=max(quantity, Decimal(0)),
                unit_of_measure=row_unit or unit,
            )
        )
        period = _next_month(period)

    return ConsumptionSeries(key=key, observations=tuple(observations))


def _load_consumption(
    session: Session, staging_run_id: int
) -> dict[tuple[str, str], list[tuple[date, Decimal, str | None]]]:
    """Every consumption row ``staging_run_id`` staged, grouped by material-plant.

    One ordered scan rather than a query per material. The staged table holds
    ~13.7k rows -- Phase 2 already collapsed 233k movements into it -- so this
    is small enough to group in memory, and doing so avoids tens of thousands of
    round trips.

    **Filtered to one staging run.** The upsert refreshes ``staging_run_id`` on
    every row it writes, so the rows carrying this run's id are exactly the ones
    it staged. Without the filter a row left behind by an older or failed run is
    indistinguishable from a current one, and the resulting series silently
    mixes two extracts.
    """
    grouped: dict[tuple[str, str], list[tuple[date, Decimal, str | None]]] = {}
    statement = (
        select(
            StagedConsumption.sap_material_number,
            StagedConsumption.sap_plant_code,
            StagedConsumption.period,
            StagedConsumption.quantity,
            StagedConsumption.unit_of_measure,
        )
        .where(StagedConsumption.staging_run_id == staging_run_id)
        .order_by(
            StagedConsumption.sap_material_number,
            StagedConsumption.sap_plant_code,
            StagedConsumption.period,
        )
    )
    for material, plant, period, quantity, unit in session.execute(statement).yield_per(5000):
        grouped.setdefault((material, plant), []).append((period, quantity, unit))
    return grouped


def _load_consumption_event_counts(
    session: Session, staging_run_id: int
) -> dict[tuple[str, str], list[tuple[date, int, int]]]:
    """Every staged consumption row's issue/reversal transaction counts, grouped
    by material-plant.

    Separate from :func:`_load_consumption`, which loads *quantity* for the
    demand statistics (ADI/CV-squared/non_zero_periods). This loads the
    transaction-level counts the SOP 3.1.1 consumption trigger needs -- a
    materially different metric (see ``consumption_count_12m`` on
    ``MaterialFeature``), so it is not derived from ``non_zero_periods``.
    """
    grouped: dict[tuple[str, str], list[tuple[date, int, int]]] = {}
    statement = select(
        StagedConsumption.sap_material_number,
        StagedConsumption.sap_plant_code,
        StagedConsumption.period,
        StagedConsumption.issue_count,
        StagedConsumption.reversal_count,
    ).where(
        StagedConsumption.staging_run_id == staging_run_id
    ).order_by(
        StagedConsumption.sap_material_number,
        StagedConsumption.sap_plant_code,
        StagedConsumption.period,
    )
    for material, plant, period, issue_count, reversal_count in session.execute(
        statement
    ).yield_per(5000):
        grouped.setdefault((material, plant), []).append(
            (period, issue_count, reversal_count)
        )
    return grouped


def _load_issue_lines(
    session: Session, staging_run_id: int
) -> dict[tuple[str, str], list[tuple[date, float]]]:
    """The single issues staged for ``staging_run_id`` (OAR-scope material-plants only), grouped by material-plant.

    Filtered to the run for the same reason as :func:`_load_consumption`: a row an older run left behind must not mix
    two extracts. A run whose issue-line step did not run has no rows here, and an OAR row then falls back to the
    monthly average (``oar_issue_size_source = MONTHLY_AVERAGE``).
    """
    grouped: dict[tuple[str, str], list[tuple[date, float]]] = {}
    statement = (
        select(
            StagedIssueLine.sap_material_number,
            StagedIssueLine.sap_plant_code,
            StagedIssueLine.posting_date,
            StagedIssueLine.net_quantity,
        )
        .where(StagedIssueLine.staging_run_id == staging_run_id)
        .order_by(
            StagedIssueLine.sap_material_number,
            StagedIssueLine.sap_plant_code,
            StagedIssueLine.posting_date,
        )
    )
    for material, plant, posted, quantity in session.execute(statement).yield_per(5000):
        grouped.setdefault((material, plant), []).append((posted, float(quantity)))
    return grouped


def _load_po_lead_times(session: Session) -> dict[tuple[str, str], list[int]]:
    """Observed PO lead times in days (goods receipt minus PO creation), per material-plant; cancelled orders left out.

    Read only to give an OAR material-plant a lead time when MARC PLIFZ is missing or 0 (``oar_window.oar_lead_time``).
    """
    statement = text(
        """
        SELECT sap_material_number, sap_plant_code, lead_time_days
          FROM i7_staged_purchase_order
         WHERE lead_time_days IS NOT NULL
           AND is_cancelled = :cancelled
        """
    )
    grouped: dict[tuple[str, str], list[int]] = {}
    for material, plant, days in session.execute(statement, {"cancelled": False}):
        grouped.setdefault((material, plant), []).append(days)
    return grouped


def _months_back(reference: date, months: int) -> date:
    """The first day of the month ``months`` months before ``reference``."""
    total = reference.year * 12 + (reference.month - 1) - months
    year, month = divmod(total, 12)
    return date(year, month + 1, 1)


def consumption_count(
    rows: list[tuple[date, int, int]] | None, reference: date | None, months: int
) -> int:
    """MSEG issue transactions minus reversal transactions, trailing ``months``
    months ending at ``reference`` (the extract's own last staged month).

    Strictly a transaction-level count -- never converted into a count of
    non-zero months, and never derived from ``non_zero_periods``. Floored at
    zero: a month where reversals were staged without their matching issue
    (e.g. the issue predates the extract) must not make the trailing count
    negative.
    """
    if not rows or reference is None:
        return 0
    window_start = _months_back(reference, months - 1)
    total = sum(
        issue_count - reversal_count
        for period, issue_count, reversal_count in rows
        if window_start <= period <= reference
    )
    return max(total, 0)


def consumption_count_12m(
    rows: list[tuple[date, int, int]] | None, reference: date | None
) -> int:
    """:func:`consumption_count` over the trailing 12 months (kept for callers that mean exactly that)."""
    return consumption_count(rows, reference, 12)


def observation_window(
    session: Session, staging_run_id: int | None = None
) -> tuple[date, date] | None:
    """The extract's demand observation window: first to last staged month.

    Derived from the data rather than configured, because it is a property of
    what was delivered. Returns ``None`` when nothing is staged, which is the
    only case where no window exists.

    Scoped to one staging run when given one. The window sets ``n`` for *every*
    material-plant through densification, so a stale row from an older extract
    does not merely add itself -- it lengthens the window, and with it the
    zero-filled history of every series in the build. ``staging_run_id=None``
    keeps the unscoped behaviour for callers that genuinely want "everything
    staged", and for the existing tests that assert on it.
    """
    statement = select(
        func.min(StagedConsumption.period), func.max(StagedConsumption.period)
    )
    if staging_run_id is not None:
        statement = statement.where(StagedConsumption.staging_run_id == staging_run_id)
    low, high = session.execute(statement).one()
    if low is None or high is None:
        return None
    return low, high


@dataclass(frozen=True)
class _StockPosition:
    current_stock: Decimal | None
    quality_inspection_stock: Decimal | None
    blocked_stock: Decimal | None
    stock_in_transfer: Decimal | None
    restricted_use_stock: Decimal | None
    returns_stock: Decimal | None
    storage_location_count: int


_STOCK_SQL = """
    SELECT sap_material_number, sap_plant_code,
           SUM(unrestricted_use_stock) AS current_stock,
           SUM(quality_inspection_stock) AS quality_inspection_stock,
           SUM(blocked_stock) AS blocked_stock,
           SUM(stock_in_transfer) AS stock_in_transfer,
           SUM(restricted_use_stock) AS restricted_use_stock,
           SUM(returns_stock) AS returns_stock,
           COUNT(*) AS storage_location_count
      FROM i7_staged_stock
     WHERE is_active = 1
     GROUP BY sap_material_number, sap_plant_code
"""
# ``is_active = 1`` here as well as in the universe CTE, and the two are not
# redundant. The CTE decides whether a material-plant EXISTS; this decides what
# its stock IS. A material-plant can be active -- still carried by MARC, still
# holding stock at other storage locations -- while one of its MARD rows has
# gone from the snapshot. Summing that dead location back in would overstate
# on-hand stock and inflate storage_location_count for a material-plant that is
# otherwise entirely current, and on-hand stock is what ROP is compared
# against. The row itself stays, deactivated, as the audit of what was there.


def _load_stock(session: Session) -> dict[tuple[str, str], _StockPosition]:
    """Stock position per material-plant, summed across storage locations.

    Aggregated in SQL rather than per material-plant queries, for the same
    reason as :func:`_load_purchase_order_counts`. ``SUM`` over an all-NULL
    group returns NULL, not 0 -- a material-plant whose MARD rows never
    populated a given column stays unknown rather than reading as empty stock.
    """
    positions: dict[tuple[str, str], _StockPosition] = {}
    for row in session.execute(text(_STOCK_SQL)):
        positions[(row.sap_material_number, row.sap_plant_code)] = _StockPosition(
            current_stock=row.current_stock,
            quality_inspection_stock=row.quality_inspection_stock,
            blocked_stock=row.blocked_stock,
            stock_in_transfer=row.stock_in_transfer,
            restricted_use_stock=row.restricted_use_stock,
            returns_stock=row.returns_stock,
            storage_location_count=row.storage_location_count,
        )
    return positions


def _load_purchase_order_counts(session: Session) -> dict[tuple[str, str], int]:
    """PO lines per material-plant that have a usable duration.

    Counted in SQL. Availability only -- the 1-730 day window and the tiering
    are Phase 5 policy, so nothing is filtered on plausibility here.
    """
    statement = text(
        """
        SELECT sap_material_number, sap_plant_code, COUNT(*) AS n
          FROM i7_staged_purchase_order
         WHERE lead_time_days IS NOT NULL
           AND is_cancelled = :cancelled
         GROUP BY sap_material_number, sap_plant_code
        """
    )
    return {(row[0], row[1]): row[2] for row in session.execute(statement, {"cancelled": False})}


_ATTRIBUTE_SQL = """
    WITH universe AS (
        -- The material-plant universe is every key MARC (i7_staged_material_plant)
        -- OR MARD (i7_staged_stock) has ever seen for this material-plant --
        -- not MARC alone. MARC currently holds plants 1300/1200 only (zero rows
        -- for Gamsberg/1500), while MARD is multi-plant; driving this query from
        -- MARC alone silently drops every Gamsberg material-plant, including its
        -- stock, from the feature store entirely. See README's "Plant coverage
        -- gap" section: MARC-dependent fields (MRP type, ROP, lead time, OAR
        -- classification) are correctly unavailable for Gamsberg until MARC is
        -- re-extracted -- but that is a reason for those specific columns to be
        -- NULL, not a reason for the material-plant row itself to not exist.
        -- is_active = 1 only: a material-plant a COMPLETE snapshot stopped
        -- carrying is excluded here, which excludes it from the feature store
        -- and therefore from forecasting, inventory, OAR and recommendations
        -- at once -- the same single-gate reasoning as the deletion_flag
        -- filter below. Deactivation is reversible (the row returns to an
        -- extract, the sweep reactivates it); the row itself is never deleted.
        SELECT sap_material_number, sap_plant_code FROM i7_staged_material_plant
         WHERE is_active = 1
        UNION
        SELECT sap_material_number, sap_plant_code FROM i7_staged_stock
         WHERE is_active = 1
    )
    SELECT u.sap_material_number,
           u.sap_plant_code,
           p.mrp_type,
           p.mrp_controller,
           p.current_safety_stock,
           p.current_reorder_point,
           p.current_maximum_stock,
           p.planned_delivery_time_days,
           m.material_status,
           m.created_on AS material_created_on,
           p.criticality,
           p.unit_price,
           p.currency
      FROM universe u
      LEFT JOIN i7_staged_material_plant p
             ON p.sap_material_number = u.sap_material_number
            AND p.sap_plant_code = u.sap_plant_code
      LEFT JOIN i7_staged_material m
             ON m.sap_material_number = u.sap_material_number
     WHERE (p.deletion_flag IS NULL OR p.deletion_flag = :not_deleted)
       AND (m.deletion_flag IS NULL OR m.deletion_flag = :not_deleted)
     ORDER BY u.sap_material_number, u.sap_plant_code
"""
# A material-plant MARC explicitly flags for deletion (LVORM/deletion_flag =
# True) must never reach the feature store -- this is the earliest point
# every downstream stage (forecast, inventory, OAR, recommendations) reads
# from, so excluding it here is excluding it everywhere at once, per Solution
# Design Stage 5's "be an active material" requirement.
#
# The same holds for the material-level flag (MARA LVORM, ``m.deletion_flag``): a
# material flagged for deletion in MARA is out at every plant, so none of its
# material-plants is built. Before 2026-10-19 only the plant-level flag was
# applied; a MARA-flagged material was still sized (it was merely not allowed to
# be a similar material for others).
#
# NULL passes deliberately -- both "no MARC row for this material-plant"
# (Gamsberg has zero MARC rows; the universe CTE above exists precisely so
# that absence does not remove the row) and "MARC row exists but LVORM was
# never maintained" are "we do not know", not "known deleted". The same
# distinction the confirmed OAR rule already draws for DISMM (blank counts as
# in-scope, not as UNKNOWN) -- unknown is not evidence of deletion. Bound as a
# parameter rather than a literal ``= 0``/``= false`` in the text so the
# dialect encodes the boolean itself; the champion-model filter that broke on
# SQL Server for exactly this reason is the cautionary case.


_RATE_PLACES = Decimal("0.0001")


def _rounded(value: Decimal | None) -> Decimal | None:
    return value.quantize(_RATE_PLACES) if value is not None else None


def _declining_row(
    run_id: int, material: str, plant: str, evaluation: DecliningEvaluation
) -> dict[str, Any]:
    """One evaluation as a row of ``i7_declining_demand_evaluation``."""
    return {
        "feature_run_id": run_id,
        "sap_material_number": material,
        "sap_plant_code": plant,
        "status": evaluation.status.value,
        "reason": evaluation.reason[:255],
        "rule_version": evaluation.rule_version,
        "window_start": evaluation.window_start,
        "window_end": evaluation.window_end,
        "months_evaluated": evaluation.months_evaluated,
        "nonzero_months": evaluation.nonzero_months,
        "early_nonzero": evaluation.early_nonzero,
        "recent_nonzero": evaluation.recent_nonzero,
        "early_rate": _rounded(evaluation.early_rate),
        "recent_rate": _rounded(evaluation.recent_rate),
        "decline_pct": _rounded(evaluation.decline_pct),
        "latest_months_zero": evaluation.latest_months_zero,
    }


def _months_between(first: date, last: date) -> int:
    """Calendar months from ``first`` to ``last``, both included."""
    return (last.year - first.year) * 12 + (last.month - first.month) + 1


def _write_declining_evaluations(session: Session, result: FeatureBuildResult, window, policy) -> None:
    """Persist this build's declining-demand evaluations and say what they found."""
    rows = result.declining_rows
    needed = policy.declining_demand.window_months + 1
    if window is not None and _months_between(*window) < needed:
        logger.warning(
            "feature run %d: the extract covers %d months; declining-demand needs %d "
            "(%d complete months plus the latest staged month, which is treated as incomplete) "
            "-- every evaluation will say so",
            result.run_id,
            _months_between(*window),
            needed,
            policy.declining_demand.window_months,
        )
    if rows:
        batch_size = safe_batch_size(
            DecliningDemandEvaluation, 2000, session.get_bind().dialect.name
        )
        for start in range(0, len(rows), batch_size):
            upsert(
                session,
                DecliningDemandEvaluation,
                rows[start : start + batch_size],
                ["feature_run_id", "sap_material_number", "sap_plant_code"],
            )
    flagged = result.declining_status_counts.get("DECLINING_DEMAND", 0)
    logger.info(
        "feature run %d: declining-demand (%s, rule %s): %d evaluated, %d flagged, by status %s",
        result.run_id,
        result.declining_mode,
        policy.declining_demand.rule_version,
        len(rows),
        flagged,
        result.declining_status_counts,
    )


def _upsert(session: Session, rows: list[dict[str, Any]]) -> None:
    """Insert a batch, updating on the material-plant natural key.

    An atomic upsert for the same reason as Phase 2: idempotency must be a
    database property, since an application-level existence check races with a
    concurrent build. See :mod:`app.core.upsert`.
    """
    upsert(session, MaterialFeature, rows, ["sap_material_number", "sap_plant_code"])


class StagingNotReady(RuntimeError):
    """No staging run this build is allowed to read.

    Raised rather than returned so no caller can mistake it for an empty
    catalogue: "nothing was staged successfully" and "everything was staged and
    none of it qualified" produce the same zero and mean opposite things.
    """


def resolve_staging_run(session: Session) -> StagingRun:
    """The one staging run features may be built from.

    The newest ``succeeded`` run, and nothing else. Two states are refused
    rather than worked around:

    * **A run still ``running``.** Its ``i7_staging_run`` row is committed before
      any staging work begins, so a concurrent build can see the run exists while
      its rows are still being written -- and a run killed mid-write (an App
      Service restart, an OOM) leaves that row saying ``running`` forever with
      whatever it had managed to commit. Either way the rows carry no mark saying
      they are incomplete, so the run's status is the only thing that can say so.
    * **No succeeded run at all.** A first-ever build, or every run so far
      failed. Either way there is no consistent version to read.

    A ``failed`` run newer than the newest succeeded one is *not* an error: its
    partial rows stay in the table (staging upserts and never rolls back), but
    pinning to the succeeded run means they are not read, because every staged
    row carries the id of the run that wrote it.
    """
    running = session.execute(
        select(StagingRun.id)
        .where(StagingRun.status == "running")
        .order_by(StagingRun.id.desc())
        .limit(1)
    ).scalar()
    if running is not None:
        raise StagingNotReady(
            f"staging run {running} is still running; features would be built "
            "from a partially written run"
        )

    run = session.execute(
        select(StagingRun)
        .where(StagingRun.status == STATUS_SUCCEEDED)
        .order_by(StagingRun.id.desc())
        .limit(1)
    ).scalars().first()
    if run is None:
        raise StagingNotReady(
            "no staging run has succeeded; run app.initiatives.i7.adapters."
            "extract.stage_extract first"
        )
    return run


def build_features(policy: PolicyDocument | None = None) -> FeatureBuildResult:
    """Compute features for every staged material-plant.

    Idempotent: a second build converges on the same rows.

    Refuses to build when staging is not in a readable state -- see
    :func:`resolve_staging_run`. The refusal is recorded as a ``failed``
    feature run rather than raised to the caller, so an operator asking "what
    happened at 02:00?" finds the answer in the same table as every other run.
    """
    if policy is None:
        # The deployed policy: the history window is the configured one (``I7_HISTORY_WINDOW_MONTHS``, 24). A caller
        # that passes its own policy has chosen its window and keeps it.
        from app.initiatives.i7.policy.dev_fixtures import oar_sizing_policy

        policy = apply_history_window(PolicyDocument(), get_settings().i7_history_window_months)
        # The OAR own-usage inputs read the deployed lead-time default; nothing else of the deployed policy is taken on.
        policy = policy.model_copy(update={"oar_sizing": oar_sizing_policy()})
    session_factory = get_sessionmaker()

    with session_factory() as session:
        try:
            staging_run = resolve_staging_run(session)
        except StagingNotReady as exc:
            detail = f"StagingNotReady: {exc}"
            logger.error("feature build refused: %s", exc)
            run = FeatureBuildRun(
                status=STATUS_FAILED,
                policy_id=policy.policy_id,
                policy_version=policy.policy_version,
                error=detail[:4000],
                finished_at=datetime.now(timezone.utc),
            )
            session.add(run)
            session.commit()
            return FeatureBuildResult(
                run_id=run.id, status=STATUS_FAILED, error=detail
            )

        staging_run_id = staging_run.id
        run = FeatureBuildRun(
            status="running",
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
            consumption_movement_types=staging_run.consumption_movement_types,
            staging_run_id=staging_run_id,
            source_fingerprint=staging_run.source_fingerprint,
        )
        session.add(run)
        session.commit()
        run_id = run.id

    logger.info(
        "feature run %d: building from staging run %d", run_id, staging_run_id
    )

    result = FeatureBuildResult(run_id=run_id)
    result.declining_mode = get_settings().i7_declining_demand_mode

    try:
        with session_factory() as session:
            logger.info("feature run %d: loading consumption", run_id)
            consumption = _load_consumption(session, staging_run_id)
            consumption_events = _load_consumption_event_counts(session, staging_run_id)
            purchase_orders = _load_purchase_order_counts(session)
            stock = _load_stock(session)
            issue_lines = _load_issue_lines(session, staging_run_id)
            po_lead_times = _load_po_lead_times(session)
            window = observation_window(session, staging_run_id)
            # The extract's own first-to-last window above is what OAR reads (its donor gate, its
            # target history, the demand check's statistics, the conversion count's reference month) and is
            # left exactly as it was. The demand window below is what everything outside OAR scope --
            # classification, forecasting and the stock figures -- reads, and what an OAR row's demand
            # pattern (ADI / CV-squared / class) reads. See _build_one.
            consumption_window = resolve_window_for_run(
                session, staging_run_id, policy.consumption_window
            )
            result.window = consumption_window
            if consumption_window.is_usable:
                logger.info("feature run %d: demand %s", run_id, consumption_window.describe())
            else:
                logger.warning(
                    "feature run %d: demand window is %s -- %s. Material-plants outside OAR scope are "
                    "flagged MISSING_DATA and their recommendations blocked until the months are "
                    "validated or the extract is reloaded",
                    run_id,
                    consumption_window.status.value,
                    consumption_window.describe(),
                )

            logger.info("feature run %d: computing features", run_id)
            batch_size = safe_batch_size(MaterialFeature, 2000, session.get_bind().dialect.name)
            batch: list[dict[str, Any]] = []
            built = 0

            # Fetched whole, then written: SQL Server refuses a write on a
            # connection whose result is still being read ("Connection is busy
            # with results for another command") unless MARS is in effect, and
            # on Azure it was not -- the first nonprod feature build failed on
            # its first batch, 13 Oct 2026. One row per staged material-plant
            # (about 70,000), so holding them is cheap; staging reads the same
            # way (see app.initiatives.i7.adapters.extract._read).
            attribute_rows = session.execute(
                text(_ATTRIBUTE_SQL), {"not_deleted": False}
            ).all()
            # VZI's internal materials (ores and concentrates, ``VZI_INTERNAL_EXCLUDED_MATERIALS``) are never built, so no
            # ROP, max stock, OAR size or Stock Item to OAR is worked out for them, and they cannot lend a value as an OAR
            # donor: every later stage starts from this table. ``i7_material_feature`` is upserted by material-plant and
            # nothing else removes a row, so one written before the exclusion is deleted here too.
            vzi_internal = vzi_internal_materials()
            if vzi_internal:
                attribute_rows = [
                    r for r in attribute_rows
                    if not is_vzi_internal(r.sap_material_number, r.sap_plant_code, vzi_internal)
                ]
                purged = session.execute(
                    delete(MaterialFeature).where(
                        vzi_internal_condition(MaterialFeature.sap_material_number, MaterialFeature.sap_plant_code)
                    )
                ).rowcount
                logger.info(
                    "feature run %d: %d VZI internal material-plant(s) left out, %d stored feature row(s) removed",
                    run_id, len(vzi_internal), purged or 0,
                )
            # A creation date shared by a batch of materials is a migration date, not an age (oar_window.effective_window).
            suspect_ersda = oar_window.suspect_ersda_dates(
                ((r.sap_material_number, r.material_created_on) for r in attribute_rows),
                policy.oar_sizing.ersda_shared_date_threshold,
            )
            if suspect_ersda:
                logger.warning(
                    "feature run %d: %d MARA creation date(s) are shared by %d or more materials and are not used as an "
                    "age: %s",
                    run_id,
                    len(suspect_ersda),
                    policy.oar_sizing.ersda_shared_date_threshold,
                    ", ".join(sorted(day.isoformat() for day in suspect_ersda)[:10]),
                )
            for row in attribute_rows:
                feature = _build_one(
                    row,
                    consumption,
                    consumption_events,
                    purchase_orders,
                    stock,
                    window,
                    policy,
                    run_id,
                    result,
                    declining_mode=result.declining_mode,
                    consumption_window=consumption_window,
                    issue_lines=issue_lines,
                    po_lead_times=po_lead_times,
                    suspect_ersda_dates=suspect_ersda,
                )
                batch.append(feature)
                if len(batch) >= batch_size:
                    _upsert(session, batch)
                    built += len(batch)
                    batch = []

            if batch:
                _upsert(session, batch)
                built += len(batch)

            result.features = built
            if result.declining_mode != "off":
                _write_declining_evaluations(session, result, window, policy)
            session.commit()

        with session_factory() as session:
            stored = session.get(FeatureBuildRun, run_id)
            stored.status = STATUS_SUCCEEDED
            stored.features_built = result.features
            stored.finished_at = datetime.now(timezone.utc)
            _record_window(stored, result.window, policy)
            session.commit()

        logger.info(
            "feature run %d: %d features -- classes %s, OAR %s",
            run_id,
            result.features,
            result.demand_class_counts,
            result.oar_scope_counts,
        )
        return result

    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        logger.error("feature run %d failed: %s", run_id, detail)
        result.status = STATUS_FAILED
        result.error = detail
        try:
            with session_factory() as session:
                stored = session.get(FeatureBuildRun, run_id)
                stored.status = STATUS_FAILED
                stored.error = detail[:4000]
                stored.finished_at = datetime.now(timezone.utc)
                session.commit()
        except Exception:
            logger.exception("feature run %d: could not record the failure either", run_id)
        return result


def apply_history_window(policy: PolicyDocument, months: int) -> PolicyDocument:
    """``policy`` with the history window set to ``months`` (``I7_HISTORY_WINDOW_MONTHS``).

    ``months`` is the one window every material-plant's ``history_status`` is judged over, with the same anchor as the
    demand window. ``0`` is the explicit all-time setting (an OAR row's status over the whole extract, as before):
    it must be chosen on purpose and is logged loudly; nothing falls back to it. Anything from 1 to 5 is refused,
    because the history gate itself needs 6 months.
    """
    gate = policy.history_gate.minimum_history_months
    window = policy.consumption_window
    if months == 0:
        logger.warning(
            "I7_HISTORY_WINDOW_MONTHS=0: history_status is judged over the WHOLE extract for OAR rows. This is the "
            "earlier behaviour and needs approval; it is not the approved setting."
        )
        return policy.model_copy(update={"consumption_window": window.model_copy(update={"history_over_window": False})})
    if months < gate:
        raise ValueError(f"history window of {months} months is shorter than the {gate} months the history gate needs")
    if months == window.window_months and window.history_over_window:
        return policy
    sizing = policy.oar_sizing
    return policy.model_copy(
        update={
            "consumption_window": window.model_copy(update={"window_months": months, "history_over_window": True}),
            # The OAR own-usage window is the demand window: they move together.
            "oar_sizing": sizing.model_copy(
                update={
                    "own_history_months": months,
                    "issue_line_history_months": max(sizing.issue_line_history_months, months),
                }
            ),
        }
    )


def _month_list(months: tuple[date, ...]) -> str | None:
    """``YYYY-MM`` list for a run column (255 characters, so about 36 months), or ``None`` when empty."""
    return ", ".join(month.strftime("%Y-%m") for month in months)[:255] or None


def _record_window(stored: FeatureBuildRun, window: ConsumptionWindow | None, policy: PolicyDocument | None = None) -> None:
    """Write the demand window onto the run, so forecasting and the audit read the same one.

    Also the history window length the statuses were judged over, so a run can be read correctly later.
    """
    if window is None:
        return
    if policy is not None:
        policy_window = policy.consumption_window
        stored.history_window_months = policy_window.window_months if policy_window.history_over_window else 0
    stored.window_status = window.status.value
    stored.window_start = window.start
    stored.window_end = window.end
    stored.window_missing_months = _month_list(window.missing_months)
    stored.window_trailing_months = _month_list(window.trailing_incomplete_months)


def _oar_own_usage(
    row: Any,
    key: MaterialPlantKey,
    rows: list[tuple[date, Decimal, str | None]] | None,
    consumption_window: ConsumptionWindow,
    history_status: str,
    policy: PolicyDocument,
    event_rows: list[tuple[date, int, int]] | None,
    single_issues: list[tuple[date, float]] | None,
    po_days: list[int] | None,
    suspect_ersda_dates: frozenset[date] = frozenset(),
) -> dict[str, Any]:
    """The ``oar_*`` columns of one OAR material-plant (see :mod:`.oar_window`).

    The window is the demand window; the effective window starts where the material-plant started (ERSDA, else its
    first movement, else assumed window-old). A window that cannot be used (a month of it missing or incomplete)
    leaves the statistics NULL and the tier MISSING_DATA -- never zeros.
    """
    sizing = policy.oar_sizing
    lead_time = oar_window.oar_lead_time(
        row.planned_delivery_time_days,
        oar_window.median_po_lead_time(po_days, policy.lead_time),
        sizing.lead_time_default_days,
        policy.lead_time,
    )
    demand_range = consumption_window.range
    if not consumption_window.is_usable or demand_range is None:
        return oar_window.oar_columns(
            window=None,
            series=None,
            net_issue_events=0,
            single_issue_sizes=None,
            history_status=history_status,
            lead_time=lead_time,
            gate=policy.history_gate,
            classification=policy.classification,
        )

    first_movement = rows[0][0] if rows else None
    effective = oar_window.effective_window(
        demand_range,
        consumption_window.first_staged_month,
        getattr(row, "material_created_on", None),
        first_movement,
        suspect_ersda_dates,
    )
    if effective.months > 0:
        series = (
            _densify(rows, key, (effective.start, effective.end))
            if rows
            else ConsumptionSeries(key=key, observations=())
        )
        # Net issue transactions over the effective window: the count the conversion rule reads (``consumption_count``),
        # over this window instead of the policy's 12 months.
        events = consumption_count(event_rows, effective.end, effective.months)
        after = _next_month(effective.end)
        sizes = [
            size for posted, size in (single_issues or ()) if effective.start <= posted < after
        ]
    else:
        series = ConsumptionSeries(key=key, observations=())
        events = 0
        sizes = []
    return oar_window.oar_columns(
        window=effective,
        series=series,
        net_issue_events=events,
        single_issue_sizes=sizes or None,
        history_status=history_status,
        lead_time=lead_time,
        gate=policy.history_gate,
        classification=policy.classification,
    )


def _build_one(
    row: Any,
    consumption: dict[tuple[str, str], list[tuple[date, Decimal, str | None]]],
    consumption_events: dict[tuple[str, str], list[tuple[date, int, int]]],
    purchase_orders: dict[tuple[str, str], int],
    stock: dict[tuple[str, str], _StockPosition],
    window: tuple[date, date] | None,
    policy: PolicyDocument,
    run_id: int,
    result: FeatureBuildResult,
    declining_mode: str = "off",
    consumption_window: ConsumptionWindow | None = None,
    issue_lines: dict[tuple[str, str], list[tuple[date, float]]] | None = None,
    po_lead_times: dict[tuple[str, str], list[int]] | None = None,
    suspect_ersda_dates: frozenset[date] = frozenset(),
) -> dict[str, Any]:
    """One material-plant's features.

    ``consumption_window`` is the demand window (24 calendar months ending at the latest verified complete
    month). For every material-plant **outside OAR scope** their classification (ADI / CV-squared), routing,
    and the demand statistics the stock figures read are computed over it, and the history gate over it is
    stored as ``window_history_status``. Two things are deliberately left over the extract's whole history,
    because OAR reads them and the window must not move what OAR sees: ``history_status`` (a donor is a
    material-plant with ``history_status = 'SUFFICIENT'``) and ``consumption_count_12m`` (the conversion
    trigger).

    An **OAR** material-plant follows the window for its demand *pattern* only: ``adi``, ``cv_squared``,
    ``demand_class`` and the routing columns. Every other column -- including the statistics the OAR demand
    check reads (``total_periods``, ``total_demand``, the means and deviations) -- stays over the whole
    extract, so an OAR recommendation's numbers and checks do not move. ``None`` -- as the older callers
    pass -- builds everything as before.

    An OAR material-plant ALSO gets its own-usage inputs in separate ``oar_*`` columns (:mod:`.oar_window`): the
    effective window, the statistics and pattern over it, the history tier, issue sizes and the OAR lead time. Those
    never replace the columns above, so a stock item and the similarity path read exactly what they read before.
    """
    from app.initiatives.i7.contracts import MaterialAttributes
    from app.initiatives.i7.contracts.enums import DemandPattern, ScopeDecision

    material = row.sap_material_number
    plant = row.sap_plant_code
    key = MaterialPlantKey(
        material=MaterialIdentity(sap_material_number=material),
        plant=PlantIdentity(sap_plant_code=plant),
    )

    rows = consumption.get((material, plant))
    if rows and window is not None:
        series = _densify(rows, key, window)
    else:
        # No demand movements at all. An empty series rather than a window of
        # zeros: "never consumed" is NO_HISTORY, a different state from "in the
        # window and did not move", and conflating them would send 41,140
        # material-plants through the gate as though they had been observed.
        series = ConsumptionSeries(key=key, observations=())

    statistics = demand_statistics(series)
    event_rows = consumption_events.get((material, plant))
    reference_date = window[1] if window is not None else None
    # The window is the policy's (ConversionTriggerPolicy.consumption_count_months: 12 at present), not a
    # literal. The stored column is still called consumption_count_12m -- a historical name; it holds this count.
    count_12m = consumption_count(event_rows, reference_date, policy.conversion_triggers.consumption_count_months)
    history = assess_history(statistics, policy.history_gate, policy.confidence)
    # What ``history_status`` / ``data_sufficiency`` store. Over the history window for EVERY row when a window is
    # given -- target and donor alike, on one anchor -- and the whole-extract ``history`` above otherwise (older callers
    # and the explicit all-time setting). Classification below and the declining-demand rule keep reading ``history``.
    stored_history = history
    over_window = consumption_window is not None and policy.consumption_window.history_over_window

    # Classification only runs when the gate passed. A cold-start material has
    # too little evidence for ADI and CV-squared to mean anything, and labelling
    # it anyway would give the OAR path a demand class it never earned.
    if history.status is HistoryStatus.SUFFICIENT:
        demand_class = classify_demand(
            statistics.adi.value, statistics.cv_squared.value, policy.classification
        )
    else:
        demand_class = DemandPattern.UNCLASSIFIED

    routing = route_models(demand_class)

    # Declining demand is only asked of material-plants with enough history --
    # the rest go to OAR and have no demand series to judge. Off by default.
    if declining_mode != "off" and history.status is HistoryStatus.SUFFICIENT:
        evaluation = evaluate_dense_series(series.observations, policy.declining_demand)
        result.declining_rows.append(_declining_row(run_id, material, plant, evaluation))
        result.declining_status_counts[evaluation.status.value] = (
            result.declining_status_counts.get(evaluation.status.value, 0) + 1
        )

    attributes = MaterialAttributes(
        key=key,
        mrp_type=row.mrp_type,
        mrp_controller=row.mrp_controller,
        material_status=row.material_status,
    )
    oar = assess_oar_scope(attributes, policy.oar)

    routing_reason = routing.reason
    window_history_status: str | None = None
    # The statistics ADI / CV-squared are read from. ``None`` means ``statistics`` (whatever it is by the end of
    # this block); an OAR row sets it to the window's, because only its pattern follows the window.
    pattern_statistics = None
    if consumption_window is not None and oar.scope is not ScopeDecision.IN_SCOPE:
        if consumption_window.is_usable:
            window_series = (
                _densify(rows, key, consumption_window.range)
                if rows
                else ConsumptionSeries(key=key, observations=())
            )
            window_statistics = demand_statistics(window_series)
            window_history = assess_history(window_statistics, policy.history_gate, policy.confidence)
            window_history_status = window_history.status.value
            if over_window:
                stored_history = window_history
            if window_history.status is HistoryStatus.SUFFICIENT:
                demand_class = classify_demand(
                    window_statistics.adi.value, window_statistics.cv_squared.value, policy.classification
                )
                routing_reason = route_models(demand_class).reason
            else:
                demand_class = DemandPattern.UNCLASSIFIED
                routing_reason = f"WINDOW: {window_history.reason}"
            routing = route_models(demand_class)
            statistics, series = window_statistics, window_series
        else:
            # A month of the window is missing or incomplete. Whatever the statistics said, they are not
            # evidence: the row keeps its (whole-history) numbers for OAR's sake and is not classified, so it
            # is not forecast and its recommendation cannot be finalised.
            window_history_status = "MISSING_DATA"
            if over_window and rows:
                # Consumption exists but the window cannot be vouched for: MISSING_DATA, not NO_HISTORY (which is "no
                # consumption rows at all") and never the whole-extract answer.
                stored_history = missing_window_assessment(consumption_window.describe(), policy.confidence)
            demand_class = DemandPattern.UNCLASSIFIED
            routing = route_models(demand_class)
            routing_reason = f"MISSING_DATA: {consumption_window.describe()}"
    elif consumption_window is not None:
        # An OAR material-plant: its demand PATTERN (ADI / CV-squared, class, routing) follows the 24-month window,
        # and nothing else does. ``statistics`` and ``series`` stay over the extract's whole history, so
        # ``total_periods`` / ``total_demand`` / the means and deviations (read by the OAR demand check),
        # ``history_status`` (the donor gate) and ``consumption_count_12m`` (the conversion trigger) are exactly
        # what they were. ``window_history_status`` stays ``None`` too: it blocks stock-item recommendations on a
        # missing month, and an OAR recommendation does not use the pattern, so it is never blocked by it.
        if consumption_window.is_usable:
            pattern_series = (
                _densify(rows, key, consumption_window.range)
                if rows
                else ConsumptionSeries(key=key, observations=())
            )
            pattern_statistics = demand_statistics(pattern_series)
            pattern_history = assess_history(pattern_statistics, policy.history_gate, policy.confidence)
            if over_window:
                stored_history = pattern_history
            if pattern_history.status is HistoryStatus.SUFFICIENT:
                demand_class = classify_demand(
                    pattern_statistics.adi.value, pattern_statistics.cv_squared.value, policy.classification
                )
                routing_reason = route_models(demand_class).reason
            else:
                demand_class = DemandPattern.UNCLASSIFIED
                routing_reason = f"WINDOW: {pattern_history.reason}"
        else:
            # A month of the window is missing or incomplete: a pattern over it is not evidence, as for a stock
            # item. The row keeps its whole-history ADI / CV-squared numbers and is simply not classified. Its history
            # status is MISSING_DATA (when it has consumption at all) -- never the whole-extract verdict.
            if over_window and rows:
                stored_history = missing_window_assessment(consumption_window.describe(), policy.confidence)
            demand_class = DemandPattern.UNCLASSIFIED
            routing_reason = f"MISSING_DATA: {consumption_window.describe()}"
        routing = route_models(demand_class)

    if pattern_statistics is None:
        pattern_statistics = statistics

    if window_history_status is not None:
        result.window_history_status_counts[window_history_status] = (
            result.window_history_status_counts.get(window_history_status, 0) + 1
        )

    order_count = purchase_orders.get((material, plant), 0)
    stock_position = stock.get((material, plant))

    oar_columns = oar_window.empty_columns()
    if oar.scope is ScopeDecision.IN_SCOPE and consumption_window is not None:
        oar_columns = _oar_own_usage(
            row,
            key,
            rows,
            consumption_window,
            stored_history.status.value,
            policy,
            event_rows,
            (issue_lines or {}).get((material, plant)),
            (po_lead_times or {}).get((material, plant)),
            suspect_ersda_dates,
        )

    lead_time = resolve_lead_time(key, row.planned_delivery_time_days)

    result.history_status_counts[stored_history.status.value] = (
        result.history_status_counts.get(stored_history.status.value, 0) + 1
    )
    result.demand_class_counts[demand_class.value] = (
        result.demand_class_counts.get(demand_class.value, 0) + 1
    )
    result.oar_scope_counts[oar.scope.value] = (
        result.oar_scope_counts.get(oar.scope.value, 0) + 1
    )

    return {
        "sap_material_number": material,
        "sap_plant_code": plant,
        "total_periods": statistics.total_periods,
        "non_zero_periods": statistics.non_zero_periods,
        "consumption_count_12m": count_12m,
        "first_period": series.observations[0].period if series.observations else None,
        "last_period": series.observations[-1].period if series.observations else None,
        "history_months": statistics.total_periods,
        "history_status": stored_history.status.value,
        "window_history_status": window_history_status,
        "data_sufficiency": stored_history.sufficiency.value,
        "required_history_months": stored_history.required_months,
        "total_demand": statistics.total_demand if statistics.total_periods else None,
        "mean_demand_all_periods": statistics.mean_all_periods,
        "std_dev_demand_all_periods": statistics.std_dev_all_periods,
        "mean_non_zero_demand": statistics.mean_non_zero,
        "std_dev_non_zero_demand": statistics.std_dev_non_zero,
        "adi": pattern_statistics.adi.value,
        "adi_status": pattern_statistics.adi.status.value,
        "cv_squared": pattern_statistics.cv_squared.value,
        "cv_squared_status": pattern_statistics.cv_squared.status.value,
        "demand_class": demand_class.value,
        "baseline_model": routing.baseline.value if routing.baseline else None,
        "challenger_model": routing.challenger.value if routing.challenger else None,
        "routing_reason": routing_reason[:255],
        "oar_scope": oar.scope.value,
        "oar_reason": oar.reason[:255],
        "oar_rollup_status": oar.rollup_status,
        # Absent criticality stays absent -- never defaulted to NORMAL.
        "criticality": row.criticality,
        "mrp_type": row.mrp_type,
        "material_status": row.material_status,
        "unit_price": row.unit_price,
        "currency": row.currency,
        "has_unit_price": row.unit_price is not None,
        "has_criticality": row.criticality is not None,
        "has_mrp_type": row.mrp_type is not None,
        "has_material_status": row.material_status is not None,
        "has_consumption": bool(rows),
        "has_lead_time": order_count > 0,
        "purchase_order_count": order_count,
        "current_safety_stock": row.current_safety_stock,
        "current_reorder_point": row.current_reorder_point,
        "current_maximum_stock": row.current_maximum_stock,
        "planned_delivery_time_days": row.planned_delivery_time_days,
        "lead_time_source": lead_time.source.value,
        "lead_time_days": lead_time.lead_time_days,
        "current_stock": stock_position.current_stock if stock_position else None,
        "quality_inspection_stock": (
            stock_position.quality_inspection_stock if stock_position else None
        ),
        "blocked_stock": stock_position.blocked_stock if stock_position else None,
        "stock_in_transfer": stock_position.stock_in_transfer if stock_position else None,
        "restricted_use_stock": (
            stock_position.restricted_use_stock if stock_position else None
        ),
        "returns_stock": stock_position.returns_stock if stock_position else None,
        "has_stock_data": stock_position is not None,
        "storage_location_count": (
            stock_position.storage_location_count if stock_position else 0
        ),
        "feature_run_id": run_id,
        **oar_columns,
    }
