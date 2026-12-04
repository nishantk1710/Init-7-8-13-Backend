""""AI on the day" for Non-AI OAR reservations -- app/initiatives/i13/non_ai_suggestion.

The four pattern examples are real non-prod histories (plant 1300, the 24
months Jun 2024 - May 2026 as the Usage Pattern API serves them, 2 Dec 2026);
every expected number is the one the request screen gives for them.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.assistant.savings import PRICE_NOT_STAGED, UnitPrice
from app.initiatives.i13 import demand_pattern as dp
from app.initiatives.i13.non_ai_suggestion import compute, runner, sources, store
from app.initiatives.i13.non_ai_suggestion.asof import (
    PoLine,
    PoState,
    StockMove,
    line_created_on,
    open_po_as_of,
    stock_as_of,
)
from app.initiatives.i13.non_ai_suggestion.compute import DayInputs, Line, history_last_month, size
from app.initiatives.i13.snapshot import MonthlyConsumption
from app.models.base import Base
from app.models.i13_non_ai_suggestion import NonAiSuggestionRecord

#: 5000061849 -- Smooth: average 2.96, monthly SD 1.90.
SMOOTH = [3, 5, 1, 4, 6, 2, 3, 5, 3, 5, 2, 5, 6, 6, 2, 3, 2, 0, 1, 1, 1, 3, 2, 0]
#: 5000070519 -- Erratic.
ERRATIC = [20, 120, 90, 20, 20, 35, 140, 25, 150, 41, 109, 0, 20, 30, 70, 20, 96, 30, 0, 40, 30, 0, 0, 0]
#: 5000021964 -- Intermittent: 6 issue months (p = 0.25), 3 each time.
INTERMITTENT = [5, 0, 0, 0, 0, 0, 0, 0, 3, 1, 0, 0, 0, 5, 0, 0, 3, 0, 0, 1, 0, 0, 0, 0]
#: 5000021468 -- Lumpy: median issue month 10.
LUMPY = [0, 0, 0, 0, 10, 14, 10, 37, 6, 12, 0, 0, 0, 0, 5, 7, 20, 6, 10, 0, 0, 0, 0, 0]
#: 3 issue months: not enough history.
SPARSE = [0, 0, 0, 0, 0, 0, 30, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0]

#: Raised 15 Jun 2026: the history is the 24 full months before, Jun 2024 - May 2026.
RAISED = date(2026, 6, 15)
BY_WINDOW = {1: None, 3: date(2026, 9, 15), 6: date(2026, 12, 15), 12: date(2027, 6, 15)}
PRICE = UnitPrice(price=Decimal("1250"), currency="ZAR")
LEVEL = 0.9


def series(values: list[int], last: str = "2026-05") -> list[dp.MonthIssue]:
    end = dp._month_index(last)
    months = [dp._month_name(end - len(values) + 1 + i) for i in range(len(values))]
    return dp.history_window(zip(months, values), last, 24)


def line(reserved: int = 40, *, window: int = 3, created: date | None = RAISED, bdter: date | None = None) -> Line:
    return Line(
        reservation_number="2061800", reservation_item="1", material="5000061849", plant="1300",
        created_on=created, requirement_date=bdter if bdter is not None or window == 1 else BY_WINDOW[window],
        reserved_quantity=Decimal(reserved), unit="EA",
    )


def sized(values, *, stock=0, reserved=40, window=3, price=PRICE, created=RAISED, bdter=None, open_po_lines=()):
    l = line(reserved, window=window, created=created, bdter=bdter)
    inputs = DayInputs(current_stock=Decimal(stock), po_lines=list(open_po_lines))
    return size(l, series(values), "2026-05", inputs, price, level=LEVEL, history_months=24)


# --- the four patterns, pinned to the request screen's numbers -----------------------------


class TestPinnedPatterns:
    @pytest.mark.parametrize("window, expected", [(3, 12), (12, 33)])
    def test_smooth(self, window, expected):
        row = sized(SMOOTH, stock=2, window=window)
        assert row["pattern"] == dp.SMOOTH
        assert row["average"] == pytest.approx(2.96, abs=0.01)
        assert row["spread"] == pytest.approx(1.90, abs=0.01)
        assert row["held"] == 2
        assert row["suggested"] == expected

    def test_smooth_twelve_months_is_held_to_one_years_use(self):
        row = sized(SMOOTH, stock=2, window=12)
        assert (row["plan"], row["ceiling"], row["capped"], row["target"]) == (44, 35, True, 35)
        assert row["suggested"] == 33

    @pytest.mark.parametrize("window, expected, capped", [(3, 242, False), (12, 553, True)])
    def test_erratic(self, window, expected, capped):
        row = sized(ERRATIC, window=window)
        assert row["pattern"] == dp.ERRATIC
        assert (row["suggested"], row["capped"]) == (expected, capped)

    @pytest.mark.parametrize("window, expected, capped", [(3, 6, False), (6, 9, False), (12, 9, True)])
    def test_intermittent(self, window, expected, capped):
        row = sized(INTERMITTENT, window=window)
        assert row["pattern"] == dp.INTERMITTENT
        assert row["chance"] == pytest.approx(0.25)
        assert row["typical_size"] == pytest.approx(3)
        assert (row["suggested"], row["capped"]) == (expected, capped)

    @pytest.mark.parametrize("window, expected", [(3, 20), (6, 40), (12, 80)])
    def test_lumpy_is_a_guide_with_no_saving(self, window, expected):
        row = sized(LUMPY, window=window, reserved=100)
        assert row["pattern"] == dp.LUMPY
        assert row["typical_size"] == 10
        assert row["suggested"] == expected
        assert row["outcome"] == compute.GUIDE_ONLY
        assert (row["counts_saving"], row["saving_quantity"], row["saving_value"]) == (False, None, None)


# --- what is stored beside the number ------------------------------------------------------


class TestRow:
    def test_ai_lower_counts_the_saving_at_the_price(self):
        row = sized(SMOOTH, stock=2, window=3, reserved=40)
        assert row["outcome"] == compute.AI_LOWER
        assert row["difference"] == Decimal(28)
        assert row["saving_quantity"] == Decimal(28)
        assert row["saving_value"] == Decimal("35000.00")
        assert row["currency"] == "ZAR"

    def test_ai_higher_shows_the_difference_and_saves_nothing(self):
        row = sized(SMOOTH, stock=2, window=3, reserved=5)
        assert row["outcome"] == compute.AI_HIGHER
        assert row["difference"] == Decimal(-7)
        assert (row["saving_quantity"], row["saving_value"]) == (Decimal(0), Decimal("0.00"))

    def test_same(self):
        assert sized(SMOOTH, stock=2, window=3, reserved=12)["outcome"] == compute.SAME

    def test_no_price_keeps_the_units_and_names_the_gap(self):
        row = sized(SMOOTH, stock=2, window=3, price=UnitPrice(missing=PRICE_NOT_STAGED))
        assert row["saving_quantity"] == Decimal(28)
        assert row["saving_value"] is None
        assert row["price_note"].startswith("No price")

    def test_not_enough_history_suggests_nothing(self):
        row = sized(SPARSE)
        assert row["pattern"] == dp.UNCLASSIFIED
        assert row["suggested"] is None
        assert row["outcome"] == compute.NOT_ENOUGH_HISTORY
        assert (row["difference"], row["saving_quantity"]) == (None, None)

    def test_the_working_is_the_rules_own_sentence(self):
        row = sized(SMOOTH, stock=2, window=3)
        direct = dp.suggest(series(SMOOTH), stock_on_hand=Decimal(2), open_po_quantity=Decimal(0),
                            window_start=RAISED, window_end=BY_WINDOW[3], level=LEVEL)
        assert row["reason"] == direct.reason

    def test_series_is_stored_in_full(self):
        stored = json.loads(sized(SMOOTH)["series_json"])
        assert len(stored) == 24
        assert stored[0] == {"month": "2024-06", "quantity": 3.0}
        assert stored[-1]["month"] == "2026-05"


class TestWindowAndDay:
    def test_window_runs_to_the_requirement_date(self):
        row = sized(SMOOTH, window=6)
        assert (row["window_months"], row["window_basis"]) == (6, "BDTER")

    def test_no_requirement_date_is_one_month(self):
        row = sized(SMOOTH, window=1)
        assert (row["window_months"], row["window_basis"]) == (1, "DEFAULT")

    def test_requirement_date_on_or_before_the_raised_date_is_one_month(self):
        row = sized(SMOOTH, bdter=RAISED)
        assert (row["window_months"], row["window_basis"]) == (1, "DEFAULT")

    def test_window_over_a_year_is_twelve_months(self):
        row = sized(SMOOTH, bdter=date(2028, 1, 1))
        assert row["window_months"] == 12

    def test_without_crdat_it_is_not_sized(self):
        # Prod, 3 Dec 2026: undated lines were old open reservations whose
        # requirement date (31 Dec 2026) merely fell after go-live.
        assert sized(SMOOTH, created=None, bdter=date(2026, 12, 31)) is None

    def test_no_date_at_all_is_not_sized(self):
        assert sized(SMOOTH, created=None, window=1) is None

    def test_newest_reservation_first_by_number_not_text(self):
        keys = [("990386", "1"), ("4100012345", "2"), ("4100012345", "1"), ("985763", "1")]
        assert runner.newest_first(keys) == [
            ("4100012345", "2"), ("4100012345", "1"), ("990386", "1"), ("985763", "1"),
        ]

    def test_history_ends_the_month_before(self):
        assert history_last_month(date(2026, 11, 9), None) == "2026-10"

    def test_history_is_capped_where_the_extract_ends(self):
        assert history_last_month(date(2026, 11, 9), "2026-03") == "2026-03"
        assert history_last_month(date(2026, 2, 9), "2026-03") == "2026-01"


# --- stock and open PO on the day -----------------------------------------------------


class TestAsOf:
    def test_stock_is_today_less_what_moved_since(self):
        moves = [StockMove(date(2026, 6, 10), Decimal(-3), "261"), StockMove(date(2026, 6, 20), Decimal(-4), "261"),
                 StockMove(date(2026, 7, 1), Decimal(10), "EKBE")]
        assert stock_as_of(Decimal(8), moves, RAISED) == (Decimal(2), False, False)

    def test_stock_rebuilt_below_zero_is_zero_and_flagged(self):
        assert stock_as_of(Decimal(1), [StockMove(RAISED, Decimal(5), "101")], RAISED) == (Decimal(0), True, False)

    def test_a_stock_type_move_after_the_day_is_flagged(self):
        assert stock_as_of(Decimal(5), [StockMove(RAISED, Decimal(0), "343")], RAISED)[2] is True

    def test_line_date_prefers_the_lines_own_date(self):
        assert line_created_on(date(2026, 6, 1), date(2026, 1, 1), date(2026, 5, 1)) == date(2026, 6, 1)

    def test_line_date_is_the_later_of_order_and_requisition(self):
        assert line_created_on(None, date(2026, 5, 2), date(2026, 10, 22)) == date(2026, 10, 22)
        assert line_created_on(None, date(2026, 5, 2), None) == date(2026, 5, 2)
        assert line_created_on(None, None, None) is None

    def test_a_line_added_to_an_old_order_after_the_day_is_not_supply(self):
        # Order from May; the line came from a requisition dated after the day
        # (the 2061710/1 case: dated by the header alone it counted).
        late = PoLine("4100110190", "2090", line_created_on(None, date(2026, 5, 2), date(2026, 6, 20)),
                      Decimal(8), PoState.OPEN)
        early = PoLine("4100110190", "10", line_created_on(None, date(2026, 5, 2), None), Decimal(5), PoState.OPEN,
                       [(date(2026, 5, 20), Decimal(2))])
        assert open_po_as_of([late, early], RAISED) == (Decimal(3), 1)

    def test_open_po_reduces_the_suggestion(self):
        po = PoLine("4100000001", "10", date(2026, 5, 1), Decimal(5), PoState.OPEN)
        row = sized(SMOOTH, stock=2, window=3, open_po_lines=[po])
        assert row["open_po_on_day"] == Decimal(5)
        assert row["suggested"] == 12 - 5


# --- the step after detection --------------------------------------------------------


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[NonAiSuggestionRecord.__table__])
    with Session(engine) as session:
        yield session


@pytest.fixture
def wired(monkeypatch):
    """The reads replaced: two Non-AI items in RESB, one detection knows of but RESB does not."""
    runner._UNSIZABLE.clear()
    keys = [("2061800", "1"), ("2061801", "1"), ("2061899", "1")]
    lines = {
        keys[0]: Line("2061800", "1", "5000061849", "1300", RAISED, BY_WINDOW[3], Decimal(40), "EA"),
        keys[1]: Line("2061801", "1", "5000021468", "1300", RAISED, BY_WINDOW[3], Decimal(30), "EA"),
    }
    reads = {"lines": 0}

    def reservation_lines(_db, wanted):
        reads["lines"] += 1
        return {k: v for k, v in lines.items() if k in set(wanted)}

    monkeypatch.setattr(sources, "non_ai_keys", lambda _db: keys)
    monkeypatch.setattr(sources, "reservation_lines", reservation_lines)
    monkeypatch.setattr(sources, "day_inputs", lambda _db, pairs, **_kw: {p: DayInputs(current_stock=Decimal(2)) for p in pairs})
    monkeypatch.setattr(runner, "unit_price", lambda _db, m, p: PRICE)
    months = {
        ("5000061849", "1300"): SMOOTH,
        ("5000021468", "1300"): LUMPY,
    }
    snapshot = SimpleNamespace(
        reference_date=date(2026, 12, 1),
        monthly_consumption={
            key: tuple(MonthlyConsumption(month=m.month, issued_quantity=Decimal(m.quantity), issue_count=1,
                                          received_quantity=Decimal(0))
                       for m in series(values))
            for key, values in months.items()
        },
    )
    return snapshot, reads


def test_sizes_each_new_item_once(db, wired):
    snapshot, reads = wired
    first = runner.refresh(db, snapshot)
    db.commit()
    assert (first.candidates, first.to_size, first.sized, first.not_in_resb) == (3, 3, 2, 1)
    row = store.one(db, ("2061800", "1"))
    assert (row.suggested, row.outcome, row.saving_value) == (12, compute.AI_LOWER, Decimal("35000.00"))
    assert store.one(db, ("2061801", "1")).outcome == compute.GUIDE_ONLY

    again = runner.refresh(db, snapshot)
    assert (again.to_size, again.sized) == (1, 0)  # only the unsizable one is left, and it is skipped
    assert reads["lines"] == 1


def test_a_new_rule_sizes_them_again(db, wired, monkeypatch):
    snapshot, _ = wired
    runner.refresh(db, snapshot)
    db.commit()
    monkeypatch.setattr(compute, "RULE_DATE", "2027-01-01")
    result = runner.refresh(db, snapshot)
    db.commit()
    assert result.sized == 2
    assert db.query(NonAiSuggestionRecord).count() == 2
    assert {r.rule_version for r in db.query(NonAiSuggestionRecord)} == {"pattern-2027-01-01/L0.9/H24"}


def test_batch_limit_leaves_the_rest_for_the_next_run(db, wired):
    snapshot, _ = wired
    result = runner.refresh(db, snapshot, limit=1)
    assert (result.sized + result.not_in_resb, result.remaining) == (1, 2)


def test_card_totals(db, wired):
    snapshot, _ = wired
    runner.refresh(db, snapshot)
    db.commit()
    t = store.totals(db)
    assert (t.lines, t.ai_lower, t.guide_only) == (2, 1, 1)
    assert t.saving_value == Decimal("35000.00")
    assert t.saving_quantity == Decimal(28)
    assert store.keys(db, outcome=compute.AI_LOWER) == {("2061800", "1")}


# --- the API's helpers ---------------------------------------------------------------


def test_api_is_off_without_the_flag(db, wired, monkeypatch):
    from app.api.i13 import non_ai_suggestion as api
    from app.api.i13.reservation_ledger import ai_on_the_day_keys
    from app.core.config import get_settings

    snapshot, _ = wired
    runner.refresh(db, snapshot)
    db.commit()
    monkeypatch.setattr(get_settings(), "i13_non_ai_suggestion_enabled", False)
    assert api.non_ai_suggestion_summary(material=None, plant=None, db=db).enabled is False
    assert api.briefs_for(db, [("2061800", "1")]) == {}
    assert ai_on_the_day_keys(db, "any") == set()
    assert ai_on_the_day_keys(db, None) is None


def test_api_serves_the_stored_row(db, wired, monkeypatch):
    from app.api.i13 import non_ai_suggestion as api
    from app.api.i13.reservation_ledger import ai_on_the_day_keys
    from app.core.config import get_settings

    snapshot, _ = wired
    runner.refresh(db, snapshot)
    db.commit()
    monkeypatch.setattr(get_settings(), "i13_non_ai_suggestion_enabled", True)
    brief = api.briefs_for(db, [("2061800", "1")])[("2061800", "1")]
    assert (brief.suggested, brief.outcome) == (12, "AI lower")
    detail = api.non_ai_suggestion_detail("2061800", "1", db=db)
    assert len(detail.series) == 24
    assert detail.window_months == 3
    assert detail.reason.startswith("Last 24 months")
    totals = api.non_ai_suggestion_summary(material=None, plant=None, db=db)
    assert (totals.enabled, totals.lines, totals.ai_lower) == (True, 2, 1)
    assert ai_on_the_day_keys(db, "any") == {("2061800", "1"), ("2061801", "1")}
    assert ai_on_the_day_keys(db, "Guide only") == {("2061801", "1")}


# --- preview: read-only, history from the MSEG rows ---------------------------------------


def test_preview_builds_history_from_mseg_and_writes_a_csv(db, monkeypatch, tmp_path):
    import csv

    from app.initiatives.i13.non_ai_suggestion import preview

    runner._UNSIZABLE.clear()
    key = ("2061800", "1")
    issue_rows = []
    for month, qty in zip(series(SMOOTH), SMOOTH):
        if qty:
            y, m = map(int, month.month.split("-"))
            issue_rows.append({"Matnr": "5000061849", "Werks": "1300", "Bwart": "261", "Menge": Decimal(qty),
                               "BudatMkpf": date(y, m, 15), "Rsnum": "999", "Rspos": "1"})
    # Issued against the reservation itself after the day: 15 > the suggestion of 12.
    issue_rows.append({"Matnr": "5000061849", "Werks": "1300", "Bwart": "261", "Menge": Decimal(15),
                       "BudatMkpf": date(2026, 7, 1), "Rsnum": "2061800", "Rspos": "1"})
    monkeypatch.setattr(sources, "non_ai_keys", lambda _db: [key])
    monkeypatch.setattr(sources, "reservation_lines", lambda _db, keys: {
        key: Line("2061800", "1", "5000061849", "1300", RAISED, BY_WINDOW[3], Decimal(40), "EA")})
    # Stock movements are given separately (none here), so stock on the day is 2, as in the pinned example.
    monkeypatch.setattr(sources, "day_inputs", lambda _db, pairs, **_kw: {
        p: DayInputs(current_stock=Decimal(2), issue_rows=issue_rows) for p in pairs})
    monkeypatch.setattr(runner, "unit_price", lambda _db, m, p: PRICE)

    out = tmp_path / "preview.csv"
    assert preview.run(db, limit=None, out=out) == 0
    rows = list(csv.DictReader(out.open(encoding="utf-8-sig")))
    assert len(rows) == 1
    row = rows[0]
    assert (row["pattern"], row["suggested"], row["outcome"]) == ("SMOOTH", "12", "AI lower")
    assert row["window_months"] == "3"
    assert row["issued_so_far"] == "15"
    assert row["issued_more_than_suggested"] == "True"
    assert db.query(NonAiSuggestionRecord).count() == 0  # nothing stored


# --- MSEG is read only from the earliest date a line needs --------------------


def test_movements_from_is_a_month_before_the_earliest_history():
    early = Line("1", "1", "M", "1300", date(2026, 6, 15), None, Decimal(1), "EA")
    late = Line("2", "1", "M", "1300", date(2026, 11, 3), None, Decimal(1), "EA")
    undated = Line("3", "1", "M", "1300", None, None, Decimal(1), "EA")
    # Raised 15 Jun 2026: history Jun 2024 .. May 2026, so from 1 May 2024.
    assert runner.movements_from([late, undated, early], None, 24) == date(2024, 5, 1)
    # A cap ends the history earlier, and the start moves back with it.
    # Cap Mar 2026: history Apr 2024 .. Mar 2026, so from 1 Mar 2024.
    assert runner.movements_from([late], "2026-03", 24) == date(2024, 3, 1)
    # A one-month history still reaches back to the day itself or before.
    assert runner.movements_from([late], None, 1) == date(2026, 9, 1)
    assert runner.movements_from([undated], None, 24) is None


def test_mseg_read_is_bounded_and_po_lines_are_not(monkeypatch):
    seen: dict = {}

    def fetch(_db, sql, table, *_a, params=None):
        seen[table] = (sql, params)
        return []

    monkeypatch.setattr(sources, "_fetch_prefiltered", fetch)
    sources.day_inputs(None, {("M", "1300")}, since=date(2024, 5, 1))
    sql, params = seen["mseg"]
    assert "h.posting_date >= :since" in sql and params == {"since": "2024-05-01"}
    assert seen["ekpo"][1] is None

    sources.day_inputs(None, {("M", "1300")})
    assert ":since" not in seen["mseg"][0] and seen["mseg"][1] is None


# --- EBAN / EKBE / EKKO limited through EKPO's materials, in one query -------------


def test_requisitions_and_receipts_are_limited_through_ekpo_materials():
    from sqlalchemy import text as sql_text

    engine = create_engine("sqlite://")
    with Session(engine) as session:
        session.execute(sql_text('CREATE TABLE raw_ekpo ("EBELN" TEXT, "EBELP" TEXT, "MATNR" TEXT, "WERKS" TEXT, "BANFN" TEXT, "BNFPO" TEXT)'))
        session.execute(sql_text('CREATE TABLE raw_eban ("BANFN" TEXT, "BNFPO" TEXT, "BADAT" TEXT, "MATNR" TEXT)'))
        session.execute(sql_text('CREATE TABLE raw_ekbe ("EBELN" TEXT, "EBELP" TEXT, "BWART" TEXT, "MENGE" TEXT, "BUDAT" TEXT)'))
        eban = sources._restricted_by_ekpo(session, "eban", "purchase_requisition", "purchase_requisition", "raw_materials")
        ekbe = sources._restricted_by_ekpo(session, "ekbe", "purchasing_document", "purchasing_document", "raw_materials")
        assert 'WHERE "BANFN" IN (SELECT "BANFN" FROM raw_ekpo WHERE LTRIM(RTRIM("MATNR")) IN :raw_materials)' in eban
        assert 'WHERE "EBELN" IN (SELECT "EBELN" FROM raw_ekpo WHERE LTRIM(RTRIM("MATNR")) IN :raw_materials)' in ekbe
        # No raw EKKO: nothing to limit, the caller keeps the plain view.
        assert sources._restricted_by_ekpo(session, "ekko", "purchasing_document", "purchasing_document", "x") is None


def test_po_lines_keep_only_their_own_documents_and_fall_back_by_number(monkeypatch):
    ekpo = [{"purchasing_document": "4500000001", "item": "10", "material": "M", "plant": "1300",
             "order_quantity": "5", "delivery_completed": "", "deletion_indicator": "", "creation_date": "2026-01-10",
             "purchase_requisition": "1000000001", "item_of_requisition": "10"},
            {"purchasing_document": "5500000001", "item": "10", "material": "M", "plant": "1300",
             "order_quantity": "7", "delivery_completed": "", "deletion_indicator": "", "creation_date": "2026-01-10",
             "purchase_requisition": "", "item_of_requisition": ""}]
    # EKKO is read on its own and matched by PO number; 5500000001 is a contract.
    ekko = [{"purchasing_document": "4500000001", "purchasing_doc_type": "NB", "created_on": "2026-01-09"},
            {"purchasing_document": "5500000001", "purchasing_doc_type": "MK", "created_on": "2026-01-09"},
            {"purchasing_document": "4599999999", "purchasing_doc_type": "MK", "created_on": "2026-01-09"}]
    receipts = [
        {"purchasing_document": "4500000001", "item": "10", "movement_type": "101", "quantity": "2",
         "debit_credit_ind": "S", "posting_date": "2026-02-01"},
        # Another plant's PO for the same material: read with it, never counted here.
        {"purchasing_document": "4599999999", "item": "10", "movement_type": "101", "quantity": "9",
         "debit_credit_ind": "S", "posting_date": "2026-02-01"},
    ]
    by_number: list = []

    def prefiltered(_db, _sql, table, *_a, params=None):
        by_number.append(table)
        return ekpo if table == "ekpo" else []

    monkeypatch.setattr(sources, "_fetch_prefiltered", prefiltered)
    via_ekpo = {"ekbe": receipts, "ekko": ekko}
    monkeypatch.setattr(sources, "_fetch_via_ekpo", lambda _db, _sql, table, *_a: via_ekpo.get(table))
    monkeypatch.setattr(sources, "get_settings", lambda: SimpleNamespace(
        i13_non_order_doc_type_set={"MK"}, i13_open_po_respect_closed=True))
    lines, _ = sources._po_lines(None, ["M"])
    order, contract = lines[("M", "1300")]
    assert [qty for _, qty in order.receipts] == [Decimal(2)]
    assert (order.state, contract.state) == (PoState.OPEN, PoState.NOT_AN_ORDER)
    assert by_number == ["ekpo", "eban"]  # EBAN fell back to the read by number; EKBE did not
