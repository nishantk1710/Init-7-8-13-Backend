"""Recommendation generation orchestration.

    Phase 3 feature store + Phase 4 forecast + Phase 5 inventory + Phase 6 OAR
        -> builder -> i7_recommendation

Reads the latest successful run of each upstream phase in two grouped queries
and assembles one recommendation per material-plant in memory, batching the
insert. No query happens per material. The one external call per material is
the explanation text (``rationale.generate_rationale``, an AI call when a
provider is configured); those run ``I7_RATIONALE_CONCURRENCY`` at a time,
with no database connection held open while they wait.

**The forecast run is pinned to the selected inventory run, not independently
re-derived.** ``forecast_run_id`` is read from
``i7_inventory_run.forecast_run_id`` -- the exact forecast run the selected
inventory calculation was actually built from -- rather than from
``latest_forecast_run(latest feature_run_id)``. The two can drift apart once
the feature store has advanced past the last executed forecast run: an
independent "latest forecast run for the latest feature generation" lookup
then returns ``None`` even though the selected inventory run's own forecast
join succeeded and already produced real SS/ROP values (Part 28 audit
finding). Pinning to the inventory run's own value means the recommendation's
forecast join can never disagree with the run its SS/ROP were actually
computed from.

**Idempotent by the same pattern as every earlier phase.** A recommendation's
identity is the tuple of upstream run ids plus the policy and formula
versions; the unique constraint on ``i7_recommendation`` makes a repeat run
with unchanged inputs a no-op rather than a duplicate.
"""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.initiatives.i7.recommendations import blend_path, builder, rationale, repository
from app.initiatives.i7.recommendations.builder import BuiltRecommendation
from app.initiatives.i7.recommendations.types import (
    PROTECTED_STATUSES,
    RECOMMENDATION_FORMULA_VERSION,
    recommendation_formula_version_for,
)
from app.initiatives.i7.policy import PolicyDocument
from app.models.i7_recommendation import (
    SUPERSEDED_STATUS,
    CriticalityReviewDecision,
    Recommendation,
    not_superseded,
)

logger = logging.getLogger(__name__)

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"


@dataclass
class RecommendationRunResult:
    status: str = STATUS_SUCCEEDED
    recommendations_written: int = 0
    reused_existing: int = 0
    held_in_approval: int = 0
    """Material-plants left untouched because their newest recommendation is in the approval chain or approved and
    waiting for SAP (``PROTECTED_STATUSES``). No row is built, explained or written for them."""
    held_in_adoption: int = 0
    """Only on a manual run (``protect_adoption_window=True``): material-plants also left untouched because their
    newest recommendation was handed to SAP and its adoption is still being tracked. Not part of ``held_in_approval``."""
    status_counts: dict[str, int] = field(default_factory=dict)
    reactivated: int = 0
    """Reused OAR rows made the newest of their material-plant again, after another method's untouched row had been written on top
    of them; that row is marked SUPERSEDED, never deleted (see :func:`_resurface`)."""
    not_resurfaced: int = 0
    """Reused rows that could not be made the newest because the row on top of them was already acted on."""
    decisions_superseded: int = 0
    """Criticality-review decisions that no longer hold (the material's criticality or history tier changed)."""
    error: str | None = None


def _unacted(row: Recommendation) -> bool:
    """Nobody has done anything with this row: not submitted, adjusted, decided on or requested for conversion. Deleting it
    loses nothing a person did; it is derived data a later run would write again."""
    return (
        row.status in ("NOT_EVALUABLE", "READY_FOR_REVIEW")
        and row.current_version == 1
        and row.chain_index == 0
        and row.adjustment_count == 0
        and not row.manually_converted
        and not row.criticality_review_choice
    )


def _supersede(row: Recommendation, by_id: int) -> None:
    row.status_before_supersede = row.status
    row.status = SUPERSEDED_STATUS
    row.superseded_by_id = by_id


def _revive(row: Recommendation) -> None:
    row.status = row.status_before_supersede or "NOT_EVALUABLE"
    row.status_before_supersede = None
    row.superseded_by_id = None


def _resurface(session: Session, reused: list[tuple[int, str, str]]) -> tuple[int, int]:
    """Make each reused OAR row the newest of its material-plant again, where that is safe. Returns ``(reactivated, left)``.

    The app shows the NEWEST row per material-plant (the highest id that is not SUPERSEDED). Switching the sizing method writes a
    row for the new method on top of the old one; switching back with unchanged inputs finds the old method's row already there
    and, by the idempotency rule, writes nothing -- leaving the other method's row on top, so the app would keep showing the method
    that is no longer selected. So the rows on top step aside: each is marked SUPERSEDED (its status is kept, and it points at the row
    that replaced it). **Nothing is deleted**, and a row is only superseded when it is derived data nobody has touched. If the reused row
    is itself superseded (the method was switched the other way before) it is made current again, with the status it had. If a row on
    top has been acted on, nothing changes and the count says so.
    """
    if not reused:
        return 0, 0
    ids = sorted({existing for existing, _, _ in reused})
    own_status: dict[int, str] = {}
    for start in range(0, len(ids), 500):
        for row_id, status in session.execute(
            select(Recommendation.id, Recommendation.status).where(Recommendation.id.in_(ids[start : start + 500]))
        ).all():
            own_status[row_id] = status
    newest: dict[tuple[str, str], int] = {}
    materials = sorted({material for _, material, _ in reused})
    for start in range(0, len(materials), 500):
        for material, plant, row_id in session.execute(
            select(Recommendation.sap_material_number, Recommendation.sap_plant_code, func.max(Recommendation.id))
            .where(Recommendation.sap_material_number.in_(materials[start : start + 500]), not_superseded())
            .group_by(Recommendation.sap_material_number, Recommendation.sap_plant_code)
        ).all():
            newest[(material, plant)] = row_id

    reactivated = left = 0
    for existing_id, material, plant in reused:
        top = newest.get((material, plant))
        if own_status.get(existing_id) != SUPERSEDED_STATUS and (top is None or top == existing_id):
            continue  # already the newest current row
        above = session.execute(
            select(Recommendation)
            .where(
                Recommendation.sap_material_number == material,
                Recommendation.sap_plant_code == plant,
                Recommendation.id > existing_id,
                not_superseded(),
            )
            .order_by(Recommendation.id)
        ).scalars().all()
        if any(not _unacted(row) for row in above):
            left += 1
            continue
        for row in above:
            _supersede(row, existing_id)
        me = session.get(Recommendation, existing_id)
        if me is not None and me.status == SUPERSEDED_STATUS:
            _revive(me)
        reactivated += 1
    if reactivated or left:
        session.flush()
    return reactivated, left


def _recommendation_id(material: str, plant: str, is_oar: bool) -> str:
    """A stable, human-readable identity -- not a UUID, so a log line or an
    approver's URL names the material-plant directly."""
    kind = "OAR" if is_oar else "STD"
    return f"REC-{kind}-{material}-{plant}"


def _trace_text(entries: tuple) -> str | None:
    if not entries:
        return None
    return ";".join(f"{key}={value}" for key, value in entries)[:2000]


def _factors_text(factors: tuple) -> str | None:
    if not factors:
        return None
    return "\n".join(f"{factor.label}: {factor.detail}" for factor in factors)[:2000]


#: How often the explanation step reports progress, in recommendations.
RATIONALE_PROGRESS_EVERY = 500


def _generate_rationales(
    built: list[BuiltRecommendation], workers: int
) -> list[rationale.RationaleResult]:
    """One explanation per recommendation, in the same order, ``workers`` at a time.

    Each call is an independent HTTP request to the AI provider, so they run
    side by side; ``generate_rationale`` never raises (any failure becomes the
    template text). Progress is logged so a long run can be followed.
    """
    results: list[rationale.RationaleResult | None] = [None] * len(built)
    sources: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="i7-rationale") as pool:
        futures = {
            pool.submit(rationale.generate_rationale, item): index
            for index, item in enumerate(built)
        }
        for done, future in enumerate(as_completed(futures), start=1):
            outcome = future.result()
            results[futures[future]] = outcome
            sources[outcome.source] = sources.get(outcome.source, 0) + 1
            if done % RATIONALE_PROGRESS_EVERY == 0 or done == len(built):
                logger.info(
                    "recommendation explanations: %d of %d done (%s)",
                    done,
                    len(built),
                    ", ".join(f"{name} {count}" for name, count in sorted(sources.items())),
                )
    return results  # type: ignore[return-value]  # every slot is filled above


def _to_row(
    built: BuiltRecommendation, rationale_result: rationale.RationaleResult, policy: Any = None
) -> dict[str, Any]:
    conversion = built.conversion
    impact = built.impact

    return {
        "recommendation_id": _recommendation_id(
            built.sap_material_number, built.sap_plant_code, bool(built.is_oar)
        ),
        "sap_material_number": built.sap_material_number,
        "sap_plant_code": built.sap_plant_code,
        "feature_run_id": built.feature_run_id,
        "forecast_run_id": built.forecast_run_id,
        "inventory_run_id": built.inventory_run_id,
        "oar_run_id": built.oar_run_id,
        "policy_id": built.policy_id,
        "policy_version": built.policy_version,
        # Per category and per safety stock setting (see recommendation_formula_version_for). Without a policy
        # (a direct caller) it is the plain version, as before.
        "formula_version": (
            RECOMMENDATION_FORMULA_VERSION
            if policy is None
            else recommendation_formula_version_for(built.is_oar, policy)
        ),
        "is_oar": built.is_oar,
        "demand_class": built.demand_class,
        "history_status": built.history_status,
        "criticality": built.criticality,
        "current_safety_stock": built.current_safety_stock,
        "current_rop": built.current_rop,
        "current_max_stock": built.current_max_stock,
        "recommended_safety_stock": built.recommended_safety_stock,
        "recommended_rop": built.recommended_rop,
        "recommended_max_stock": built.recommended_max_stock,
        "baseline_model": built.baseline_model,
        "forecast_rate": built.forecast_rate,
        "lead_time_method": built.lead_time_method,
        "safety_stock_method": built.safety_stock_method,
        "max_stock_strategy": built.max_stock_strategy,
        "confidence": built.confidence,
        "oar_neighbour_count": built.oar_neighbour_count,
        "oar_best_similarity": built.oar_best_similarity,
        "oar_similarity_status": built.oar_similarity_status,
        "oar_estimate_status": built.oar_estimate_status,
        "circuit": built.circuit,
        "unit_price": built.unit_price,
        "lead_time_days": built.lead_time_days,
        "lead_time_variance_days": built.lead_time_variance_days,
        "service_level": built.service_level,
        "z_factor": built.z_factor,
        "conversion_eligibility": conversion.eligibility.value if conversion else None,
        "conversion_trigger": conversion.trigger.value if conversion else None,
        "conversion_detail": conversion.detail[:500] if conversion else None,
        "consumption_count_12m": conversion.consumption_count_12m if conversion else None,
        "consumption_count_threshold": (
            conversion.consumption_count_threshold if conversion else None
        ),
        "consumption_count_months": (
            conversion.consumption_count_months if conversion else None
        ),
        "production_impact": conversion.production_impact if conversion else None,
        "blocking_reason": (built.blocking_reason or "")[:500] or None,
        "factors_text": _factors_text(built.factors),
        "calculation_trace": _trace_text(built.calculation_trace),
        "rationale_text": rationale_result.text,
        "rationale_source": rationale_result.source,
        "impact_status": impact.status.value,
        "safety_stock_delta": impact.safety_stock.delta if impact.safety_stock else None,
        "rop_delta": impact.reorder_point.delta if impact.reorder_point else None,
        "max_stock_delta": impact.maximum_stock.delta if impact.maximum_stock else None,
        "sizing_method_requested": built.sizing_method_requested,
        "sizing_method_used": built.sizing_method_used,
        "sizing_model_type": built.sizing_model_type,
        "sizing_model_version": built.sizing_model_version,
        "sizing_fallback_reason": (built.sizing_fallback_reason or "")[:200] or None,
        "sizing_history_tier": built.sizing_history_tier,
        "sizing_demand_pattern": built.sizing_demand_pattern,
        "sizing_lead_time_source": built.sizing_lead_time_source,
        "sizing_review_flags": ";".join(built.sizing_review_flags)[:200] or None,
        "sizing_action": built.sizing_action,
        "insurance_min_rop": built.insurance_min_rop,
        "insurance_min_max": built.insurance_min_max,
        "values_source": built.values_source,
        "criticality_review_choice": built.criticality_review_choice,
        "criticality_review_by": built.criticality_review_by,
        "criticality_review_at": built.criticality_review_at,
        "status": built.status.value,
        "chain_index": 0,
        "adjustment_count": 0,
        "current_version": 1,
    }


def generate_recommendations(
    policy: PolicyDocument | None = None, *, protect_adoption_window: bool = False
) -> RecommendationRunResult:
    """Build recommendations for every material-plant from the latest
    successful upstream runs.

    ``policy`` defaults to the dev-fixture-aware default (see
    ``app.initiatives.i7.policy.dev_fixtures.default_policy``), matching
    every other phase's fallback. The recommended SS/ROP/Max values
    themselves are read from the upstream rows and never depend on this, but
    the builder asks the policy two questions it would otherwise answer
    wrongly in a dev run: whether the service level is configured (which
    decides the blocking reason and the explanation factors) and the holding
    cost rate (used by the expected-impact calculation). Production is
    unaffected -- with neither dev flag set, ``default_policy()`` returns
    exactly the ``PolicyDocument()`` this line used to construct.

    ``protect_adoption_window`` is set by a MANUAL run only ("Generate new recommendations"): it also leaves alone a
    material-plant whose newest recommendation was handed to SAP and is still inside its adoption tracking (see
    ``repository.load_adoption_window_material_plants``). The quarterly run keeps its existing rule (False).
    """
    from app.initiatives.i7.policy.dev_fixtures import default_policy

    policy = policy or default_policy()
    blend_enabled = get_settings().i7_oar_blend_enabled
    if blend_enabled:
        # A distinct identity, so a run with the blend is never reused as one without it (or the reverse).
        policy = policy.model_copy(update={"policy_id": f"{policy.policy_id}+oar-blend"})
    session_factory = get_sessionmaker()
    result = RecommendationRunResult()

    try:
        # Three steps, and the explanations sit between two sessions on
        # purpose: they are slow external calls (hours one at a time), and a
        # connection held idle that long is dropped by Azure SQL, which used to
        # fail the whole run at the very end.
        with session_factory() as session:
            inventory_run_id = repository.latest_inventory_run(session)
            oar_run_id = repository.latest_oar_run(session)
            # Pinned to the selected inventory run's own forecast_run_id, not
            # independently re-derived from the latest feature run: the two
            # can drift apart once the feature store has advanced past the
            # last executed forecast run, at which point an independent
            # "latest forecast run for the latest feature run" lookup returns
            # None even though the selected inventory run's own forecast join
            # succeeded and already produced real SS/ROP values (Part 28
            # audit finding). Reading the inventory run's own forecast_run_id
            # instead means this can never disagree with the run SS/ROP were
            # actually computed from.
            forecast_run_id = (
                repository.forecast_run_for_inventory_run(session, inventory_run_id)
                if inventory_run_id is not None
                else None
            )

            built: list[BuiltRecommendation] = []

            # A material-plant whose newest recommendation is in the approval chain, or approved and waiting for
            # SAP, keeps that row: it is neither built nor explained nor written again, so approvers keep the
            # numbers they are deciding on and the adoption notices keep reading the same row. It is released
            # when the change is executed and adopted in SAP (see PROTECTED_STATUSES).
            protected = repository.load_protected_material_plants(session, PROTECTED_STATUSES)
            in_adoption: set[tuple[str, str]] = set()
            if protect_adoption_window:
                in_adoption = repository.load_adoption_window_material_plants(
                    session, datetime.now(timezone.utc).date(), policy.adoption.monitoring_window_days
                ) - protected
                protected = protected | in_adoption
            held: set[tuple[str, str]] = set()

            def is_held(row) -> bool:
                key = (row.sap_material_number, row.sap_plant_code)
                if key in protected:
                    held.add(key)
                    return True
                return False

            if inventory_run_id is not None:
                for row in repository.load_normal_inputs(
                    session, inventory_run_id, forecast_run_id
                ):
                    if is_held(row):
                        continue
                    built.append(builder.build_normal_recommendation(row, policy))

            decisions = (
                repository.load_active_criticality_decisions(session) if policy.oar_sizing.method != "similarity" else {}
            )
            if policy.oar_sizing.method != "similarity":
                # The material's own usage (oar_statistic / oar_model). Every OAR material-plant of the feature store is
                # sized, whether or not a similarity run covered it; a held (in approval, awaiting SAP) one is left alone
                # exactly as on the similarity path.
                own_rows = [row for row in repository.load_own_usage_inputs(session, oar_run_id) if not is_held(row)]
                uses_models = policy.oar_sizing.method == "oar_model" or policy.oar_sizing.shadow
                series = repository.load_effective_series(session, own_rows) if uses_models else {}
                # The approved LightGBM artifact (saved gate passed AND I7_OAR_LIGHTGBM_ENABLED), loaded once. Its version is pinned into the policy
                # for the rest of the run: the row identity is a hash of the policy, so a retrain is a new identity, never a silent reuse.
                from app.initiatives.i7.oar_lightgbm import repository as lightgbm_repository  # lazy: the sizers import this package

                lightgbm = lightgbm_repository.load_approved(session, policy) if uses_models else None
                if lightgbm is not None:
                    policy = policy.model_copy(
                        update={"oar_sizing": policy.oar_sizing.model_copy(update={"lightgbm_model_version": lightgbm.version})}
                    )
                for row in own_rows:
                    key = (row.sap_material_number, row.sap_plant_code)
                    built.append(builder.build_own_usage_recommendation(row, policy, series.get(key), decisions.get(key), lightgbm=lightgbm))
            elif oar_run_id is not None:
                oar_rows = [
                    row
                    for row in repository.load_oar_inputs(session, oar_run_id)
                    if not is_held(row)
                ]
                blends = blend_path.evaluate_rows(session, oar_rows, policy) if blend_enabled else {}
                for row in oar_rows:
                    built.append(
                        builder.build_oar_recommendation(
                            row, policy, blends.get((row.sap_material_number, row.sap_plant_code))
                        )
                    )
                for row in repository.load_uncovered_oar_targets(session, oar_run_id):
                    if is_held(row):
                        continue
                    built.append(builder.deferred_recommendation(row, policy))

            result.held_in_adoption = len(held & in_adoption)
            result.held_in_approval = len(held) - result.held_in_adoption
            if held:
                logger.info(
                    "recommendation generation: %d material-plant(s) held back, already in the approval chain "
                    "or approved and waiting for SAP",
                    len(held),
                )

        workers = get_settings().i7_rationale_concurrency
        logger.info(
            "recommendation generation: %d built, writing explanations %d at a time",
            len(built),
            workers,
        )
        rationales = _generate_rationales(built, workers)

        rows = [_to_row(item, outcome, policy) for item, outcome in zip(built, rationales)]
        for row in rows:
            result.status_counts[row["status"]] = (
                result.status_counts.get(row["status"], 0) + 1
            )

        with session_factory() as session:
            written = 0
            reused = 0
            reused_keys: list[tuple[int, str, str]] = []
            for row in rows:
                existing = session.execute(
                    select(Recommendation.id).where(
                        Recommendation.sap_material_number == row["sap_material_number"],
                        Recommendation.sap_plant_code == row["sap_plant_code"],
                        Recommendation.feature_run_id == row["feature_run_id"],
                        Recommendation.forecast_run_id == row["forecast_run_id"],
                        Recommendation.inventory_run_id == row["inventory_run_id"],
                        Recommendation.oar_run_id == row["oar_run_id"],
                        Recommendation.policy_id == row["policy_id"],
                        Recommendation.policy_version == row["policy_version"],
                        Recommendation.formula_version == row["formula_version"],
                    )
                ).scalar_one_or_none()

                if existing is not None:
                    reused += 1
                    if row.get("is_oar"):  # only an OAR row can be reused under a method switch
                        reused_keys.append((existing, row["sap_material_number"], row["sap_plant_code"]))
                    continue

                session.add(Recommendation(**row))
                written += 1

            result.recommendations_written = written
            result.reused_existing = reused
            if reused_keys:
                result.reactivated, result.not_resurfaced = _resurface(session, reused_keys)
            stale = [
                (item.sap_material_number, item.sap_plant_code, item.stale_decision_reason)
                for item in built
                if getattr(item, "stale_decision_reason", None)
            ]
            for material, plant, why in stale:
                session.execute(
                    update(CriticalityReviewDecision)
                    .where(
                        CriticalityReviewDecision.sap_material_number == material,
                        CriticalityReviewDecision.sap_plant_code == plant,
                        CriticalityReviewDecision.superseded_at.is_(None),
                    )
                    .values(superseded_at=datetime.now(timezone.utc), superseded_reason=why)
                )
            result.decisions_superseded = len(stale)
            session.commit()

        logger.info(
            "recommendation generation: %d written, %d reused (%d brought back as the newest, %d left under a row "
            "already acted on), %d criticality decisions superseded, %d held back in approval, %d held back in SAP "
            "adoption, statuses %s",
            result.recommendations_written,
            result.reused_existing,
            result.reactivated,
            result.not_resurfaced,
            result.decisions_superseded,
            result.held_in_approval,
            result.held_in_adoption,
            result.status_counts,
        )
        return result

    except Exception as exc:
        result.status = STATUS_FAILED
        result.error = f"{type(exc).__name__}: {exc}"
        logger.error("recommendation generation failed: %s", result.error)
        return result
