"""How a recommendation's sizing reads on the detail card: the method, its reason in plain words, the numbers behind it.

PURE: from the stored row (its sizing columns and its ``calculation_trace`` text) to plain values. Nothing here decides anything;
it only presents what the builder stored, so the card and the Excel export cannot disagree with the row.
"""

from __future__ import annotations

from typing import Any

SIMILARITY = "similarity"

#: Trace entries worth showing a reviewer, in the order shown, with their labels.
KEY_VALUES: tuple[tuple[str, str], ...] = (
    ("path", "Calculation"),
    ("model", "Model"),
    ("lightgbm_model_version", "Model version"),
    ("lightgbm_quantile_raw", "Modelled lead-time demand covered"),
    ("horizon_months", "Lead-time horizon (months)"),
    ("lightgbm_contrib_1", "Main driver 1 (feature: effect on the ROP)"),
    ("lightgbm_contrib_2", "Main driver 2"),
    ("lightgbm_contrib_3", "Main driver 3"),
    ("alpha", "Smoothing constant (alpha)"),
    ("forecast_monthly", "Forecast per month"),
    ("sigma_e", "Forecast error (RMSE)"),
    ("error_points", "Forecast error points"),
    ("lambda_lead_time", "Expected demand events in the lead time"),
    ("events_k", "Events the quantile is built on"),
    ("tail_quantile", "Quantile covering the service level"),
    ("tail_probability", "Probability it covers"),
    ("expected_lead_time_demand", "Expected demand over the lead time"),
    ("variability_cover", "Variability cover (inside the ROP)"),
    ("rop_raw", "ROP before rounding"),
    ("normal_approximation_rop", "ROP by the normal approximation (for comparison)"),
    ("order_cycle_term", "Max: order-cycle term"),
    ("issue_size_term", "Max: issue-size term"),
    ("rop_floor_applied", "ROP raised to the minimum of 1"),
    ("statistic_rop", "Statistical ROP (for comparison)"),
    ("service_level", "Service level"),
    ("z_factor", "z"),
)


def parse_trace(text: str | None) -> dict[str, str]:
    """The stored ``key=value;key=value`` trace as a dict (the first ``=`` splits; the last of a repeated key wins)."""
    found: dict[str, str] = {}
    for part in (text or "").split(";"):
        key, sep, value = part.partition("=")
        if sep and key:
            found[key.strip()] = value.strip()
    return found


def _percent(level: str | None) -> str | None:
    try:
        return f"{float(level) * 100:g}%"
    except (TypeError, ValueError):
        return None


def _number(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def reason_text(row: Any, trace: dict[str, str]) -> str | None:
    """The plain-language reason for a SIZED own-usage row; ``None`` for similarity (its own wording stays) and for a row
    with no values.

    * statistic: "Based on this material's own usage: 7 issues over 24 months (intermittent), 31-day lead time, 98% service level."
    * SBA / SES: "Forecast about 0.4 units a month (SBA, from 7 demand months over 24). The reorder point covers 98% of lead-time demand."
    * a decided insurance minimum says so instead.
    """
    method = row.sizing_method_used
    if method in (None, SIMILARITY):
        return None
    if getattr(row, "values_source", None) == "INSURANCE_MINIMUM":
        who = f" by {row.criticality_review_by}" if getattr(row, "criticality_review_by", None) else ""
        return f"Insurance minimum chosen{who} because the material has no usable usage history. These values were not sized."
    if row.recommended_rop is None:
        return None

    issues, months, demand = trace.get("usage_issue_events"), trace.get("usage_window_months"), trace.get("usage_demand_months")
    pattern = (row.sizing_demand_pattern or "").lower()
    pattern_text = f" ({pattern})" if pattern and pattern != "unclassified" else ""
    days = row.lead_time_days
    lead = f", {float(days):g}-day lead time" if days is not None else ""
    level = _percent(trace.get("service_level"))
    level_text = f", {level} service level" if level else ""

    if method == "oar_model" and row.sizing_model_type in ("sba", "ses"):
        name = row.sizing_model_type.upper()
        forecast = _number(trace.get("forecast_monthly"))
        rate = f"about {forecast:.2g} units a month" if forecast is not None else "a monthly rate"
        basis = (
            f"from {demand} demand months over {months}" if row.sizing_model_type == "sba" and demand and months
            else f"from {months} months of usage" if months else "from this material's own usage"
        )
        cover = f" The reorder point covers {level} of lead-time demand." if level else ""
        text = f"Forecast {rate} ({name}, {basis}).{cover}"
    elif method == "oar_model" and row.sizing_model_type == "lightgbm":
        forecast = _number(trace.get("forecast_monthly"))
        rate = f"about {forecast:.2g} units a month" if forecast is not None else "a monthly rate"
        version = f", {row.sizing_model_version}" if getattr(row, "sizing_model_version", None) else ""
        drivers = [
            trace[key].split(":")[0].replace("_", " ")
            for key in ("lightgbm_contrib_1", "lightgbm_contrib_2", "lightgbm_contrib_3")
            if trace.get(key)
        ]
        cover = f" The reorder point covers {level} of lead-time demand." if level else ""
        text = f"Forecast {rate} (LightGBM, a model trained across many materials{version}).{cover}"
        if drivers:
            text += f" What moved it most: {', '.join(drivers)}."
    else:
        usage = f"{issues} issues over {months} months" if issues and months else "its recorded usage"
        text = f"Based on this material's own usage: {usage}{pattern_text}{lead}{level_text}."
    if row.sizing_fallback_reason:
        text += f" A simpler method answered ({row.sizing_fallback_reason.replace(';', ', ')})."
    return text


def key_values(trace: dict[str, str]) -> list[dict[str, str]]:
    return [{"label": label, "value": trace[key]} for key, label in KEY_VALUES if key in trace and trace[key] != ""]


def shadow_results(trace: dict[str, str]) -> list[dict[str, Any]]:
    """What the methods that were not selected would have said (``shadow_<method>_*`` trace entries)."""
    out: list[dict[str, Any]] = []
    for method in ("oar_statistic", "oar_model", "similarity"):
        status = trace.get(f"shadow_{method}_status")
        error = trace.get(f"shadow_{method}")
        if status is None and error is None:
            continue
        note = error or trace.get(f"shadow_{method}_blocked") or trace.get(f"shadow_{method}_fallback")
        out.append(
            {
                "method": method,
                "status": status,
                "rop": _number(trace.get(f"shadow_{method}_rop")),
                "max_stock": _number(trace.get(f"shadow_{method}_max")),
                "note": note,
            }
        )
    return out


def donor_reference(trace: dict[str, str]) -> dict[str, Any] | None:
    if "donor_reference" not in trace:
        return None
    return {
        "rop": _number(trace.get("donor_reference_rop")),
        "max_stock": _number(trace.get("donor_reference_max")),
        "label": trace["donor_reference"],
    }


def sizing_info(row: Any, review_comment: str | None = None) -> dict[str, Any] | None:
    """The detail card's sizing block for an OAR row; ``None`` for a stock item. A row stored before the sizing methods existed was
    made by ``similarity`` and reads as such."""
    if not row.is_oar:
        return None
    trace = parse_trace(row.calculation_trace)
    method_used = row.sizing_method_used or SIMILARITY
    review = None
    if getattr(row, "criticality_review_choice", None):
        review = {
            "choice": row.criticality_review_choice,
            "decided_by": row.criticality_review_by,
            "decided_at": row.criticality_review_at,
            "comment": review_comment,
        }
    return {
        "method_requested": row.sizing_method_requested or method_used,
        "method_used": method_used,
        "model_type": row.sizing_model_type,
        "model_version": row.sizing_model_version,
        "fallback_chain": [step for step in (row.sizing_fallback_reason or "").split(";") if step],
        "history_tier": row.sizing_history_tier,
        "demand_pattern": row.sizing_demand_pattern,
        "lead_time_source": row.sizing_lead_time_source,
        "review_flags": [flag for flag in (row.sizing_review_flags or "").split(";") if flag],
        "action": row.sizing_action,
        "values_source": row.values_source,
        "insurance_min_rop": row.insurance_min_rop,
        "insurance_min_max": row.insurance_min_max,
        "criticality_review": review,
        "reason": reason_text(row, trace),
        "key_values": key_values(trace) if method_used != SIMILARITY else [],
        "shadow": shadow_results(trace),
        "donor_reference": donor_reference(trace),
        "show_donors": method_used == SIMILARITY,
    }
