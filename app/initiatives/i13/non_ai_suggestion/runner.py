"""Size the Non-AI reservation items not sized yet, and store them.

Runs after detection (``notification_jobs.run_exception_detection``), behind
``I13_NON_AI_SUGGESTION_ENABLED``, at most ``I13_NON_AI_SUGGESTION_BATCH``
items a run so the nightly job stays short; ``backfill`` in ``__main__`` runs
it to the end. Reads first, then writes, then the caller commits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.assistant.savings import UnitPrice, unit_price
from app.core.config import get_settings
from app.core.logging import get_logger
from app.initiatives.i13 import demand_pattern as dp
from app.initiatives.i13.non_ai_suggestion import sources, store
from app.initiatives.i13.non_ai_suggestion.compute import DayInputs, Sized, history_last_month, rule_version, size

logger = get_logger(__name__)

Key = tuple[str, str]

def newest_first(keys) -> list[Key]:
    """Highest reservation number first, compared as numbers: as text, "990386"
    sorts above "4100012345" and an old 6-digit series came first."""
    return sorted(keys, key=lambda k: (int(k[0]) if k[0].isdigit() else -1, k[0], k[1]), reverse=True)


#: Items found unsizable in this process (no live RESB row, or no date at all).
#: Nothing is stored for them, so without this they would be read again every
#: run and, past the batch size, keep real ones waiting. A restart re-checks them.
_UNSIZABLE: set[Key] = set()


@dataclass
class RefreshResult:
    candidates: int = 0
    """Non-AI reservation items detection knows of."""
    to_size: int = 0
    """Of those, not sized yet (or sized with an older rule)."""
    sized: int = 0
    not_in_resb: int = 0
    """No live RESB row: deleted (XLOEK), a receipt, zero quantity, or not in the extract."""
    no_day: int = 0
    """Neither a raised nor a requirement date."""
    remaining: int = 0
    """Left for the next run (the batch limit)."""
    errors: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return (
            f"{self.sized} sized of {self.to_size} to size ({self.candidates} Non-AI items); "
            f"{self.not_in_resb} not in RESB, {self.no_day} with no raised date (CRDAT), "
            f"{self.remaining} left for the next run"
        )


def refresh(
    db: Session,
    snapshot: Any,
    *,
    force: bool = False,
    limit: int | None = None,
    only: list[Key] | None = None,
) -> RefreshResult:
    """Size and store up to ``limit`` Non-AI items not yet sized with today's
    rule (every one with ``force``). ``snapshot`` is the served I13 snapshot:
    the monthly issues come from it, the Usage Pattern tab's own series."""
    settings = get_settings()
    level = settings.i13_qty_pattern_service_level
    months = settings.i13_qty_pattern_history_months
    version = rule_version(level, months)
    limit = settings.i13_non_ai_suggestion_batch if limit is None else limit

    candidates = only if only is not None else sources.non_ai_keys(db)
    stored = store.versions(db)
    todo = [k for k in candidates if force or stored.get(k) != version]
    result = RefreshResult(candidates=len(candidates), to_size=len(todo))
    if not (force or only is not None):
        # Newest reservation first, skipping what this process already found unsizable.
        todo = newest_first(k for k in todo if k not in _UNSIZABLE)
    batch, result.remaining = todo[:limit], max(0, len(todo) - limit)
    if not batch:
        return result

    rows, unsizable, no_day = size_keys(db, batch, history_from=_snapshot_history(snapshot))
    result.not_in_resb = len(unsizable) - no_day
    result.no_day = no_day
    _UNSIZABLE.update(unsizable)
    result.sized = store.save(db, rows)
    logger.info("AI on the day: %s", result)
    return result


#: (material, plant, last month, months) -> the monthly series and the month it ends.
HistoryFrom = Callable[[str, str, str, int, DayInputs], tuple[list[dp.MonthIssue], str]]


def _snapshot_history(snapshot: Any) -> HistoryFrom:
    """The served I13 snapshot's monthly issues: the Usage Pattern tab's own series."""

    def history(material: str, plant: str, last_month: str, months: int, _inputs: DayInputs):
        found = dp.history_from_snapshot(snapshot, material, plant, last_month=last_month, months=months)
        return list(found.series), found.last_month

    return history


def movement_history(material: str, plant: str, last_month: str, months: int, inputs: DayInputs):
    """The same series built from the MSEG rows just read -- the snapshot's own
    function (``snapshot._monthly_consumption``), for a run with no snapshot it
    can read (``preview`` against another environment's database)."""
    from app.initiatives.i13.snapshot import _monthly_consumption

    monthly = _monthly_consumption(inputs.issue_rows).get((material, plant), ())
    pairs = [(m.month, m.issued_quantity) for m in monthly]
    return dp.history_window(pairs, last_month, months), last_month


def movements_from(lines: Any, cap: str | None, months: int) -> date | None:
    """The earliest posting date any of ``lines`` needs from MSEG: one month
    before the start of its ``months`` of history (a reversal there may pair
    with an issue just before), and never after its own day (the stock rebuild
    walks back from today to the day). None when no line has a day."""
    earliest: date | None = None
    for line in lines:
        day = line.day
        if day is None:
            continue
        year, month = map(int, history_last_month(day, cap).split("-"))
        index = year * 12 + month - 1 - months
        start = min(date(index // 12, index % 12 + 1, 1), day)
        earliest = start if earliest is None else min(earliest, start)
    return earliest


def size_keys(
    db: Session, keys: list[Key], *, history_from: HistoryFrom, inputs_out: dict | None = None
) -> tuple[list[Sized], set[Key], int]:
    """Size ``keys`` without storing anything: ``(rows, keys not sized, of which undated)``.
    ``inputs_out`` receives each (material, plant)'s day inputs, for a caller that reports on them."""
    settings = get_settings()
    level = settings.i13_qty_pattern_service_level
    months = settings.i13_qty_pattern_history_months
    cap = settings.i13_qty_pattern_last_month

    lines = sources.reservation_lines(db, keys)
    unsizable = {k for k in keys if k not in lines}
    pairs = {(line.material, line.plant) for line in lines.values()}
    inputs = sources.day_inputs(db, pairs, since=movements_from(lines.values(), cap, months))
    if inputs_out is not None:
        inputs_out.update(inputs)
    prices: dict[Key, UnitPrice] = {pair: unit_price(db, *pair) for pair in pairs}

    rows: list[Sized] = []
    no_day = 0
    for key in keys:
        line = lines.get(key)
        if line is None:
            continue
        day = line.day
        if day is None:
            no_day += 1
            unsizable.add(key)
            continue
        pair = (line.material, line.plant)
        day_inputs = inputs.get(pair, DayInputs(current_stock=None))
        series, last_month = history_from(line.material, line.plant, history_last_month(day, cap), months, day_inputs)
        sized = size(line, series, last_month, day_inputs, prices[pair], level=level, history_months=months)
        if sized is not None:
            rows.append(sized)
    return rows, unsizable, no_day
