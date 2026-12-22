"""The step-by-step calculation behind an OAR row's reorder point and max, for the "i" dialog.

DETERMINISTIC and read-only: every step is filled from the row and its calculation trace (what the sizer stored); nothing is recalculated except
display arithmetic on those stored figures (a table of chances from the stored expected-demands figure, and the same square-root expression the
sizer used, shown with its numbers). Numbers are shown to 2 decimals. No AI.

A step is ``{title, formula, numbers, result, note, table}``; the dialog shows them in order, then the raw trace under "Technical details".
There is one walkthrough per way a row was sized: the normal approximation, the compound-Poisson cover, the exact tail, SES / SBA, LightGBM and
similarity.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Mapping

from app.initiatives.i7.recommendations.oar_reason import SIMILARITY, dec, month_label


def f2(value: Any) -> str:
    """A figure to two decimals; a whole number stays whole."""
    d = dec(value)
    if d is None:
        return "?"
    if d == d.to_integral_value():
        return f"{int(d):,}"
    return f"{d:,.2f}"


def step(title: str, *, formula: str | None = None, numbers: str | None = None, result: str | None = None,
         note: str | None = None, table: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"title": title, "formula": formula, "numbers": numbers, "result": result, "note": note, "table": table}


def _sq(value: Any) -> Decimal | None:
    d = dec(value)
    return d * d if d is not None else None


def _levels(trace: Mapping[str, str]) -> tuple[str, str]:
    """``(service level as a percent, z)``: ``85%`` and ``1.04``."""
    level = dec(trace.get("service_level"))
    return (f"{int((level * 100).quantize(Decimal(1)))}%" if level is not None else "?", f2(trace.get("z_factor")))


def _lead_time_step(trace: Mapping[str, str]) -> dict[str, Any] | None:
    days, months = dec(trace.get("lead_time_days")), dec(trace.get("lead_time_months"))
    if days is None or months is None or months == 0:
        return None
    return step(
        "Lead time in months",
        formula="Lₘ = lead time in days ÷ 30.44",
        numbers=f"{f2(days)} ÷ {f2(days / months)}",
        result=f"Lₘ = {f2(months)} months",
    )


def _reorder_point_step(row: Any, trace: Mapping[str, str]) -> dict[str, Any]:
    return step(
        "Reorder point",
        formula="ROP = round up (expected usage + cover)",
        numbers=f"round up ({f2(trace.get('expected_lead_time_demand'))} + {f2(trace.get('variability_cover'))})",
        result=f"ROP = {f2(row.recommended_rop)}",
    )


def _max_step(rop: Any, maximum: Any, trace: Mapping[str, str]) -> dict[str, Any] | None:
    cycle, issue, months = dec(trace.get("order_cycle_term")), dec(trace.get("issue_size_term")), trace.get("order_cycle_months")
    if dec(rop) is None or dec(maximum) is None or cycle is None or issue is None:
        return None
    bigger = max(cycle, issue)
    return step(
        "Maximum stock",
        formula=f"Max = ROP + larger of (monthly usage × {months} months, usual issue size)",
        numbers=f"{f2(rop)} + larger of ({f2(cycle)}, {f2(issue)}) = {f2(rop)} + {f2(bigger)}",
        result=f"Max = {f2(maximum)}",
        note="Raised to the reorder point: a maximum is never below it." if trace.get("max_stock_floor_applied") == "true" else None,
    )


def _buffer_step(rop: Any, trace: Mapping[str, str]) -> dict[str, Any] | None:
    expected = dec(trace.get("expected_lead_time_demand"))
    if dec(rop) is None or expected is None:
        return None
    return step(
        "Buffer inside the reorder point",
        formula="Buffer = ROP − expected usage while waiting",
        numbers=f"{f2(rop)} − {f2(expected)}",
        result=f"{f2(dec(rop) - expected)} units. There is no separate safety stock.",
    )


def _chance_table(lam: Decimal, events: int | None) -> dict[str, Any]:
    chance, cumulative, rows = math.exp(-float(lam)), 0.0, []
    stop = min((events if events is not None else 3) + 1, 7)
    for n in range(0, stop + 1):
        if n > 0:
            chance *= float(lam) / n
        cumulative += chance
        rows.append([str(n), f"{chance * 100:.1f}%", f"{cumulative * 100:.1f}%"])
    return {"headers": ["Demands while waiting", "Chance", "Adds up to"], "rows": rows}


def _compound_poisson_steps(row: Any, trace: Mapping[str, str], exact: bool) -> list[dict[str, Any] | None]:
    pct, z = _levels(trace)
    lam = dec(trace.get("lambda_lead_time"))
    steps: list[dict[str, Any] | None] = [
        _lead_time_step(trace),
        step(
            "Average gap between demand months",
            formula="p = window months ÷ demand months",
            numbers=f"{trace.get('usage_window_months')} ÷ {trace.get('usage_demand_months')}",
            result=f"p = {f2(trace.get('p_interval_months'))} months",
        ),
        step("Expected demands while waiting", formula="λ = Lₘ ÷ p",
             numbers=f"{f2(trace.get('lead_time_months'))} ÷ {f2(trace.get('p_interval_months'))}", result=f"λ = {f2(lam)}"),
        step("Expected usage while waiting", formula="λ × average size of a demand",
             numbers=f"{f2(lam)} × {f2(trace.get('mu_nz'))}", result=f"{f2(trace.get('expected_lead_time_demand'))} units"),
    ]
    if exact and lam is not None:
        events = dec(trace.get("events_k"))
        covered = dec(trace.get("tail_probability"))
        steps.append(step(
            f"Smallest stock that covers {pct} of cases",
            formula="add up the chance of 0, 1, 2 … demands (and their sizes) until the target is reached",
            result=f"{f2(trace.get('tail_quantile'))} units (it covers {f2(covered * 100 if covered is not None else None)}% of cases)",
            table=_chance_table(lam, int(events) if events is not None else None),
        ))
        if dec(trace.get("normal_approximation_rop")) is not None:
            steps.append(step(
                "Why not the quick formula",
                note=(f"Fewer than 1 demand is expected while waiting, so the normal formula (which gave "
                      f"{f2(trace.get('normal_approximation_rop'))}) is not reliable."),
            ))
        steps.append(step("Reorder point", result=f"ROP = {f2(row.recommended_rop)}"))
    else:
        steps.append(step(
            "Cover for variability",
            formula="cover = z × √(λ × (σ² + μ²))",
            numbers=f"{z} × √({f2(lam)} × ({f2(_sq(trace.get('sigma_nz')))} + {f2(_sq(trace.get('mu_nz')))}))",
            result=f"{f2(trace.get('variability_cover'))} units",
            note=f"z = {z} comes from the {pct} service level.",
        ))
        steps.append(_reorder_point_step(row, trace))
    return steps


def _normal_steps(row: Any, trace: Mapping[str, str]) -> list[dict[str, Any] | None]:
    pct, z = _levels(trace)
    return [
        _lead_time_step(trace),
        step("Usual monthly usage and how much it varies", formula="D = average units a month; σ = how much a month varies",
             result=f"D = {f2(trace.get('d_avg'))} units, σ = {f2(trace.get('sigma_d'))}"),
        step("Lead time variation", formula="σL = lead time spread in months", result=f"σL = {f2(trace.get('sigma_lead_time_months'))} months"),
        step("Expected usage while waiting", formula="D × Lₘ",
             numbers=f"{f2(trace.get('d_avg'))} × {f2(trace.get('lead_time_months'))}", result=f"{f2(trace.get('expected_lead_time_demand'))} units"),
        step("Cover for variability", formula="cover = z × √(Lₘ × σ² + D² × σL²)",
             numbers=(f"{z} × √({f2(trace.get('lead_time_months'))} × {f2(_sq(trace.get('sigma_d')))} "
                      f"+ {f2(_sq(trace.get('d_avg')))} × {f2(_sq(trace.get('sigma_lead_time_months')))})"),
             result=f"{f2(trace.get('variability_cover'))} units", note=f"z = {z} comes from the {pct} service level."),
        _reorder_point_step(row, trace),
    ]


def _model_steps(row: Any, trace: Mapping[str, str], model: str | None) -> list[dict[str, Any] | None]:
    pct, z = _levels(trace)
    name = (model or trace.get("model") or "forecast").upper()
    alpha = f" (smoothing {f2(trace.get('alpha'))})" if trace.get("alpha") else ""
    return [
        _lead_time_step(trace),
        step(f"Expected monthly usage ({name})", formula=f"F = {name} forecast of monthly usage{alpha}",
             numbers=f"from the last {trace.get('usage_window_months')} months", result=f"F = {f2(trace.get('forecast_monthly'))} units a month"),
        step("Typical forecast error", formula="σe = typical gap between the forecast and the actual month",
             numbers=f"from {trace.get('error_points')} months", result=f"σe = {f2(trace.get('sigma_e'))} units"),
        step("Expected usage while waiting", formula="F × Lₘ",
             numbers=f"{f2(trace.get('forecast_monthly'))} × {f2(trace.get('lead_time_months'))}", result=f"{f2(trace.get('expected_lead_time_demand'))} units"),
        step("Cover for variability", formula="cover = z × √(Lₘ × σe² + F² × σL²)",
             numbers=(f"{z} × √({f2(trace.get('lead_time_months'))} × {f2(_sq(trace.get('sigma_e')))} "
                      f"+ {f2(_sq(trace.get('forecast_monthly')))} × {f2(_sq(trace.get('sigma_lead_time_months')))})"),
             result=f"{f2(trace.get('variability_cover'))} units", note=f"z = {z} comes from the {pct} service level."),
        _reorder_point_step(row, trace),
    ]


def _lightgbm_steps(row: Any, trace: Mapping[str, str]) -> list[dict[str, Any] | None]:
    pct, _ = _levels(trace)
    drivers = [
        [str(i), (trace.get(f"lightgbm_contrib_{i}") or "").split(":")[0].replace("_", " "), (trace.get(f"lightgbm_contrib_{i}") or ":").split(":", 1)[-1]]
        for i in range(1, 6) if trace.get(f"lightgbm_contrib_{i}")
    ]
    steps: list[dict[str, Any] | None] = [
        _lead_time_step(trace),
        step("Period looked at", formula="horizon = lead time in months, rounded up", result=f"{trace.get('horizon_months')} months"),
        step("Expected monthly usage", formula="F = the model's forecast of next month's usage", result=f"F = {f2(trace.get('forecast_monthly'))} units a month"),
        step(f"Usage the model expects to be covered at {pct}", formula="the model is trained to predict this level directly",
             result=f"{f2(trace.get('lightgbm_quantile_raw'))} units"),
    ]
    if drivers:
        steps.append(step("What moved the model's answer most", table={"headers": ["Rank", "Feature", "Effect (units)"], "rows": drivers}))
    steps.append(step("Reorder point", formula="ROP = round up (that level), at least 1",
                      numbers=f"round up ({f2(trace.get('lightgbm_quantile_raw'))})", result=f"ROP = {f2(row.recommended_rop)}"))
    return steps


def _similarity_steps(row: Any) -> list[dict[str, Any] | None]:
    n, sim = getattr(row, "oar_neighbour_count", None), dec(getattr(row, "oar_best_similarity", None))
    closest = f", closest match {int((sim * 100).quantize(Decimal(1)))}%" if sim is not None else ""
    return [
        step("Similar materials found", result=f"{n if n is not None else '?'} similar materials{closest}"),
        step("Their stock levels", formula="each similar material's current reorder point and maximum in SAP, weighted by how close the match is",
             result="the weighted middle value is taken", note="No usage of this material itself is used."),
        step("Reorder point", result=f"ROP = {f2(row.recommended_rop)}"),
        step("Maximum stock", result=f"Max = {f2(getattr(row, 'recommended_max_stock', None))}"),
    ]


def calculation(row: Any, trace: Mapping[str, str]) -> dict[str, Any] | None:
    """``{steps, technical}`` for the dialog, or ``None`` when there is nothing to explain (a stock item, or a row with no value)."""
    if not row.is_oar or row.recommended_rop is None:
        return None
    method = row.sizing_method_used or SIMILARITY
    path = trace.get("path", "")
    if method == SIMILARITY:
        steps = _similarity_steps(row)
    elif path == "COMPOUND_POISSON_EXACT_TAIL":
        steps = _compound_poisson_steps(row, trace, exact=True)
    elif path == "COMPOUND_POISSON":
        steps = _compound_poisson_steps(row, trace, exact=False)
    elif path == "NORMAL_APPROXIMATION":
        steps = _normal_steps(row, trace)
    elif path == "LIGHTGBM_QUANTILE":
        steps = _lightgbm_steps(row, trace)
    elif path == "MODEL_FORECAST":
        steps = _model_steps(row, trace, row.sizing_model_type)
    else:
        return None
    if method != SIMILARITY:
        steps += [_max_step(row.recommended_rop, getattr(row, "recommended_max_stock", None), trace), _buffer_step(row.recommended_rop, trace)]
        peak, when = trace.get("peak_month_qty"), month_label(trace.get("peak_month"))
        if trace.get("peak_month_unusual") == "true" and peak:
            steps.append(step("Largest month", note=f"One month was unusually large: {f2(peak)} units" + (f" in {when}" if when else "") + "."))
    return {"steps": [s for s in steps if s], "technical": [{"label": key, "value": value} for key, value in trace.items()]}
