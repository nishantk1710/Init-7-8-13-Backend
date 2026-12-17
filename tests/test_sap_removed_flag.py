"""Rows SAP no longer returns, small sets read whole (app/ingest/sap_removed.py,
the flag-only pass): tracked, flagged after two complete reads, unflagged when
SAP returns them, held back by the brake -- and never deleted. Against real
(SQLite) raw tables and the real tracking table. SAP is stubbed; no network."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.ingest import sap_removed, sync_rows
from app.ingest.fetch import MODE_DELTA, FetchResult
from app.ingest.load import STATUS_FAILED, STATUS_SUCCEEDED, LoadResult
from app.ingest.sap_removed import FlagOutcome
from app.ingest.manifest import spec_for
from app.models.base import Base
from app.models.sap_removed_row import SapRemovedRow
from app.shared.plant_scope import IN_SCOPE_PLANTS

USERS = spec_for("UserDetailsSet")
DEPTS = spec_for("DepartmentCodeSet")
DOA = spec_for("DOAApprovalSet")

T0 = datetime(2026, 12, 13, 2, 0, tzinfo=timezone.utc)
WEEK = timedelta(days=7)
PLANT = sorted(IN_SCOPE_PLANTS)[0]


def _settings(**overrides) -> Settings:
    base = dict(sap_removed_flag_enabled=True)
    base.update(overrides)
    return Settings(_env_file=None, **base)


@pytest.fixture
def settings(monkeypatch):
    holder = {"s": _settings()}
    monkeypatch.setattr(sap_removed, "get_settings", lambda: holder["s"])

    def set_(**overrides):
        holder["s"] = _settings(**overrides)

    return set_


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[SapRemovedRow.__table__])
    with engine.begin() as c:
        c.execute(text("CREATE TABLE raw_user_details (BNAME TEXT, NAME_FIRST TEXT, NAME_LAST TEXT, "
                       "NAME_TEXT TEXT, SMPT_ADDR TEXT)"))
        c.execute(text("CREATE TABLE raw_dept_codes (WERKS TEXT, DEPT_CODE TEXT, DEPT_NAME TEXT)"))
        c.execute(text("CREATE TABLE raw_doa_approval (MANDT TEXT, LOC_CODE TEXT, UNIT_CODE TEXT, DEPARTMENT TEXT, "
                       "SECTION_NAME TEXT, EMP_GRADE TEXT, APPR_ID TEXT, IS_PRIMARYUSER TEXT, APPR_NAME TEXT)"))
    return engine


def _users(engine, *ids: str) -> None:
    with engine.begin() as c:
        for user in ids:
            c.execute(text("INSERT INTO raw_user_details VALUES (:b, 'A', 'B', 'A B', :m)"),
                      {"b": user, "m": f"{user.lower()}@example.com"})


def _sap_users(*ids: str) -> list[dict]:
    return [{"Bname": user, "name_text": "A B"} for user in ids]


def _count(engine, table: str) -> int:
    with engine.connect() as c:
        return c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()


def _tracked(engine) -> dict[str, dict]:
    return {r["row_key"]: r for r in sap_removed.tracked(engine)}


def _flag(engine, spec, rows, now):
    return sap_removed.flag_missing(spec, rows, engine=engine, now=now)


@pytest.fixture
def users(engine):
    _users(engine, "JSMITH", "AKUMAR", "PNAIDOO")
    return engine


# --- Off, and which sets -----------------------------------------------------------------------


class TestOff:
    def test_off_by_default_and_the_default_sets_are_all_flag_only(self) -> None:
        s = Settings(_env_file=None)
        assert s.sap_removed_flag_enabled is False
        assert set(s.sap_removed_flag_set_list) == sap_removed.FLAG_ONLY_SETS
        # No set is both flag-only and deletable.
        assert not sap_removed.FLAG_ONLY_SETS & set(sap_removed.REMOVAL_RULES)

    def test_switched_off_does_nothing(self, monkeypatch, users) -> None:
        monkeypatch.setattr(sap_removed, "get_settings", lambda: Settings(_env_file=None))
        assert _flag(users, USERS, _sap_users("JSMITH"), T0) is None
        assert _tracked(users) == {}

    def test_a_set_outside_flag_only_sets_is_never_touched_even_when_listed(self, settings) -> None:
        settings(sap_removed_flag_sets="UserDetailsSet,MaterialValuationSet,PurchaseRequisitionSet")
        assert sap_removed.flag_applies_to("UserDetailsSet")
        assert not sap_removed.flag_applies_to("MaterialValuationSet")
        assert not sap_removed.flag_applies_to("PurchaseRequisitionSet")

    def test_a_set_left_off_the_list_is_not_flagged(self, settings, users) -> None:
        settings(sap_removed_flag_sets="DOAApprovalSet")
        assert _flag(users, USERS, _sap_users("JSMITH"), T0) is None


# --- Flagging ------------------------------------------------------------------------------------


class TestFlag:
    def test_one_miss_is_tracked_not_flagged(self, settings, users) -> None:
        outcome = _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0)

        assert (outcome.read, outcome.ours, outcome.missing, outcome.new, outcome.flagged) == (2, 3, 1, 1, 0)
        row = _tracked(users)["PNAIDOO"]
        assert row["status"] == "missing" and row["miss_count"] == 1
        assert row["entity_set"] == "UserDetailsSet" and row["raw_table"] == "raw_user_details"

    def test_two_complete_reads_flag_it_and_nothing_is_deleted(self, settings, users) -> None:
        _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0)
        outcome = _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0 + WEEK)

        assert outcome.flagged == 1 and outcome.flagged_total == 1 and outcome.brake is None
        row = _tracked(users)["PNAIDOO"]
        assert row["status"] == "flagged" and row["miss_count"] == 2
        assert "never deleted" in row["note"]
        assert _count(users, "raw_user_details") == 3
        assert "nothing deleted" in outcome.describe()

    def test_a_flagged_row_stays_flagged_and_is_counted(self, settings, users) -> None:
        for week in range(3):
            outcome = _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0 + week * WEEK)
        assert outcome.flagged == 0 and outcome.flagged_total == 1
        assert _tracked(users)["PNAIDOO"]["miss_count"] == 3

    def test_two_reads_too_close_together_do_not_flag(self, settings, users) -> None:
        _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0)
        outcome = _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0 + timedelta(hours=1))
        assert outcome.flagged == 0 and _tracked(users)["PNAIDOO"]["status"] == "missing"

    def test_back_in_sap_is_unflagged(self, settings, users) -> None:
        _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0)
        _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0 + WEEK)

        outcome = _flag(users, USERS, _sap_users("JSMITH", "AKUMAR", "PNAIDOO"), T0 + 2 * WEEK)

        assert outcome.returned == 1 and outcome.flagged_total == 0
        row = _tracked(users)["PNAIDOO"]
        assert row["status"] == "returned" and "no longer flagged" in row["note"]

    def test_gone_again_after_returning_starts_the_count_again(self, settings, users) -> None:
        _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0)
        _flag(users, USERS, _sap_users("JSMITH", "AKUMAR", "PNAIDOO"), T0 + WEEK)

        outcome = _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0 + 2 * WEEK)

        assert outcome.new == 1 and outcome.flagged == 0
        assert _tracked(users)["PNAIDOO"]["miss_count"] == 1

    def test_keys_match_with_and_without_leading_zeros(self, settings, engine) -> None:
        with engine.begin() as c:
            c.execute(text(f"INSERT INTO raw_dept_codes VALUES ('{PLANT}', '01234', 'Plant Maintenance')"))
        outcome = _flag(engine, DEPTS, [{"Werks": PLANT, "DeptCode": "1234"}], T0)
        assert outcome.missing == 0 and _tracked(engine) == {}

    def test_a_replaced_doa_approver_is_flagged_and_the_new_one_is_not(self, settings, engine) -> None:
        old = ("BM", "MINE", "ENG", "PLANT", "M4", "OLDAPPR")
        new = ("BM", "MINE", "ENG", "PLANT", "M4", "NEWAPPR")
        with engine.begin() as c:
            for key in (old, new):
                c.execute(text("INSERT INTO raw_doa_approval VALUES ('100', :a, :b, :c, :d, :e, :f, 'X', 'N')"),
                          dict(zip("abcdef", key)))
        props = ["LocCode", "UnitCode", "Department", "SectionName", "EmpGrade", "ApprId"]
        sap = [dict(zip(props, new))]

        _flag(engine, DOA, sap, T0)
        outcome = _flag(engine, DOA, sap, T0 + WEEK)

        assert outcome.flagged == 1
        assert {k: r["status"] for k, r in _tracked(engine).items()} == {"/".join(old): "flagged"}
        assert _count(engine, "raw_doa_approval") == 2


class TestNotARead:
    def test_sap_returning_nothing_is_not_counted(self, settings, users) -> None:
        outcome = _flag(users, USERS, [], T0)
        assert outcome.skipped and "no rows" in outcome.skipped
        assert _tracked(users) == {}

    def test_no_raw_table_is_skipped(self, settings, engine) -> None:
        outcome = _flag(engine, spec_for("ReleaseCodeDescriptionSet"), [{"Mandt": "100"}], T0)
        assert outcome.skipped and _tracked(engine) == {}

    def test_no_tracking_table_is_an_error_not_a_raise(self, settings) -> None:
        bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        outcome = _flag(bare, USERS, _sap_users("JSMITH"), T0)
        assert outcome.error and "sap_removed_row" in outcome.error

    def test_other_plants_are_not_judged(self, settings, engine) -> None:
        with engine.begin() as c:
            c.execute(text("INSERT INTO raw_dept_codes VALUES ('9999', '11111', 'Elsewhere')"))
            c.execute(text(f"INSERT INTO raw_dept_codes VALUES ('{PLANT}', '22222', 'Here')"))
        outcome = _flag(engine, DEPTS, [{"Werks": PLANT, "DeptCode": "22222"}], T0)
        assert outcome.ours == 1 and outcome.missing == 0 and _tracked(engine) == {}


class TestBrake:
    @pytest.fixture
    def twenty(self, engine):
        _users(engine, *(f"U{i:02d}" for i in range(20)))
        return engine

    def test_too_many_missing_at_once_flags_nothing(self, settings, twenty) -> None:
        settings(sap_removed_flag_max_share=0.10)
        keep = _sap_users(*(f"U{i:02d}" for i in range(14)))     # 6 of 20 missing: above max(2, 5)

        _flag(twenty, USERS, keep, T0)
        outcome = _flag(twenty, USERS, keep, T0 + WEEK)

        assert outcome.brake and outcome.flagged == 0 and outcome.flagged_total == 0
        statuses = {r["status"] for r in _tracked(twenty).values()}
        assert statuses == {"missing"}
        assert all("brake" in r["note"] for r in _tracked(twenty).values())
        assert _count(twenty, "raw_user_details") == 20

    def test_up_to_five_at_once_always_passes(self, settings, twenty) -> None:
        keep = _sap_users(*(f"U{i:02d}" for i in range(15)))     # 5 of 20
        _flag(twenty, USERS, keep, T0)
        assert _flag(twenty, USERS, keep, T0 + WEEK).flagged == 5

    def test_rows_already_flagged_do_not_count_toward_the_brake(self, settings, twenty) -> None:
        first = _sap_users(*(f"U{i:02d}" for i in range(15)))    # U15-U19 gone: flagged
        _flag(twenty, USERS, first, T0)
        _flag(twenty, USERS, first, T0 + WEEK)
        later = _sap_users(*(f"U{i:02d}" for i in range(12)))    # U12-U14 gone too: 3 new, 8 missing in all

        _flag(twenty, USERS, later, T0 + 2 * WEEK)
        outcome = _flag(twenty, USERS, later, T0 + 3 * WEEK)

        assert outcome.brake is None and outcome.flagged == 3 and outcome.flagged_total == 8


# --- Only a complete whole read counts ------------------------------------------------------------


def _fetched(**kw) -> FetchResult:
    base = dict(entity_set="UserDetailsSet", prefix="odata/x/2026-12-13", mode="full", rows=3, counted=3)
    base.update(kw)
    return FetchResult(**base)


def _loaded(status=STATUS_SUCCEEDED, error=None) -> LoadResult:
    return LoadResult("UserDetailsSet", "odata_user_details", status, rows=3, raw="raw_user_details: ...", error=error)


class TestCompleteRead:
    def test_a_clean_whole_read_passes(self) -> None:
        assert sap_removed.whole_read_problem(_fetched(), _loaded()) is None

    @pytest.mark.parametrize(
        ("fetched", "loaded", "says"),
        [
            (_fetched(mode=MODE_DELTA), _loaded(), "not a whole read"),
            (_fetched(error="HTTP 500"), _loaded(), "not clean"),
            (_fetched(stable=False), _loaded(), "not clean"),
            (_fetched(duplicate_keys=2, stable=True), _loaded(), "duplicate"),
            (_fetched(counted=None), _loaded(), "$count"),
            (_fetched(rows=2, counted=3), _loaded(), "against a $count"),
            (_fetched(rows=0, counted=0), _loaded(), "no rows"),
            (_fetched(), _loaded(STATUS_FAILED, "merge refused"), "merge"),
        ],
    )
    def test_anything_less_is_not_compared(self, fetched, loaded, says) -> None:
        assert says in sap_removed.whole_read_problem(fetched, loaded)

    def test_an_incomplete_read_tracks_nothing(self, settings, monkeypatch, users) -> None:
        monkeypatch.setattr(sync_rows, "landed_rows", lambda storage, prefix: pytest.fail("must not read rows"))
        outcome = sap_removed.flag_after_whole_read(USERS, _fetched(rows=2, counted=3), _loaded(), engine=users)
        assert outcome.skipped and _tracked(users) == {}

    def test_a_complete_read_is_read_back_from_its_landing(self, settings, monkeypatch, users) -> None:
        asked = []
        monkeypatch.setattr(sync_rows, "landed_rows",
                            lambda storage, prefix: asked.append(prefix) or _sap_users("JSMITH", "AKUMAR"))

        outcome = sap_removed.flag_after_whole_read(USERS, _fetched(rows=2, counted=2), _loaded(),
                                                    engine=users, storage=object(), now=T0)

        assert asked == ["odata/x/2026-12-13"] and outcome.missing == 1

    def test_off_does_not_even_look(self, monkeypatch, users) -> None:
        monkeypatch.setattr(sap_removed, "get_settings", lambda: Settings(_env_file=None))
        assert sap_removed.flag_after_whole_read(USERS, _fetched(), _loaded(), engine=users) is None


# --- What the readers ask --------------------------------------------------------------------------


class TestFlaggedRowKeys:
    def test_only_flagged_rows_of_that_table(self, settings, users) -> None:
        _flag(users, USERS, _sap_users("JSMITH"), T0)
        _flag(users, USERS, _sap_users("JSMITH", "AKUMAR"), T0 + WEEK)   # AKUMAR back, PNAIDOO flagged
        with Session(users) as db:
            assert sap_removed.flagged_row_keys(db, "raw_user_details") == {"PNAIDOO"}
            assert sap_removed.flagged_row_keys(db, "raw_dept_codes") == frozenset()

    def test_no_tracking_table_means_none_flagged_and_the_session_still_works(self) -> None:
        bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        with Session(bare) as db:
            assert sap_removed.flagged_row_keys(db, "raw_user_details") == frozenset()
            assert db.execute(text("SELECT 1")).scalar() == 1


# --- Wired into the whole reads ------------------------------------------------------------------


class _Pull:
    """fetch_set and load_set stubbed; the flag pass recorded, answering ``answer``."""

    def __init__(self, monkeypatch, answer=None):
        from app.ingest import fetch, load, refresh, sap_system

        self.asked: list[str] = []
        self.answer = answer

        def fetch_set(spec, **kw):
            return FetchResult(entity_set=spec.name, prefix="p", mode=kw.get("mode"), rows=3, counted=3)

        def load_set(spec, **kw):
            return LoadResult(spec.name, spec.raw_table, STATUS_SUCCEEDED, rows=3, raw="raw_x: 0 changed of 3 matched")

        def flag(spec, fetched, loaded, **kw):
            self.asked.append(f"{spec.name} {fetched.mode}")
            return self.answer

        monkeypatch.setattr(fetch, "fetch_set", fetch_set)
        monkeypatch.setattr(load, "load_set", load_set)
        monkeypatch.setattr(sap_removed, "flag_after_whole_read", flag)
        monkeypatch.setattr(sap_system, "recorded", lambda: None)
        monkeypatch.setattr(refresh, "_record_completion", lambda outcome: None)
        monkeypatch.setattr(refresh, "verified_deltas", lambda chosen: (list(chosen), {}))
        monkeypatch.setattr(refresh, "open_row_keys", lambda spec, start, **kw: [])


class TestWiring:
    def test_the_full_pull_flags_after_the_merge_and_says_so(self, monkeypatch) -> None:
        from app.ingest import scheduler

        pull = _Pull(monkeypatch, FlagOutcome(missing=2, flagged=1, flagged_total=2))
        flags: list = []

        detail = scheduler._pull_whole_and_merge("UserDetailsSet", "odata", flags)

        assert pull.asked == ["UserDetailsSet full"]
        assert detail.startswith("raw_x: 0 changed") and "1 newly flagged, 2 flagged" in detail
        assert "nothing deleted" in detail and len(flags) == 1

    def test_the_full_pull_summary_counts_flags_only_when_the_pass_ran(self, monkeypatch) -> None:
        from app.ingest import scheduler

        def settings(names):
            return lambda: type("S", (), {"ingest_prefix": "odata", "odata_full_pull_set_list": names})()

        pull = _Pull(monkeypatch, FlagOutcome(missing=1, flagged=1, flagged_total=3))
        monkeypatch.setattr(scheduler, "get_settings", settings(["DOAApprovalSet", "UserDetailsSet"]))
        summary = scheduler.run_odata_full_pull_cycle()
        assert summary["pulled"] == 2 and summary["flagged"] == 2 and summary["flagged_total"] == 6

        pull.answer = None   # off: the summary is what it always was
        assert scheduler.run_odata_full_pull_cycle() == {"pulled": 2, "failed": 0, "errors": []}

    def test_the_nightly_refresh_flags_a_whole_entry_only(self, monkeypatch) -> None:
        from app.ingest import refresh

        pull = _Pull(monkeypatch, FlagOutcome(missing=0))
        monkeypatch.setattr(
            refresh, "get_settings",
            lambda: type("S", (), {"ingest_prefix": "odata", "odata_refresh_sets": "", "odata_refresh_open_rows": False})(),
        )

        summary = refresh.run_odata_refresh_cycle(
            [refresh.parse_entry("UserDetailsSet"), refresh.parse_entry("PurchaseRequisitionSet:12m")],
            today=T0.date(),
        )

        assert summary["pulled"] == 2
        assert pull.asked == ["UserDetailsSet full"]
        assert "0 row(s) SAP no longer returns" in summary["sets"][0]["raw"]
        assert "no longer returns" not in summary["sets"][1]["raw"]
