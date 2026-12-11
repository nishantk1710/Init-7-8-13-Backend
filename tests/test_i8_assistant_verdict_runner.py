"""The two phases: capture the shelf, judge once there is a price.

Against sqlite in memory, never the local copy of production -- the DB suites
that build snapshots DROP the raw tables, which emptied this machine once
already (8-Dec-2026).

The paths that matter most have no data behind them yet. On the 2-Dec-2026
export only five lines fall on or after the cutover and all five are new
purchases, so every repair path below -- waiting for a price, carrying the
first sitting's findings forward, giving up on a price that never comes -- is
covered here or it is covered nowhere.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.initiatives.i8.assistant_verdict import runner, store
from app.initiatives.i8.assistant_verdict.rules import (
    DEARER_THAN_NEW,
    NO_CONCERN,
    QUESTIONED,
    STOCK_COVERED,
    Finding,
)
from app.initiatives.i8.config import I8Settings
from app.initiatives.i8.register import NEW_PURCHASE, REPAIR
from app.models.i8_assistant_verdict import (
    STATUS_AWAITING_PRICE,
    STATUS_JUDGED,
    AssistantVerdictRecord as R,
)

D = Decimal


@pytest.fixture
def db():
    engine = create_engine("sqlite://", future=True)
    R.__table__.create(bind=engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as session:
        yield session


def cfg(**over) -> I8Settings:
    base = dict(
        _env_file=None,
        assistant_verdict_enabled=True,
        assistant_verdict_cutover=date(2026, 12, 1),
        assistant_verdict_price_wait_days=60,
        assistant_verdict_batch=300,
    )
    base.update(over)
    return I8Settings(**base)


def stored(
    db,
    *,
    line_type: str = REPAIR,
    raised_on: date = date(2026, 12, 1),
    status: str = STATUS_AWAITING_PRICE,
    findings_json: str | None = None,
    **over,
) -> R:
    fields = dict(
        requisition="1000000001",
        requisition_item="10",
        material="8000000001",
        plant="1300",
        line_type=line_type,
        raised_on=raised_on,
        raised_on_basis="EBAN_BADAT",
        quantity=D("1"),
        capture_kind="Captured",
        stock_on_day=D("0"),
        open_po_on_day=D("0"),
        open_po_all=D("0"),
        open_po_lines=0,
        po_dating_known=True,
        status=status,
        findings_json=findings_json,
    )
    fields.update(over)
    row = R(**fields)
    db.add(row)
    db.flush()
    return row


class TestTheTableRemembersOneLineOnce:
    def test_a_captured_key_is_reported_with_its_rule_version(self, db) -> None:
        stored(db, status=STATUS_JUDGED, rule_version="verdict-x/5")
        assert store.captured_keys(db) == {("1000000001", "10"): "verdict-x/5"}

    def test_a_row_still_waiting_reports_an_empty_version(self, db) -> None:
        stored(db)
        assert store.captured_keys(db) == {("1000000001", "10"): ""}

    def test_reading_by_key_returns_the_findings_parsed(self, db) -> None:
        stored(
            db,
            status=STATUS_JUDGED,
            rule_codes="STOCK_COVERED",
            findings_json='[{"code":"STOCK_COVERED","headline":"h","detail":"d","evidence":["e"]}]',
        )
        got = store.read(db, [("1000000001", "10")])[("1000000001", "10")]
        assert got.rule_codes == ("STOCK_COVERED",)
        assert got.findings[0]["headline"] == "h"

    def test_a_key_nobody_captured_is_simply_absent(self, db) -> None:
        assert store.read(db, [("9999999999", "10")]) == {}


class TestARuleChangeSendsVerdictsBackToTheQueue:
    def test_a_row_judged_with_an_old_rule_is_requeued(self, db) -> None:
        row = stored(db, status=STATUS_JUDGED, rule_version="verdict-OLD/5", outcome=NO_CONCERN)
        assert store.forget(db, "verdict-NEW/5") == 1
        assert row.status == STATUS_AWAITING_PRICE
        assert row.outcome is None

    def test_a_row_judged_with_the_current_rule_is_left_alone(self, db) -> None:
        row = stored(db, status=STATUS_JUDGED, rule_version="verdict-NEW/5", outcome=NO_CONCERN)
        assert store.forget(db, "verdict-NEW/5") == 0
        assert row.status == STATUS_JUDGED

    def test_the_captured_shelf_survives_a_rule_change(self, db) -> None:
        """The verdict is an opinion and can be redone. What the plant held
        that day is a record and must not be touched."""
        row = stored(
            db, status=STATUS_JUDGED, rule_version="old", stock_on_day=D("7"),
            open_po_on_day=D("3"),
        )
        store.forget(db, "new")
        assert (row.stock_on_day, row.open_po_on_day) == (D("7"), D("3"))
        assert row.capture_kind == "Captured"


class TestWhoWaitsForAPrice:
    def test_only_a_repair_waits(self) -> None:
        from app.initiatives.i8.assistant_verdict.rules import LineFacts

        def facts(line_type):
            return LineFacts(
                key="PR-1-10", line_type=line_type, material="8000000001", plant="1300",
                day=date(2026, 12, 1), day_basis="EBAN_BADAT", quantity=D("1"),
                session_id=None, usable_stock_on_day=D("0"), stock_is_floor=False,
                stock_condition_unknown=False, stock_type_move_after=False,
                reorder_point=None, open_po_on_day=D("0"), open_po_lines=0,
                open_po_all=D("0"), po_dating_known=True, line_value=None,
                new_price=None, peers=(),
            )

        assert runner._needs_a_price(facts(REPAIR)) is True
        assert runner._needs_a_price(facts(NEW_PURCHASE)) is False


class TestJudgingOnceThePriceArrives:
    def test_a_repair_with_no_price_and_time_left_keeps_waiting(self, db, monkeypatch) -> None:
        row = stored(db, raised_on=date(2026, 12, 1))
        monkeypatch.setattr(runner, "load_inputs", lambda *a, **k: _no_inputs())
        runner.judge_waiting(db, cfg(), today=date(2026, 12, 8))
        assert row.status == STATUS_AWAITING_PRICE

    def test_a_repair_whose_wait_ran_out_is_judged_without_a_price(self, db, monkeypatch) -> None:
        """97% of repair requisitions do get an order. This is the other 3%,
        which would otherwise wait for ever."""
        row = stored(db, raised_on=date(2026, 1, 1))
        monkeypatch.setattr(runner, "load_inputs", lambda *a, **k: _no_inputs())
        totals = runner.judge_waiting(db, cfg(), today=date(2026, 12, 8))
        assert row.status == STATUS_JUDGED
        assert row.price_checked is False
        assert totals.judged_without_price == 1

    def test_a_dear_repair_is_questioned_when_the_price_lands(self, db, monkeypatch) -> None:
        row = stored(db, raised_on=date(2026, 12, 1))
        monkeypatch.setattr(
            runner, "load_inputs",
            lambda *a, **k: _inputs_with_price(netpr="1500", peinh="1", new_price="1000"),
        )
        runner.judge_waiting(db, cfg(), today=date(2026, 12, 8))
        assert row.status == STATUS_JUDGED
        assert row.price_checked is True
        assert row.outcome == QUESTIONED
        assert DEARER_THAN_NEW in (row.rule_codes or "")

    def test_a_cheap_repair_passes_when_the_price_lands(self, db, monkeypatch) -> None:
        row = stored(db, raised_on=date(2026, 12, 1))
        monkeypatch.setattr(
            runner, "load_inputs",
            lambda *a, **k: _inputs_with_price(netpr="400", peinh="1", new_price="1000"),
        )
        runner.judge_waiting(db, cfg(), today=date(2026, 12, 8))
        assert row.outcome == NO_CONCERN

    def test_the_first_sittings_findings_travel_forward(self, db, monkeypatch) -> None:
        """The lines in flight beside this one are long settled by the time a
        price arrives. What was seen then has to be carried, not re-derived."""
        row = stored(
            db,
            raised_on=date(2026, 12, 1),
            findings_json=(
                '[{"code":"STOCK_COVERED","headline":"There were enough on the shelf that day",'
                '"detail":"d","evidence":["PR-x"]}]'
            ),
        )
        monkeypatch.setattr(
            runner, "load_inputs",
            lambda *a, **k: _inputs_with_price(netpr="1500", peinh="1", new_price="1000"),
        )
        runner.judge_waiting(db, cfg(), today=date(2026, 12, 8))
        codes = (row.rule_codes or "").split("|")
        assert STOCK_COVERED in codes, "the capture sitting's finding was lost"
        assert DEARER_THAN_NEW in codes, "the price sitting's finding is missing"

    def test_a_requeued_new_purchase_is_not_held_for_a_price(self, db, monkeypatch) -> None:
        """No new-purchase rule reads a price, so none of them waits for one.

        The gate used to apply to every row in the queue, and a rule bump puts
        new purchases in it -- 60 of them sat at "Awaiting price" on the
        production copy for a figure that would never have been read, until
        the 60-day wait timed them out (9-Dec-2026).
        """
        row = stored(db, raised_on=date(2026, 12, 1), line_type=NEW_PURCHASE)
        row.status = "AWAITING_PRICE"
        row.outcome = None
        db.flush()
        monkeypatch.setattr(runner, "load_inputs", lambda *a, **k: _no_inputs())

        runner.judge_waiting(db, cfg(), today=date(2026, 12, 10))

        assert row.status == "JUDGED", "a new purchase was held back for a price"

    def test_a_rejudged_row_keeps_its_working(self, db, monkeypatch) -> None:
        """Both write paths store the same shape.

        They did not until 9-Dec-2026: the runner's copy gained the findings'
        ``table`` of documents and ``store.judge``'s did not, so every row
        written through the price sitting lost its working without a word.
        Caught on the production copy after a re-judge wrote 3,005 rows.
        """
        from app.initiatives.i8.assistant_verdict import store
        from app.initiatives.i8.assistant_verdict.rules import EvidenceTable

        finding = Finding(
            code=STOCK_COVERED, headline="h", detail="d", evidence=("e",),
            table=EvidenceTable(columns=("A",), rows=(("1",),), total="t", note=None),
        )
        stored = store.findings_json((finding,))

        assert stored is not None
        assert '"table"' in stored, "the working was dropped on the way into the row"
        import json as _json
        assert _json.loads(stored)[0]["table"]["total"] == "t"

    def test_a_carried_finding_is_not_recorded_twice(self, db, monkeypatch) -> None:
        row = stored(
            db,
            raised_on=date(2026, 12, 1),
            findings_json=(
                '[{"code":"DEARER_THAN_NEW","headline":"h","detail":"d","evidence":[]}]'
            ),
        )
        monkeypatch.setattr(
            runner, "load_inputs",
            lambda *a, **k: _inputs_with_price(netpr="1500", peinh="1", new_price="1000"),
        )
        runner.judge_waiting(db, cfg(), today=date(2026, 12, 8))
        assert (row.rule_codes or "").split("|").count(DEARER_THAN_NEW) == 1


class TestTheRuleVersionMovesWithTheRules:
    def test_it_names_the_date_and_the_rule_count(self) -> None:
        from app.initiatives.i8.assistant_verdict.rules import RULE_CODES

        assert runner.rule_version() == f"verdict-{runner.RULE_DATE}/{len(RULE_CODES)}"

    def test_adding_a_rule_changes_it(self, monkeypatch) -> None:
        """So stored verdicts are judged again rather than quietly disagreeing
        with the code that produced them."""
        before = runner.rule_version()
        monkeypatch.setattr(runner, "RULE_CODES", ("A", "B", "C", "D", "E", "F"))
        assert runner.rule_version() != before


class TestTheCheapGateInFrontOfTheExpensiveRun:
    """``run`` is called after every delta, once an hour, for ever. The reads
    behind a capture take about two minutes, so the usual answer -- nothing to
    do -- has to cost almost nothing. Measured on the local copy: 277s before
    this gate, 5s after."""

    def test_nothing_waiting_means_the_reads_never_happen(self, db, monkeypatch) -> None:
        def explode(*a, **k):  # pragma: no cover -- the point is that it is not called
            raise AssertionError("load_inputs ran when there was nothing to do")

        monkeypatch.setattr(runner, "load_inputs", explode)
        monkeypatch.setattr(store, "pending", lambda *a, **k: (0, 0))
        assert runner.run(db, cfg(), today=date(2026, 12, 9)) == runner.RunTotals()

    def test_a_line_to_capture_opens_the_gate(self, db, monkeypatch) -> None:
        monkeypatch.setattr(store, "pending", lambda *a, **k: (1, 0))
        monkeypatch.setattr(runner, "load_inputs", lambda *a, **k: _no_inputs())
        monkeypatch.setattr(runner, "build_facts", lambda *a, **k: [])
        runner.run(db, cfg(), today=date(2026, 12, 9))  # does not raise: the reads ran

    def test_the_reads_are_paid_for_once_not_twice(self, db, monkeypatch) -> None:
        """Both phases want the same five passes. Loading them per phase was
        the other half of the 277 seconds."""
        calls = []
        monkeypatch.setattr(store, "pending", lambda *a, **k: (1, 1))
        monkeypatch.setattr(runner, "load_inputs", lambda *a, **k: (calls.append(1), _no_inputs())[1])
        monkeypatch.setattr(runner, "build_facts", lambda *a, **k: [])
        runner.run(db, cfg(), today=date(2026, 12, 9))
        assert len(calls) == 1, f"load_inputs ran {len(calls)} times"

    def test_a_rule_change_opens_the_gate_on_its_own(self, db, monkeypatch) -> None:
        """Rows sent back to the queue have to be judged again even when
        nothing new has arrived."""
        stored(db, status=STATUS_JUDGED, rule_version="verdict-OLD/5")
        monkeypatch.setattr(store, "pending", lambda *a, **k: (0, 0))
        monkeypatch.setattr(runner, "load_inputs", lambda *a, **k: _no_inputs())
        monkeypatch.setattr(runner, "build_facts", lambda *a, **k: [])
        assert runner.run(db, cfg(), today=date(2026, 12, 9)).requeued == 1


class TestTheSwitchIsOff:
    def test_the_setting_defaults_to_off(self) -> None:
        assert I8Settings(_env_file=None).assistant_verdict_enabled is False

    def test_the_cutover_defaults_to_the_start_of_2024(self) -> None:
        """Measured, not picked (9-Dec-2026). The rewind produced a figure on
        98% of 2026 lines and 93% of 2025 but 47% of 2018, and 2018-2023
        together carry 23 questioned lines against 41 from 2024 on."""
        assert I8Settings(_env_file=None).assistant_verdict_cutover == date(2024, 1, 1)

    def test_run_does_nothing_at_all_while_it_is_off(self, db) -> None:
        totals = runner.run(db, cfg(assistant_verdict_enabled=False))
        assert totals == runner.RunTotals()


# --- doubles ---------------------------------------------------------------


class _Inputs:
    def __init__(self, lines=(), new_price=None):
        self.lines = list(lines)
        self.new_price = new_price or {}
        self.moves = {}
        self.po_lines = {}
        self.po_index = {}
        self.first_receipt = {}
        self.promised = {}
        self.stock = {}
        self.usable = {}
        self.damaged = {}
        self.condition_known = set()
        self.reorder_point = {}


def _no_inputs() -> _Inputs:
    return _Inputs()


def _inputs_with_price(*, netpr: str, peinh: str, new_price: str) -> _Inputs:
    return _Inputs(
        lines=[{"banfn": "1000000001", "bnfpo": "10", "netpr": D(netpr), "peinh": D(peinh)}],
        new_price={("8000000001", "1300"): D(new_price)},
    )
