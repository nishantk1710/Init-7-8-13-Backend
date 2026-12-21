"""Markdown and CSV for the reports. Formatting only: every number is computed elsewhere."""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.initiatives.i7.oar_report.backtest import BacktestRun, Outcome
from app.initiatives.i7.oar_report.calibration import Suggestion

PERCENT_FIELDS = {
    "share", "share_of_fallbacks", "share_of_sized", "share_of_slow_movers", "fill_rate", "cycle_coverage",
    "target_service_level", "coverage_vs_target",
}

BACKTEST_CAVEATS = (
    "`similarity` is replayed from the donor result stored by the latest similarity run. Donors' values are their CURRENT SAP settings, "
    "not what they were a year ago, so this row is \"what today's recommendation would have done\", not a clean out-of-sample test.",
    "The lead time, its spread and the unit price are today's, for every method alike.",
    "Where no single issue lines are staged for a material, its monthly quantity is spread evenly over the month. That is smoother than real "
    "demand and flatters every method; the `demand_source` column of the case file says which materials this applies to.",
    "The number of issue events behind the fit is the number of staged issue lines in the fit months, or, with none, the number of months with demand.",
    "The replay starts with Max on hand, loses (does not back-order) demand it cannot serve, and rounds a lead time up to whole periods.",
    "One year is a small sample for a slow mover: a year with no stockout may be a year with no demand. Read the number of cases and cycles beside every rate.",
    "Working capital is average stock x the material-plant's unit price, in ZAR, for prices stated in ZAR or NAD above the placeholder floor; other materials "
    "are left out of that column (`priced_cases` says how many are in).",
    "LightGBM is in the backtest only when a BACKTEST-ONLY artifact trained through month 12 exists (`python -m app.initiatives.i7.oar_lightgbm train --train-until <month 12>`): "
    "it has seen nothing after month 12, so months 13-24 are out of sample for it like every other method. A production artifact is never used here (it saw those months). "
    "The gate is bypassed so the backtest can measure it; the artifact's own saved verdict is printed beside the results. "
    "`answered_by_method` counts the cases a method's own numbers were used for (LightGBM, like SBA, hands a material with few expected demand events to the statistic).",
)


def _fmt(key: str, value: Any) -> str:
    if value is None:
        return "–"
    if key in PERCENT_FIELDS and isinstance(value, float):
        return f"{value:.1%}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return str(value)


def md_table(rows: Sequence[Mapping[str, Any]], columns: Sequence[str] | None = None) -> str:
    if not rows:
        return "_none_\n"
    cols = list(columns or rows[0].keys())
    out = ["| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for row in rows:
        out.append("| " + " | ".join(_fmt(c, row.get(c)) for c in cols) + " |")
    return "\n".join(out) + "\n"


def write_csv(path: Path, rows: Sequence[Mapping[str, Any]], columns: Sequence[str] | None = None) -> None:
    cols = list(columns or (rows[0].keys() if rows else ["note"]))
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(cols)
        for row in rows:
            writer.writerow(["" if row.get(c) is None else (f"{row[c]:.6f}" if isinstance(row[c], float) else row[c]) for c in cols])
        if not rows:
            writer.writerow(["no rows"])


def case_rows(outcomes: Sequence[Outcome]) -> list[dict[str, Any]]:
    out = []
    for o in outcomes:
        s = o.simulation
        out.append(
            {
                "material": o.material, "plant": o.plant, "method": o.method, "answered_by": o.sized.answered_by,
                "status": o.sized.status, "not_sized_reason": o.sized.blocking_reason, "fallback": o.sized.fallback_reason,
                "pattern": o.pattern, "criticality": o.criticality, "history_tier": o.history_tier,
                "rop": o.sized.rop, "max": o.sized.max_stock, "review_flags": ";".join(o.sized.flags) or None,
                "demand_source": o.demand_source, "target_service_level": o.target,
                "stockout_events": s.stockout_events if s else None, "fill_rate": s.fill_rate if s else None,
                "average_stock_units": s.average_stock if s else None, "cycles_measured": s.cycles_measured if s else None,
                "cycles_covered": s.cycles_covered if s else None, "working_capital_zar": o.working_capital_zar,
            }
        )
    return out


SUMMARY_COLUMNS = (
    "scope", "method", "pattern", "criticality", "cases_sized", "answered_by_method", "cases_not_sized", "cases_with_stockout", "stockout_events",
    "fill_rate", "average_stock_units", "working_capital_zar", "priced_cases", "cycles_measured", "cycle_coverage",
    "target_service_level", "coverage_vs_target",
)
HEADLINE_COLUMNS = (
    "method", "cases_sized", "answered_by_method", "cases_not_sized", "stockout_events", "fill_rate", "average_stock_units", "working_capital_zar",
    "priced_cases", "cycle_coverage", "target_service_level", "coverage_vs_target",
)


def backtest_markdown(run: BacktestRun, summary: Sequence[Mapping[str, Any]]) -> str:
    overall = lambda scope: [r for r in summary if r["scope"] == scope and r["pattern"] == "ALL" and r["criticality"] == "ALL"]
    skipped = ", ".join(f"{k}: {v}" for k, v in sorted(run.skipped.items())) or "none"
    lines = [
        "## Backtest: fit on months 1-12, replay months 13-24",
        "",
        f"Replay by **{run.granularity}** stock. {run.cases_run:,} material-plants with 24 months of usage were run (skipped here: {skipped}). "
        f"Methods: {', '.join(run.labels)}.",
        "",
        run.lightgbm_note or "LightGBM is not in this run.",
        "",
        "### Like for like: only the material-plants every method sized",
        "",
        md_table(overall("common"), HEADLINE_COLUMNS),
        "",
        "### Everything each method sized (the methods differ in which materials that is)",
        "",
        md_table(overall("sized"), HEADLINE_COLUMNS),
        "",
        "Each method by demand pattern and by criticality is in `backtest_summary.csv`; every material-plant and method is in `backtest_cases.csv`.",
        "",
        "### Read this before the numbers",
        "",
        *[f"- {c}" for c in BACKTEST_CAVEATS],
        "",
    ]
    return "\n".join(lines)


def distribution_markdown(report: Mapping[str, Sequence[Mapping[str, Any]]], rows_total: int, newest: datetime | None, policy_id: str | None) -> str:
    sections = (
        ("Rows by sizing method", "by_method"),
        ("Fallbacks: why a method did not answer", "fallbacks"),
        ("History tier x criticality x eligibility", "tier_by_criticality"),
        ("Criticality review path", "review"),
        ("Review flag frequency (sized rows; slow movers = INTERMITTENT and LUMPY)", "flags"),
        ("SBA, SES and LightGBM share", "sba_share"),
        ("Rows that change against the other approach", "versus_comparator"),
    )
    lines = [
        "## Distribution: what the latest recommendation run did",
        "",
        f"{rows_total:,} newest not-superseded OAR recommendations" + (f", newest written {newest:%Y-%m-%d %H:%M}" if newest else "") + (f", policy `{policy_id}`" if policy_id else "") + ".",
        "",
    ]
    for title, key in sections:
        lines += [f"### {title}", "", md_table(report.get(key, [])), ""]
    lines += [
        "Limits: the calculation trace is stored cut at 2,000 characters, so a comparison or flag kept only there is missing from a row whose trace was cut "
        "(counted, not guessed). A row held in the approval chain keeps the numbers it was approved on, which may come from an earlier run.",
        "",
    ]
    return "\n".join(lines)


def calibration_markdown(
    suggestions: Sequence[Suggestion], evidence: Mapping[str, Sequence[Mapping[str, Any]]], notes: Mapping[str, str]
) -> str:
    lines = [
        "## Calibration: suggested values, with the evidence",
        "",
        "A suggestion is a stated rule applied to the numbers beside it, from one year of replay. It is a starting point for the business to confirm; "
        "no setting is changed by this report.",
        "",
        md_table(
            [{"setting": s.setting, "current": s.current, "suggested": s.suggested if s.suggested is not None else "not enough evidence", "rule": s.rule, "note": s.note} for s in suggestions]
        ),
    ]
    titles = {
        "tail": "exact_tail_below_events: oar_statistic on the slow movers the threshold can affect",
        "ersda_top": "ersda_shared_date_threshold: the busiest MARA creation dates",
        "ersda_candidates": "ersda_shared_date_threshold: what each candidate would ignore",
        "months": "history_gate.minimum_history_months: fit on the last k months",
        "demand_months": "history_gate.minimum_non_zero_periods: materials with at least m months of demand",
        "cycle": "order_cycle_months: Max cover",
    }
    for key, title in titles.items():
        if key in evidence:
            lines += ["", f"### {title}", ""]
            if key in notes:
                lines += [notes[key], ""]
            lines += [md_table(evidence[key])]
    return "\n".join(lines)
