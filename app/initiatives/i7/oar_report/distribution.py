"""What the latest recommendation run did, by sizing method: a read of ``i7_recommendation`` and nothing more.

The rows read are the newest, not-superseded recommendation of each OAR material-plant (the ones the app shows). Everything
here is counting; the arithmetic is on plain :class:`RecRow` objects so it is testable without a database.

Limits, printed in the report:

* The calculation trace is stored as text cut at 2,000 characters. A flag or comparison that lives only in the trace
  (``rop_floor_applied``, the shadow values) is missing from a row whose trace was cut; those rows are counted, not guessed.
* A row held in the approval chain keeps the numbers it was approved on, which may come from an earlier run.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Iterable, Sequence

SLOW_PATTERNS = ("INTERMITTENT", "LUMPY")
FLAG_ROP_FLOOR = "ROP_FLOOR_APPLIED"


@dataclass(frozen=True)
class RecRow:
    material: str
    plant: str
    status: str
    criticality: str | None = None
    history_tier: str | None = None
    eligibility: str | None = None
    method_requested: str | None = None
    method_used: str | None = None
    model_type: str | None = None
    fallback_reason: str | None = None
    demand_pattern: str | None = None
    flags: tuple[str, ...] = ()
    action: str | None = None
    values_source: str | None = None
    rop: Decimal | None = None
    max_stock: Decimal | None = None
    trace: dict[str, str] = field(default_factory=dict)
    generated_at: datetime | None = None

    @property
    def is_sized(self) -> bool:
        return self.rop is not None and self.max_stock is not None and self.values_source != "INSURANCE_MINIMUM"


def parse_trace(text: str | None) -> dict[str, str]:
    """``key=value;key=value`` (the stored text). A fragment with no ``=`` -- the cut end of a long trace -- is dropped."""
    out: dict[str, str] = {}
    for part in (text or "").split(";"):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            out[key.strip()] = value.strip()
    return out


def _share(count: int, total: int) -> float | None:
    return count / total if total else None


def _sorted(counter: Counter) -> list[tuple[Any, int]]:
    return sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0])))


def by_method(rows: Sequence[RecRow]) -> list[dict[str, Any]]:
    """Rows by the method requested, the one that answered and the model."""
    counter: Counter = Counter((r.method_requested or "(before sizing methods)", r.method_used or "(none)", r.model_type or "") for r in rows)
    return [
        {"method_requested": req, "method_used": used, "model_type": model, "rows": n, "share": _share(n, len(rows))}
        for (req, used, model), n in _sorted(counter)
    ]


def fallbacks(rows: Sequence[RecRow]) -> list[dict[str, Any]]:
    """Why a method did not answer: the first step of the chain, and the whole chain. Rows that did not fall back are omitted."""
    chains = Counter(r.fallback_reason for r in rows if r.fallback_reason)
    total = sum(chains.values())
    return [
        {"first_reason": chain.split(";")[0], "chain": chain, "rows": n, "share_of_fallbacks": _share(n, total)}
        for chain, n in _sorted(chains)
    ]


def tier_by_criticality(rows: Sequence[RecRow]) -> list[dict[str, Any]]:
    """History tier x criticality x conversion eligibility, with how many of each were sized."""
    counts: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        key = (r.history_tier or "(none)", r.criticality or "(none)", r.eligibility or "(none)")
        counts[key][0] += 1
        counts[key][1] += 1 if r.is_sized else 0
    return [
        {"history_tier": t, "criticality": c, "eligibility": e, "rows": n, "sized": s}
        for (t, c, e), (n, s) in sorted(counts.items())
    ]


def review_counts(rows: Sequence[RecRow]) -> list[dict[str, Any]]:
    """The criticality-review path: rows waiting for a decision, closed as a downgrade, or on the insurance minimum."""
    waiting = sum(1 for r in rows if r.action == "CRITICALITY_REVIEW" and r.status == "NOT_EVALUABLE")
    flagged = sum(1 for r in rows if "CRITICALITY_REVIEW" in r.flags and r.is_sized)
    downgrade = sum(1 for r in rows if r.status == "DOWNGRADE_RECOMMENDED")
    insured = sum(1 for r in rows if r.values_source == "INSURANCE_MINIMUM")
    return [
        {"what": "CRITICALITY_REVIEW: no value, waiting for a reviewer", "rows": waiting},
        {"what": "CRITICALITY_REVIEW flag beside a sized value (critical, sparse history)", "rows": flagged},
        {"what": "DOWNGRADE_RECOMMENDED: reviewer chose Normal (pending change in SAP)", "rows": downgrade},
        {"what": "Insurance minimum chosen by a reviewer", "rows": insured},
    ]


def flag_frequency(rows: Sequence[RecRow]) -> list[dict[str, Any]]:
    """How often each review flag appears among the SIZED rows, overall and for slow movers (INTERMITTENT / LUMPY).

    ``ROP_FLOOR_APPLIED`` is read from the trace (``rop_floor_applied=true``: the exact tail gave 0 and the ROP was raised to 1).
    """
    sized = [r for r in rows if r.is_sized]
    slow = [r for r in sized if r.demand_pattern in SLOW_PATTERNS]
    truncated = sum(1 for r in sized if r.method_used in ("oar_statistic", "oar_model") and "rop_floor_applied" not in r.trace and r.trace.get("path") == "COMPOUND_POISSON_EXACT_TAIL")

    def flags_of(r: RecRow) -> set[str]:
        out = set(r.flags)
        if r.trace.get("rop_floor_applied") == "true":
            out.add(FLAG_ROP_FLOOR)
        return out

    names = sorted({f for r in sized for f in flags_of(r)})
    rows_out = []
    for name in names:
        n = sum(1 for r in sized if name in flags_of(r))
        ns = sum(1 for r in slow if name in flags_of(r))
        rows_out.append(
            {"flag": name, "rows": n, "share_of_sized": _share(n, len(sized)), "slow_mover_rows": ns, "share_of_slow_movers": _share(ns, len(slow))}
        )
    rows_out.append({"flag": "(sized rows)", "rows": len(sized), "share_of_sized": 1.0 if sized else None, "slow_mover_rows": len(slow), "share_of_slow_movers": 1.0 if slow else None})
    if truncated:
        rows_out.append({"flag": "(exact-tail rows whose trace was cut: floor unknown)", "rows": truncated, "share_of_sized": _share(truncated, len(sized)), "slow_mover_rows": None, "share_of_slow_movers": None})
    return rows_out


def sba_share(rows: Sequence[RecRow]) -> list[dict[str, Any]]:
    """How much of the output SBA (and SES, and LightGBM) answered (the design expects it to be rare: it needs at least one expected demand event in the lead time)."""
    sized = [r for r in rows if r.is_sized]
    model = [r for r in sized if r.method_used == "oar_model"]
    sba = [r for r in model if r.model_type == "sba"]
    ses = [r for r in model if r.model_type == "ses"]
    lightgbm = [r for r in model if r.model_type == "lightgbm"]
    few = sum(1 for r in rows if r.fallback_reason and "FEW_EXPECTED_EVENTS_IN_LEAD_TIME" in r.fallback_reason)
    return [
        {"what": "sized rows", "rows": len(sized), "share_of_sized": 1.0 if sized else None},
        {"what": "answered by SBA", "rows": len(sba), "share_of_sized": _share(len(sba), len(sized))},
        {"what": "answered by SES", "rows": len(ses), "share_of_sized": _share(len(ses), len(sized))},
        {"what": "answered by LightGBM", "rows": len(lightgbm), "share_of_sized": _share(len(lightgbm), len(sized))},
        {"what": "SBA stepped aside: fewer than the minimum expected events in the lead time", "rows": few, "share_of_sized": _share(few, len(sized))},
    ]


def comparator(row: RecRow) -> tuple[str, int | None, int | None] | tuple[None, None, None]:
    """What this row is compared with: ``(name, rop, max)``.

    Under an own-usage method the comparison is the similarity value (``shadow_similarity_*``, stored from the donor run);
    under ``similarity`` it is the own-usage statistic (``shadow_oar_statistic_*``). ``(None, ...)`` when the trace has none.
    """
    name = "oar_statistic" if row.method_used == "similarity" else "similarity"
    rop, mx = row.trace.get(f"shadow_{name}_rop"), row.trace.get(f"shadow_{name}_max")
    if rop is None or mx is None:
        return None, None, None
    try:
        return name, int(Decimal(rop)), int(Decimal(mx))
    except ArithmeticError:
        return None, None, None


def versus_similarity(rows: Sequence[RecRow]) -> list[dict[str, Any]]:
    """Of the sized rows, how many get different numbers than the other approach would give.

    Needs the shadow comparison on (``I7_OAR_SIZING_SHADOW=true``). ``no comparator`` counts rows with none in the trace (shadow off,
    the donor run did not cover the material, or the trace was cut).
    """
    sized = [r for r in rows if r.is_sized]
    tally: dict[str, Counter] = defaultdict(Counter)
    for r in sized:
        name, rop, mx = comparator(r)
        if name is None:
            tally["(none)"]["no comparator"] += 1
            continue
        t = tally[name]
        t["compared"] += 1
        if (rop, mx) == (int(r.rop), int(r.max_stock)):
            t["same ROP and max"] += 1
        else:
            t["ROP higher than comparator" if int(r.rop) > rop else "ROP lower than comparator" if int(r.rop) < rop else "ROP equal, max differs"] += 1
    out = []
    for name, t in sorted(tally.items()):
        for what, n in sorted(t.items()):
            out.append({"comparator": name, "what": what, "rows": n, "share_of_sized": _share(n, len(sized))})
    return out


def distribution_report(rows: Sequence[RecRow]) -> dict[str, list[dict[str, Any]]]:
    return {
        "by_method": by_method(rows),
        "fallbacks": fallbacks(rows),
        "tier_by_criticality": tier_by_criticality(rows),
        "review": review_counts(rows),
        "flags": flag_frequency(rows),
        "sba_share": sba_share(rows),
        "versus_comparator": versus_similarity(rows),
    }


# --- The database read ----------------------------------------------------------------------------------------------------


def load_rows(session) -> list[RecRow]:
    """The newest not-superseded OAR recommendation of every material-plant."""
    from sqlalchemy import func, select

    from app.models.i7_recommendation import Recommendation, not_superseded

    newest = (
        select(func.max(Recommendation.id))
        .where(not_superseded(), Recommendation.is_oar.is_(True))
        .group_by(Recommendation.sap_material_number, Recommendation.sap_plant_code)
    )
    out = []
    for r in session.execute(select(Recommendation).where(Recommendation.id.in_(newest))).scalars():
        out.append(
            RecRow(
                material=r.sap_material_number, plant=r.sap_plant_code, status=r.status, criticality=r.criticality,
                history_tier=r.sizing_history_tier, eligibility=r.conversion_eligibility,
                method_requested=r.sizing_method_requested, method_used=r.sizing_method_used, model_type=r.sizing_model_type,
                fallback_reason=r.sizing_fallback_reason, demand_pattern=r.sizing_demand_pattern,
                flags=tuple(f for f in (r.sizing_review_flags or "").split(";") if f), action=r.sizing_action,
                values_source=r.values_source, rop=r.recommended_rop, max_stock=r.recommended_max_stock,
                trace=parse_trace(r.calculation_trace), generated_at=r.generated_at,
            )
        )
    return out
