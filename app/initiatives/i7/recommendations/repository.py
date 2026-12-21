"""Bulk reads of Phase 3/4/5/6 outputs for the recommendation builder.

Two grouped queries, not one per material-plant -- the builder never opens a
session itself, and everything it needs arrives as plain rows already joined
against the latest successful run of each upstream phase.
"""

from collections.abc import Iterable
from datetime import date, timedelta

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.orm import Session

from app.initiatives.i7.smooth_demand import SMOOTH_DEMAND_CLASS
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation, SapAdoptionResult, not_superseded

_NORMAL_SQL = """
    SELECT f.sap_material_number, f.sap_plant_code, f.demand_class, f.history_status,
           f.window_history_status,
           f.criticality, f.non_zero_periods, f.feature_run_id,
           f.consumption_count_12m, f.oar_scope,
           f.baseline_model, c.forecast_rate, c.model_name AS forecast_model,
           f.current_safety_stock, f.current_reorder_point, f.current_maximum_stock,
           f.unit_price,
           i.lead_time_method, i.valid_po_count, i.lt_avg_months,
           i.lt_avg_days, i.sigma_lt_days, i.circuit,
           i.service_level, i.z_factor,
           i.safety_stock_status, i.safety_stock_method, i.safety_stock, i.detail,
           i.rop_status, i.rop,
           i.max_stock_status, i.max_stock_strategy, i.max_stock,
           i.inventory_run_id,
           c.forecast_run_id
      FROM i7_material_feature f
      JOIN i7_inventory_calculation i
        ON i.sap_material_number = f.sap_material_number
       AND i.sap_plant_code = f.sap_plant_code
       AND i.inventory_run_id = :inventory_run_id
      LEFT JOIN i7_forecast c
        ON c.sap_material_number = f.sap_material_number
       AND c.sap_plant_code = f.sap_plant_code
       AND c.forecast_run_id = :forecast_run_id
       AND c.is_champion = :champion
       AND c.forecast_status = 'SUCCESS'
     WHERE f.oar_scope <> 'IN_SCOPE'
       AND f.demand_class <> :smooth
"""
# Every non-OAR material-plant (VB / other) the inventory stage saw: forecast-based ones, and
# cold-start ones it recorded as NOT_EVALUABLE_NO_HISTORY, so they are listed as not evaluable
# instead of silently missing. OAR ones take the OAR path below whatever their history.
# :smooth -- no recommendation is built for a SMOOTH material-plant: its current SAP values stand
# (app.initiatives.i7.smooth_demand).

_OAR_SQL = """
    SELECT f.sap_material_number, f.sap_plant_code, f.history_status, f.criticality,
           f.non_zero_periods, f.consumption_count_12m, f.demand_class, f.feature_run_id,
           f.oar_scope,
           t.status, t.confidence, t.candidates_considered, t.eligible_candidates,
           t.neighbour_count, t.best_similarity,
           t.estimate_status, t.estimate_trace, t.safety_stock AS oar_safety_stock,
           t.rop AS oar_rop, t.max_stock AS oar_max_stock,
           t.oar_run_id,
           f.current_safety_stock, f.current_reorder_point, f.current_maximum_stock,
           f.unit_price,
           f.total_periods, f.total_demand, f.mean_demand_all_periods,
           f.std_dev_demand_all_periods, f.lead_time_days, f.planned_delivery_time_days,
           w.window_end
      FROM i7_material_feature f
      JOIN i7_oar_target t
        ON t.sap_material_number = f.sap_material_number
       AND t.sap_plant_code = f.sap_plant_code
       AND t.oar_run_id = :oar_run_id
      LEFT JOIN (
            SELECT feature_run_id, MAX(last_period) AS window_end
              FROM i7_material_feature
             GROUP BY feature_run_id
           ) w
        ON w.feature_run_id = f.feature_run_id
     WHERE f.oar_scope = 'IN_SCOPE'
"""
# The last six columns feed the target-demand sanity check (oar.demand_check): the target's own consumption
# and lead time, and the latest month the extract holds (the window's end -- the data's, not the system date's).
# current_safety_stock / current_reorder_point / current_maximum_stock /
# unit_price all read from the feature store (f.), not re-joined from
# i7_staged_material_plant / i7_staged_material: Phase 3 already carried every
# one of these through from staging (see features/builder.py's _ATTRIBUTE_SQL),
# so the staging joins here were a second, independent read of values the
# feature store already has.

_UNCOVERED_OAR_SQL = """
    SELECT f.sap_material_number, f.sap_plant_code, f.history_status, f.criticality,
           f.non_zero_periods, f.consumption_count_12m, f.demand_class, f.oar_scope,
           f.feature_run_id, f.unit_price
      FROM i7_material_feature f
     WHERE f.oar_scope = 'IN_SCOPE'
       AND NOT EXISTS (
             SELECT 1 FROM i7_oar_target t
              WHERE t.sap_material_number = f.sap_material_number
                AND t.sap_plant_code = f.sap_plant_code
                AND t.oar_run_id = :oar_run_id
       )
"""


def latest_feature_run(session: Session) -> int | None:
    return session.execute(
        text("select max(id) from i7_feature_run where status = 'succeeded'")
    ).scalar()


def latest_forecast_run(session: Session, feature_run_id: int | None = None) -> int | None:
    """The most recent successful forecast run.

    Scoped to ``feature_run_id`` when given: a forecast run only has rows for
    the material-plants its own feature generation classified as
    ``SUFFICIENT``, so joining a recommendation batch built for feature
    generation N against a forecast run built for an older generation
    silently drops any material that generation N newly classified. Found
    during Phase 9 SIT (test_domain_integration.py) -- the real database has
    outrun forecasting (feature generation 20 exists; forecasting has only
    ever run against generation 8), and picking the global latest forecast
    run regardless of which feature generation the caller is building for
    produced 21 recommendations with a silently-missing forecast_rate.

    Callers that do not pass a ``feature_run_id`` keep the old "global latest"
    behaviour, matching every other ``latest_*_run`` helper here -- this
    parameter is additive, not a change to their contract.
    """
    if feature_run_id is None:
        return session.execute(
            text("select max(id) from i7_forecast_run where status = 'succeeded'")
        ).scalar()
    return session.execute(
        text(
            "select max(id) from i7_forecast_run "
            "where status = 'succeeded' and feature_run_id = :feature_run_id"
        ),
        {"feature_run_id": feature_run_id},
    ).scalar()


def latest_inventory_run(session: Session) -> int | None:
    return session.execute(
        text("select max(id) from i7_inventory_run where status = 'succeeded'")
    ).scalar()


def forecast_run_for_inventory_run(session: Session, inventory_run_id: int) -> int | None:
    """The forecast run the given inventory run actually used.

    The recommendation builder used to re-derive its own "latest forecast
    run for the latest feature run" independently of which inventory run it
    was joining against (see ``latest_forecast_run``'s own history: a feature
    generation can outrun forecasting, in which case that independent lookup
    returns ``None`` even when the selected inventory run's own forecast join
    succeeded and produced real SS/ROP values). Reading
    ``i7_inventory_run.forecast_run_id`` instead ties the recommendation's
    forecast join to the exact run its SS/ROP were actually computed from --
    the two can never disagree, because they are the same run.
    """
    return session.execute(
        text("select forecast_run_id from i7_inventory_run where id = :inventory_run_id"),
        {"inventory_run_id": inventory_run_id},
    ).scalar()


def latest_oar_run(session: Session) -> int | None:
    return session.execute(
        text("select max(id) from i7_oar_run where status = 'succeeded'")
    ).scalar()


_PROTECTED_SQL = text(
    """
    SELECT r.sap_material_number, r.sap_plant_code
    FROM i7_recommendation r
    JOIN (
        SELECT MAX(id) AS id
        FROM i7_recommendation
        WHERE status <> 'SUPERSEDED'
        GROUP BY sap_material_number, sap_plant_code
    ) newest ON newest.id = r.id
    WHERE r.status IN :statuses
    """
).bindparams(bindparam("statuses", expanding=True))


def load_protected_material_plants(
    session: Session, statuses: Iterable[str]
) -> set[tuple[str, str]]:
    """``(material, plant)`` whose NEWEST recommendation row is in one of ``statuses``.

    The newest row is the highest id, the same rule the pages and the notifications use (``_latest_only`` in
    app/api/i7/recommendations.py). One grouped query, never one per material.
    """
    wanted = [str(status) for status in statuses]
    if not wanted:
        return set()
    rows = session.execute(_PROTECTED_SQL, {"statuses": wanted}).all()
    return {(row[0], row[1]) for row in rows}


#: The states a recommendation is in once its final approval handed it to SAP and SAP execution was recorded, or the
#: adoption result was written onto it. ``SAP_EXECUTION_PENDING`` is not here: it is already in ``PROTECTED_STATUSES``.
ADOPTION_WINDOW_STATUSES: tuple[str, ...] = ("SAP_EXECUTED", "ADOPTED", "PARTIALLY_ADOPTED", "NOT_ADOPTED")


def load_adoption_window_material_plants(
    session: Session, today: date, window_days: int | None
) -> set[tuple[str, str]]:
    """``(material, plant)`` whose NEWEST recommendation was handed to SAP and is still being tracked for adoption.

    Used only by a manual run (``generate_recommendations(protect_adoption_window=True)``). The SAP adoption check
    follows the newest row per material-plant, so a fresh row on top of a handed-over one would end its tracking early.

    Still tracked means: the newest row is in ``ADOPTION_WINDOW_STATUSES``, a final approval handed it over (the
    ledger entry the adoption check starts its window from), and either the window (hand-over + ``window_days``) has
    not ended, or the adoption result for THIS hand-over is not final yet (the check is still waiting for a SAP
    refresh after the window). A row with no hand-over on the ledger has no window, as for the adoption check itself.
    """
    if window_days is None:
        return set()
    newest = (
        select(func.max(Recommendation.id))
        .where(not_superseded())
        .group_by(Recommendation.sap_material_number, Recommendation.sap_plant_code)
    )
    rows = session.execute(
        select(Recommendation.recommendation_id, Recommendation.sap_material_number, Recommendation.sap_plant_code)
        .where(Recommendation.id.in_(newest), Recommendation.status.in_(ADOPTION_WINDOW_STATUSES))
    ).all()
    if not rows:
        return set()

    ids = sorted({row.recommendation_id for row in rows})
    handovers: dict[str, date] = {}
    finals: dict[str, list[tuple[date | None, date | None]]] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        for rid, stamp in session.execute(
            select(ApprovalLedgerEntry.recommendation_id, func.max(ApprovalLedgerEntry.timestamp))
            .where(
                ApprovalLedgerEntry.recommendation_id.in_(chunk),
                ApprovalLedgerEntry.action == "APPROVE",
                ApprovalLedgerEntry.new_status == "SAP_EXECUTION_PENDING",
            )
            .group_by(ApprovalLedgerEntry.recommendation_id)
        ).all():
            if stamp is not None:
                handovers[rid] = stamp.date()
        for rid, window_start, finalised_on in session.execute(
            select(
                SapAdoptionResult.recommendation_id, SapAdoptionResult.window_start, SapAdoptionResult.finalised_on
            ).where(SapAdoptionResult.recommendation_id.in_(chunk))
        ).all():
            finals.setdefault(rid, []).append((window_start, finalised_on))

    protected: set[tuple[str, str]] = set()
    for row in rows:
        handed_off_on = handovers.get(row.recommendation_id)
        if handed_off_on is None:
            continue
        if today <= handed_off_on + timedelta(days=window_days):
            protected.add((row.sap_material_number, row.sap_plant_code))
            continue
        final = any(
            finalised_on is not None and (window_start is None or window_start == handed_off_on)
            for window_start, finalised_on in finals.get(row.recommendation_id, [])
        )
        if not final:
            protected.add((row.sap_material_number, row.sap_plant_code))
    return protected


def load_normal_inputs(session: Session, inventory_run_id: int, forecast_run_id: int | None):
    """Every non-OAR (VB / other) material-plant joined to its latest Phase 4/5 result."""
    return list(
        session.execute(
            text(_NORMAL_SQL),
            {
                "inventory_run_id": inventory_run_id,
                "forecast_run_id": forecast_run_id,
                "champion": True,
                "smooth": SMOOTH_DEMAND_CLASS,
            },
        )
    )


def load_oar_inputs(session: Session, oar_run_id: int, target: tuple[str, str] | None = None):
    """Every OAR (ND / PD / blank) material-plant joined to its Phase 6 result.

    ``target`` -- ``(material, plant)`` -- narrows it to that one material-plant, for rebuilding a single
    recommendation after its similar materials changed; the row is the same shape either way."""
    if target is None:
        return list(session.execute(text(_OAR_SQL), {"oar_run_id": oar_run_id}))
    return list(
        session.execute(
            text(_OAR_SQL + " AND f.sap_material_number = :material AND f.sap_plant_code = :plant"),
            {"oar_run_id": oar_run_id, "material": target[0], "plant": target[1]},
        )
    )


_MONTHLY_CONSUMPTION_SQL = """
    SELECT sap_material_number, sap_plant_code, period, SUM(quantity) AS quantity
      FROM i7_staged_consumption
     WHERE period >= :first_month AND period <= :last_month
     GROUP BY sap_material_number, sap_plant_code, period
"""
# One grouped read of the window, not one per material-plant. Staging holds a row only for a month that had
# movements, so a month with no row is a month with no consumption -- a fact only for months the feature run
# verified complete (see recommendations.blend_path).


def load_monthly_consumption(session: Session, first_month, last_month) -> dict:
    """``{(material, plant): {first-of-month: quantity}}`` for the months from ``first_month`` to ``last_month``."""
    monthly: dict = {}
    for row in session.execute(
        text(_MONTHLY_CONSUMPTION_SQL), {"first_month": first_month, "last_month": last_month}
    ):
        monthly.setdefault((row.sap_material_number, row.sap_plant_code), {})[row.period] = row.quantity
    return monthly


_ISSUE_LINES_SQL = """
    SELECT material, plant, posting_date, quantity, movement_type, reservation
      FROM n_mseg
     WHERE movement_type IN :movement_types
       AND material IN :materials
"""


def load_issue_lines(session: Session, materials, movement_types) -> dict:
    """``{(material, plant): [movement lines]}`` for the given materials -- single issues and their reversals.

    The same source and movement types the monthly consumption is staged from (``n_mseg``), read per line so a
    single issue's size is known. Filtered to the materials asked for in SQL; the dates are the caller's, because the
    posting date is raw text.
    """
    from sqlalchemy import bindparam

    keys = sorted({m for m in materials})
    grouped: dict = {}
    statement = text(_ISSUE_LINES_SQL).bindparams(
        bindparam("movement_types", expanding=True), bindparam("materials", expanding=True)
    )
    for start in range(0, len(keys), 500):
        for row in session.execute(
            statement, {"movement_types": list(movement_types), "materials": keys[start : start + 500]}
        ):
            grouped.setdefault((str(row.material).strip(), str(row.plant).strip()), []).append(row)
    return grouped


_OAR_NEIGHBOURS_SQL = """
    SELECT n.sap_material_number, n.sap_plant_code, n.neighbour_material, n.neighbour_plant, n.rank,
           n.combined_similarity, n.safety_stock, n.rop, n.max_stock, n.inventory_eligible
      FROM i7_oar_neighbour n
     WHERE n.oar_run_id = :oar_run_id
"""


def load_oar_neighbours(session: Session, oar_run_id: int) -> dict:
    """``{(material, plant): [neighbour rows by rank]}`` -- every top-K donor the run stored.

    That includes a donor a reviewer later removed: the caller sets those aside (``oar.exclusions``)."""
    grouped: dict = {}
    for row in session.execute(text(_OAR_NEIGHBOURS_SQL), {"oar_run_id": oar_run_id}):
        grouped.setdefault((row.sap_material_number, row.sap_plant_code), []).append(row)
    for rows in grouped.values():
        rows.sort(key=lambda r: r.rank)
    return grouped


def load_feature_lead_times(session: Session, feature_run_id: int) -> dict:
    """``{(material, plant): lead time in days}`` from a feature run -- the resolved lead time, else MARC-PLIFZ."""
    lead_times: dict = {}
    for row in session.execute(
        text(
            "SELECT sap_material_number, sap_plant_code, lead_time_days, planned_delivery_time_days "
            "FROM i7_material_feature WHERE feature_run_id = :run"
        ),
        {"run": feature_run_id},
    ):
        days = row.lead_time_days if row.lead_time_days is not None else row.planned_delivery_time_days
        if days is not None:
            lead_times[(row.sap_material_number, row.sap_plant_code)] = days
    return lead_times


_OAR_OWN_USAGE_SQL = """
    SELECT f.sap_material_number, f.sap_plant_code, f.history_status, f.criticality,
           f.non_zero_periods, f.consumption_count_12m, f.demand_class, f.feature_run_id, f.oar_scope,
           f.current_safety_stock, f.current_reorder_point, f.current_maximum_stock, f.unit_price,
           f.lead_time_days, f.planned_delivery_time_days,
           f.oar_history_tier, f.oar_age_source, f.oar_window_start, f.oar_window_months, f.oar_demand_months,
           f.oar_issue_events, f.oar_total_qty, f.oar_mean_monthly_qty, f.oar_std_monthly_qty,
           f.oar_mean_nonzero_qty, f.oar_std_nonzero_qty, f.oar_adi, f.oar_cv_squared, f.oar_demand_pattern,
           f.oar_mean_issue_size, f.oar_p75_issue_size, f.oar_max_issue_size, f.oar_issue_size_source,
           f.oar_lead_time_days, f.oar_lead_time_source, f.oar_sigma_lead_time_days,
           t.oar_run_id, t.status, t.confidence, t.neighbour_count, t.best_similarity,
           t.estimate_status, t.safety_stock AS oar_safety_stock, t.rop AS oar_rop, t.max_stock AS oar_max_stock
      FROM i7_material_feature f
      LEFT JOIN i7_oar_target t
        ON t.sap_material_number = f.sap_material_number
       AND t.sap_plant_code = f.sap_plant_code
       AND t.oar_run_id = :oar_run_id
     WHERE f.oar_scope = 'IN_SCOPE'
"""
# Every OAR material-plant of the feature store, with its own-usage columns, and -- when an OAR run exists -- the similarity
# result stored for it (LEFT JOIN: a material the similarity run did not cover is still sized from its own usage). The
# similarity columns are only a shadow comparison and a labelled reference; the own-usage methods never size from them.


def load_own_usage_inputs(session: Session, oar_run_id: int | None):
    """Every OAR material-plant with its ``oar_*`` own-usage columns, for ``oar_statistic`` and ``oar_model``.

    ``oar_run_id`` may be ``None`` (no similarity run): the similarity columns are then all NULL.
    """
    return list(session.execute(text(_OAR_OWN_USAGE_SQL), {"oar_run_id": oar_run_id}))


def load_effective_series(session: Session, rows) -> dict:
    """``{(material, plant): monthly series}`` over each row's effective window, for the ``oar_model`` sizer.

    The window comes from the row's own ``oar_window_start`` / ``oar_window_months`` (stored by the feature build), so the
    series is the one its statistics were computed over. One grouped read of staging, not one per material. A row with no
    window (an unusable demand window) gets no series.
    """
    from app.initiatives.i7.features import oar_window

    spans = {}
    for row in rows:
        start, months = getattr(row, "oar_window_start", None), getattr(row, "oar_window_months", None)
        if start is None or not months:
            continue
        end = oar_window.first_of_month(start)
        for _ in range(months - 1):
            end = date(end.year + (end.month == 12), end.month % 12 + 1, 1)
        spans[(row.sap_material_number, row.sap_plant_code)] = oar_window.EffectiveWindow(
            oar_window.first_of_month(start), end, months, oar_window.AgeSource.ASSUMED
        )
    if not spans:
        return {}
    monthly = load_monthly_consumption(session, min(w.start for w in spans.values()), max(w.end for w in spans.values()))
    return {
        key: oar_window.monthly_series([(period, qty, None) for period, qty in monthly.get(key, {}).items()], window)
        for key, window in spans.items()
    }


def load_active_criticality_decisions(session: Session) -> dict:
    """``{(material, plant): decision}`` for every criticality-review decision still in force (not superseded).

    Plain objects, not ORM rows, so they are safe to hold after the session closes. At most one per material-plant (a new
    decision supersedes the old one when it is made).
    """
    from types import SimpleNamespace

    from app.models.i7_recommendation import CriticalityReviewDecision

    found: dict = {}
    for decision in session.execute(
        select(CriticalityReviewDecision).where(CriticalityReviewDecision.superseded_at.is_(None)).order_by(CriticalityReviewDecision.id)
    ).scalars():
        found[(decision.sap_material_number, decision.sap_plant_code)] = SimpleNamespace(
            choice=decision.choice, decided_by=decision.decided_by, decided_at=decision.decided_at, comment=decision.comment,
            criticality=decision.criticality, history_tier=decision.history_tier,
            insurance_min_rop=decision.insurance_min_rop, insurance_min_max=decision.insurance_min_max,
        )
    return found


def load_uncovered_oar_targets(session: Session, oar_run_id: int):
    """OAR material-plants with no Phase 6 result at all -- the feature
    store and OAR runs can drift apart if OAR has not been re-run since the
    last feature build."""
    return list(session.execute(text(_UNCOVERED_OAR_SQL), {"oar_run_id": oar_run_id}))
