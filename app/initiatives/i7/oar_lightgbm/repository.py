"""The database side of the OAR LightGBM artifact: the training corpus, saving an artifact, loading the approved one.

Nothing here runs in a pipeline run except :func:`load_approved`, which reads one row and never raises: a model that cannot be loaded is "not
available" and the sizer records it, it does not fail a recommendation.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i7.forecasting import lightgbm_model as lgbm
from app.initiatives.i7.oar_lightgbm.training import Trained

logger = get_logger(__name__)


def load_corpus(session: Session, policy) -> tuple[list[lgbm.OarSeries], dict[str, int]]:
    """Every OAR material-plant with at least ``lightgbm_min_effective_months`` of effective history and a lead time, as a series to train on."""
    from app.initiatives.i7.features import oar_window
    from app.initiatives.i7.recommendations import repository

    minimum = policy.oar_sizing.lightgbm_min_effective_months
    days_per_month = float(policy.lead_time.days_per_month)
    skipped: dict[str, int] = {}
    usable = []
    for row in repository.load_own_usage_inputs(session, None):
        if (row.oar_window_months or 0) < minimum or row.oar_window_start is None:
            skipped["SHORT_HISTORY"] = skipped.get("SHORT_HISTORY", 0) + 1
        elif row.oar_lead_time_days is None or row.oar_lead_time_days <= 0:
            skipped["NO_LEAD_TIME"] = skipped.get("NO_LEAD_TIME", 0) + 1
        else:
            usable.append(row)
    series = repository.load_effective_series(session, usable)
    corpus = []
    for row in sorted(usable, key=lambda r: (r.sap_material_number, r.sap_plant_code)):
        values = series.get((row.sap_material_number, row.sap_plant_code))
        if not values or len(values) != row.oar_window_months:
            skipped["NO_SERIES"] = skipped.get("NO_SERIES", 0) + 1
            continue
        price = float(row.unit_price) if row.unit_price is not None and row.unit_price > 0 else None
        corpus.append(
            lgbm.OarSeries(
                row.sap_material_number, row.sap_plant_code, tuple(values), oar_window.first_of_month(row.oar_window_start),
                float(row.oar_lead_time_days) / days_per_month, row.criticality, price,
            )
        )
    return corpus, skipped


def _jsonable(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def save_artifact(session: Session, trained: Trained, policy, *, now: datetime | None = None):
    """Store a trained artifact as a new row (never an update) and return it. ``trained`` must hold models and an evaluation."""
    from app.models.i7_oar import OarLightgbmModel

    if trained.models is None or trained.evaluation is None:
        raise ValueError("nothing to save: training produced no models")
    now = now or datetime.now(timezone.utc)
    text = lgbm.models_to_json(trained.models)
    version = f"oar-lgbm-{now:%Y%m%d%H%M%S}-{hashlib.sha256(text.encode()).hexdigest()[:8]}"
    evaluation = trained.evaluation
    row = OarLightgbmModel(
        version=version,
        feature_version=trained.models.feature_version,
        feature_names=json.dumps(list(trained.models.feature_names)),
        training_window_start=trained.window_start,
        training_window_end=trained.window_end,
        training_series=trained.training_series,
        training_rows=trained.training_rows,
        quantile_levels=",".join(trained.levels),
        model_count=trained.models.model_count,
        seed=trained.seed,
        params=json.dumps({"rounds": trained.rounds, "folds": _jsonable(evaluation.folds), "objective_quantile": "quantile", "objective_point": "tweedie",
                           "tweedie_variance_power": lgbm.TWEEDIE_VARIANCE_POWER}),
        policy_id=policy.policy_id,
        policy_version=policy.policy_version,
        metrics=json.dumps(_jsonable(evaluation.segments)),
        segments_passed=",".join(evaluation.segments_passed),
        gate_passed=evaluation.gate_passed,
        models_text=text,
    )
    session.add(row)
    session.flush()
    return row


def load_approved(session: Session, policy) -> lgbm.OarArtifact | None:
    """The artifact a run may score with, or ``None``.

    Approved = ``I7_OAR_LIGHTGBM_ENABLED`` (the human switch) AND the artifact's saved gate passed. The pinned version
    (``lightgbm_model_version``) if there is one, else the latest artifact whose gate passed. A pinned version whose gate failed is NOT used
    (never a silent substitute). Never raises: an unreadable artifact is logged and treated as not available.
    """
    from app.models.i7_oar import OarLightgbmModel

    sizing = policy.oar_sizing
    if not sizing.lightgbm_enabled:
        return None
    try:
        query = select(OarLightgbmModel).where(OarLightgbmModel.gate_passed.is_(True))
        if sizing.lightgbm_model_version:
            query = query.where(OarLightgbmModel.version == sizing.lightgbm_model_version)
        row = session.execute(query.order_by(OarLightgbmModel.id.desc()).limit(1)).scalars().first()
        if row is None:
            return None
        return lgbm.OarArtifact(
            row.version, lgbm.models_from_json(row.models_text), frozenset(s for s in row.segments_passed.split(",") if s)
        )
    except Exception:
        logger.exception("the OAR LightGBM artifact could not be loaded; treating it as not available")
        return None


def list_artifacts(session: Session) -> list[dict[str, Any]]:
    from app.models.i7_oar import OarLightgbmModel

    return [
        {
            "version": r.version, "created_at": r.created_at, "gate_passed": r.gate_passed, "segments_passed": r.segments_passed,
            "levels": r.quantile_levels, "models": r.model_count, "rows": r.training_rows, "series": r.training_series,
            "window": f"{r.training_window_start} .. {r.training_window_end}", "feature_version": r.feature_version,
        }
        for r in session.execute(select(OarLightgbmModel).order_by(OarLightgbmModel.id.desc())).scalars()
    ]
