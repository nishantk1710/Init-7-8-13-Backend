"""The OAR Verdict preview: the saving rule, loading a prod CSV, and its routes."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.db import get_db
from app.initiatives.i13.verdict_preview import rule, store
from app.main import create_app
from app.models.base import Base
from app.models.i13_verdict_preview import VerdictPreviewRow

API = f"{get_settings().api_prefix}/i13/verdict-preview"


def judge(**kw):
    base = dict(outcome=rule.AI_LOWER, reserved=D(10), suggested=D(0), issued=D(0), stock_on_day=D(0),
                open_po_on_day=D(0), claimed_same_day=None, unit_price=D(100))
    return rule.judge(**{**base, **kw})


class TestRule:
    def test_covered_by_stock_buys_nothing_and_saves_nothing(self):
        # 2073940/1 on prod: reserved 10, 59.44 in stock + 35.94 on order, AI 0.
        j = judge(stock_on_day=D("59.44"), open_po_on_day=D("35.94"), unit_price=D("19483.07"))
        assert j.verdict == rule.NO_CONCERN  # the assistant would not have bought new either
        assert j.bought_new == 0 and j.saving_qty == 0 and j.saving_value is None
        assert "issued from stock, nothing bought new" in j.saving_reason
        assert "95.38 available (59.44 stock + 35.94 open PO)" in j.saving_reason
        on_order = judge(stock_on_day=D(0), open_po_on_day=D(50))
        assert "covered by stock and a PO already on order" in on_order.saving_reason

    def test_only_what_had_to_be_bought_can_be_saved(self):
        # 2071425/1 on prod: reserved 600, nothing available, AI would have bought 196.
        j = judge(reserved=D(600), suggested=D(196), unit_price=D("1302.03"))
        assert j.verdict == rule.WE_DISAGREE
        assert j.bought_new == 600 and j.saving_qty == 404
        assert j.saving_value == D(404) * D("1302.03")
        assert "404 too many × R 1 302 = R 526 020" in j.saving_reason

    def test_part_covered_by_stock(self):
        j = judge(reserved=D(100), stock_on_day=D("58.75"), suggested=D(0), unit_price=D(10))
        assert j.bought_new == D("41.25") and j.saving_qty == D("41.25")

    def test_what_was_used_anyway_is_not_a_saving(self):
        # Reserved 30, 10 in stock -> 20 bought; 25 issued -> 15 of it needed; AI 12.
        j = judge(reserved=D(30), stock_on_day=D(10), suggested=D(12), issued=D(25))
        assert j.bought_new == 20 and j.saving_qty == 5
        j = judge(reserved=D(30), stock_on_day=D(10), suggested=D(0), issued=D(30))
        assert j.saving_qty == 0 and "would have been short" in j.saving_reason
        assert j.verdict == rule.NO_CONCERN

    def test_same_day_claim_is_named(self):
        j = judge(stock_on_day=D(0), claimed_same_day=D("58.75"))
        assert "after 58.75 reserved earlier that day" in j.saving_reason

    def test_other_outcomes_never_save(self):
        assert judge(outcome=rule.SAME, suggested=D(10)).verdict == rule.NO_CONCERN
        assert judge(outcome=rule.AI_HIGHER, suggested=D(20)).saving_qty == 0
        assert judge(outcome=rule.GUIDE_ONLY).verdict == rule.GUIDE
        assert judge(outcome=rule.NOT_ENOUGH, suggested=None).verdict == rule.NOT_ENOUGH_TO_TELL

    def test_no_price_keeps_the_quantity(self):
        j = judge(unit_price=None)
        assert j.saving_qty == 10 and j.saving_value is None and "no price" in j.saving_reason


HEADER = (
    "reservation,item,material,plant,raised_on,raised_basis,required_by,window_months,window_basis,reserved,unit,"
    "issued_so_far,pattern,stock_on_day,open_po_on_day,open_po_incl_late,claimed_same_day,suggested,outcome,"
    "unit_price,reason"
)
ROWS = [
    "2071425,1,5000091704,1500,2026-11-19,CRDAT,,1,DEFAULT,600,EA,0,SMOOTH,0,0,0,,196,AI lower,1302.03,why",
    "2073940,1,5000071817,1300,2026-11-30,CRDAT,,1,DEFAULT,10,EA,0,SMOOTH,59.44,35.94,35.94,,0,AI lower,19483.07,why",
    "2060001,1,5000000001,1300,2026-10-02,CRDAT,,1,DEFAULT,5,EA,5,SMOOTH,0,0,0,,5,Same,10,why",
    "2060002,1,4000002882,1500,2026-11-19,CRDAT,,1,DEFAULT,50000,KG,0,SMOOTH,90000,0,0,,0,AI lower,51.41,why",
    "2060003,1,5000000002,1300,2026-10-03,CRDAT,,1,DEFAULT,3,EA,0,,0,0,0,,,Not enough history,10,why",
]


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[VerdictPreviewRow.__table__])
    return sessionmaker(bind=engine)


@pytest.fixture
def csv_file(tmp_path: Path) -> Path:
    path = tmp_path / "nonai_prod_full.csv"
    path.write_text("﻿" + "\n".join([HEADER, *ROWS]) + "\n", encoding="utf-8")
    return path


class TestStore:
    def test_load_judges_leaves_reagents_out_and_replaces(self, factory, csv_file):
        with factory() as db:
            result = store.load(db, csv_file, ("1", "2", "3", "4", "9"))
            assert (result.loaded, result.left_out, result.with_saving) == (4, 1, 1)
            assert result.saving_value == D(404) * D("1302.03")
            store.load(db, csv_file, ("1", "2", "3", "4", "9"))  # again: replaced, not doubled
            assert db.query(VerdictPreviewRow).count() == 4

    def test_summary_rows_and_lookup(self, factory, csv_file):
        with factory() as db:
            store.load(db, csv_file, ("4",))
            s = store.summary(db)
            assert s["rows"] == 4 and s["disagree"] == 1 and s["with_saving"] == 1
            counts = s["filter_counts"]
            assert (counts["covered"], counts["justified"], counts["same-higher"], counts["no-concern"]) == (1, 0, 1, 2)
            assert s["by_outcome"]["Not enough history"] == 1
            found, total = store.rows(db, verdict="disagree")
            assert total == 1 and found[0].reservation_number == "2071425"
            assert [r.reservation_number for r in store.rows(db, verdict="covered")[0]] == ["2073940"]
            assert [r.reservation_number for r in store.lookup(db, [("2073940", "1"), ("999", "1")])] == ["2073940"]
            assert store.clear(db) == 4 and store.summary(db) is None


@pytest.fixture
def client(factory, csv_file, monkeypatch):
    with factory() as db:
        store.load(db, csv_file, ("4",))

    def _db():
        with factory() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = _db
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestRoutes:
    def test_off_by_default(self, client, monkeypatch):
        monkeypatch.setattr(get_settings(), "i13_verdict_preview_enabled", False)
        assert client.get(f"{API}/summary").status_code == 404
        assert client.get(f"{API}/rows", params={"verdict": "disagree"}).status_code == 404

    def test_on(self, client, monkeypatch):
        monkeypatch.setattr(get_settings(), "i13_verdict_preview_enabled", True)
        summary = client.get(f"{API}/summary").json()
        assert summary["rows"] == 4 and summary["sources"] == ["nonai_prod_full.csv"]
        rows = client.get(f"{API}/rows", params={"verdict": "disagree"})
        assert rows.headers["X-Total-Count"] == "1"
        assert rows.json()[0]["bought_new"] in ("600.000", "600", 600)
        assert client.get(f"{API}/rows", params={"verdict": "nonsense"}).status_code == 422
        looked = client.get(f"{API}/lookup", params={"keys": "2073940/1,2060001/1,1/1"}).json()
        assert sorted(r["reservation_number"] for r in looked) == ["2060001", "2073940"]
