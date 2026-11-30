"""The pipeline stage that (re)builds the persisted material classifications.

It reads the materials the staging stage just wrote (``i7_staged_material``: number, description, MTART), hands
them to the shared classifier's ``sync`` -- which writes only new, changed or old-classifier rows -- and records the
run in ``material_classification_run``. The classification itself is shared and initiative-neutral
(``app.shared.material_classification``); only this loader is I07's.

THIS STAGE NEVER FAILS THE PIPELINE. Nothing downstream needs it while the OAR category gate is off (the default),
and when the gate is on a missing or stale classification simply means that material is not gated (the consumer
ignores a row whose description hash or classifier version does not match). So a problem is written to the run
row and logged, and the pipeline carries on -- the same convention as the reverse-conversion stage.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.core.db import get_sessionmaker
from app.core.logging import get_logger
from app.models.i7_pipeline import STATUS_FAILED, STATUS_RUNNING, STATUS_SUCCEEDED
from app.models.i7_staging import StagedMaterial
from app.models.material_classification import MaterialClassificationRun
from app.shared.material_classification import CLASSIFIER_VERSION
from app.shared.material_classification import store

logger = get_logger(__name__)


@dataclass
class ClassificationStageResult:
    """What the stage did, in the shape the pipeline reads (``status`` and ``error``).

    ``status`` is what the PIPELINE sees and is always "succeeded"; whether the classification itself worked is
    ``run_status``, which is also what is stored on the run row."""

    status: str = STATUS_SUCCEEDED
    run_id: int | None = None
    run_status: str = STATUS_SUCCEEDED
    materials: int = 0
    classified: int = 0
    unchanged: int = 0
    removed: int = 0
    high: int = 0
    medium: int = 0
    low: int = 0
    errors: int = 0
    error: str | None = None


def load_materials(session) -> list[store.MaterialInput]:
    """Every staged material: the number, the description and the MTART."""
    return [
        store.MaterialInput(number, description, material_type)
        for number, description, material_type in session.execute(
            select(StagedMaterial.sap_material_number, StagedMaterial.description, StagedMaterial.material_type)
        )
    ]


def run_material_classification(*, session_factory=None, classifier=None) -> ClassificationStageResult:
    """(Re)build ``material_classification``. Never raises. ``session_factory`` and ``classifier`` are test seams."""
    result = ClassificationStageResult()
    session_factory = session_factory or get_sessionmaker()
    kwargs = {"classifier": classifier} if classifier is not None else {}

    run_id: int | None = None
    try:
        with session_factory() as session:
            run = MaterialClassificationRun(status=STATUS_RUNNING, classifier_version=CLASSIFIER_VERSION)
            session.add(run)
            session.commit()
            run_id = run.id
        result.run_id = run_id

        with session_factory() as session:
            outcome = store.sync(session, load_materials(session), **kwargs)
            session.commit()
        result.materials = outcome.materials_seen
        result.classified, result.unchanged, result.removed = outcome.classified, outcome.unchanged, outcome.removed
        result.high, result.medium, result.low, result.errors = outcome.high, outcome.medium, outcome.low, outcome.errors
        _close(session_factory, run_id, STATUS_SUCCEEDED, result, None)
        logger.info(
            "material classification: %d materials, %d (re)classified, %d unchanged, %d removed "
            "(HIGH %d, MEDIUM %d, LOW %d, classifier errors %d) [%s]",
            result.materials, result.classified, result.unchanged, result.removed,
            result.high, result.medium, result.low, result.errors, CLASSIFIER_VERSION,
        )
    except Exception as exc:  # noqa: BLE001 -- recorded, never propagated
        message = f"{type(exc).__name__}: {exc}"
        logger.exception("material classification failed; the pipeline carries on")
        result.run_status = STATUS_FAILED
        result.error = message
        if run_id is not None:
            _close(session_factory, run_id, STATUS_FAILED, result, message)
    return result


def _close(session_factory, run_id: int, status: str, result: ClassificationStageResult, error: str | None) -> None:
    try:
        with session_factory() as session:
            session.execute(
                update(MaterialClassificationRun)
                .where(MaterialClassificationRun.id == run_id)
                .values(
                    status=status,
                    finished_at=datetime.now(timezone.utc),
                    materials_seen=result.materials,
                    classified=result.classified,
                    unchanged=result.unchanged,
                    removed=result.removed,
                    high=result.high,
                    medium=result.medium,
                    low=result.low,
                    errors=result.errors,
                    error=(error or None) and error[:4000],
                )
            )
            session.commit()
    except Exception:  # noqa: BLE001 -- losing the audit row must not turn into a pipeline failure
        logger.exception("could not record the classification run %s", run_id)
