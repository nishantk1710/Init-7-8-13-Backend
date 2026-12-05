"""The I07 source fingerprint, and ``run_now`` -- the quarterly timer's runner.

In-memory SQLite. The fingerprint is recorded on every pipeline run (which data
version it processed) and read by the quarterly timer to skip a run when no
I07 source table has ever loaded. It no longer decides WHETHER to run: the
"rebuild when SAP data changes" trigger has been removed, and the pipeline
runs on its quarterly due dates (see ``test_pipeline_scheduler.py``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.initiatives.i7 import pipeline as pipeline_module
from app.initiatives.i7 import watch as watch_module
from app.initiatives.i7.snapshot import I7_RAW_TABLES
from app.initiatives.i7.watch import source_fingerprint
from app.models.base import Base
from app.models.csv_extract import CsvExtractRequest
from app.models.i7_pipeline import STATUS_SUCCEEDED, PipelineRun
from app.models.ingestion import IngestionRun

BASE = datetime(2026, 10, 9, 1, 0, tzinfo=timezone.utc)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(
        engine,
        tables=[
            IngestionRun.__table__,
            PipelineRun.__table__,
            CsvExtractRequest.__table__,
        ],
    )
    with Session(engine) as session:
        yield session


def _load(session, table: str, *, status: str = "succeeded", minutes: int = 0):
    at = BASE + timedelta(minutes=minutes)
    row = IngestionRun(
        source_file=f"csv:{table}:F{minutes:08d}",
        target_table=table,
        row_count=10,
        status=status,
        started_at=at,
        finished_at=at,
    )
    session.add(row)
    session.commit()
    return row


def _pipeline_run(session, fingerprint: str, status: str = STATUS_SUCCEEDED):
    row = PipelineRun(
        status=status,
        trigger_reason="test",
        source_fingerprint=fingerprint,
        started_at=BASE,
        finished_at=BASE,
    )
    session.add(row)
    session.commit()
    return row


# --- The fingerprint ------------------------------------------------------


class TestSourceFingerprint:
    def test_an_empty_history_fingerprints_as_empty(self, session) -> None:
        assert source_fingerprint(session) == ""

    def test_a_failed_load_does_not_move_the_fingerprint(self, session) -> None:
        """A failed load must not look like new data: the pipeline would run
        against rows the loader itself says are not there."""
        _load(session, "raw_marc")
        before = source_fingerprint(session)

        _load(session, "raw_marc", status="failed", minutes=10)

        assert source_fingerprint(session) == before

    def test_a_new_successful_load_moves_the_fingerprint(self, session) -> None:
        _load(session, "raw_marc")
        before = source_fingerprint(session)

        _load(session, "raw_marc", minutes=10)

        assert source_fingerprint(session) != before

    def test_a_load_of_an_unrelated_table_is_ignored(self, session) -> None:
        """I08 and I13 tables move constantly. Watching them would rerun the
        whole I07 pipeline for data it does not read."""
        _load(session, "raw_marc")
        before = source_fingerprint(session)

        _load(session, "raw_lfa1", minutes=10)
        _load(session, "raw_resb", minutes=11)

        assert source_fingerprint(session) == before

    def test_two_loads_in_the_same_second_still_differ(self, session) -> None:
        """The run id is in the fingerprint as well as the timestamp, so a
        reload finishing within a clock tick still registers."""
        _load(session, "raw_marc", minutes=0)
        before = source_fingerprint(session)
        _load(session, "raw_marc", minutes=0)

        assert source_fingerprint(session) != before

    def test_the_fingerprint_fits_its_columns_with_every_table_loaded(self, session) -> None:
        """Regression: spelled out, twelve watched tables came to ~600 characters
        and SQL Server refused the insert into the String(512) columns on
        production ('string or binary data would be truncated')."""
        from app.models.i7_features import FeatureBuildRun
        from app.models.i7_staging import StagingRun

        for minutes, table in enumerate(I7_RAW_TABLES):
            _load(session, table, minutes=minutes)

        fingerprint = source_fingerprint(session)

        assert fingerprint
        for model in (StagingRun, FeatureBuildRun, PipelineRun):
            assert len(fingerprint) <= model.source_fingerprint.type.length

    def test_every_watched_table_is_an_i7_source(self) -> None:
        """raw_mkpf is deliberately absent: MSEG carries BUDAT_MKPF
        denormalised and I07 staging never joins MKPF."""
        assert "raw_mkpf" not in I7_RAW_TABLES
        assert "raw_marc" in I7_RAW_TABLES
        assert "odata_material_plant" in I7_RAW_TABLES


# --- No self-triggering ---------------------------------------------------


def test_the_pipelines_own_writes_cannot_move_the_fingerprint(session) -> None:
    """Structural, not a guard that could be forgotten: the fingerprint reads
    ingestion_run, which only the raw-layer loaders write. The pipeline writes
    i7_staged_*, i7_*_run and i7_pipeline_run -- disjoint sets."""
    _load(session, "raw_marc")
    before = source_fingerprint(session)

    _pipeline_run(session, before)
    session.add(
        CsvExtractRequest(
            request_id="FMARC00000001",
            sap_table="MARC",
            entity_set="MARCSet",
            from_date="20230101",
            to_date="20261009",
            status="complete",
            reconcile="exact",
            expected_rows=10,
            received_rows=10,
            fired_at=BASE,
        )
    )
    session.commit()

    assert source_fingerprint(session) == before


# --- run_now ---------------------------------------------------------------


class TestRunNow:
    """The quarterly timer's runner: runs whether or not the data changed, and never raises."""

    @pytest.fixture
    def wired(self, session, monkeypatch):
        factory = sessionmaker(bind=session.get_bind())
        monkeypatch.setattr("app.core.db.get_sessionmaker", lambda: factory, raising=False)
        return factory

    def test_it_runs_even_when_the_source_is_unchanged(self, session, wired, monkeypatch) -> None:
        _load(session, "raw_marc")
        _pipeline_run(session, source_fingerprint(session))  # this data was already processed
        called = []

        class Result:
            run_id, status = 9, STATUS_SUCCEEDED

            def stage_statuses_text(self):
                return "staging=succeeded"

        def fake(reason):
            called.append(reason)
            return Result()

        monkeypatch.setattr(pipeline_module, "run_pipeline_for_current_source", fake)

        outcome = watch_module.run_now("quarterly")

        assert called == ["quarterly"]
        assert outcome == "run 9: succeeded (staging=succeeded)"

    def test_a_busy_pipeline_is_reported_as_a_skip_not_a_failure(self, session, wired, monkeypatch) -> None:
        """A run started by hand, or by another instance, holds the lock."""

        def busy(reason):
            raise pipeline_module.PipelineBusy("another run holds the lock")

        monkeypatch.setattr(pipeline_module, "run_pipeline_for_current_source", busy)

        assert "skipped" in watch_module.run_now("quarterly")

    def test_a_raising_pipeline_does_not_escape(self, session, wired, monkeypatch) -> None:
        """A tick that raises would kill the loop that calls it."""

        def boom(reason):
            raise RuntimeError("database went away")

        monkeypatch.setattr(pipeline_module, "run_pipeline_for_current_source", boom)

        outcome = watch_module.run_now("quarterly")

        assert "raised" in outcome
        assert "database went away" in outcome


# --- The watcher stays off ------------------------------------------------


def test_the_watcher_is_disabled_by_default() -> None:
    """Production triggering stays off until memory and runtime are measured
    against the real database. Asserted so enabling it is a deliberate, visible
    change rather than a default nobody re-examined."""
    from app.core.config import Settings

    assert Settings().i7_pipeline_watch_enabled is False


def test_no_watcher_loop_is_started_from_the_application() -> None:
    """app.main starts the ingest scheduler and the I08/I13 snapshot watchers.
    It must not start an I07 pipeline loop while the flag is unproven."""
    import inspect

    import app.main

    source = inspect.getsource(app.main)
    # Named symbols, not the substring "i7": app.main legitimately imports
    # app.schemas.i7.errors for the shared error envelope, and asserting on the
    # bare string would fail on that and teach nothing.
    assert "run_now" not in source
    assert "i7.watch" not in source
    assert "run_pipeline" not in source
