"""The two timers: what a full-refresh cycle does, in what order, and when.

Everything the cycle calls is stubbed; the sequencing is what is tested.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from app.ingest import scheduler


class _Fake:
    def __init__(self, monkeypatch, *, pull_ok=True, load_ok=True, fetch_ok=True, merge_ok=True):
        from app.ingest import csv_load, csv_pull, fetch, load
        from app.ingest.csv_load import CsvLoadResult, STATUS_SUCCEEDED as LOAD_OK, STATUS_FAILED as LOAD_BAD
        from app.ingest.csv_pull import PullResult
        from app.ingest.fetch import FetchResult
        from app.ingest.load import LoadResult, STATUS_SUCCEEDED, STATUS_FAILED
        from app.models.csv_extract import STATUS_COMPLETE, STATUS_TIMEOUT

        self.log: list[str] = []

        def pull_all(**kw):
            self.log.append("csv pull")
            return [PullResult("MARA", "R1", STATUS_COMPLETE if pull_ok else STATUS_TIMEOUT, received_rows=2040),
                    PullResult("EKKO", "R2", STATUS_TIMEOUT, error="no chunk arrived")]

        def load_all(**kw):
            self.log.append("csv load")
            return [CsvLoadResult("MARA", "raw_mara", LOAD_OK if load_ok else LOAD_BAD, rows=2040,
                                  error=None if load_ok else "disk")]

        def fetch_set(spec, **kw):
            self.log.append(f"fetch {spec.name} {kw.get('mode')} advance={kw.get('advance_watermark')}")
            r = FetchResult(entity_set=spec.name, prefix="p", mode="full", rows=2183)
            if not fetch_ok:
                r.error = "boom"
            return r

        def load_set(spec, **kw):
            self.log.append(f"load {spec.name}")
            return LoadResult(spec.name, spec.raw_table, STATUS_SUCCEEDED if merge_ok else STATUS_FAILED,
                              rows=2183, raw="raw_marc: 2183 updated, 0 inserted" if merge_ok else None,
                              error=None if merge_ok else "merge refused")

        monkeypatch.setattr(csv_pull, "pull_all", pull_all)
        monkeypatch.setattr(csv_load, "load_all", load_all)
        monkeypatch.setattr(fetch, "fetch_set", fetch_set)
        monkeypatch.setattr(load, "load_set", load_set)


class TestSnapshotRefreshAfterDelta:
    """A cycle that loaded rows asks the snapshots to check their fingerprints;
    one that loaded nothing, or is switched off, leaves them to their watchers."""

    @staticmethod
    def _tick_with(monkeypatch, summary: dict, *, enabled: bool = True) -> list[str]:
        asked: list[str] = []

        class _Lock:
            def acquire(self) -> bool:
                return True

            def release(self) -> None:
                pass

        monkeypatch.setattr(scheduler, "_Lock", _Lock)
        monkeypatch.setattr(scheduler, "run_delta_cycle", lambda: summary)
        monkeypatch.setattr(scheduler, "_schedule_snapshot_refresh", lambda trigger: asked.append(trigger))
        monkeypatch.setattr(
            scheduler, "get_settings",
            lambda: type("S", (), {"snapshot_refresh_after_delta": enabled})(),
        )
        asyncio.run(scheduler._tick("timer"))
        return asked

    def test_a_cycle_that_loaded_rows_asks_for_a_check(self, monkeypatch) -> None:
        summary = {"fetched": 7, "loaded": 7, "rows": 1200, "failed": 0, "skipped": 14, "errors": []}
        assert self._tick_with(monkeypatch, summary) == ["timer"]

    def test_a_cycle_that_loaded_nothing_does_not(self, monkeypatch) -> None:
        summary = {"fetched": 0, "loaded": 0, "rows": 0, "failed": 1, "skipped": 0, "errors": ["delta cycle refused: x"]}
        assert self._tick_with(monkeypatch, summary) == []

    def test_switched_off_leaves_it_to_the_watchers(self, monkeypatch) -> None:
        summary = {"fetched": 7, "loaded": 7, "rows": 1200, "failed": 0, "skipped": 14, "errors": []}
        assert self._tick_with(monkeypatch, summary, enabled=False) == []

    def test_a_pending_refresh_absorbs_a_second_request(self, monkeypatch) -> None:
        """Two cycles inside the settle wait share one check, which sees both."""
        created: list[str] = []

        async def run() -> None:
            async def never(trigger: str) -> None:
                created.append(trigger)
                await asyncio.sleep(3600)

            monkeypatch.setattr(scheduler, "_refresh_snapshots_after_delta", never)
            scheduler._refresh_task = None
            scheduler._schedule_snapshot_refresh("timer")
            scheduler._schedule_snapshot_refresh("event: PR 1")
            await asyncio.sleep(0)
            assert created == ["timer"]
            await scheduler.stop_event_runner()
            assert scheduler._refresh_task is None

        asyncio.run(run())

    def test_the_checks_run_both_snapshots_and_survive_one_failing(self, monkeypatch) -> None:
        from app.initiatives.i8 import service as i8_service
        from app.initiatives.i13 import snapshot as i13_snapshot

        class _Session:
            def close(self) -> None:
                pass

        monkeypatch.setattr("app.core.db.get_sessionmaker", lambda: _Session)
        monkeypatch.setattr(i13_snapshot, "check_fingerprint", lambda db, *, min_interval_seconds: True)

        def boom(db, *, min_interval_seconds):
            raise RuntimeError("I08 unavailable")

        monkeypatch.setattr(i8_service, "check_source_fingerprint", boom)

        assert scheduler.check_snapshots("timer") == {"I13": True, "I08": False}


def test_the_cycle_runs_sweep_then_load_then_enrichment(monkeypatch) -> None:
    fake = _Fake(monkeypatch)

    summary = scheduler.run_full_refresh_cycle()

    assert fake.log == [
        "csv pull", "csv load",
        "fetch MaterialPlantSet full advance=False", "load MaterialPlantSet",
        # The tables no CSV extract fills, read whole after the enrichment sets
        # -- the small ones only: the reservation requests wait for --first-load.
        "fetch DepartmentCodeSet full advance=False", "load DepartmentCodeSet",
        "fetch RequestApprovalSet full advance=False", "load RequestApprovalSet",
        "fetch ReleaseCodeDescriptionSet full advance=False", "load ReleaseCodeDescriptionSet",
        "fetch UserDetailsSet full advance=False", "load UserDetailsSet",
        "fetch DOAApprovalSet full advance=False", "load DOAApprovalSet",
    ]
    assert summary["pulled"] == 1 and summary["loaded"] == 1 and summary["enriched"] == 6
    assert summary["rows"] == 2040
    # EKKO's timeout is reported, not hidden, and does not stop the rest.
    assert summary["failed"] == 1 and any("EKKO" in e for e in summary["errors"])


def test_a_failed_enrichment_is_counted_not_raised(monkeypatch) -> None:
    _Fake(monkeypatch, merge_ok=False)

    summary = scheduler.run_full_refresh_cycle()

    assert summary["enriched"] == 0
    assert any("MaterialPlantSet" in e and "merge refused" in e for e in summary["errors"])


def test_enrichment_never_advances_a_watermark(monkeypatch) -> None:
    """A full read is not a measured delta position; the CSV load owns the mark."""
    fake = _Fake(monkeypatch)
    scheduler.run_full_refresh_cycle()
    assert "advance=False" in fake.log[2]


class TestTheDeltaCycleGate:
    """Per set, per system: an unverified declaration is left out and named,
    and the verified sets run. Before 2026-10-15 one unverified declaration
    refused the whole cycle, which would have stopped QA's running deltas
    the day the new sets were declared on DEV."""

    @staticmethod
    def _cycle(monkeypatch) -> tuple[dict, list[str]]:
        from app.ingest import sap_system

        ran: list[str] = []

        class _Report:
            baselined: list = []

            def summary(self):
                return {"fetched": 0, "loaded": 0, "rows": 0, "failed": 0, "advanced": {}, "errors": []}

        def sweep(chosen, **kw):
            ran.extend(s.name for s in chosen)
            return _Report()

        monkeypatch.setattr(sap_system, "recorded", lambda: None)
        monkeypatch.setattr("app.ingest.sweep.run_delta_sweep", sweep)
        monkeypatch.setattr("app.integrations.sap.client.SapClient", lambda: object())
        monkeypatch.setattr(
            scheduler, "get_settings",
            lambda: type("S", (), {"ingest_prefix": "odata", "csv_delta_enabled": False})(),
        )
        return scheduler.run_delta_cycle(), ran

    def test_an_unverified_set_is_left_out_and_the_rest_run(self, monkeypatch) -> None:
        from app.ingest import manifest
        from app.ingest.manifest import Delta

        monkeypatch.setitem(manifest.DELTAS, "VendorSet", Delta(field="NeverProbedProperty"))

        summary, ran = self._cycle(monkeypatch)

        assert "VendorSet" not in ran and "POHistorySet" in ran
        assert "never probed" in summary["unverified"]["VendorSet"]
        assert summary["failed"] == 0 and summary["errors"] == []

    def test_with_everything_verified_nothing_is_left_out_for_that_reason(self, monkeypatch) -> None:
        summary, ran = self._cycle(monkeypatch)

        assert summary["unverified"] == {}
        assert {"POHistorySet", "GoodsMovementItemSet", "ReservationItemSet"} <= set(ran)


class TestTheWeeklyOdataFullPull:
    @staticmethod
    def _system_ok(monkeypatch) -> None:
        from app.ingest import sap_system

        monkeypatch.setattr(sap_system, "recorded", lambda: None)
        monkeypatch.setattr(
            scheduler, "get_settings",
            lambda: type("S", (), {"ingest_prefix": "odata", "odata_full_pull_set_list": ["MaterialValuationSet"]})(),
        )

    def test_the_set_is_read_whole_and_merged_without_touching_a_mark(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch)
        self._system_ok(monkeypatch)

        summary = scheduler.run_odata_full_pull_cycle()

        assert fake.log == ["fetch MaterialValuationSet full advance=False", "load MaterialValuationSet"]
        assert summary == {"pulled": 1, "failed": 0, "errors": []}

    def test_a_refused_merge_is_counted_not_raised(self, monkeypatch) -> None:
        _Fake(monkeypatch, merge_ok=False)
        self._system_ok(monkeypatch)

        summary = scheduler.run_odata_full_pull_cycle()

        assert summary["pulled"] == 0 and summary["failed"] == 1
        assert any("MaterialValuationSet" in e and "merge refused" in e for e in summary["errors"])

    def test_the_wrong_sap_system_refuses_before_calling_sap(self, monkeypatch) -> None:
        from app.ingest import sap_system

        fake = _Fake(monkeypatch)
        self._system_ok(monkeypatch)
        monkeypatch.setattr(sap_system, "verdict", lambda recorded, configured: "database holds DEV, CPI_PATH is QA")

        summary = scheduler.run_odata_full_pull_cycle()

        assert fake.log == [] and summary["failed"] == 1 and "refused" in summary["errors"][0]


class TestTheWeeklyPullWaitsForTheDelta:
    """MaterialPlantSet and StorageLocationStockSet are pulled whole AND have an
    hourly delta; both fire on the hour and merge through the same staging
    table, so the weekly tick holds the delta's lock while it merges."""

    @staticmethod
    def _locks(monkeypatch, *, delta_granted: bool = True):
        made: list[dict] = []

        class _Lock:
            def __init__(self, name: str = scheduler.LOCK_NAME, timeout_ms: int = 0) -> None:
                self.entry = {"name": name, "timeout_ms": timeout_ms, "released": False}
                made.append(self.entry)

            def acquire(self) -> bool:
                return delta_granted if self.entry["name"] == scheduler.LOCK_NAME else True

            def release(self) -> None:
                self.entry["released"] = True

        ran: list[bool] = []
        monkeypatch.setattr(scheduler, "_Lock", _Lock)
        monkeypatch.setattr(scheduler, "run_odata_full_pull_cycle",
                            lambda: ran.append(True) or {"pulled": 1, "failed": 0, "errors": []})
        return made, ran

    def test_it_waits_for_the_delta_lock_and_releases_both(self, monkeypatch) -> None:
        made, ran = self._locks(monkeypatch)

        asyncio.run(scheduler._odata_full_pull_tick())

        assert ran == [True]
        assert [(m["name"], m["timeout_ms"]) for m in made] == [
            (scheduler.ODATA_FULL_PULL_LOCK_NAME, 0),
            (scheduler.LOCK_NAME, scheduler.FULL_PULL_DELTA_WAIT_MS),
        ]
        assert all(m["released"] for m in made)

    def test_a_delta_that_never_lets_go_skips_the_pull_and_frees_its_own_lock(self, monkeypatch) -> None:
        made, ran = self._locks(monkeypatch, delta_granted=False)

        asyncio.run(scheduler._odata_full_pull_tick())

        assert ran == []
        assert made[0]["name"] == scheduler.ODATA_FULL_PULL_LOCK_NAME and made[0]["released"]


class TestSecondsUntilWeekday:
    def test_later_this_week(self) -> None:
        now = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)  # a Thursday
        assert scheduler.seconds_until_weekday(6, 2, now) == (2 * 24 + 14) * 3600

    def test_today_but_already_past_means_next_week(self) -> None:
        now = datetime(2026, 10, 18, 2, 0, 1, tzinfo=timezone.utc)  # Sunday, just past
        assert scheduler.seconds_until_weekday(6, 2, now) == pytest.approx(7 * 24 * 3600 - 1)

    def test_today_and_still_to_come(self) -> None:
        now = datetime(2026, 10, 18, 1, 30, tzinfo=timezone.utc)  # Sunday, before
        assert scheduler.seconds_until_weekday(6, 2, now) == 30 * 60


class TestSecondsUntilNextSlot:
    """The delta timer sits on the clock, not an interval after the last run.

    What that buys: with two workers, the loser of the lock used to sleep the
    interval from its own skipped tick and land just after the winner's cycle
    ended, re-pulling the same windows -- 63 of 271 cycles between 13 and 22
    Oct ran back to back that way. On a shared boundary the loser's next slot
    IS the winner's next slot."""

    def test_an_hourly_tick_lands_on_the_hour(self) -> None:
        now = datetime(2026, 11, 4, 10, 59, 0, tzinfo=timezone.utc)
        assert scheduler.seconds_until_next_slot(3600, now) == pytest.approx(60)

    def test_on_the_boundary_the_next_slot_is_a_full_interval_away(self) -> None:
        now = datetime(2026, 11, 4, 11, 0, 0, tzinfo=timezone.utc)
        assert scheduler.seconds_until_next_slot(3600, now) == pytest.approx(3600)

    def test_a_fast_cycle_cannot_refire_the_slot_it_just_ran(self) -> None:
        # Within a second of the boundary counts as that slot already fired.
        now = datetime(2026, 11, 4, 10, 59, 59, 500000, tzinfo=timezone.utc)
        assert scheduler.seconds_until_next_slot(3600, now) == pytest.approx(3600.5)

    def test_both_workers_compute_the_same_boundary(self) -> None:
        """However far apart their cycles ended, they wake together -- which is
        what lets the lock's loser skip instead of re-running the winner's work."""
        a = datetime(2026, 11, 4, 10, 7, 13, tzinfo=timezone.utc)
        b = datetime(2026, 11, 4, 10, 51, 42, tzinfo=timezone.utc)
        wake_a = a.timestamp() + scheduler.seconds_until_next_slot(3600, a)
        wake_b = b.timestamp() + scheduler.seconds_until_next_slot(3600, b)
        assert wake_a == pytest.approx(wake_b)


class TestSecondsUntil:
    def test_later_today(self) -> None:
        now = datetime(2026, 9, 28, 0, 30, tzinfo=timezone.utc)
        assert scheduler.seconds_until(1, now) == 30 * 60

    def test_already_past_means_tomorrow(self) -> None:
        now = datetime(2026, 9, 28, 1, 0, 1, tzinfo=timezone.utc)
        assert scheduler.seconds_until(1, now) == pytest.approx(24 * 3600 - 1)

    def test_hour_wraps(self) -> None:
        now = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
        assert scheduler.seconds_until(25, now) == 13 * 3600


class TestStart:
    def _settings(self, monkeypatch, **overrides):
        from app.core.config import Settings
        base = dict(database_url="mssql+pyodbc://x", storage_url="abfss://y", cpi_base_url="", cpi_token_url="",
                    cpi_client_id="", cpi_client_secret="")
        base.update(overrides)
        s = Settings(_env_file=None, **base)
        monkeypatch.setattr(scheduler, "get_settings", lambda: s)
        return s

    def test_nothing_enabled_starts_nothing(self, monkeypatch) -> None:
        self._settings(monkeypatch)
        assert scheduler.start(None) is None

    def test_full_refresh_alone_starts_a_task(self, monkeypatch) -> None:
        import asyncio

        self._settings(monkeypatch, full_refresh_enabled=True)

        async def run():
            task = scheduler.start(None)
            assert task is not None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(run())

    def test_missing_database_refuses_to_start(self, monkeypatch) -> None:
        self._settings(monkeypatch, full_refresh_enabled=True, database_url="")
        assert scheduler.start(None) is None

    def test_the_weekly_odata_full_pull_alone_starts_a_task(self, monkeypatch) -> None:
        import asyncio

        self._settings(monkeypatch, odata_full_pull_enabled=True)

        async def run():
            task = scheduler.start(None)
            assert task is not None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(run())

    def test_the_daily_odata_refresh_alone_starts_a_task(self, monkeypatch) -> None:
        import asyncio

        settings = self._settings(monkeypatch, odata_refresh_enabled=True)
        assert settings.odata_refresh_hour_utc == 23 and settings.odata_refresh_open_rows is True

        async def run():
            task = scheduler.start(None)
            assert task is not None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(run())
