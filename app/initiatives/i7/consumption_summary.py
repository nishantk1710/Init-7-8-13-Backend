"""How much, and how often, a material-plant was used in the latest 12 months, for the list tables.

The three recommendation tables (Stock item, OAR to Stock item and Stock item to OAR) show one "Consumption (12M)"
column. Each row's figures come from here, in one query for the whole page, so the column costs no request per row.

The rules are the ones the conversion rules already use, so the column agrees with them:

* **Quantity** is the net issued quantity (issues minus reversals) of each month, floored at zero per month, added
  over the window. A month goes negative when a reversal posts after the issue it cancels; demand is not negative, so
  that month counts as zero (the same floor ``features.builder._densify`` and the detail chart apply).
* **Issues** are issue transactions minus reversal transactions over the whole window, floored at zero as a whole --
  the count the Stock item to OAR rule reads (``reverse_conversion.metrics``).
* **Months used** are the months of the window whose net quantity is above zero.
* **Last used** is the latest month up to the window's end with net quantity above zero, from any history staged, so
  a row with no use in the window can still say when it was last used.

Read-only. Nothing here is stored. With no usable window there are no figures at all, never a guess.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.initiatives.i7.features.builder import observation_window
from app.initiatives.i7.features.consumption_window import WindowStatus
from app.models.i7_features import FeatureBuildRun
from app.models.i7_staging import StagedConsumption

WINDOW_MONTHS = 12
"""The column's window: the latest 12 complete months."""

_ZERO = Decimal(0)


@dataclass(frozen=True)
class StagedMonth:
    """One staged month of one material-plant, as ``i7_staged_consumption`` holds it."""

    period: date
    quantity: Decimal
    issue_count: int
    reversal_count: int
    unit_of_measure: str | None = None


@dataclass(frozen=True)
class WindowConsumption:
    """One material-plant's use over the window. See the module docstring for each rule."""

    window_start: date
    window_end: date
    months: int
    quantity: Decimal
    issue_count: int
    months_with_use: int
    last_used: date | None
    unit_of_measure: str | None


def _first_of_month(value: date) -> date:
    return value.replace(day=1)


def _add_months(value: date, months: int) -> date:
    index = value.year * 12 + (value.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def window_start_for(window_end: date, months: int = WINDOW_MONTHS) -> date:
    """The first month of the ``months``-month window that ends with ``window_end``'s month."""
    return _add_months(_first_of_month(window_end), -(months - 1))


def summarise(staged: Iterable[StagedMonth], *, window_end: date, months: int = WINDOW_MONTHS) -> WindowConsumption:
    """Measure one material-plant's months over the window ending with ``window_end``'s month.

    ``staged`` may hold rows before the window (they decide only ``last_used``), rows after it (ignored) and several
    rows for one month (added together)."""
    end = _first_of_month(window_end)
    start = window_start_for(end, months)

    quantity: dict[date, Decimal] = defaultdict(lambda: _ZERO)
    issues: dict[date, int] = defaultdict(int)
    unit: str | None = None
    for row in staged:
        period = _first_of_month(row.period)
        if period > end:
            continue
        quantity[period] += row.quantity
        issues[period] += row.issue_count - row.reversal_count
        if unit is None and row.unit_of_measure:
            unit = row.unit_of_measure

    used = sorted(period for period, total in quantity.items() if total > _ZERO)
    in_window = [period for period in used if period >= start]
    return WindowConsumption(
        window_start=start,
        window_end=end,
        months=months,
        quantity=sum((quantity[period] for period in in_window), _ZERO),
        issue_count=max(sum(count for period, count in issues.items() if period >= start), 0),
        months_with_use=len(in_window),
        last_used=used[-1] if used else None,
        unit_of_measure=unit,
    )


def monthly_issue_counts(staged: Iterable[StagedMonth]) -> dict[date, int]:
    """Net issue transactions of each month (issues minus reversals, floored at zero per month), for a chart's
    Issues row. A month with no staged row is absent: the caller reads it as 0."""
    counts: dict[date, int] = defaultdict(int)
    for row in staged:
        counts[_first_of_month(row.period)] += row.issue_count - row.reversal_count
    return {period: max(count, 0) for period, count in counts.items()}


# --- Reading the staged months -----------------------------------------------------------------


def fetch_staged_months(
    session: Session, keys: Iterable[tuple[str, str]], *, up_to: date
) -> dict[tuple[str, str], list[StagedMonth]]:
    """Every staged month up to ``up_to`` of each ``(material, plant)`` in ``keys``, in one query, oldest first.

    Filtered by material in SQL and by the exact pair here (as ``reverse_conversion.repository.fetch_alternatives``
    does), so the query needs no tuple ``IN``. A pair with nothing staged is absent."""
    wanted = set(keys)
    if not wanted:
        return {}
    statement = (
        select(
            StagedConsumption.sap_material_number,
            StagedConsumption.sap_plant_code,
            StagedConsumption.period,
            StagedConsumption.quantity,
            StagedConsumption.issue_count,
            StagedConsumption.reversal_count,
            StagedConsumption.unit_of_measure,
        )
        .where(
            StagedConsumption.sap_material_number.in_(sorted({material for material, _ in wanted})),
            StagedConsumption.period <= _first_of_month(up_to),
        )
        .order_by(StagedConsumption.period)
    )
    found: dict[tuple[str, str], list[StagedMonth]] = defaultdict(list)
    for material, plant, period, quantity, issue_count, reversal_count, unit in session.execute(statement):
        if (material, plant) in wanted:
            found[(material, plant)].append(
                StagedMonth(period, quantity, issue_count or 0, reversal_count or 0, unit)
            )
    return dict(found)


def window_consumption_for(
    session: Session,
    keys: Iterable[tuple[str, str]],
    *,
    window_end: date,
    months: int = WINDOW_MONTHS,
) -> dict[tuple[str, str], WindowConsumption]:
    """:func:`summarise` for every ``(material, plant)`` in ``keys``, in one query. A pair with nothing staged was not
    used in the window (staging keeps only months with a movement), so it answers zero use and no last-used month."""
    wanted = set(keys)
    staged = fetch_staged_months(session, wanted, up_to=window_end)
    return {key: summarise(staged.get(key, ()), window_end=window_end, months=months) for key in wanted}


def recommendation_window_end(session: Session) -> date | None:
    """The month the Stock item and OAR recommendations' consumption runs to: the end of the demand window the latest
    feature run recorded (the window the detail chart shows), or the extract's last staged month for a run built
    before windows were recorded. ``None`` when there is no usable window -- the column then says it is not
    available rather than counting months nobody observed.

    Reads the recorded window itself rather than through ``latest_run_window``, which rolls the session back when its
    table is missing: this runs inside list requests and report generation, where a rollback would throw away work the
    caller has not committed."""
    try:
        recorded = session.execute(
            select(FeatureBuildRun.window_status, FeatureBuildRun.window_end)
            .where(FeatureBuildRun.status == "succeeded")
            .order_by(FeatureBuildRun.id.desc())
            .limit(1)
        ).first()
    except (OperationalError, ProgrammingError):
        recorded = None  # the window was never recorded here: the same as a run built before windows existed
    if recorded is not None and recorded.window_status is not None:
        if recorded.window_status != WindowStatus.USABLE.value or recorded.window_end is None:
            return None
        return recorded.window_end
    window = observation_window(session)
    return window[1] if window else None
