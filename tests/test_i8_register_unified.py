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
