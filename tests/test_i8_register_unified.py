"""The promise I8_UNIFIED_REGISTER_ENABLED makes: off, nothing moves.

The register this branch rebuilds passed UAT and its open count reconciles
with SAP's own open-PO list. Turning the switch on takes it from 52 rows to
7,889 (24-Nov-2026 production export), which is the point -- but until
somebody turns it on, every default in the chain has to keep the old
behaviour, and a default is exactly the kind of thing that drifts silently.

So each one is asserted here by name rather than left to the reader of three
modules. There is no database in this file: these are defaults and pure
predicates, which is all the promise rests on.

The build itself is covered by the staged-vs-direct parity tests, which need a
database and skip without one.
"""

from __future__ import annotations

import inspect

from datetime import date

from app.initiatives.i8 import register, requisitions, service
from app.initiatives.i8.config import I8Settings


class TestTheSwitchIsOffUntilSomebodyTurnsItOn:
    def test_the_setting_defaults_to_off(self) -> None:
        assert I8Settings(_env_file=None).unified_register_enabled is False

    def test_it_is_one_env_line_either_way(self) -> None:
        """The rollback, and the reason this is a setting rather than a branch:
        production is one line behind nonprod whichever way it goes."""
        assert I8Settings(_env_file=None, unified_register_enabled=True).unified_register_enabled


class TestEveryDefaultKeepsTheOldBehaviour:
    """Each default below is what a caller gets by saying nothing."""

    def test_the_register_builds_repairs_unless_asked_otherwise(self) -> None:
        default = inspect.signature(register.load_repair_lines).parameters["line_type"].default
        assert default == register.REPAIR

    def test_a_built_line_is_a_repair_unless_told_otherwise(self) -> None:
        field = register.RepairLine.__dataclass_fields__["line_type"]
        assert field.default == register.REPAIR

    def test_a_repair_request_is_recognised_by_its_reservation_unless_asked_otherwise(self) -> None:
        """The rule that feeds the reservation assistant on production. It
        moves only when the switch is on."""
        for fn in (requisitions.classify_repair_requests, requisitions.load_repair_requests):
            assert inspect.signature(fn).parameters["by_document_type"].default is False

    def test_the_snapshot_carries_no_new_purchase_lines_unless_built(self) -> None:
        field = service.Snapshot.__dataclass_fields__["purchase_lines"]
        assert field.default == ()


class TestTheTwoHalvesStayApart:
    """``lines`` feeds ``open_repair_index``, and through it the assistant's
    answer to "is a repair already open for this part". A new purchase must
    never be able to answer that."""

    CFG = I8Settings(_env_file=None)

    def test_the_snapshot_holds_them_in_separate_fields(self) -> None:
        assert "purchase_lines" in service.Snapshot.__dataclass_fields__
        assert "lines" in service.Snapshot.__dataclass_fields__

    def test_no_po_line_passes_both_gates(self) -> None:
        """A line that did would be listed twice, once under each type, and
        would land in both halves."""
        for pstyp in ["0", "2", "3", "9", "", None]:
            row = {"pstyp": pstyp, "matnr": "8000000007"}
            assert not (
                register.is_repair_line(row, self.CFG)
                and register.is_new_purchase_po_line(row, self.CFG)
            )

    def test_open_repair_index_is_fed_from_the_repair_half_only(self) -> None:
        """Asserted on the source rather than on a built snapshot, because the
        build needs a database. The call must read ``lines``; a future edit
        passing it the purchase half too is what this catches."""
        source = inspect.getsource(service.build_snapshot)
        assert "open_repair_index(lines)" in source
        assert "open_repair_index(purchase_lines" not in source


class TestTheTwoIdentificationRulesAgree:
    """The register gates a PO line on its item category and a PR on its
    document type. They are independent readings of the same fact, measured to
    agree on every in-scope 80-series line on the 24-Nov-2026 export."""

    CFG = I8Settings(_env_file=None)

    def test_the_pairs_the_cross_tab_found(self) -> None:
        for bsart, pstyp in [("ZMNP", "3"), ("NB", "0"), ("ZMPR", "0")]:
            by_pr = register.is_repair_requisition({"bsart": bsart}, self.CFG)
            by_po = register.is_repair_line({"pstyp": pstyp}, self.CFG)
            assert by_pr is by_po, f"{bsart} and item category {pstyp} disagree"


class TestTheRegisterEndpointServesBothHalves:
    """The step that was missing on the first pass: the build created the
    new-purchase lines and the endpoint never read them, so turning the switch
    on changed nothing anyone could see.

    Asserted on the source because the handler needs a snapshot and a database.
    What these catch is the same omission happening again.
    """

    def test_the_endpoint_adds_the_purchase_half_when_the_switch_is_on(self) -> None:
        from app.api.i8 import router

        source = inspect.getsource(router.get_register)
        assert "snapshot.purchase_lines" in source, (
            "the register endpoint does not read the new-purchase lines; the "
            "switch would build them and show nobody"
        )
        assert "cfg.unified_register_enabled" in source

    def test_it_is_the_only_place_the_two_halves_meet(self) -> None:
        """Everywhere else they stay apart, so a new purchase can never answer
        "is a repair already open for this part"."""
        from app.api.i8 import router

        readers = [
            name
            for name, fn in vars(router).items()
            if inspect.isfunction(fn)
            and "snapshot.purchase_lines" in (inspect.getsource(fn) or "")
        ]
        assert readers == ["get_register"], readers


class TestTheApiSaysWhichKindOfLineItIs:
    def test_a_row_defaults_to_repair(self) -> None:
        """So a row stored by an older build still validates, and a frontend
        that does not read the field is unaffected."""
        from app.api.i8.schemas import RepairChain

        assert RepairChain.model_fields["line_type"].default == "REPAIR"


class TestANewPurchaseGetsAShorterLifecycle:
    """A stage that can never be filled is worse than one that is absent: the
    reader cannot tell it from a stage whose data is missing. That reasoning
    retired "Removed from machine" on 26-Oct-2026 and applies again here.

    541 is the goods issue of a faulty unit to a repairer. Nothing is sent
    anywhere when a new unit is bought, so "Sent to vendor" and "At vendor"
    would be blank on every purchase row for ever.
    """

    @staticmethod
    def _line(**over):
        from types import SimpleNamespace

        values = dict(
            purchasing_document="4100106268", item="10", item_category="0",
            doc_type="ZDOM", raised_at=date(2026, 9, 5), dispatched_at=None,
            due_date=None, days_at_vendor=None, pr_number="1000293920",
            pr_item="10", pr_requested_on=date(2026, 9, 1), pr_department=None,
            line_type=register.NEW_PURCHASE,
            # A real RepairLine always carries this, and the timeline reads it:
            # "At vendor" is not drawn on a line SAP has closed (2-Dec-2026).
            line_status=register.OPEN,
        )
        values.update(over)
        return SimpleNamespace(**values)

    def stages(self, **over) -> list[str]:
        from app.api.i8.mappers import timeline

        return [s.stage for s in timeline(self._line(**over), date(2026, 10, 1))]

    def test_a_purchase_has_no_vendor_leg(self) -> None:
        stages = self.stages()
        assert "dispatched" not in stages
        assert "at_vendor" not in stages

    def test_a_purchase_has_no_condition_declaration(self) -> None:
        """It assesses a repairable unit coming off a machine, and nothing
        comes off a machine when a new one is bought."""
        assert "declared" not in self.stages()

    def test_a_repair_keeps_every_stage_it_had(self) -> None:
        stages = self.stages(line_type=register.REPAIR, item_category="3")
        for stage in ("pr_raised", "po_raised", "dispatched", "at_vendor"):
            assert stage in stages, stage

    def test_a_line_that_does_not_say_is_treated_as_a_repair(self) -> None:
        """An older snapshot's rows carry no line_type at all."""
        from types import SimpleNamespace

        from app.api.i8.mappers import timeline

        bare = self._line()
        del bare.line_type
        assert isinstance(bare, SimpleNamespace)
        assert "dispatched" in [s.stage for s in timeline(bare, date(2026, 10, 1))]

    def test_the_order_stage_is_not_called_a_repair_po(self) -> None:
        from app.api.i8.mappers import timeline

        po = next(s for s in timeline(self._line(), date(2026, 10, 1)) if s.stage == "po_raised")
        assert po.label == "Purchase order raised"
        assert "Repair PO" not in (po.evidence or "")


class TestTheMaterialHistoryPanel:
    """Everything asked for on one material, repair and purchase together.

    The panel the detail page needs to answer the question the register exists
    to raise: has this part been repaired over and over, or bought new over and
    over, and which was happening when.
    """

    @staticmethod
    def _snapshot(**over):
        from datetime import datetime, timezone
        from decimal import Decimal

        from app.initiatives.i8.acquisitions import NewAcquisition
        from app.initiatives.i8.register import RegisterStats
        from app.initiatives.i8.universe import UniverseStats

        fields = dict(
            reference_date=date(2026, 11, 24),
            built_at=datetime(2026, 11, 24, tzinfo=timezone.utc),
            build_seconds=1.0,
            lines=(),
            register_stats=RegisterStats(),
            universe=(),
            universe_stats=UniverseStats(rows=0, materials=0, plants=0),
            acquisitions=(),
        )
        fields.update(over)
        return service.Snapshot(**fields)

    @staticmethod
    def _po_line(**over):
        from decimal import Decimal
        from types import SimpleNamespace

        values = dict(
            material_id="8000000944", plant="1300", pr_number="1000295350", pr_item="00010",
            purchasing_document="4100106799", item="00010", net_price=Decimal("3156820.00"),
            line_type=register.NEW_PURCHASE, line_status=register.CLOSED,
            raised_at=date(2025, 2, 3), pr_requested_on=date(2025, 1, 31),
            due_date=date(2025, 2, 22),
        )
        values.update(over)
        return SimpleNamespace(**values)

    @staticmethod
    def _acquisition(**over):
        from decimal import Decimal

        from app.initiatives.i8.acquisitions import NewAcquisition

        values = dict(
            purchasing_document="1000295350", item="00010", material_id="8000000944",
            plant="1300", description="SCREEN DABMAR", ordered_qty=Decimal("1"),
            raised_at=date(2025, 1, 31), document_type="PR", requested_by="BINCO",
        )
        values.update(over)
        return NewAcquisition(**values)

    def test_a_converted_new_buy_pr_is_listed_once_not_twice(self) -> None:
        """It is in acquisitions as the requisition AND in purchase_lines as
        the order. Listing both would make the part look bought twice as often
        as it was -- which is the number a reader of this panel is counting."""
        snap = self._snapshot(
            purchase_lines=(self._po_line(),),
            acquisitions=(self._acquisition(),),
        )
        history = snap.history_for_material("8000000944")
        assert len(history) == 1

    def test_the_order_wins_because_it_knows_more(self) -> None:
        """Vendor, price and whether it has been received are on the order."""
        snap = self._snapshot(
            purchase_lines=(self._po_line(),), acquisitions=(self._acquisition(),)
        )
        entry = snap.history_for_material("8000000944")[0]
        assert entry.purchase_order == "4100106799"
        assert entry.status == register.ORDERED_RECEIVED
        assert entry.value is not None

    def test_an_unconverted_new_buy_pr_is_still_listed(self) -> None:
        snap = self._snapshot(acquisitions=(self._acquisition(purchasing_document="1000326982"),))
        history = snap.history_for_material("8000000944")
        assert len(history) == 1
        assert history[0].status == register.PR_RAISED
        assert history[0].purchase_order is None

    def test_direct_purchase_orders_are_left_out(self) -> None:
        """As they are left out of the register itself (ruled 1-Dec-2026)."""
        snap = self._snapshot(acquisitions=(self._acquisition(document_type="PO"),))
        assert snap.history_for_material("8000000944") == ()

    def test_repairs_and_purchases_appear_together_newest_first(self) -> None:
        repair = self._po_line(
            material_id="8000000944", pr_number="2000028722", purchasing_document="4500001706",
            line_type=register.REPAIR, line_status=register.OPEN,
            pr_requested_on=date(2025, 7, 17),
        )
        snap = self._snapshot(
            lines=(repair,),
            purchase_lines=(self._po_line(),),
            acquisitions=(self._acquisition(),),
        )
        history = snap.history_for_material("8000000944")
        assert [e.line_type for e in history] == [register.REPAIR, register.NEW_PURCHASE]
        assert [e.raised_at for e in history] == [date(2025, 7, 17), date(2025, 1, 31)]

    def test_another_material_is_not_in_it(self) -> None:
        snap = self._snapshot(purchase_lines=(self._po_line(material_id="8000000493"),))
        assert snap.history_for_material("8000000944") == ()


class TestTheRowSaysWhetherItsPartWasNoticed:
    """A register row carries `flagged`; the detail page says what.

    Precomputed per (material, plant) on the snapshot, because both rules are
    questions about a part at a plant -- how many of its requests are waiting,
    and whether a repair of it is late -- so every row of that part shares the
    answer, and running the rules per row would repeat the same work.
    """

    def test_a_row_is_unflagged_unless_told_otherwise(self) -> None:
        from app.api.i8.schemas import RepairChain

        assert RepairChain.model_fields["flagged"].default is False

    def test_nothing_is_flagged_while_the_switch_is_off(self) -> None:
        """The signals read a history that is only assembled when the unified
        register is on, so with it off every row is unflagged and the count is
        zero -- not stale, absent."""
        from app.api.i8 import router

        source = inspect.getsource(router.get_register)
        assert (
            "flagged = snapshot.flagged_materials if cfg.unified_register_enabled else frozenset()"
            in source
        )

    def test_the_needs_look_view_exists_and_is_counted(self) -> None:
        from app.api.i8 import router
        from app.api.i8.schemas import RegisterViewCounts

        assert "needs_look" in RegisterViewCounts.model_fields
        assert '"needsLook"' in inspect.getsource(router.get_register)


class TestAClosedLineIsNotAtTheVendor:
    """"At vendor" is present tense, and a closed line's unit came back.

    Shown with the clock still running it read "at the vendor, 700 days" on a
    line closed two years ago, because days_at_vendor is dispatch-to-today.
    """

    @staticmethod
    def _line(**over):
        from types import SimpleNamespace

        values = dict(
            purchasing_document="4500001706", item="00010", item_category="3",
            doc_type="ZREP", raised_at=date(2025, 7, 17), dispatched_at=date(2025, 8, 1),
            due_date=None, days_at_vendor=480, pr_number="2000028722", pr_item="00010",
            pr_requested_on=date(2025, 7, 17), pr_department="10303",
            line_type=register.REPAIR, line_status=register.OPEN,
        )
        values.update(over)
        return SimpleNamespace(**values)

    def stages(self, **over) -> list[str]:
        from app.api.i8.mappers import timeline

        return [s.stage for s in timeline(self._line(**over), date(2026, 12, 2))]

    def test_an_open_line_still_shows_it(self) -> None:
        """The most useful thing on the register: a unit sitting at a vendor."""
        assert "at_vendor" in self.stages()

    def test_a_closed_line_does_not(self) -> None:
        assert "at_vendor" not in self.stages(line_status=register.CLOSED)

    def test_a_closed_line_keeps_the_dispatch_it_had(self) -> None:
        """Only the present-tense stage goes. "Sent to vendor" is a thing that
        happened and still carries its date."""
        stages = self.stages(line_status=register.CLOSED)
        assert "dispatched" in stages
        assert stages[-1] == "dispatched"
