"""What I07's source data looks like, and starting a pipeline run.

The pipeline is started on a quarterly schedule (``pipeline_scheduler``), not when SAP data changes: the business works
from one frozen set of recommendations per quarter. This module used to decide "has the data changed since the last
good run?" and rerun the pipeline when it had; that trigger has been removed.

What is left:

* :func:`source_fingerprint` -- the I07 raw layer's load history reduced to one string. Every pipeline run records it
  (``i7_pipeline_run.source_fingerprint``), so a run says which data version it processed, and the quarterly timer
  reads it to skip a run when no I07 source table has ever loaded.
* :func:`run_now` -- start a run against the current source, never raising (the quarterly timer's runner).

The fingerprint reads ``ingestion_run``, which only the raw-layer loaders write; the pipeline writes ``i7_staged_*``,
``i7_*_run`` and ``i7_pipeline_run``, none of which it reads. A pipeline run therefore cannot move it.
"""

from __future__ import annotations

import hashlib

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.initiatives.i7.snapshot import I7_RAW_TABLES
from app.models.ingestion import IngestionRun

logger = get_logger(__name__)


def source_fingerprint(session: Session) -> str:
    """What the I07 raw layer looks like right now, as one comparable string.

    Built only from ``succeeded`` loads: a failed or partial load must not move
    the fingerprint, or the pipeline would run against data the loader itself
    says is not there. A table that has never loaded simply contributes nothing,
    which is the honest representation -- it is absent, not empty.

    The result is a SHA-256 digest of the per-table ``table:run_id:finished``
    entries, not the entries themselves. Spelled out, one entry per watched table
    runs to about 50 characters, so twelve tables came to ~600 and overflowed the
    ``String(512)`` ``source_fingerprint`` columns (``i7_staging_run``,
    ``i7_feature_run``, ``i7_pipeline_run``) -- SQL Server rejects the insert
    rather than truncating it. A digest is a fixed 71 characters however many
    tables are watched, needs no migration, and compares exactly as the
    readable string did. "No successful load of anything" is still ``""``,
    which the quarterly timer reads as "nothing to run on".
    """
    rows = session.execute(
        select(
            IngestionRun.target_table,
            func.max(IngestionRun.id),
            func.max(IngestionRun.finished_at),
        )
        .where(
            IngestionRun.status == "succeeded",
            IngestionRun.target_table.in_(I7_RAW_TABLES),
        )
        .group_by(IngestionRun.target_table)
        .order_by(IngestionRun.target_table)
    ).all()
    if not rows:
        return ""
    entries = "|".join(f"{table}:{run_id}:{finished}" for table, run_id, finished in rows)
    return "sha256:" + hashlib.sha256(entries.encode("utf-8")).hexdigest()


def run_now(trigger_reason: str) -> str:
    """Run the pipeline against the current source WITHOUT asking whether it changed.

    The quarterly timer's runner (``pipeline_scheduler``): a quarterly run is due on its date whether or not SAP data
    moved, because the rolling windows the forecasts and recommendations read have moved on regardless. Never raises --
    a failure inside the pipeline is already recorded on its own run row -- and reports a held lock as a skip.
    """
    from app.initiatives.i7.pipeline import PipelineBusy, run_pipeline_for_current_source

    logger.info("I07 pipeline started unconditionally: %s", trigger_reason)
    try:
        result = run_pipeline_for_current_source(trigger_reason)
    except PipelineBusy as exc:
        logger.info("I07 pipeline already running; skipping this tick")
        return f"skipped: {exc}"
    except Exception as exc:  # noqa: BLE001
        logger.exception("I07 pipeline raised outside its own error handling")
        return f"raised: {type(exc).__name__}: {exc}"

    return f"run {result.run_id}: {result.status} ({result.stage_statuses_text()})"
