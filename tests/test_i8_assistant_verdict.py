"""The rewind, and the rules that read it.

No database: :mod:`app.initiatives.i8.assistant_verdict.asof` and ``.rules``
are pure by design, which is why the rules can be argued about here instead of
in a CSV. The reads in ``.sources`` need one and are exercised by running the
preview.

The tests that matter most are the ones asserting a rule does NOT fire. A
verdict names somebody's decision, so a rule that fires on a correct decision
costs more than one that misses -- the three cases the signals module refuses
to flag are each pinned below.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.initiatives.i8.assistant_verdict import asof, rules
from app.initiatives.i8.register import NEW_PURCHASE, REPAIR

D = Decimal


def move(day: str, qty: str, mvt: str = "261") -> asof.StockMove:
    return asof.StockMove(posted=date.fromisoformat(day), quantity=D(qty), movement_type=mvt)


def po(
    *,
    created: str | None = "2026-01-01",
    ordered: str = "10",
    state: asof.PoState = asof.PoState.OPEN,
    receipts: list[tuple[str, str]] | None = None,
    promised: str | None = "2026-06-01",
    number: str = "4500000001",
    item: str = "10",
) -> asof.PoLine:
    return asof.PoLine(
        po_number=number,
        po_item=item,
        created_on=date.fromisoformat(created) if created else None,
        ordered=D(ordered),
        state=state,
        receipts=[(date.fromisoformat(d), D(q)) for d, q in (receipts or [])],
        promised=date.fromisoformat(promised) if promised else None,
    )


class TestStockIsRewoundOffTodaysBalance:
    def test_movements_since_the_day_come_back_off(self) -> None:
        # 5 on the shelf now; 3 were issued since, so there were 8 that morning.
        stock, floor, _ = asof.stock_as_of(D("5"), [move("2026-03-01", "-3")], date(2026, 1, 1))
        assert (stock, floor) == (D("8"), False)

    def test_a_movement_on_the_day_itself_counts_as_after_it(self) -> None:
        """The decision was taken in the morning; a posting that day came later."""
        stock, _, _ = asof.stock_as_of(D("5"), [move("2026-01-01", "-3")], date(2026, 1, 1))
        assert stock == D("8")

    def test_movements_before_the_day_are_left_alone(self) -> None:
        stock, _, _ = asof.stock_as_of(D("5"), [move("2025-12-31", "-3")], date(2026, 1, 1))
        assert stock == D("5")

    def test_running_out_of_movements_floors_at_zero_and_says_so(self) -> None:
        """MSEG does not reach back for ever. A negative is the extract ending,
        not a plant that owed units, and the flag is what the rules read."""
        stock, floor, _ = asof.stock_as_of(D("1"), [move("2026-03-01", "9")], date(2026, 1, 1))
        assert (stock, floor) == (D("0"), True)

    def test_a_stock_type_move_since_is_reported(self) -> None:
        _, _, type_move = asof.stock_as_of(D("5"), [move("2026-03-01", "-3", "321")], date(2026, 1, 1))
        assert type_move is True

    def test_nothing_known_at_all_stays_unknown_rather_than_zero(self) -> None:
        assert asof.stock_as_of(None, [], date(2026, 1, 1)) == (None, False, False)


class TestAPoLineIsDatedByTheLineNotTheOrder:
    def test_the_lines_own_date_wins(self) -> None:
        assert asof.line_created_on(date(2026, 5, 1), date(2024, 1, 1), date(2024, 1, 1)) == date(2026, 5, 1)

    def test_without_one_the_later_of_order_and_requisition_wins(self) -> None:
        """I13 traced a false saving to taking the order's date alone: a line
        added months later to an old order counted as supply that did not exist."""
        assert asof.line_created_on(None, date(2024, 1, 1), date(2026, 5, 1)) == date(2026, 5, 1)

    def test_nothing_at_all_leaves_it_undated(self) -> None:
        assert asof.line_created_on(None, None, None) is None


class TestOpenSupplyOnAPastDay:
    def test_an_open_line_created_before_the_day_counts(self) -> None:
        assert asof.open_po_as_of([po(created="2025-01-01")], date(2026, 1, 1)) == (D("10"), 1)

    def test_a_line_created_on_or_after_the_day_did_not_exist_yet(self) -> None:
        assert asof.open_po_as_of([po(created="2026-01-01")], date(2026, 1, 1)) == (D("0"), 0)

    def test_an_undated_line_is_left_out_rather_than_assumed(self) -> None:
        assert asof.open_po_as_of([po(created=None)], date(2026, 1, 1)) == (D("0"), 0)

    def test_a_contract_or_rfq_is_never_supply(self) -> None:
        line = po(created="2025-01-01", state=asof.PoState.NOT_AN_ORDER)
        assert asof.open_po_as_of([line], date(2026, 1, 1)) == (D("0"), 0)

    def test_what_arrived_before_the_day_is_already_off_the_order(self) -> None:
        line = po(created="2025-01-01", ordered="10", receipts=[("2025-06-01", "4")])
        assert asof.open_po_as_of([line], date(2026, 1, 1)) == (D("6"), 1)

    def test_a_line_closed_since_counts_only_what_it_went_on_to_receive(self) -> None:
        """SAP records that a line is closed, never when. The rest was never
        coming, so crediting the full order would invent supply."""
        line = po(created="2025-01-01", ordered="10", state=asof.PoState.CLOSED,
                  receipts=[("2026-06-01", "3")])
        assert asof.open_po_as_of([line], date(2026, 1, 1)) == (D("3"), 1)


class TestSupplyYouCouldActuallyRelyOn:
    def test_an_order_still_inside_its_promised_date_counts(self) -> None:
        line = po(created="2025-01-01", promised="2026-06-01")
        assert asof.dependable_po_as_of([line], date(2026, 1, 1)) == (D("10"), 1)

    def test_an_order_already_past_its_promised_date_does_not(self) -> None:
        """The signals module's lesson, applied to purchases as well as repairs:
        of 44 open repair lines, 21 were overdue -- supply that is late is a
        problem, not a reason to criticise somebody for ordering more."""
        line = po(created="2025-01-01", promised="2025-06-01")
        assert asof.dependable_po_as_of([line], date(2026, 1, 1)) == (D("0"), 0)

    def test_an_order_nobody_promised_a_date_for_does_not_either(self) -> None:
        line = po(created="2025-01-01", promised=None)
        assert asof.dependable_po_as_of([line], date(2026, 1, 1)) == (D("0"), 0)

    def test_it_is_never_more_than_everything_left_open(self) -> None:
        lines = [po(created="2025-01-01", promised="2026-06-01"),
                 po(created="2025-01-01", promised="2025-06-01", number="4500000002")]
        dependable, _ = asof.dependable_po_as_of(lines, date(2026, 1, 1))
        everything, _ = asof.open_po_as_of(lines, date(2026, 1, 1))
        assert dependable < everything


class TestTheWorkingIsReadableByABuyer:
    def test_each_line_says_why_it_counted_or_did_not(self) -> None:
        out = asof.po_contributions(
            [
                po(created="2026-06-01", number="A"),
                po(created=None, number="B"),
                po(created="2025-01-01", state=asof.PoState.NOT_AN_ORDER, number="C"),
            ],
            date(2026, 1, 1),
        )
        notes = {c.po_number: c.note for c in out}
        assert notes["A"] == "Created on or after the day"
        assert notes["B"] == "No creation date: left out"
        assert notes["C"] == "Contract or RFQ: never open supply"
        assert all(c.counted == D("0") for c in out)

    def test_a_late_line_says_it_was_late_and_counts_nothing(self) -> None:
        """The reader's first question about a line that did not count is
        "why not", and "late" is an answer they can check against SAP."""
        [out] = asof.po_contributions(
            [po(created="2025-01-01", promised="2025-06-01")], date(2026, 1, 1)
        )

        assert out.counted == D("0")
        assert out.note == "Promised 2025-06-01, so already late that day: a problem, not supply"
        assert out.promised == date(2025, 6, 1)

    def test_an_undated_line_says_so_and_counts_nothing(self) -> None:
        [out] = asof.po_contributions([po(created="2025-01-01", promised=None)], date(2026, 1, 1))

        assert out.counted == D("0")
        assert out.note == "No date ever promised: not supply to rely on"

    def test_a_line_already_received_says_that_rather_than_its_date(self) -> None:
        """Receipts are tested before dates: a line that had already arrived
        did not count because it arrived, which is what its reader needs
        told -- not that it was also late."""
        [out] = asof.po_contributions(
            [po(created="2025-01-01", promised="2025-06-01", receipts=[("2025-02-01", "10")])],
            date(2026, 1, 1),
        )

        assert out.note == "Fully received before the day"

    def test_the_working_adds_up_to_the_figure_the_rule_fired_on(self) -> None:
        """THE point of this working. The rule's headline quotes
        ``dependable_po_as_of``; the table under it is this. A reader who adds
        the column up and gets a different number stops believing the headline.

        These two drifted apart once already: the late and undated tests were
        added to the rule after the 19-Nov-2026 prod analysis and never reached
        the working, which went on explaining the looser figure.
        """
        day = date(2026, 1, 1)
        lines = [
            po(created="2025-01-01", promised="2026-06-01", number="4500000001"),
            po(created="2025-01-01", promised="2025-06-01", number="4500000002"),  # late
            po(created="2025-01-01", promised=None, number="4500000003"),  # undated
            po(created="2026-06-01", promised="2026-09-01", number="4500000004"),  # not yet
            po(created="2025-01-01", promised="2026-06-01", number="4500000005",
               receipts=[("2025-02-01", "10")]),  # already in
        ]

        quantity, line_count = asof.dependable_po_as_of(lines, day)
        working = asof.po_contributions(lines, day)

        assert sum((c.counted for c in working), D("0")) == quantity
        assert len([c for c in working if c.counted > 0]) == line_count
        assert quantity > 0, "a test where nothing counted would prove nothing"

    def test_every_line_of_the_part_is_listed_even_when_it_counted_nothing(self) -> None:
        """So the table can say "3 others were open but did not count" rather
        than silently dropping them."""
        lines = [po(number="4500000001"), po(created=None, number="4500000002")]
        assert len(asof.po_contributions(lines, date(2026, 1, 1))) == 2


# --- the rules -------------------------------------------------------------


def facts(**over) -> rules.LineFacts:
    base = dict(
        key="PR-1000000001-10",
        line_type=NEW_PURCHASE,
        material="8000000001",
        plant="1300",
        day=date(2026, 1, 1),
        day_basis="EBAN_BADAT",
        quantity=D("2"),
        session_id=None,
        usable_stock_on_day=D("0"),
        stock_is_floor=False,
        stock_condition_unknown=False,
        stock_type_move_after=False,
        reorder_point=None,
        open_po_on_day=D("0"),
        open_po_lines=0,
        open_po_all=D("0"),
        po_dating_known=True,
        line_value=None,
        new_price=None,
        peers=(),
    )
    base.update(over)
    return rules.LineFacts(**base)


def peer(**over) -> rules.PeerLine:
    base = dict(
        key="PR-1000000002-10",
        line_type=REPAIR,
        raised_on=date(2025, 6, 1),
        ordered_on=date(2025, 7, 1),
        due_date=date(2026, 6, 1),
        received_on=None,
        quantity=D("1"),
    )
    base.update(over)
    return rules.PeerLine(**base)


class TestWhatTheOutcomeSays:
    def test_a_line_raised_through_the_assistant_is_not_second_guessed(self) -> None:
        verdict = rules.judge(facts(session_id="ABC123XYZ9", usable_stock_on_day=D("99")))
        assert verdict.outcome == rules.VIA_ASSISTANT
        assert verdict.findings == ()

    def test_a_line_with_no_date_cannot_be_judged(self) -> None:
        assert rules.judge(facts(day=None)).outcome == rules.CANNOT_TELL

    def test_a_rewind_that_hit_the_floor_cannot_be_judged(self) -> None:
        assert rules.judge(facts(stock_is_floor=True)).outcome == rules.CANNOT_TELL

    def test_a_missing_reorder_point_is_not_a_blind_spot(self) -> None:
        """Most of the series is planned by MRP rather than to a reorder point.
        Calling those unjudgeable would put CANNOT_TELL on nine lines in ten."""
        assert rules.judge(facts(reorder_point=None)).outcome == rules.NO_CONCERN

    def test_nothing_against_it_says_so_plainly(self) -> None:
        verdict = rules.judge(facts())
        assert verdict.outcome == rules.NO_CONCERN
        assert verdict.codes == ()


class TestBuyingNewWhileTheShelfHadSome:
    def test_it_fires_when_the_shelf_could_cover_it_and_hold_the_reorder_point(self) -> None:
        verdict = rules.judge(
            facts(usable_stock_on_day=D("10"), quantity=D("2"), reorder_point=D("5"))
        )
        assert verdict.outcome == rules.QUESTIONED
        assert rules.STOCK_COVERED in verdict.codes

    def test_it_does_not_fire_when_issuing_would_breach_the_reorder_point(self) -> None:
        """Buying to keep the level covered is the buyer doing their job."""
        verdict = rules.judge(
            facts(usable_stock_on_day=D("6"), quantity=D("2"), reorder_point=D("5"))
        )
        assert rules.STOCK_COVERED not in verdict.codes

    def test_it_never_fires_without_a_reorder_point_to_hold(self) -> None:
        verdict = rules.judge(
            facts(usable_stock_on_day=D("99"), quantity=D("2"), reorder_point=None)
        )
        assert rules.STOCK_COVERED not in verdict.codes

    def test_it_never_fires_on_a_floored_rewind(self) -> None:
        verdict = rules.judge(
            facts(usable_stock_on_day=D("99"), reorder_point=D("1"), stock_is_floor=True)
        )
        assert rules.STOCK_COVERED not in verdict.codes

    def test_it_stands_down_when_damaged_units_cannot_be_told_apart(self) -> None:
        verdict = rules.judge(
            facts(usable_stock_on_day=D("99"), reorder_point=D("1"), stock_condition_unknown=True)
        )
        assert rules.STOCK_COVERED not in verdict.codes
        assert verdict.outcome == rules.CANNOT_TELL


class TestBuyingNewWhileSomethingWasOnOrder:
    def test_it_fires_when_enough_was_on_order(self) -> None:
        verdict = rules.judge(facts(quantity=D("2"), open_po_on_day=D("5"), open_po_lines=1))
        assert rules.SUPPLY_ON_ORDER in verdict.codes

    def test_it_does_not_fire_when_what_was_on_order_fell_short(self) -> None:
        verdict = rules.judge(facts(quantity=D("8"), open_po_on_day=D("5"), open_po_lines=1))
        assert rules.SUPPLY_ON_ORDER not in verdict.codes

    def test_it_reads_dependable_supply_not_everything_left_open(self) -> None:
        """open_po_all carries the late and undated orders and no rule reads it."""
        verdict = rules.judge(
            facts(quantity=D("2"), open_po_on_day=D("0"), open_po_all=D("99"))
        )
        assert rules.SUPPLY_ON_ORDER not in verdict.codes


class TestTheFindingShowsWhichOrders:
    """The TL's ruling, 9-Dec-2026: a finding that asserts "14 already ordered
    across 2 line(s)" tells a reader to believe it or not. It has to name the
    orders, so they can go and look."""

    def _finding(self, **over):
        over.setdefault("quantity", D("1"))
        over.setdefault("open_po_on_day", D("14"))
        over.setdefault("open_po_lines", 2)
        verdict = rules.judge(facts(**over))
        return next(f for f in verdict.findings if f.code == rules.SUPPLY_ON_ORDER)

    def test_without_the_documents_it_still_states_its_case(self) -> None:
        """The price sitting holds none, and a finding with no working is
        better than a finding with an empty table under it."""
        assert self._finding().table is None

    def test_it_names_each_order_with_its_dates(self) -> None:
        lines = [
            po(created="2025-11-01", promised="2026-06-01", ordered="10", number="4500000001"),
            po(created="2025-12-01", promised="2026-07-01", ordered="4", number="4500000002"),
        ]
        table = self._finding(po_lines=lines).table

        assert table is not None
        assert table.columns[0] == "Purchase order"
        assert [r[0] for r in table.rows] == ["4500000001/10", "4500000002/10"]
        assert [r[2] for r in table.rows] == ["2026-06-01", "2026-07-01"]

    def test_the_total_is_the_sum_of_the_rows_above_it(self) -> None:
        """A reader adds the column up. The line underneath has to agree with
        their arithmetic, not with a figure they cannot see."""
        lines = [
            po(created="2025-11-01", promised="2026-06-01", ordered="10", number="4500000001"),
            po(created="2025-12-01", promised="2026-07-01", ordered="4", number="4500000002"),
        ]
        table = self._finding(po_lines=lines).table

        counted = sum(D(r[4].replace(",", "")) for r in table.rows if r[4] != "--")
        assert counted == D("14")
        assert table.total.startswith("14 counted across 2 line(s)")

    def test_an_order_that_did_not_count_is_listed_with_the_reason(self) -> None:
        """Not dropped. A reader who can see a line of this part open in SAP
        and cannot see why it was ignored has been given an argument."""
        lines = [
            po(created="2025-11-01", promised="2026-06-01", ordered="14", number="4500000001"),
            po(created="2025-11-01", promised="2025-01-01", ordered="99", number="4500000002"),
        ]
        table = self._finding(po_lines=lines).table

        late = next(r for r in table.rows if r[0] == "4500000002/10")
        assert late[4] == "--"
        assert "already late" in late[5]

    def test_it_says_so_when_the_orders_have_moved_since_the_day(self) -> None:
        """A row judged again after a rule change rebuilds its working from
        today's documents against figures recorded days ago. Where the two no
        longer agree, neither is allowed to quietly win."""
        lines = [po(created="2025-11-01", promised="2026-06-01", ordered="10")]
        table = self._finding(po_lines=lines, open_po_on_day=D("14")).table

        assert "The figure recorded on the day was 14" in table.note

    def test_a_part_with_many_orders_says_how_many_it_left_out(self) -> None:
        lines = [po(created="2025-11-01", promised="2026-06-01", ordered="14")] + [
            po(created=None, number=f"45000001{n:02d}") for n in range(12)
        ]
        table = self._finding(po_lines=lines).table

        assert len(table.rows) == rules.MAX_WORKING_ROWS
        assert "further line(s)" in table.note


class TestTheStockFindingShowsItsArithmetic:
    def test_it_shows_what_came_back_off_todays_shelf(self) -> None:
        moves = [
            asof.StockMove(posted=date(2026, 3, 1), movement_type="261", quantity=D("-3")),
            asof.StockMove(posted=date(2026, 4, 1), movement_type="101", quantity=D("5")),
        ]
        verdict = rules.judge(
            facts(
                quantity=D("1"),
                usable_stock_on_day=D("8"),
                reorder_point=D("2"),
                stock_today=D("10"),
                moves=moves,
            )
        )
        table = next(f for f in verdict.findings if f.code == rules.STOCK_COVERED).table

        assert table is not None
        assert {r[0] for r in table.rows} == {"261", "101"}
        assert "10 on the shelf today" in table.total
        assert "= 8 that day" in table.total

    def test_a_line_whose_figures_were_read_not_rebuilt_shows_no_arithmetic(self) -> None:
        """Captured within the hour: nothing moved, so there is no sum to
        show and dressing a plain reading up as one would be a lie."""
        verdict = rules.judge(
            facts(quantity=D("1"), usable_stock_on_day=D("8"), reorder_point=D("2"),
                  stock_today=D("8"), moves=())
        )
        assert next(f for f in verdict.findings if f.code == rules.STOCK_COVERED).table is None


class TestBuyingNewWhileARepairWasOut:
    def test_it_fires_when_the_repair_was_still_inside_its_promised_date(self) -> None:
        verdict = rules.judge(facts(peers=(peer(due_date=date(2026, 6, 1)),)))
        assert rules.REPAIR_DUE_BACK in verdict.codes

    def test_it_does_not_fire_when_the_repair_was_already_late(self) -> None:
        """Of 44 open repair lines on prod, 21 were overdue. A repair being in
        flight is true of most purchases, and buying is usually right."""
        verdict = rules.judge(facts(peers=(peer(due_date=date(2025, 6, 1)),)))
        assert rules.REPAIR_DUE_BACK not in verdict.codes

    def test_it_does_not_fire_when_nobody_promised_a_date(self) -> None:
        verdict = rules.judge(facts(peers=(peer(due_date=None),)))
        assert rules.REPAIR_DUE_BACK not in verdict.codes

    def test_a_repair_received_before_the_day_was_not_out(self) -> None:
        verdict = rules.judge(facts(peers=(peer(received_on=date(2025, 9, 1)),)))
        assert rules.REPAIR_DUE_BACK not in verdict.codes

    def test_a_repair_raised_after_the_purchase_was_not_out_either(self) -> None:
        verdict = rules.judge(facts(peers=(peer(raised_on=date(2026, 5, 1)),)))
        assert rules.REPAIR_DUE_BACK not in verdict.codes


class TestSendingForRepair:
    def test_dearer_than_a_new_one_is_questioned(self) -> None:
        verdict = rules.judge(
            facts(line_type=REPAIR, line_value=D("1500"), new_price=D("1000"))
        )
        assert verdict.outcome == rules.QUESTIONED
        assert rules.DEARER_THAN_NEW in verdict.codes

    def test_cheaper_than_a_new_one_is_the_point_of_repairing(self) -> None:
        verdict = rules.judge(
            facts(line_type=REPAIR, line_value=D("400"), new_price=D("1000"))
        )
        assert verdict.outcome == rules.NO_CONCERN

    def test_no_price_means_no_opinion_rather_than_a_cheap_shot(self) -> None:
        verdict = rules.judge(facts(line_type=REPAIR, line_value=D("1500"), new_price=None))
        assert rules.DEARER_THAN_NEW not in verdict.codes

    def test_two_repairs_already_waiting_unordered_is_questioned(self) -> None:
        waiting = (
            peer(key="a", ordered_on=None, raised_on=date(2025, 1, 1)),
            peer(key="b", ordered_on=None, raised_on=date(2025, 2, 1)),
        )
        verdict = rules.judge(facts(line_type=REPAIR, peers=waiting))
        assert rules.STACKED_UNORDERED in verdict.codes

    def test_one_repair_waiting_is_a_queue_not_a_finding(self) -> None:
        waiting = (peer(key="a", ordered_on=None, raised_on=date(2025, 1, 1)),)
        verdict = rules.judge(facts(line_type=REPAIR, peers=waiting))
        assert rules.STACKED_UNORDERED not in verdict.codes

    def test_repairs_that_were_all_ordered_are_not_a_backlog(self) -> None:
        """Several repairs open at once is ordinary where a site runs identical
        units. It counts only together with nobody ordering them."""
        ordered = (
            peer(key="a", ordered_on=date(2025, 2, 1)),
            peer(key="b", ordered_on=date(2025, 3, 1)),
        )
        verdict = rules.judge(facts(line_type=REPAIR, peers=ordered))
        assert rules.STACKED_UNORDERED not in verdict.codes


class TestTheThingsThatMustNeverBeFindings:
    def test_stock_on_the_shelf_during_a_repair_is_the_rotable_cycle(self) -> None:
        """Swap in the good unit, send the failed one out. 17 register lines
        looked like this on the 19-Nov-2026 analysis; not one was a problem."""
        verdict = rules.judge(
            facts(line_type=REPAIR, usable_stock_on_day=D("99"), reorder_point=D("1"))
        )
        assert verdict.outcome == rules.NO_CONCERN
        assert verdict.codes == ()

    def test_no_repair_rule_reads_stock_at_all(self) -> None:
        plenty = rules.judge(facts(line_type=REPAIR, usable_stock_on_day=D("99"), reorder_point=D("1")))
        none = rules.judge(facts(line_type=REPAIR, usable_stock_on_day=D("0"), reorder_point=D("1")))
        assert plenty.codes == none.codes

    def test_a_repair_in_flight_alone_does_not_condemn_a_purchase(self) -> None:
        """Overdue or never promised, which is 40 of 44 open repair lines on
        prod: the repair is the thing to chase, not the purchase to question."""
        verdict = rules.judge(facts(peers=(peer(due_date=None), peer(key="c", due_date=date(2025, 1, 1)))))
        assert verdict.outcome == rules.NO_CONCERN
