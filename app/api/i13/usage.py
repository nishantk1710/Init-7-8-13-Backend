"""GET /api/i13/grni, GET /api/i13/usage-patterns.

The two OAR screens that never had a backend: the 30-day goods-received-not-
issued list and the month-by-month usage pattern. Both are served from the I13
snapshot only (``app.initiatives.i13.snapshot``) -- there is no live path,
because neither existed before the snapshot and both would be a full-tenant
rebuild per request without it.

* **GRNI** applies the rule WATCH already applies per material-plant
  (``watch._gr_not_issued``: received - issued > 0 and the last GR at least
  ``I13_GR_NOT_ISSUED_THRESHOLD_DAYS`` old), per PO line -- issued being the
  line's reservation's issues or the stock issued out of its deliveries,
  oldest first (``stock_issue_matching``). FRS FR-6.
* **Usage patterns** are the net monthly goods issues and receipts from the
  same reversal-aware movement netting WATCH's consumption uses. The history
  is only as deep as the delivered MSEG extract (blocker B4), so the response
  says which months it covers rather than implying twelve.
"""

from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.api.i13.deps import page, require_snapshot, with_material_names
from app.core.config import get_settings
from app.initiatives.i13 import grni_ageing
from app.initiatives.i13.config import I13Config, get_i13_config
from app.initiatives.i13.snapshot import GrniEntry, I13Snapshot, MonthlyConsumption
from app.initiatives.i13.snapshot_store.reader import SqlSnapshot
from app.schemas.i13 import GrniEntryResponse, MonthlyConsumptionResponse, UsagePatternResponse
from app.shared.material_scope import MaterialScope

router = APIRouter()


def _require_snapshot(snapshot: I13Snapshot | SqlSnapshot = Depends(require_snapshot)) -> I13Snapshot | SqlSnapshot:
    """These routes have no live path, so they serve the snapshot even when
    ``I13_SNAPSHOT_ENABLED`` is off for the others."""
    return snapshot


def _ageing(item: GrniEntry) -> tuple[str, date, bool]:
    """(age band, due date, outstanding) -- see ``grni_ageing``."""
    entry = item.ledger
    due = grni_ageing.due_date(entry.latest_gr_date, entry.next_planned_issue_date)
    as_of = grni_ageing.reference_date(entry.latest_gr_date, item.days_since_gr)
    return grni_ageing.band_of(item.days_since_gr), due, grni_ageing.is_outstanding(due, as_of)


def _days_range(min_days: int | None, age_band: str | None) -> tuple[int | None, int | None]:
    """``min_days`` narrowed by an age band, as (lowest, highest) days since GR."""
    if age_band is None:
        return min_days, None
    if age_band not in grni_ageing.AGE_BANDS:
        raise HTTPException(
            status_code=422, detail=f"age_band must be one of {', '.join(grni_ageing.AGE_BANDS)}, got {age_band!r}."
        )
    low, high = grni_ageing.AGE_BANDS[age_band]
    lows = [x for x in (min_days, low) if x is not None]
    return (max(lows) if lows else None), high


def _grni_response(item: GrniEntry, threshold_days: int) -> GrniEntryResponse:
    entry = item.ledger
    band, due, outstanding = _ageing(item)
    return GrniEntryResponse(
        age_band=band,
        due_date=due,
        outstanding=outstanding,
        ledger_id=entry.ledger_id,
        material=entry.material,
        plant=entry.plant,
        material_scope=item.material_scope.value,
        pr_number=entry.pr_number,
        pr_item=entry.pr_item,
        po_number=entry.po_number,
        po_item=entry.po_item,
        reservation_number=entry.reservation_number,
        reservation_item=entry.reservation_item,
        received_quantity=entry.received_quantity,
        issued_quantity=entry.issued_quantity,
        outstanding_quantity=item.outstanding_quantity,
        first_gr_date=entry.first_gr_date,
        last_gr_date=entry.latest_gr_date,
        days_since_gr=item.days_since_gr,
        threshold_days=threshold_days,
        delivery_count=entry.delivery_count,
        first_issue_date=entry.first_gi_date,
        last_issue_date=entry.latest_gi_date,
        issue_match=entry.issue_match,
        next_planned_issue_date=entry.next_planned_issue_date,
        next_planned_issue_quantity=entry.next_planned_issue_quantity,
        utilisation_status=entry.utilisation_status,
    )


@router.get("/grni", response_model=list[GrniEntryResponse])
@with_material_names()
def list_grni(
    response: Response,
    plant: str | None = Query(None),
    material: str | None = Query(None),
    min_days: int | None = Query(None, ge=0, description="Only entries at least this many days since GR."),
    age_band: str | None = Query(
        None,
        description="Months since the last GR: UP_TO_3M, 3_TO_6M, 6_TO_12M or OVER_12M (user review, Dec 2026).",
    ),
    outstanding: bool | None = Query(
        None, description="True: only lines past their due date -- the plan's next issue date, else GR + 3 months."
    ),
    include_out_of_scope: bool = Query(False, description="Include non-OAR (Min-Max/Excluded) materials."),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    snapshot: I13Snapshot | SqlSnapshot = Depends(_require_snapshot),
    config: I13Config = Depends(get_i13_config),
) -> list[GrniEntryResponse]:
    """Oldest goods receipt first. ``X-Total-Count`` carries the full count."""
    lowest, highest = _days_range(min_days, age_band)
    if isinstance(snapshot, SqlSnapshot):
        rows, total = snapshot.grni(
            plant=plant, material=material, min_days=lowest, max_days=highest, outstanding=outstanding,
            oar_only=not include_out_of_scope, limit=limit, offset=offset,
        )
        response.headers["X-Total-Count"] = str(total)
        threshold_days = config.watch.gr_not_issued_threshold_days
        return [_grni_response(item, threshold_days) for item in rows]
    items = [
        item
        for item in snapshot.grni_entries
        if (include_out_of_scope or item.material_scope is MaterialScope.OAR)
        and (not plant or item.ledger.plant == plant)
        and (not material or item.ledger.material == material)
        and (lowest is None or item.days_since_gr >= lowest)
        and (highest is None or item.days_since_gr <= highest)
        and (not outstanding or _ageing(item)[2])
    ]
    threshold = config.watch.gr_not_issued_threshold_days
    return [_grni_response(item, threshold) for item in page(items, response, limit=limit, offset=offset)]


def _filled_months(series: tuple[MonthlyConsumption, ...], months: tuple[str, ...]) -> list[MonthlyConsumption]:
    by_month = {m.month: m for m in series}
    zero = Decimal("0")
    return [by_month.get(month) or MonthlyConsumption(month, zero, 0, zero) for month in months]


def _usage_response(snapshot: I13Snapshot, key: tuple[str, str]) -> UsagePatternResponse:
    material, plant = key
    series = snapshot.monthly_consumption.get(key, ())
    watch = snapshot.watch.get(key)
    issued_months = [m for m in series if m.issued_quantity > 0]
    return UsagePatternResponse(
        material=material,
        plant=plant,
        material_scope=snapshot.scope_of(material, plant).value,
        aging_band=watch.aging_band.value if watch else None,
        stock_on_hand=watch.stock_on_hand if watch else snapshot.stock_by_key.get(key),
        average_monthly_consumption=watch.average_monthly_consumption if watch else None,
        months_of_cover=watch.months_of_cover if watch else None,
        inventory_turns=watch.inventory_turns if watch else None,
        days_since_last_movement=watch.days_since_last_movement if watch else None,
        issued_quantity_total=sum((m.issued_quantity for m in series), Decimal("0")),
        issue_count_total=sum(m.issue_count for m in series),
        active_months=len(issued_months),
        last_issue_month=issued_months[-1].month if issued_months else None,
        months=[
            MonthlyConsumptionResponse.model_validate(m) for m in _filled_months(series, snapshot.history_months)
        ],
    )


def _stored_usage_response(row, watch, months: tuple[str, ...]) -> UsagePatternResponse:
    """:func:`_usage_response` for one row of the SQL store's usage."""
    (material, plant), series, stock, scope = row
    issued_months = [m for m in series if m.issued_quantity > 0]
    if watch is not None:
        scope = watch.material_scope.value
    return UsagePatternResponse(
        material=material,
        plant=plant,
        material_scope=scope,
        aging_band=watch.aging_band.value if watch else None,
        stock_on_hand=watch.stock_on_hand if watch else stock,
        average_monthly_consumption=watch.average_monthly_consumption if watch else None,
        months_of_cover=watch.months_of_cover if watch else None,
        inventory_turns=watch.inventory_turns if watch else None,
        days_since_last_movement=watch.days_since_last_movement if watch else None,
        issued_quantity_total=sum((m.issued_quantity for m in series), Decimal("0")),
        issue_count_total=sum(m.issue_count for m in series),
        active_months=len(issued_months),
        last_issue_month=issued_months[-1].month if issued_months else None,
        months=[MonthlyConsumptionResponse.model_validate(m) for m in _filled_months(series, months)],
    )


def usage_excluded() -> frozenset[tuple[str, str]]:
    """``I13_USAGE_EXCLUDED_MATERIALS`` as (material, plant) pairs."""
    pairs = set()
    for item in get_settings().i13_usage_excluded_materials.split(","):
        plant, _, material = item.strip().partition(":")
        if plant and material:
            pairs.add((material.strip(), plant.strip()))
    return frozenset(pairs)


def _is_excluded(key: tuple[str, str], excluded: frozenset[tuple[str, str]]) -> bool:
    return (key[0].lstrip("0") or key[0], key[1]) in {(m.lstrip("0") or m, p) for m, p in excluded}


@router.get("/usage-patterns", response_model=list[UsagePatternResponse])
@with_material_names()
def list_usage_patterns(
    response: Response,
    plant: str | None = Query(None),
    material: str | None = Query(None),
    aging_band: str | None = Query(None),
    include_out_of_scope: bool = Query(False, description="Include non-OAR (Min-Max/Excluded) materials."),
    # Up to 2,000 a page so an export of every OAR position (about 14,000) takes a few requests.
    limit: int = Query(50, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    snapshot: I13Snapshot | SqlSnapshot = Depends(_require_snapshot),
) -> list[UsagePatternResponse]:
    """Material-plants with any movement history, most issued first.

    ``X-I13-History-Months`` names the first and last month the delivered
    movement history covers (e.g. ``2025-08..2026-08``). From the SQL store,
    the last ``I13_USAGE_HISTORY_MONTHS`` of it. VZI's internal materials
    (``I13_USAGE_EXCLUDED_MATERIALS``) are left out.
    """
    excluded = usage_excluded()
    if isinstance(snapshot, SqlSnapshot):
        rows, total = snapshot.usage(
            plant=plant, material=material, aging_band=aging_band, oar_only=not include_out_of_scope,
            limit=limit, offset=offset, excluded=excluded,
        )
        response.headers["X-Total-Count"] = str(total)
        months = snapshot.history_months
        if months:
            response.headers["X-I13-History-Months"] = f"{months[0]}..{months[-1]}"
        watch = snapshot.watch_for_keys(row[0] for row in rows)
        return [_stored_usage_response(row, watch.get(row[0]), months) for row in rows]
    wanted_band = aging_band.upper() if aging_band else None
    keys = [
        key
        for key in snapshot.monthly_consumption
        if (not plant or key[1] == plant)
        and (not material or key[0] == material)
        and (include_out_of_scope or snapshot.scope_of(*key) is MaterialScope.OAR)
        and not _is_excluded(key, excluded)
        and (
            wanted_band is None
            or ((w := snapshot.watch.get(key)) is not None and w.aging_band.value == wanted_band)
        )
    ]
    issued_total = {
        key: sum((m.issued_quantity for m in snapshot.monthly_consumption[key]), Decimal("0")) for key in keys
    }
    keys.sort(key=lambda k: (-issued_total[k], k))
    months = snapshot.history_months
    if months:
        response.headers["X-I13-History-Months"] = f"{months[0]}..{months[-1]}"
    return [_usage_response(snapshot, key) for key in page(keys, response, limit=limit, offset=offset)]


@router.get("/usage-patterns/{material}/{plant}", response_model=UsagePatternResponse)
def get_usage_pattern(
    material: str, plant: str, snapshot: I13Snapshot | SqlSnapshot = Depends(_require_snapshot)
) -> UsagePatternResponse:
    key = (material, plant)
    if isinstance(snapshot, SqlSnapshot):
        row = snapshot.usage_for(material, plant)
        watch = snapshot.watch_row(material, plant)
        if row is None and watch is None:
            raise HTTPException(status_code=404, detail="No movement history for this material/plant")
        if row is None:
            row = (key, (), watch.stock_on_hand, watch.material_scope.value)
        return _stored_usage_response(row, watch, snapshot.history_months)
    if key not in snapshot.monthly_consumption and key not in snapshot.watch:
        raise HTTPException(status_code=404, detail="No movement history for this material/plant")
    return _usage_response(snapshot, key)
