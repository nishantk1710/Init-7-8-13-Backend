"""Rolling-origin validation and the gate for the OAR LightGBM artifact. PURE: no database, no clock.

**Time-based, never shuffled.** Every row is a (material, origin month) pair on a calendar axis. Three expanding folds cut that axis at fixed fractions
of the months present (``FOLD_FRACTIONS``); in fold ``k`` the model trains on rows whose targets end BEFORE the cutoff (so no training target overlaps
what is validated) and is validated on rows whose origin lies in ``[cutoff_k, cutoff_k+1)``. The reported metrics pool the validation rows of all folds.
Features at an origin are computed from ``values[:origin]`` alone, so a later observation cannot reach an earlier row.

**Against the baseline on the same rows.** For each validation row SES (SMOOTH / ERRATIC) or SBA (INTERMITTENT / LUMPY) is fitted to the same past and
turned into a lead-time-demand quantile by the production rule (C0: ``F x Lm + z x sqrt(Lm x sigma_e^2 + F^2 x sigma_Lm^2)``). A row the baseline cannot
answer (history too short, too few error points) is left out for BOTH, so the comparison is like for like.

**The gate, per demand pattern** (the pattern is the one the row's own past gives): LightGBM may be used for a pattern only if, on the held-out rows,

1. there are at least ``lightgbm_min_validation_rows`` of them,
2. its pinball loss is LOWER than the baseline's, and
3. its coverage (the share of held-out lead-time demands at or below the predicted quantile) is within ``lightgbm_coverage_tolerance`` of the
   service-level target of those rows.

Each held-out row is scored at its own material's service level (the quantile model for that level) and judged against that same level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Sequence

from app.initiatives.i7.features.classification import classify_demand
from app.initiatives.i7.forecasting import lightgbm_model as lgbm
from app.initiatives.i7.forecasting.types import ModelStatus
from app.initiatives.i7.inventory import safety_stock, service_level as service_level_module
from app.initiatives.i7.inventory.types import CalculationStatus
from app.initiatives.i7.oar.sizing.common import criticality_tier
from app.initiatives.i7.oar.sizing.model import MODEL_SBA, MODEL_SES, fit_model

import argparse
from datetime import date

SEGMENTS = ("SMOOTH", "ERRATIC", "INTERMITTENT", "LUMPY")
FREQUENT = frozenset({"SMOOTH", "ERRATIC"})
FOLD_FRACTIONS = (0.5, 0.65, 0.8)
"""Where the three expanding folds cut the calendar axis (fractions of the months present)."""

_ADI = lgbm.FEATURE_NAMES.index("adi")
_CV2 = lgbm.FEATURE_NAMES.index("cv_squared")


def pinball(alpha: float, actual: float, predicted: float) -> float:
    difference = actual - predicted
    return alpha * difference if difference >= 0 else (alpha - 1) * difference


# --- Training only up to a month (backtest-only artifacts) --------------------------------------------------------------------


def parse_train_until(text: str) -> date:
    """``YYYY-MM`` as the first day of that month (an ``argparse`` type)."""
    try:
        year, month = text.split("-")
        return date(int(year), int(month), 1)
    except (ValueError, TypeError):
        raise argparse.ArgumentTypeError(f"{text!r} is not a month: use YYYY-MM, for example 2025-06") from None


def truncate_corpus(corpus: Sequence[lgbm.OarSeries], until: date) -> list[lgbm.OarSeries]:
    """Each series cut so it ends no later than ``until``'s month (inclusive); a series that starts after it is dropped.

    Used for a backtest-only artifact: nothing after ``until`` is seen by training OR by the gate's validation, so the months after it are genuinely out of sample.
    """
    cut = lgbm.month_index(until, 0)
    out: list[lgbm.OarSeries] = []
    for series in corpus:
        keep = cut - lgbm.month_index(series.first_period, 0) + 1
        if keep <= 0:
            continue
        out.append(series._replace(values=series.values[:keep]))
    return out


# --- Service level of a row ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Level:
    key: str
    alpha: float
    z: Decimal


def level_of(criticality: str | None, policy) -> Level | None:
    """The signed service level of a criticality tier, or ``None`` when the matrix does not give one (never defaulted)."""
    result = service_level_module.resolve(policy.service_level, criticality_tier(criticality), None)
    if result.status is not CalculationStatus.SUCCESS:
        return None
    return Level(lgbm.level_key(result.service_level), float(result.service_level), result.z_factor)


def signed_levels(policy) -> list[str]:
    """The distinct service levels the signed matrix gives the tiers OAR materials can have: one quantile model each."""
    from app.initiatives.i7.contracts import Criticality

    found = {level.key for tier in Criticality if (level := level_of(tier.value, policy)) is not None}
    return sorted(found)


def segment_of(row: lgbm.OarRow, policy) -> str | None:
    """The Syntetos-Boylan pattern of the row's own past (from its features), or ``None`` when it had no demand yet."""
    adi, cv2 = row.features[_ADI], row.features[_CV2]
    if adi <= 0:
        return None
    pattern = classify_demand(Decimal(str(adi)), Decimal(str(cv2)), policy.classification).value
    return pattern if pattern in SEGMENTS else None


# --- The baseline ----------------------------------------------------------------------------------------------------------


def baseline_prediction(values: Sequence[Decimal], segment: str, lm: Decimal, policy, z: Decimal) -> tuple[float, float] | None:
    """``(lead-time-demand quantile, monthly rate F)`` from SES / SBA on ``values``, by the production rule; ``None`` if it cannot answer."""
    sizing = policy.oar_sizing
    model = MODEL_SES if segment in FREQUENT else MODEL_SBA
    if model == MODEL_SES and len(values) < sizing.ses_min_effective_months:
        return None
    fit = fit_model(model, [max(Decimal(v), Decimal(0)) for v in values], policy)
    if isinstance(fit, str) or len(fit.errors) < sizing.min_error_points or fit.forecast <= 0:
        return None
    sigma_e = (sum((e * e for e in fit.errors), Decimal(0)) / Decimal(len(fit.errors))).sqrt()
    sigma_lm = lm * Decimal(str(policy.lead_time.planned_delivery_variability_factor))
    cover = safety_stock.normal(z, lm, sigma_e, fit.forecast, sigma_lm)
    if cover.status is not CalculationStatus.SUCCESS:
        return None
    return float(fit.forecast * lm + cover.raw_safety_stock), float(fit.forecast)


# --- Folds -----------------------------------------------------------------------------------------------------------------


def known_through(row: lgbm.OarRow) -> int:
    """The last calendar month the row's target depends on: a row can train a model only for a cutoff after it."""
    return row.origin_month + row.horizon - 1 if row.ltd_target is not None else row.origin_month


def fold_cutoffs(rows: Sequence[lgbm.OarRow], fractions: Sequence[float] = FOLD_FRACTIONS) -> list[int]:
    months = sorted({row.origin_month for row in rows})
    cuts = sorted({months[min(int(len(months) * f), len(months) - 1)] for f in fractions}) if months else []
    return cuts


@dataclass
class Held:
    """One held-out row, scored by LightGBM and by the baseline."""

    segment: str
    alpha: float
    actual_ltd: float
    lgbm_quantile: float
    base_quantile: float
    actual_next: float
    lgbm_rate: float
    base_rate: float


@dataclass
class Evaluation:
    folds: list[dict[str, Any]] = field(default_factory=list)
    held: list[Held] = field(default_factory=list)
    segments: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def segments_passed(self) -> list[str]:
        return [name for name in SEGMENTS if self.segments.get(name, {}).get("gate_passed")]

    @property
    def gate_passed(self) -> bool:
        return bool(self.segments_passed)


Progress = Callable[[str], None]


def evaluate(
    corpus: Sequence[lgbm.OarSeries],
    rows: Sequence[lgbm.OarRow],
    policy,
    levels: Sequence[str],
    *,
    seed: int = lgbm.OAR_SEED,
    rounds: int = lgbm.OAR_ROUNDS,
    fractions: Sequence[float] = FOLD_FRACTIONS,
    progress: Progress | None = None,
) -> Evaluation:
    """Rolling-origin validation and the gate."""
    import numpy as np

    say = progress or (lambda message: None)
    result = Evaluation()
    cutoffs = fold_cutoffs(rows, fractions)
    for k, cutoff in enumerate(cutoffs):
        upper = cutoffs[k + 1] if k + 1 < len(cutoffs) else None
        train_rows = [row for row in rows if known_through(row) < cutoff]
        validate = [row for row in rows if row.ltd_target is not None and row.origin_month >= cutoff and (upper is None or row.origin_month < upper)]
        info: dict[str, Any] = {"cutoff_month": f"{cutoff // 12}-{cutoff % 12 + 1:02d}", "train_rows": len(train_rows), "validation_rows": len(validate)}
        models, status, detail = lgbm.train_oar(train_rows, list(levels), seed=seed, rounds=rounds)
        if models is None:
            info.update(skipped=f"{status.value}: {detail}")
            result.folds.append(info)
            say(f"fold {k + 1}: skipped ({status.value})")
            continue

        by_level: dict[str, list[lgbm.OarRow]] = {}
        resolved: dict[int, Level] = {}
        for row in validate:
            level = level_of(row.criticality, policy)
            if level is None or level.key not in models.quantile or segment_of(row, policy) is None:
                continue
            resolved[id(row)] = level
            by_level.setdefault(level.key, []).append(row)
        scored = 0
        for key, group in by_level.items():
            matrix = np.array([row.features for row in group], dtype=float)
            quantiles = np.maximum(models.quantile[key].predict(matrix), 0.0)
            rates = np.maximum(models.tweedie.predict(matrix), 0.0)
            for row, q, rate in zip(group, quantiles, rates):
                series = corpus[row.series]
                level = resolved[id(row)]
                segment = segment_of(row, policy)
                base = baseline_prediction(series.values[: row.origin], segment, Decimal(str(series.lead_time_months)), policy, level.z)
                if base is None:
                    continue
                result.held.append(Held(segment, level.alpha, row.ltd_target, float(q), base[0], row.next_target, float(rate), base[1]))
                scored += 1
        info["scored_against_baseline"] = scored
        result.folds.append(info)
        say(f"fold {k + 1}/{len(cutoffs)}: {len(train_rows)} training rows, {scored} held-out rows scored")

    result.segments = {segment: _segment_metrics(segment, result.held, policy) for segment in SEGMENTS}
    return result


def _segment_metrics(segment: str, held: Sequence[Held], policy) -> dict[str, Any]:
    sizing = policy.oar_sizing
    group = [h for h in held if h.segment == segment]
    n = len(group)
    baseline = "ses" if segment in FREQUENT else "sba"
    out: dict[str, Any] = {"baseline": baseline, "rows": n, "gate_passed": False}
    if n == 0:
        out["gate_detail"] = "no held-out rows"
        return out
    target = sum(h.alpha for h in group) / n
    lgbm_loss = sum(pinball(h.alpha, h.actual_ltd, h.lgbm_quantile) for h in group) / n
    base_loss = sum(pinball(h.alpha, h.actual_ltd, h.base_quantile) for h in group) / n
    lgbm_cov = sum(1 for h in group if h.actual_ltd <= h.lgbm_quantile) / n
    base_cov = sum(1 for h in group if h.actual_ltd <= h.base_quantile) / n
    out.update(
        target_service_level=target,
        lightgbm_pinball=lgbm_loss, baseline_pinball=base_loss,
        lightgbm_coverage=lgbm_cov, baseline_coverage=base_cov,
        lightgbm_f_mae=sum(abs(h.lgbm_rate - h.actual_next) for h in group) / n,
        baseline_f_mae=sum(abs(h.base_rate - h.actual_next) for h in group) / n,
        lightgbm_f_bias=sum(h.lgbm_rate - h.actual_next for h in group) / n,
        baseline_f_bias=sum(h.base_rate - h.actual_next for h in group) / n,
    )
    reasons = []
    if n < sizing.lightgbm_min_validation_rows:
        reasons.append(f"only {n} held-out rows, need {sizing.lightgbm_min_validation_rows}")
    if not lgbm_loss < base_loss:
        reasons.append("pinball loss is not lower than the baseline's")
    if abs(lgbm_cov - target) > sizing.lightgbm_coverage_tolerance:
        reasons.append(f"coverage {lgbm_cov:.3f} is not within {sizing.lightgbm_coverage_tolerance:g} of the target {target:.3f}")
    out["gate_passed"] = not reasons
    out["gate_detail"] = "passed" if not reasons else "; ".join(reasons)
    return out


# --- The artifact ----------------------------------------------------------------------------------------------------------


@dataclass
class Trained:
    """A trained artifact ready to save, or the reason none was made."""

    status: ModelStatus
    detail: str = ""
    models: lgbm.OarModels | None = None
    evaluation: Evaluation | None = None
    levels: list[str] = field(default_factory=list)
    training_rows: int = 0
    training_series: int = 0
    window_start: Any = None
    window_end: Any = None
    seed: int = lgbm.OAR_SEED
    rounds: int = lgbm.OAR_ROUNDS
    train_until: date | None = None
    """Set for a BACKTEST-ONLY artifact: the last month it was allowed to see."""


def train_artifact(
    corpus: Sequence[lgbm.OarSeries], policy, *, seed: int = lgbm.OAR_SEED, rounds: int = lgbm.OAR_ROUNDS,
    fractions: Sequence[float] = FOLD_FRACTIONS, progress: Progress | None = None, train_until: date | None = None,
) -> Trained:
    """Validate (rolling origin), then train the final models on every row. Refuses, saying why, when the matrix is unsigned or the corpus too small.

    With ``train_until`` (a first-of-month date) every series is cut at that month first, validation included, and the result is a backtest-only artifact.
    """
    if train_until is not None:
        corpus = truncate_corpus(corpus, train_until)
    levels = signed_levels(policy)
    if not levels:
        return Trained(ModelStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET, "the signed service-level matrix gives no level for any tier: no quantile may be assumed")
    rows: list[lgbm.OarRow] = []
    for index, series in enumerate(corpus):
        rows.extend(lgbm.oar_rows(series, index))
    if not rows:
        return Trained(ModelStatus.INSUFFICIENT_HISTORY, "no series long enough to make a training row")
    evaluation = evaluate(corpus, rows, policy, levels, seed=seed, rounds=rounds, fractions=fractions, progress=progress)
    models, status, detail = lgbm.train_oar(rows, levels, seed=seed, rounds=rounds)
    ends = [lgbm.month_index(s.first_period, len(s.values) - 1) for s in corpus]
    first = min(s.first_period for s in corpus)
    last_end = max(ends)
    return Trained(
        status, detail, models, evaluation, levels, len(rows), len(corpus), first, date(last_end // 12, last_end % 12 + 1, 1), seed, rounds,
        train_until,
    )
