"""Size the Non-AI reservation items not sized yet, and store them.

Runs after detection (``notification_jobs.run_exception_detection``), behind
``I13_NON_AI_SUGGESTION_ENABLED``, at most ``I13_NON_AI_SUGGESTION_BATCH``
items a run so the nightly job stays short; ``backfill`` in ``__main__`` runs
it to the end. Reads first, then writes, then the caller commits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.assistant.savings import UnitPrice, unit_price
from app.core.config import get_settings
from app.core.logging import get_logger
from app.initiatives.i13 import demand_pattern as dp
from app.initiatives.i13.non_ai_suggestion import sources, store
from app.initiatives.i13.non_ai_suggestion.compute import DayInputs, history_last_month, rule_version, size

logger = get_logger(__name__)

Key = tuple[str, str]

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
            f"{self.not_in_resb} not in RESB, {self.no_day} undated, {self.remaining} left for the next run"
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
    cap = settings.i13_qty_pattern_last_month
    version = rule_version(level, months)
    limit = settings.i13_non_ai_suggestion_batch if limit is None else limit

    candidates = only if only is not None else sources.non_ai_keys(db)
    stored = store.versions(db)
    todo = [k for k in candidates if force or stored.get(k) != version]
    result = RefreshResult(candidates=len(candidates), to_size=len(todo))
    if not (force or only is not None):
        # Newest reservation first, skipping what this process already found unsizable.
        todo = sorted((k for k in todo if k not in _UNSIZABLE), reverse=True)
    batch, result.remaining = todo[:limit], max(0, len(todo) - limit)
    if not batch:
        return result

    lines = sources.reservation_lines(db, batch)
    result.not_in_resb = len(batch) - len(lines)
    _UNSIZABLE.update(k for k in batch if k not in lines)
    pairs = {(line.material, line.plant) for line in lines.values()}
    inputs = sources.day_inputs(db, pairs)
    prices: dict[Key, UnitPrice] = {pair: unit_price(db, *pair) for pair in pairs}

    rows = []
    for key in batch:
        line = lines.get(key)
        if line is None:
            continue
        day = line.day
        if day is None:
            result.no_day += 1
            _UNSIZABLE.add(key)
            continue
        last_month = history_last_month(day, cap)
        history = dp.history_from_snapshot(snapshot, line.material, line.plant, last_month=last_month, months=months)
        sized = size(
            line,
            history.series,
            history.last_month,
            inputs.get((line.material, line.plant), DayInputs(current_stock=None)),
            prices[(line.material, line.plant)],
            level=level,
            history_months=months,
        )
        if sized is not None:
            rows.append(sized)
    result.sized = store.save(db, rows)
    logger.info("AI on the day: %s", result)
    return result
