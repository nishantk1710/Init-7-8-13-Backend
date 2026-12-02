"""Rows SAP no longer returns (app/ingest/sap_removed.py): tracked, confirmed,
guarded, verified, archived and deleted -- against a real (SQLite) raw_eban and
the real tracking table. SAP is stubbed; no network."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.ingest import open_docs, sap_removed, sync_rows
from app.ingest.manifest import spec_for
from app.models.base import Base
from app.models.ingestion import IngestionRun
from app.models.sap_removed_row import SapRemovedRow

SPEC = spec_for("PurchaseRequisitionSet")
T0 = datetime(2026, 12, 2, 5, 20, tzinfo=timezone.utc)
RECENT = "20261120"

GONE = ("1000326785", "00010")
KEPT_A = ("1000326001", "00010")
KEPT_B = ("1000326001", "00020")

SHAPE = sync_rows.RawShape(
    table="raw_eban", vocabulary="sap",
    columns={"Banfn": "BANFN", "Bnfpo": "BNFPO", "Badat": "BADAT", "Loekz": "LOEKZ",
             "Ebakz": "EBAKZ", "Ebeln": "EBELN", "Werks": "WERKS", "Menge": "MENGE"},
    numeric={"Menge": True}, edm={},
    identity_props=["Banfn", "Bnfpo"], identity_columns=["BANFN", "BNFPO"],
)


def _settings(**overrides) -> Settings:
    base = dict(sap_removed_enabled=True, sap_removed_apply=True)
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
    Base.metadata.create_all(engine, tables=[SapRemovedRow.__table__, IngestionRun.__table__])
    with engine.begin() as c:
        c.execute(text("CREATE TABLE raw_eban (BANFN TEXT, BNFPO TEXT, BADAT TEXT, LOEKZ TEXT, EBAKZ TEXT, "
                       "EBELN TEXT, WERKS TEXT, MENGE TEXT)"))
    return engine


def _insert(engine, key, *, badat=RECENT, loekz="", ebakz="", ebeln="", werks="1300", menge="2.000") -> None:
    with engine.begin() as c:
        c.execute(text("INSERT INTO raw_eban VALUES (:b, :p, :d, :l, :k, :e, :w, :m)"),
                  dict(b=key[0], p=key[1], d=badat, l=loekz, k=ebakz, e=ebeln, w=werks, m=menge))


def _sap(*keys, werks="1300"):
    return [{"Banfn": b, "Bnfpo": p, "Werks": werks} for b, p in keys]


def _ours(engine):
    """What open_docs._check_missing hands over: our rows' identity columns."""
    with engine.connect() as c:
        return [{"BANFN": r[0], "BNFPO": r[1]} for r in c.execute(text("SELECT BANFN, BNFPO FROM raw_eban"))]


def _raw_keys(engine):
    with engine.connect() as c:
        return sorted((r[0], r[1]) for r in c.execute(text("SELECT BANFN, BNFPO FROM raw_eban")))


def _tracked(engine):
    return {r["row_key"]: r for r in sap_removed.tracked(engine)}


class Verify:
    """The verification read: what SAP returns now, and what it was asked."""

    def __init__(self, rows=None, raises=None):
        self.rows = _sap(KEPT_A, KEPT_B) if rows is None else rows
        self.raises = raises
        self.asked: list[list[str]] = []

    def __call__(self, spec, prop, documents):
        self.asked.append(list(documents))
        if self.raises:
            raise RuntimeError(self.raises)
        return self.rows


def _run(engine, now, *, sap=None, allow_delete=True, verify=None, keys=("1000326785", "1000326001")):
    return sap_removed.process(
        SPEC, SHAPE, "Banfn", list(keys), _sap(KEPT_A, KEPT_B) if sap is None else sap, _ours(engine),
        engine=engine, allow_delete=allow_delete, now=now, verify=verify or Verify(),
    )


@pytest.fixture
def three(engine):
    for key in (GONE, KEPT_A, KEPT_B):
        _insert(engine, key)
    return engine


# --- Off, and refusing to count a bad read ----------------------------------------------------


class TestOff:
    def test_off_by_default_and_apply_off_by_default(self) -> None:
        s = Settings(_env_file=None)
        assert s.sap_removed_enabled is False and s.sap_removed_apply is False
        assert set(s.sap_removed_set_list) <= set(sap_removed.REMOVAL_RULES)
        assert set(s.sap_removed_set_list) <= set(s.open_docs_set_list)

    def test_switched_off_does_nothing(self, monkeypatch, three) -> None:
        monkeypatch.setattr(sap_removed, "get_settings", lambda: Settings(_env_file=None))
        assert _run(three, T0) is None
        assert _tracked(three) == {} and len(_raw_keys(three)) == 3

    def test_a_set_with_no_rule_is_never_touched(self, settings) -> None:
        settings(sap_removed_sets="PurchaseRequisitionSet,ReservationItemSet")
        assert sap_removed.applies_to("PurchaseRequisitionSet")
        assert not sap_removed.applies_to("ReservationItemSet")

    def test_sap_returning_nothing_is_not_a_read(self, settings, three) -> None:
        outcome = _run(three, T0, sap=[])
        assert "no rows" in outcome.error and _tracked(three) == {}

    def test_no_tracking_table_yet_is_an_error_not_a_crash(self, settings) -> None:
        bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        with bare.begin() as c:
            c.execute(text("CREATE TABLE raw_eban (BANFN TEXT, BNFPO TEXT)"))
        outcome = sap_removed.process(SPEC, SHAPE, "Banfn", ["1"], _sap(KEPT_A), [], engine=bare, now=T0)
        assert "sap_removed_row" in outcome.error


# --- Tracking and confirming --------------------------------------------------------------------


class TestConfirm:
    def test_a_first_miss_is_tracked_and_nothing_changes(self, settings, three) -> None:
        outcome = _run(three, T0)
        assert (outcome.missing, outcome.new, outcome.confirmed, outcome.deleted) == (1, 1, 0, 0)
        row = _tracked(three)["1000326785/10"]
        assert row["status"] == "missing" and row["miss_count"] == 1
        assert row["document_key"] == "1000326785"
        assert json.loads(row["key_values"]) == {"BANFN": "1000326785", "BNFPO": "00010"}
        assert len(_raw_keys(three)) == 3

    def test_two_misses_too_close_together_are_not_enough(self, settings, three) -> None:
        _run(three, T0)
        outcome = _run(three, T0 + timedelta(hours=6))
        assert outcome.confirmed == 0 and outcome.deleted == 0
        assert _tracked(three)["1000326785/10"]["miss_count"] == 2

    def test_missed_long_enough_it_is_archived_and_deleted_and_the_rest_untouched(self, settings, three) -> None:
        verify = Verify()
        for hours in (0, 6, 12):
            outcome = _run(three, T0 + timedelta(hours=hours), verify=verify)
        assert (outcome.confirmed, outcome.deleted) == (1, 1)
        assert _raw_keys(three) == [KEPT_A, KEPT_B]
        row = _tracked(three)["1000326785/10"]
        assert row["status"] == "deleted" and row["deleted_at"] is not None
        archived = json.loads(row["row_json"])
        assert archived == [{"BANFN": "1000326785", "BNFPO": "00010", "BADAT": RECENT, "LOEKZ": "", "EBAKZ": "",
                             "EBELN": "", "WERKS": "1300", "MENGE": "2.000"}]
        # The document itself and a control the same read returned, asked once.
        assert verify.asked == [["1000326001", "1000326785"]]
        with three.connect() as c:
            runs = c.execute(text("SELECT target_table, source_file, status FROM ingestion_run")).fetchall()
        assert runs == [("raw_eban", "sap-removed:PurchaseRequisitionSet", "succeeded")]

    def test_the_dry_run_says_what_it_would_delete_and_deletes_nothing(self, settings, three) -> None:
        settings(sap_removed_apply=False)
        verify = Verify()
        for hours in (0, 12):
            outcome = _run(three, T0 + timedelta(hours=hours), allow_delete=False, verify=verify)
        assert (outcome.would_delete, outcome.deleted) == (1, 0)
        assert len(_raw_keys(three)) == 3 and verify.asked == []
        row = _tracked(three)["1000326785/10"]
        assert row["status"] == "missing" and "would be deleted" in row["note"]

    def test_a_row_sap_returns_again_comes_off_the_list_and_its_clock_restarts(self, settings, three) -> None:
        _run(three, T0)
        outcome = _run(three, T0 + timedelta(hours=6), sap=_sap(GONE, KEPT_A, KEPT_B))
        assert outcome.returned == 1 and _tracked(three)["1000326785/10"]["status"] == "returned"
        _run(three, T0 + timedelta(hours=12))
        outcome = _run(three, T0 + timedelta(hours=18))
        row = _tracked(three)["1000326785/10"]
        assert outcome.deleted == 0 and row["status"] == "missing" and row["miss_count"] == 2

    def test_keys_compare_without_their_padding(self, settings, three) -> None:
        outcome = _run(three, T0, sap=_sap(("1000326785", "10"), ("1000326001", "10"), ("1000326001", "20")))
        assert outcome.missing == 0 and _tracked(three) == {}


# --- The guards -------------------------------------------------------------------------------------


def _confirm(engine, verify=None, **kw):
    """Three reads 12 hours apart; the last outcome."""
    outcome = None
    for hours in (0, 6, 12):
        outcome = _run(engine, T0 + timedelta(hours=hours), verify=verify, **kw)
    return outcome


class TestGuards:
    def test_the_brake_holds_everything_when_too_much_is_missing(self, settings, three) -> None:
        settings(sap_removed_max_rows=0)
        outcome = _confirm(three)
        assert outcome.deleted == 0 and outcome.held == 1 and "brake" in outcome.brake
        assert len(_raw_keys(three)) == 3 and _tracked(three)["1000326785/10"]["status"] == "held"

    def test_the_brake_by_share(self, settings, engine) -> None:
        settings(sap_removed_max_share=0.5)
        for item in range(10, 70, 10):        # 6 of 8 missing: 75%
            _insert(engine, ("1000326785", f"{item:05d}"))
        _insert(engine, KEPT_A)
        _insert(engine, KEPT_B)
        outcome = _confirm(engine)
        assert outcome.deleted == 0 and outcome.held == 6 and outcome.brake
        assert len(_raw_keys(engine)) == 8

    def test_a_handful_missing_is_never_a_share(self, settings, three) -> None:
        settings(sap_removed_max_share=0.01)   # 1 of 3 is 33%, but one row
        assert _confirm(three).deleted == 1

    def test_a_held_row_is_deleted_once_the_guard_clears(self, settings, three) -> None:
        settings(sap_removed_max_rows=0)
        _confirm(three)
        settings()
        outcome = _run(three, T0 + timedelta(hours=18))
        assert outcome.deleted == 1 and _raw_keys(three) == [KEPT_A, KEPT_B]

    @pytest.mark.parametrize("closed", [dict(ebeln="4100000001"), dict(loekz="X"), dict(ebakz="X")])
    def test_a_row_closed_on_our_side_is_never_deleted(self, settings, engine, closed) -> None:
        _insert(engine, GONE, **closed)
        _insert(engine, KEPT_A)
        _insert(engine, KEPT_B)
        outcome = _confirm(engine)
        assert outcome.deleted == 0 and outcome.held == 1
        assert "closed on our side" in _tracked(engine)["1000326785/10"]["note"]
        assert len(_raw_keys(engine)) == 3

    @pytest.mark.parametrize("badat", ["20251101", "", "00000000", "rubbish"])
    def test_an_old_or_undated_row_is_never_deleted(self, settings, engine, badat) -> None:
        _insert(engine, GONE, badat=badat)
        _insert(engine, KEPT_A)
        _insert(engine, KEPT_B)
        outcome = _confirm(engine)
        assert outcome.deleted == 0 and outcome.held == 1 and len(_raw_keys(engine)) == 3

    def test_a_document_an_i8_attestation_names_is_never_deleted(self, settings, three) -> None:
        with three.begin() as c:
            c.execute(text("CREATE TABLE i8_attestation (repair_document TEXT, repair_document_type TEXT)"))
            c.execute(text("INSERT INTO i8_attestation VALUES ('1000326785', 'PR')"))
        outcome = _confirm(three)
        assert outcome.deleted == 0 and "attestation" in _tracked(three)["1000326785/10"]["note"]

    def test_a_po_attestation_with_the_same_number_does_not_count(self, settings, three) -> None:
        with three.begin() as c:
            c.execute(text("CREATE TABLE i8_attestation (repair_document TEXT, repair_document_type TEXT)"))
            c.execute(text("INSERT INTO i8_attestation VALUES ('1000326785', 'PO')"))
        assert _confirm(three).deleted == 1

    def test_the_verification_read_finding_it_holds_it(self, settings, three) -> None:
        outcome = _confirm(three, verify=Verify(rows=_sap(GONE, KEPT_A, KEPT_B)))
        assert outcome.deleted == 0 and "returned it" in _tracked(three)["1000326785/10"]["note"]

    def test_an_empty_control_holds_everything(self, settings, three) -> None:
        outcome = _confirm(three, verify=Verify(rows=[]))
        assert outcome.deleted == 0 and "control" in _tracked(three)["1000326785/10"]["note"]

    def test_a_failed_verification_read_holds_everything(self, settings, three) -> None:
        outcome = _confirm(three, verify=Verify(raises="CPI 503"))
        assert outcome.deleted == 0 and "CPI 503" in _tracked(three)["1000326785/10"]["note"]
        assert len(_raw_keys(three)) == 3

    def test_the_control_is_from_the_same_plant_when_it_can_be(self, settings, engine) -> None:
        _insert(engine, GONE, werks="1500")
        _insert(engine, KEPT_A, werks="1300")
        _insert(engine, ("2000000146", "00010"), werks="1500")
        sap = _sap(KEPT_A) + _sap(("2000000146", "00010"), werks="1500")
        verify = Verify(rows=sap)
        for hours in (0, 6, 12):
            outcome = _run(engine, T0 + timedelta(hours=hours), sap=sap, verify=verify,
                           keys=("1000326785", "1000326001", "2000000146"))
        assert outcome.deleted == 1 and verify.asked == [["1000326785", "2000000146"]]


# --- The delete itself ---------------------------------------------------------------------------------


class TestDelete:
    def test_both_stored_spellings_of_one_row_go_and_are_archived(self, settings, three) -> None:
        _insert(three, ("1000326785", "10"), menge="2")
        outcome = _confirm(three)
        assert outcome.deleted == 1 and _raw_keys(three) == [KEPT_A, KEPT_B]
        archived = json.loads(_tracked(three)["1000326785/10"]["row_json"])
        assert sorted(r["BNFPO"] for r in archived) == ["00010", "10"]

    def test_a_surprise_row_count_rolls_everything_back(self, settings, three, monkeypatch) -> None:
        real = sap_removed._full_rows

        def one_row_short(connection, shape, *a, **k):
            grouped = real(connection, shape, *a, **k)
            for rows in grouped.values():
                rows.append(dict(rows[0]))   # pretend one more row than the table has
            return grouped

        _run(three, T0)
        _run(three, T0 + timedelta(hours=6))
        monkeypatch.setattr(sap_removed, "_full_rows", one_row_short)
        outcome = _run(three, T0 + timedelta(hours=12))
        assert outcome.deleted == 0 and "rolled back" in outcome.error
        assert len(_raw_keys(three)) == 3
        assert _tracked(three)["1000326785/10"]["status"] != "deleted"

    def test_sap_returning_a_deleted_row_marks_it_returned(self, settings, three) -> None:
        _confirm(three)
        _insert(three, GONE)   # what the merge does with a row SAP returns
        outcome = _run(three, T0 + timedelta(hours=18), sap=_sap(GONE, KEPT_A, KEPT_B))
        row = _tracked(three)["1000326785/10"]
        assert outcome.returned == 1 and row["status"] == "returned" and "after it was deleted" in row["note"]


# --- Restore by hand ---------------------------------------------------------------------------------------


class TestRestore:
    def test_restore_puts_the_row_back_whole_and_it_is_kept_for_good(self, settings, three) -> None:
        _confirm(three)
        row_id = _tracked(three)["1000326785/10"]["id"]
        message = sap_removed.restore(row_id, three, now=T0 + timedelta(days=1))
        assert "1 row(s) restored" in message and len(_raw_keys(three)) == 3
        with three.connect() as c:
            back = c.execute(text("SELECT MENGE, WERKS FROM raw_eban WHERE BANFN = '1000326785'")).fetchall()
        assert back == [("2.000", "1300")]
        assert _tracked(three)["1000326785/10"]["status"] == "kept"
        # Missed for days afterwards: never deleted again.
        for hours in (30, 42, 54):
            outcome = _run(three, T0 + timedelta(hours=hours))
        assert outcome.deleted == 0 and len(_raw_keys(three)) == 3
        assert _tracked(three)["1000326785/10"]["status"] == "kept"

    def test_restore_does_not_insert_a_row_twice(self, settings, three) -> None:
        _confirm(three)
        _insert(three, GONE)
        row_id = _tracked(three)["1000326785/10"]["id"]
        assert "1 already there" in sap_removed.restore(row_id, three)
        assert _raw_keys(three).count(GONE) == 1

    def test_only_a_deleted_row_can_be_restored(self, settings, three) -> None:
        _run(three, T0)
        row_id = _tracked(three)["1000326785/10"]["id"]
        with pytest.raises(ValueError):
            sap_removed.restore(row_id, three)
        with pytest.raises(LookupError):
            sap_removed.restore(999, three)


# --- Helpers ---------------------------------------------------------------------------------------------------


class TestHelpers:
    @pytest.mark.parametrize("value, expected", [
        ("24.11.2026", date(2026, 11, 24)), ("20261124", date(2026, 11, 24)),
        ("2026-11-24", date(2026, 11, 24)), ("2026-11-24T00:00:00", date(2026, 11, 24)),
        ("00000000", None), ("", None), (None, None), ("x", None),
    ])
    def test_dates_as_the_views_read_them(self, value, expected) -> None:
        assert sap_removed.parse_sap_date(value) == expected

    @pytest.mark.parametrize("row, is_open", [
        ({"LOEKZ": "", "EBAKZ": None, "EBELN": ""}, True),
        ({"LOEKZ": "", "EBAKZ": "", "EBELN": "0000000000"}, True),
        ({"LOEKZ": "X", "EBAKZ": "", "EBELN": ""}, False),
        ({"LOEKZ": "", "EBAKZ": "X", "EBELN": ""}, False),
        ({"LOEKZ": "", "EBAKZ": "", "EBELN": "4100000001"}, False),
    ])
    def test_open_is_the_refresh_rule(self, row, is_open) -> None:
        assert sap_removed._requisition_open(row) is is_open


# --- Wiring into the open-documents re-read ----------------------------------------------------------------------


class TestOpenDocsWiring:
    def _stub(self, monkeypatch, s: Settings):
        from app.ingest import fetch, load, sap_system
        from app.ingest.fetch import FetchResult
        from app.ingest.load import STATUS_SUCCEEDED, LoadResult

        seen: list[bool] = []
        monkeypatch.setattr(open_docs, "get_settings", lambda: s)
        monkeypatch.setattr(sap_system, "recorded", lambda: None)
        monkeypatch.setattr(open_docs, "open_keys", lambda *a, **k: ["1000326785"])
        monkeypatch.setattr(fetch, "fetch_set", lambda spec, **kw: FetchResult(
            entity_set=spec.name, prefix="p", mode=fetch.MODE_DELTA, rows=1))
        monkeypatch.setattr(load, "load_set", lambda spec, **kw: LoadResult(
            spec.name, spec.raw_table, STATUS_SUCCEEDED, raw="raw_eban: 0 changed"))
        monkeypatch.setattr(open_docs, "_check_missing",
                            lambda *a, allow_delete=False: seen.append(allow_delete))
        return seen

    @pytest.mark.parametrize("lock_held, apply, expected", [
        (True, True, True), (False, True, False), (True, False, False),
    ])
    def test_only_the_locked_run_with_apply_on_may_delete(self, monkeypatch, lock_held, apply, expected) -> None:
        seen = self._stub(monkeypatch, _settings(sap_removed_apply=apply))
        open_docs.run_open_docs_cycle(["PurchaseRequisitionSet"], today=date(2026, 12, 2), lock_held=lock_held)
        assert seen == [expected]

    def test_the_summary_adds_up_what_was_done(self, monkeypatch) -> None:
        self._stub(monkeypatch, _settings())

        def check_missing(spec, rule, keys, prefix, outcome, *, allow_delete=False):
            outcome.removed = {"deleted": 2, "would_delete": 0, "held": 1}

        monkeypatch.setattr(open_docs, "_check_missing", check_missing)
        summary = open_docs.run_open_docs_cycle(["PurchaseRequisitionSet"], today=date(2026, 12, 2), lock_held=True)
        assert (summary["removed_deleted"], summary["removed_held"]) == (2, 1)
