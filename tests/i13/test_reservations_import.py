"""The Reservations tab from an imported copy: rules, judging, export, load and routes."""

from __future__ import annotations

import gzip
import json
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.db import get_db
from app.initiatives.i13.reservations_import import assess, rule, store
from app.main import create_app
from app.models.base import Base
from app.models.i13_reservations_import import (
    ReservationsImportRow,
    ReservationsImportRun,
)

API = f"{get_settings().api_prefix}/i13"
PREFIXES = ("1", "2", "3", "4", "9", "5000090206")


# --- rules ------------------------------------------------------------------------


def judge(**kw):
    base = dict(outcome=rule.AI_LOWER, reserved=D(10), suggested=D(0), issued=D(0), stock_on_day=D(0),
                open_po_on_day=D(0), claimed_same_day=None, unit_price=D(100))
    return rule.judge(**{**base, **kw})


class TestNonAiRule:
    def test_covered_by_stock_is_no_concern(self):
        # 2073940/1 on prod: reserved 10, 59.44 in stock + 35.94 on order, AI 0.
        j = judge(stock_on_day=D("59.44"), open_po_on_day=D("35.94"), unit_price=D("19483.07"))
        assert j.verdict == rule.NO_CONCERN
        assert j.bought_new == 0 and j.saving_qty == 0 and j.saving_value is None
        assert "issued from stock, nothing bought new" in j.saving_reason

    def test_only_what_had_to_be_bought_can_be_saved(self):
        # 2071425/1 on prod: reserved 600, nothing available, AI would have bought 196.
        j = judge(reserved=D(600), suggested=D(196), unit_price=D("1302.03"))
        assert j.verdict == rule.WE_DISAGREE and j.saving_qty == 404
        assert "404 too many × R 1 302 = R 526 020" in j.saving_reason

    def test_what_was_used_anyway_is_not_a_saving(self):
        j = judge(reserved=D(30), stock_on_day=D(10), suggested=D(0), issued=D(30))
        assert j.saving_qty == 0 and j.verdict == rule.NO_CONCERN

    def test_other_outcomes_never_save(self):
        assert judge(outcome=rule.SAME, suggested=D(10)).verdict == rule.NO_CONCERN
        assert judge(outcome=rule.GUIDE_ONLY).verdict == rule.GUIDE
        assert judge(outcome=rule.NOT_ENOUGH, suggested=None).verdict == rule.NOT_ENOUGH_TO_TELL


def judge_ai(**kw):
    base = dict(required=D(10), suggested=D(4), final=D(4), choice="suggested", decision="proceed",
                sap_reserved=D(4), unit_price=D(133))
    return rule.judge_ai(**{**base, **kw})


class TestAiRule:
    def test_needed_less_locked(self):
        j = judge_ai()
        assert j.saving_qty == 6 and j.saving_value == D(798)
        assert "Saved 6 × R 133 = R 798" in j.saving_reason

    def test_sap_above_the_plan_counts_from_sap(self):
        j = judge_ai(sap_reserved=D(8))
        assert j.counted_from == 8 and j.saving_qty == 2
        assert "counts from 8" in j.saving_reason

    def test_no_suggestion_saves_nothing(self):
        j = judge_ai(suggested=None)
        assert j.saving_qty == 0 and j.saving_value is None and "too little history" in j.saving_reason

    def test_not_needed_and_no_price(self):
        j = judge_ai(final=D(0), decision="not_needed", sap_reserved=D(0), unit_price=None)
        assert j.saving_qty == 10 and j.saving_value is None and "not needed" in j.saving_reason


class TestAssess:
    def test_classes(self):
        sized = {"outcome": "AI lower", "reserved": "600", "suggested": "196", "stock_on_day": "0",
                 "open_po_on_day": "0", "unit_price": "1302.03", "pattern": "SMOOTH", "window_months": "1",
                 "reason": "how"}
        a = assess.assess_non_ai(sized, reserved=D(600), issued=D(0))
        assert a.verdict_class == assess.DISAGREE and a.note == "600 bought new · AI 196"
        assert ("Bought new", "600") in a.workings and a.assistant_reason == "how"
        covered = assess.assess_non_ai({**sized, "stock_on_day": "700"}, reserved=D(600), issued=D(0))
        assert covered.verdict_class == assess.COVERED and covered.verdict == "No concern"
        used = assess.assess_non_ai(sized, reserved=D(600), issued=D(600))
        assert used.verdict_class == assess.JUSTIFIED

    def test_no_firm_suggestion_is_not_judged(self):
        sized = {"reserved": "50", "suggested": "", "stock_on_day": "0", "open_po_on_day": "0", "unit_price": "10"}
        guide = assess.assess_non_ai({**sized, "outcome": "Guide only"}, reserved=D(50), issued=D(0))
        assert (guide.verdict, guide.verdict_class, guide.note) == ("Not judged", assess.NOT_JUDGED, "Used in bursts: guide only")
        short = assess.assess_non_ai({**sized, "outcome": "Not enough history"}, reserved=D(50), issued=D(0))
        assert (short.verdict, short.verdict_class, short.note) == ("Not judged", assess.NOT_JUDGED, "Too little history for a suggestion")
        assert ("Stock on hand that day", "0") in guide.workings  # the day is still shown

    def test_reserved_changed_in_sap_compares_again(self):
        sized = {"outcome": "AI lower", "reserved": "600", "suggested": "196", "stock_on_day": "0",
                 "open_po_on_day": "0", "unit_price": "1"}
        assert assess.assess_non_ai(sized, reserved=D(100), issued=D(0)).verdict_class == assess.SAME_HIGHER

    def test_why_not_judged(self):
        from datetime import date

        common = dict(prefixes=PREFIXES, sized_from=date(2026, 10, 1), sized_to=date(2026, 12, 11))
        assert assess.why_not_sized(material="4000002882", created_on=date(2026, 11, 1), **common).note == "Reagent / production"
        assert assess.why_not_sized(material="5000090206", created_on=date(2026, 11, 1), **common).note == "Left out"
        assert assess.why_not_sized(material="5000000001", created_on=None, **common).note == "No created date"
        assert assess.why_not_sized(material="5000000001", created_on=date(2026, 9, 1), **common).note == "Before 01 Oct 2026"
        assert assess.why_not_sized(material="5000000001", created_on=date(2026, 12, 14), **common).note == "Not sized yet"

    def test_ai(self):
        assert assess.assess_ai(None, sap_reserved=D(1)).verdict_class == assess.AI_NO_RECORD
        record = {"required_quantity": "10", "suggested_quantity": "4", "final_quantity": "4",
                  "quantity_choice": "suggested", "decision": "proceed", "unit_price": "133", "stock_on_hand": "2"}
        a = assess.assess_ai(record, sap_reserved=D(4))
        assert a.verdict_class == assess.AI_SAVED and a.note == "Needed 10 · reserved 4"
        assert ("Stock on hand then", "2") in a.workings


# --- export file and load ------------------------------------------------------------


def ledger_row(number, item, material, *, created="2026-11-19", qty="600", issued="0", session=None,
               status="RESERVED", plant="1500"):
    return {
        "ledger_id": f"{number}-{item}", "reservation_number": number, "reservation_item": item,
        "material": material, "material_description": f"Part {material}", "plant": plant,
        "reservation_quantity": qty, "requirement_date": created, "pr_number": None, "pr_item": None,
        "po_number": None, "po_item": None, "ordered_quantity": None, "received_quantity": None,
        "issued_quantity": issued, "first_gr_date": None, "last_gr_date": None, "first_issue_date": None,
        "last_issue_date": None, "procurement_issued_quantity": None, "direct_store_issued_quantity": None,
        "lifecycle_status": status, "reservation_pr_link_status": "NO_PR_REFERENCE", "gr_link_status": "NOT_APPLICABLE",
        "gi_link_status": "NOT_APPLICABLE", "gi_link_reason": None, "material_scope": "OAR",
        "session_id": session, "session_reference": f"{session}/1" if session else None,
        "created_by": "JDOE", "created_by_name": "Jane Doe", "goods_recipient": "Shaft", "created_date": created,
    }


ROWS = [
    ledger_row("2071425", "1", "5000091704"),
    ledger_row("2071425", "1", "5000091704"),  # a split PO line repeats the item
    ledger_row("2073940", "1", "5000071817", created="2026-11-30", qty="10", plant="1300"),
    ledger_row("2060002", "1", "4000002882", qty="50000"),
    ledger_row("2041345", "1", "5000038151", created="2026-11-03", qty="4", session="RRXVC7GKT6", status="ISSUED"),
    ledger_row("1990001", "1", "5000000009", created="2026-09-01", qty="3"),
]
SIZING_HEADER = "reservation,item,material,plant,raised_on,reserved,unit,issued_so_far,pattern,window_months,stock_on_day,open_po_on_day,claimed_same_day,suggested,outcome,unit_price,reason"
SIZING = [
    "2071425,1,5000091704,1500,2026-11-19,600,BAG,0,SMOOTH,1,0,0,,196,AI lower,1302.03,why",
    "2073940,1,5000071817,1300,2026-11-30,10,EA,0,SMOOTH,1,59.44,35.94,,0,AI lower,19483.07,why",
    "2060002,1,4000002882,1500,2026-10-01,50000,KG,0,SMOOTH,1,0,0,,0,AI lower,51.41,why",
]
AI = {"RRXVC7GKT6": {"required_quantity": "10", "suggested_quantity": "4", "final_quantity": "4",
                     "quantity_choice": "suggested", "decision": "proceed", "unit_price": "133"}}


def write_export(path: Path, rows=ROWS, *, end=True) -> Path:
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "meta", "source": "prod", "exported_at": "2026-12-15T08:00:00+00:00",
                            "snapshot_version": 241, "sap_as_of": "2026-12-15"}) + "\n")
        for i, r in enumerate(rows):
            f.write(json.dumps({"kind": "row", "seq": i, "row": r}) + "\n")
        for sid, rec in AI.items():
            f.write(json.dumps({"kind": "ai", "session_id": sid, "record": rec}) + "\n")
        if end:
            f.write(json.dumps({"kind": "end", "rows": len(rows)}) + "\n")
    return path


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[ReservationsImportRun.__table__, ReservationsImportRow.__table__])
    return sessionmaker(bind=engine)


@pytest.fixture
def files(tmp_path: Path):
    sizing = tmp_path / "nonai_prod_full.csv"
    sizing.write_text("﻿" + "\n".join([SIZING_HEADER, *SIZING]) + "\n", encoding="utf-8")
    return write_export(tmp_path / "prod_reservations.jsonl.gz"), sizing


def load(db, files):
    ledger, sizing = files
    return store.load(db, ledger, sizing=sizing, prefixes=PREFIXES, progress=lambda *_: None)


class TestLoad:
    def test_judges_counts_items_once_and_replaces(self, factory, files):
        with factory() as db:
            r = load(db, files)
            assert (r.rows, r.items) == (6, 5)
            assert r.non_ai_with_saving == 1 and r.non_ai_saving == D(404) * D("1302.03")
            assert r.ai_with_saving == 1 and r.ai_saving == D(798)
            assert r.classes[assess.COVERED] == 1 and r.classes[assess.NOT_JUDGED] == 2
            first = r.run_id
            load(db, files)  # again: the old run goes once the new one is ready
            assert db.query(ReservationsImportRun).count() == 1
            assert db.query(ReservationsImportRow).count() == 6
            assert db.query(ReservationsImportRun).one().id != first

    def test_refuses_a_cut_off_file(self, factory, files, tmp_path):
        with factory() as db, pytest.raises(SystemExit, match="incomplete"):
            store.load(db, write_export(tmp_path / "cut.jsonl.gz", end=False), sizing=None, prefixes=PREFIXES)

    def test_reads_and_summary(self, factory, files):
        with factory() as db:
            load(db, files)
            run = store.current_run(db, "prod")
            rows, total = store.list_rows(db, run, store.Filters(), limit=25, offset=0)
            assert total == 6 and [r.reservation_number for r in rows][:3] == ["2071425", "2071425", "2073940"]
            assert rows[0].assessment.verdict == "We disagree" and rows[0].source_environment == "prod"
            assert rows[0].created_by_name == "Jane Doe"  # prod's value, kept as exported
            assert "goods_recipient" not in rows[0].unavailable_fields
            _, n = store.list_rows(db, run, store.Filters(verdict="disagree"), limit=25, offset=0)
            assert n == 2  # both rows of the split item
            _, n = store.list_rows(db, run, store.Filters(ai=True), limit=25, offset=0)
            assert n == 1
            _, n = store.list_rows(db, run, store.Filters(plant="1300", verdict="covered"), limit=25, offset=0)
            assert n == 1
            _, n = store.list_rows(db, run, store.Filters(verdict="ai"), limit=25, offset=0)
            assert n == 1
            s = store.summary(db, run, store.Filters())
            assert s["non_ai_with_saving"] == 1 and s["non_ai_saving_value"] == D(404) * D("1302.03")
            assert s["ai_with_saving"] == 1 and s["ai_saving_value"] == D(798)
            assert s["filter_counts"]["disagree"] == 1 and s["filter_counts"]["not-judged"] == 2
            assert sum(s["filter_counts"].values()) == 5  # the five buckets never overlap: every item once
            assert store.summary(db, run, store.Filters(plant="1300"))["non_ai_with_saving"] == 0
            assert store.one(db, run, "2041345", "1").assessment.verdict == "Saved"
            assert store.clear(db) == 6 and store.current_run(db, "prod") is None


    def test_fields_older_code_does_not_send_are_named(self, factory, tmp_path):
        old = {k: v for k, v in ledger_row("2071425", "1", "5000091704").items()
               if k not in ("created_by", "created_by_name", "goods_recipient")}
        blank = {**ledger_row("2073940", "1", "5000071817"), "goods_recipient": None}
        with factory() as db:
            store.load(db, write_export(tmp_path / "old.jsonl.gz", rows=[old, blank]), sizing=None,
                       prefixes=PREFIXES, progress=lambda *_: None)
            rows, _ = store.list_rows(db, store.current_run(db, "prod"), store.Filters(), limit=25, offset=0)
            by_number = {r.reservation_number: r for r in rows}
            missing = by_number["2071425"].unavailable_fields
            assert {"created_by", "created_by_name", "goods_recipient"} <= set(missing)
            assert not {"assessment", "source_environment", "unavailable_fields"} & set(missing)
            assert "goods_recipient" not in by_number["2073940"].unavailable_fields  # SAP's blank


# --- export --------------------------------------------------------------------------


def test_export_pages_the_route_and_ends_with_a_count(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.api.i13 import reservation_ledger
    from app.initiatives.i13.reservations_import import export
    from app.initiatives.i13.snapshot_store import lifecycle
    from app.schemas.i13 import ReservationLedgerEntryResponse

    run = SimpleNamespace(version=241, reference_date=None, built_at=None)
    monkeypatch.setattr(lifecycle, "ready_run", lambda db: run)
    monkeypatch.setattr(export, "prime_caches", lambda db, progress: None)
    monkeypatch.setattr(export, "ai_records", lambda db, ids, progress: {sid: AI[sid] for sid in ids if sid in AI})
    calls = []

    def fake_route(*, response, limit, offset, **_):
        calls.append((limit, offset))
        response.headers["X-Total-Count"] = str(len(ROWS))
        return [ReservationLedgerEntryResponse.model_validate(r) for r in ROWS[offset : offset + limit]]

    monkeypatch.setattr(reservation_ledger, "live_reservation_ledger", fake_route)
    out = tmp_path / "x.jsonl.gz"
    export.export(object(), out, page_size=4, progress=lambda *_: None)
    lines = list(store.read_lines(out))
    assert calls == [(4, 0), (4, 4)]
    assert [l["kind"] for l in lines] == ["meta", *["row"] * 6, "ai", "end"]
    assert lines[-1]["rows"] == 6 and lines[1]["row"]["pr_number"] is None


# --- routes --------------------------------------------------------------------------


@pytest.fixture
def client(factory, files):
    with factory() as db:
        load(db, files)

    def _db():
        with factory() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = _db
    from app.api.i13.deps import snapshot_or_live

    app.dependency_overrides[snapshot_or_live] = lambda: None
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestRoutes:
    def test_off_by_default(self, client, monkeypatch):
        monkeypatch.setattr(get_settings(), "i13_reservations_import_enabled", False)
        assert client.get(f"{API}/utilisation-ledger", params={"source": "prod"}).status_code == 404
        assert client.get(f"{API}/reservations-import/summary").status_code == 404

    def test_on(self, client, monkeypatch):
        monkeypatch.setattr(get_settings(), "i13_reservations_import_enabled", True)
        listed = client.get(f"{API}/utilisation-ledger", params={"source": "prod", "verdict": "disagree", "limit": 1})
        assert listed.status_code == 200 and listed.headers["X-Total-Count"] == "2"
        row = listed.json()[0]
        assert row["assessment"]["verdict_class"] == "disagree" and row["source_environment"] == "prod"
        assert row["assessment"]["workings"][0] == {"label": "Reserved", "value": "600"}
        assert client.get(f"{API}/utilisation-ledger", params={"source": "prod", "verdict": "nope"}).status_code == 422
        summary = client.get(f"{API}/reservations-import/summary", params={"ai": "true"}).json()
        assert summary["rows"] == 1 and summary["ai_with_saving"] == 1 and summary["non_ai_with_saving"] == 0
        one = client.get(f"{API}/utilisation-ledger/2073940/1", params={"source": "prod"}).json()
        assert one["assessment"]["note"] == "Covered by stock: nothing to buy"
