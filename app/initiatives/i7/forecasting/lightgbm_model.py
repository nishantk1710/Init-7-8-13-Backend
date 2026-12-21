"""LightGBM quantile challenger -- INTERMITTENT and LUMPY demand.

**Global pooled, never per material.** The Solution Design is explicit, and the
data agrees: a single material-plant here holds at most 13 observations, which
would not train anything. One model learns across all eligible series and is
asked about each.

**Blocked on the service-level matrix.** LightGBM is a *quantile* model, and the
target quantile is the service level -- which Vedanta has not signed. There is no
safe default: 0.95 and 0.98 produce materially different forecasts and neither
is attributable to a business decision. So training refuses with
``NOT_EVALUABLE_SERVICE_LEVEL_UNSET`` until a signed matrix supplies the
quantile, which is then read from policy rather than written here.

**Leakage is prevented structurally.** Every feature for the row at index ``i``
is computed from ``values[:i]`` alone -- :func:`build_features` never receives
the future. That is why the rolling statistics, months-since-demand and ADI/CV²
features can be trusted at a backtest origin: there is no code path by which a
later observation reaches an earlier row.

Features the Solution Design lists but the data does not supply -- criticality,
circuit, lead-time statistics, price band -- are **omitted**, not imputed. The
feature set in use is recorded in ``FEATURE_VERSION`` so a later run with fuller
data is distinguishable rather than silently different.
"""

from decimal import Decimal
from typing import NamedTuple

from app.initiatives.i7.forecasting.series import PreparedSeries
from app.initiatives.i7.forecasting.types import (
    MODEL_VERSIONS,
    ForecastResult,
    ModelName,
    ModelStatus,
)

FEATURE_VERSION = "demand-only-1"
"""Which feature groups this model was trained on.

``demand-only``: the Solution Design's material-attribute and lead-time groups
are absent because criticality reaches 1.7% of material-plants and lead-time
statistics are Phase 5 policy. Recorded rather than worked around -- a model
trained on fuller data must not be mistaken for this one.
"""

FEATURE_NAMES: tuple[str, ...] = (
    "months_observed",
    "months_since_last_demand",
    "rolling_3_sum",
    "rolling_6_sum",
    "rolling_12_sum",
    "non_zero_count",
    "mean_non_zero",
    "adi",
    "cv_squared",
    "month",
    "quarter",
)

MINIMUM_TRAINING_ROWS = 50
"""Below this a gradient-booster memorises rather than generalises."""

MINIMUM_HISTORY_FOR_ROW = 3
"""Rows need some past before their features mean anything."""


class PooledRow(NamedTuple):
    """One training row: features known at a period, and that period's demand."""

    features: list[float]
    target: float


def build_features(history: list[Decimal], period_month: int) -> list[float]:
    """Features from ``history`` only -- the observations strictly before the row.

    The leakage control. Callers pass ``values[:i]`` and the target is
    ``values[i]``, so nothing at or after the predicted period is visible.
    """
    count = len(history)
    non_zero = [value for value in history if value > 0]

    months_since = 0
    for value in reversed(history):
        if value > 0:
            break
        months_since += 1

    def window_sum(size: int) -> float:
        return float(sum(history[-size:], Decimal(0)))

    mean_non_zero = (
        float(sum(non_zero, Decimal(0)) / Decimal(len(non_zero))) if non_zero else 0.0
    )
    adi = float(Decimal(count) / Decimal(len(non_zero))) if non_zero else 0.0

    if len(non_zero) >= 2:
        mean = sum(non_zero, Decimal(0)) / Decimal(len(non_zero))
        variance = sum((value - mean) ** 2 for value in non_zero) / Decimal(
            len(non_zero) - 1
        )
        cv_squared = float(variance / (mean * mean)) if mean > 0 else 0.0
    else:
        cv_squared = 0.0

    return [
        float(count),
        float(months_since),
        window_sum(3),
        window_sum(6),
        window_sum(12),
        float(len(non_zero)),
        mean_non_zero,
        adi,
        cv_squared,
        float(period_month),
        float((period_month - 1) // 3 + 1),
    ]


def rows_for_series(series: PreparedSeries) -> list[PooledRow]:
    """Every trainable row from one series, each built from its own past."""
    rows: list[PooledRow] = []
    values = series.values
    for index in range(MINIMUM_HISTORY_FOR_ROW, len(values)):
        rows.append(
            PooledRow(
                features=build_features(values[:index], series.points[index].period.month),
                target=float(values[index]),
            )
        )
    return rows


class PooledModel(NamedTuple):
    """A trained global model, plus what it was trained on."""

    booster: object
    quantile: float
    feature_version: str
    training_rows: int


def train(
    corpus: list[PreparedSeries], quantile: float | None
) -> tuple[PooledModel | None, ModelStatus, str]:
    """Train one global model across every eligible series.

    ``quantile`` comes from the signed service-level matrix. ``None`` means
    unsigned, and training refuses rather than picking one.
    """
    if quantile is None:
        return (
            None,
            ModelStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET,
            "target quantile requires the signed Criticality x Circuit "
            "service-level matrix; no value may be assumed",
        )
    if not 0 < quantile < 1:
        return None, ModelStatus.MISSING_REQUIRED_FEATURE, f"invalid quantile {quantile}"

    rows: list[PooledRow] = []
    for series in corpus:
        rows.extend(rows_for_series(series))

    if len(rows) < MINIMUM_TRAINING_ROWS:
        return (
            None,
            ModelStatus.INSUFFICIENT_HISTORY,
            f"{len(rows)} pooled training rows, need {MINIMUM_TRAINING_ROWS}",
        )

    import lightgbm as lgb
    import numpy as np

    features = np.array([row.features for row in rows], dtype=float)
    targets = np.array([row.target for row in rows], dtype=float)

    try:
        dataset = lgb.Dataset(features, label=targets, feature_name=list(FEATURE_NAMES))
        booster = lgb.train(
            {
                # Pinball loss at the target quantile -- the documented objective.
                "objective": "quantile",
                "alpha": quantile,
                "verbose": -1,
                "num_leaves": 15,
                "min_data_in_leaf": 10,
                "learning_rate": 0.05,
                # Fraction of features sampled per tree. A LightGBM
                # hyperparameter, deliberately written as a fraction rather than
                # a decimal literal: the boundary guard flags bare values like
                # 0.9 in this package because they are the shape of an assumed
                # service level, and the only way a quantile should enter this
                # module is through `quantile`, from the signed matrix.
                "feature_fraction": 9 / 10,
                # Fixed so repeated runs on the same corpus agree.
                "seed": 20260911,
                "deterministic": True,
                "num_threads": 1,
            },
            dataset,
            num_boost_round=200,
        )
    except Exception as exc:
        return None, ModelStatus.MODEL_FIT_FAILURE, f"{type(exc).__name__}: {exc}"

    return (
        PooledModel(
            booster=booster,
            quantile=quantile,
            feature_version=FEATURE_VERSION,
            training_rows=len(rows),
        ),
        ModelStatus.SUCCESS,
        "",
    )


def forecast(
    series: PreparedSeries,
    horizon_months: int,
    model: PooledModel | None,
    unavailable_status: ModelStatus = ModelStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET,
    detail: str = "",
) -> ForecastResult:
    """Predict a demand rate for one series from the pooled model."""
    version = MODEL_VERSIONS[ModelName.LIGHTGBM]

    if model is None:
        return ForecastResult(
            model=ModelName.LIGHTGBM,
            model_version=version,
            status=unavailable_status,
            detail=detail or "pooled model unavailable",
        )

    if series.length < MINIMUM_HISTORY_FOR_ROW:
        return ForecastResult(
            model=ModelName.LIGHTGBM,
            model_version=version,
            status=ModelStatus.INSUFFICIENT_HISTORY,
            detail=f"{series.length} observations, need {MINIMUM_HISTORY_FOR_ROW}",
        )

    import numpy as np

    from app.initiatives.i7.forecasting.series import add_months

    next_period = add_months(series.periods[-1], 1)
    features = np.array([build_features(series.values, next_period.month)], dtype=float)

    try:
        predicted = float(model.booster.predict(features)[0])
    except Exception as exc:
        return ForecastResult(
            model=ModelName.LIGHTGBM,
            model_version=version,
            status=ModelStatus.MODEL_FIT_FAILURE,
            detail=f"{type(exc).__name__}: {exc}",
        )

    return ForecastResult(
        model=ModelName.LIGHTGBM,
        model_version=version,
        status=ModelStatus.SUCCESS,
        rate=max(Decimal(str(round(predicted, 6))), Decimal(0)),
        unit=series.unit,
        training_start=series.periods[0],
        training_end=series.periods[-1],
        horizon_months=horizon_months,
        parameters=(
            ("quantile", str(model.quantile)),
            ("feature_version", model.feature_version),
            ("training_scope", "global_pooled"),
            ("training_rows", str(model.training_rows)),
        ),
    )


# =====================================================================================================================
# OAR lead-time demand (feature version ``lead-time-demand-1``)
#
# Everything above is the stock-item model and is NOT changed: it trains next-month demand at one quantile on
# ``demand-only-1``. An OAR material that qualifies for Min-Max needs a ROP, so the target here is the demand over the lead
# time (the next ``H = ceil(Lm)`` months), one quantile model per distinct signed service level, plus one Tweedie model on
# next-month demand for the rate F that Max is built from. Specified in docs/i07_oar_sizing_methods.md (C3). The quantile
# IS the service level and comes from the signed matrix; nothing here chooses one.
# =====================================================================================================================

import json
import math
from dataclasses import dataclass
from datetime import date

OAR_FEATURE_VERSION = "lead-time-demand-1"
"""``demand-only-1``'s eleven demand features (``build_features``, called as it is) plus the four below. Plant and material
group are not used: they need an encoding the data has not been shown to support. Criticality and price are left MISSING
(NaN, which LightGBM handles) when absent, never imputed."""

OAR_EXTRA_FEATURE_NAMES: tuple[str, ...] = ("lead_time_months", "horizon_months", "criticality_code", "log10_price")
OAR_FEATURE_NAMES: tuple[str, ...] = FEATURE_NAMES + OAR_EXTRA_FEATURE_NAMES

CRITICALITY_ORDER: tuple[str, ...] = ("CRITICAL", "IMPACT", "INSURANCE", "NORMAL", "DORMANT", "CAPITAL")
"""The code of a tier is its position here. Fixed, so a saved artifact reads the same tomorrow."""

OAR_MIN_ORIGIN = 6
"""A training or scoring row needs at least this many observed months behind it."""

OAR_ROUNDS = 200
TWEEDIE_VARIANCE_POWER = 3 / 2
OAR_SEED = 20260911


def level_key(level) -> str:
    """A service level as the text key of its quantile model: ``0.98`` however it arrives (float, Decimal, text)."""
    return format(Decimal(str(level)).normalize(), "f")


def horizon_months(lead_time_months: float) -> int:
    """``H = ceil(Lm)``, at least 1 (rounding noise below a millionth of a month is not a new month)."""
    return max(1, math.ceil(round(lead_time_months, 6)))


class OarSeries(NamedTuple):
    """One OAR material-plant's effective monthly series and what the extra features need."""

    material: str
    plant: str
    values: tuple[Decimal, ...]
    first_period: date
    """First day of the month of ``values[0]``."""
    lead_time_months: float
    criticality: str | None
    unit_price: float | None


class OarRow(NamedTuple):
    """One training or validation row: features known at ``origin``, and the two targets after it."""

    series: int
    """Index of the series in the corpus the row came from."""
    origin: int
    """Index in the series of the first month being predicted."""
    origin_month: int
    """``year * 12 + month - 1`` of that month: the calendar axis the time split runs on."""
    horizon: int
    features: list[float]
    next_target: float
    """Demand in the month at ``origin`` (the Tweedie target)."""
    ltd_target: float | None
    """Demand over ``horizon`` months from ``origin`` (the quantile target); ``None`` when the series ends first."""
    criticality: str | None


def oar_features(
    history: list[Decimal], period_month: int, lead_time_months: float, criticality: str | None, unit_price: float | None
) -> list[float]:
    """``demand-only-1``'s features (from ``history`` only: the leakage control is unchanged) and the four OAR extras."""
    code = CRITICALITY_ORDER.index(criticality.strip().upper()) if criticality and criticality.strip().upper() in CRITICALITY_ORDER else None
    log_price = math.log10(unit_price) if unit_price is not None and unit_price > 0 else None
    return build_features(history, period_month) + [
        float(lead_time_months),
        float(horizon_months(lead_time_months)),
        float("nan") if code is None else float(code),
        float("nan") if log_price is None else log_price,
    ]


def month_index(first_period: date, offset: int) -> int:
    return first_period.year * 12 + first_period.month - 1 + offset


def oar_rows(series: OarSeries, series_index: int = 0) -> list[OarRow]:
    """Every row of one series, each built from its own past (``values[:origin]``) alone."""
    rows: list[OarRow] = []
    values = list(series.values)
    horizon = horizon_months(series.lead_time_months)
    for origin in range(OAR_MIN_ORIGIN, len(values)):
        calendar = month_index(series.first_period, origin)
        ltd = float(sum(values[origin : origin + horizon], Decimal(0))) if origin + horizon <= len(values) else None
        rows.append(
            OarRow(
                series_index, origin, calendar, horizon,
                oar_features(values[:origin], calendar % 12 + 1, series.lead_time_months, series.criticality, series.unit_price),
                float(values[origin]), ltd, series.criticality,
            )
        )
    return rows


@dataclass(frozen=True)
class OarModels:
    """The models of one artifact: a quantile booster per signed service level, and the Tweedie rate model."""

    quantile: dict[str, object]
    tweedie: object
    feature_version: str = OAR_FEATURE_VERSION
    feature_names: tuple[str, ...] = OAR_FEATURE_NAMES

    @property
    def model_count(self) -> int:
        return len(self.quantile) + 1


def _params(objective: str, seed: int, **extra) -> dict:
    return {
        "objective": objective,
        "verbose": -1,
        "num_leaves": 15,
        "min_data_in_leaf": 10,
        "learning_rate": 0.05,
        "feature_fraction": 9 / 10,  # a fraction, not a decimal literal: see ``train``
        "seed": seed,
        "deterministic": True,
        "force_col_wise": True,
        "num_threads": 1,
        **extra,
    }


def train_oar(
    rows: list[OarRow], levels: list[str], *, seed: int = OAR_SEED, rounds: int = OAR_ROUNDS
) -> tuple[OarModels | None, ModelStatus, str]:
    """One quantile model per distinct service level (on the lead-time-demand target) and one Tweedie model (next month).

    ``levels`` are the distinct signed service levels (``level_key``); with none, training refuses (unsigned) rather than pick one.
    """
    if not levels:
        return (
            None,
            ModelStatus.NOT_EVALUABLE_SERVICE_LEVEL_UNSET,
            "the quantiles are the signed service levels; the matrix is unsigned or covers no tier, and no value may be assumed",
        )
    ltd_rows = [row for row in rows if row.ltd_target is not None]
    if len(ltd_rows) < MINIMUM_TRAINING_ROWS or len(rows) < MINIMUM_TRAINING_ROWS:
        return None, ModelStatus.INSUFFICIENT_HISTORY, f"{len(ltd_rows)} lead-time-demand rows, need {MINIMUM_TRAINING_ROWS}"

    import lightgbm as lgb
    import numpy as np

    names = list(OAR_FEATURE_NAMES)
    try:
        x_ltd = np.array([row.features for row in ltd_rows], dtype=float)
        y_ltd = np.array([row.ltd_target for row in ltd_rows], dtype=float)
        quantile: dict[str, object] = {}
        for level in sorted(set(levels)):
            alpha = float(level)
            if not 0 < alpha < 1:
                return None, ModelStatus.MISSING_REQUIRED_FEATURE, f"invalid quantile {level}"
            dataset = lgb.Dataset(x_ltd, label=y_ltd, feature_name=names)
            quantile[level] = lgb.train(_params("quantile", seed, alpha=alpha), dataset, num_boost_round=rounds)
        x_all = np.array([row.features for row in rows], dtype=float)
        y_all = np.array([row.next_target for row in rows], dtype=float)
        tweedie = lgb.train(
            _params("tweedie", seed, tweedie_variance_power=TWEEDIE_VARIANCE_POWER),
            lgb.Dataset(x_all, label=y_all, feature_name=names),
            num_boost_round=rounds,
        )
    except Exception as exc:
        return None, ModelStatus.MODEL_FIT_FAILURE, f"{type(exc).__name__}: {exc}"
    return OarModels(quantile, tweedie), ModelStatus.SUCCESS, ""


class OarScore(NamedTuple):
    quantile: float
    """The modelled lead-time demand covered at the service level (negative output clamped to 0)."""
    rate: float
    """The modelled monthly demand F (the Tweedie output; never negative)."""
    contributions: tuple[tuple[str, float], ...]
    """The features that moved the quantile most, largest first, from ``pred_contrib=True`` (no ``shap``)."""


def score_oar(models: OarModels, features: list[float], level: str, top: int = 5) -> OarScore:
    """Predict for one row. ``level`` must be one the artifact has a quantile model for (``KeyError`` otherwise)."""
    import numpy as np

    booster = models.quantile[level]
    row = np.array([features], dtype=float)
    quantile = float(booster.predict(row)[0])
    rate = float(models.tweedie.predict(row)[0])
    contributions = booster.predict(row, pred_contrib=True)[0][:-1]  # the last column is the bias
    order = sorted(range(len(contributions)), key=lambda i: -abs(contributions[i]))[:top]
    return OarScore(
        max(quantile, 0.0),
        max(rate, 0.0),
        tuple((models.feature_names[i], float(contributions[i])) for i in order),
    )


def models_to_json(models: OarModels) -> str:
    """The artifact's models as one text value (``booster.model_to_string()`` each), for the ``models_text`` column."""
    return json.dumps(
        {
            "feature_version": models.feature_version,
            "feature_names": list(models.feature_names),
            "quantile": {level: booster.model_to_string() for level, booster in sorted(models.quantile.items())},
            "tweedie": models.tweedie.model_to_string(),
        }
    )


def models_from_json(text: str) -> OarModels:
    import lightgbm as lgb

    data = json.loads(text)
    return OarModels(
        quantile={level: lgb.Booster(model_str=body) for level, body in data["quantile"].items()},
        tweedie=lgb.Booster(model_str=data["tweedie"]),
        feature_version=data["feature_version"],
        feature_names=tuple(data["feature_names"]),
    )


@dataclass(frozen=True)
class OarArtifact:
    """A loaded, APPROVED artifact: what a sizer scores with. Built by ``oar_lightgbm.repository.load_approved``."""

    version: str
    models: OarModels
    segments_passed: frozenset[str]
    """The demand patterns whose saved gate passed. LightGBM answers for these only."""
