"""Multi-material requests -- app/assistant/requests.py and its routes.

On an in-memory SQLite database holding the assistant's own tables, so every
record a line writes (session, turns, plan, suggestion, justification) is
written and read back for real. Routing and the assessments are the only
stand-ins: the assessments are the **real** I08/I13 objects the conftest
builds, so the script reads exactly what it reads in production.

One request below carries every case both initiatives produce:

====  =========  ======================================  =====================
line  flow       case                                    expect
====  =========  ======================================  =====================
1     OAR        quantity = suggestion                   plan, no reason
2     OAR        quantity > suggestion                   plan, QUANTITY_OVERRIDE
3     OAR        too little history (no suggestion)      plan, reason required
4     OAR        not needed                              no plan
5     repair     use the existing unit                   no reason
6     repair     new unit although one exists            NEW_ACQUISITION
7     repair     no unit anywhere                        nothing asked
--    --         consumable / OAR with no WATCH row      skipped, no session
====  =========  ======================================  =====================
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.assistant import departments
from app.assistant import requests as request_service
from app.assistant import savings
from app.assistant import script
from app.assistant import session as session_module
from app.assistant import turns as turn_module
from app.assistant.models import (
    AssistantRequest,
    AssistantSession,
    AssistantTurn,
    ConsumptionPlanRecord,
    Justification,
    QuantitySavingRecord,
    QuantitySuggestionRecord,
)
from app.assistant.router import Flow, RoutedFlow
from app.assistant.session import SessionError
from app.core.config import get_settings
from app.core.db import get_db
from app.initiatives.i13.reservation_assistant import build as build_i13
from app.initiatives.i8.models import RepairAttestation
from app.initiatives.i8.reservation_assistant import build as build_i08
from app.models.base import Base
from app.models.i13_session_link import SessionReservationLink
from app.models.i7_staging import StagedMaterialPlant
from app.shared.material_scope import MaterialScope
from tests.assistant.conftest import TODAY, repair_line, repair_request, universe_row, watch_metric

PLANT = "1300"
ACTOR = "coordinator-1"

_TABLES = [
    AssistantRequest.__table__,
    AssistantSession.__table__,
    AssistantTurn.__table__,
    Justification.__table__,
    ConsumptionPlanRecord.__table__,
    QuantitySuggestionRecord.__table__,
    QuantitySavingRecord.__table__,
    SessionReservationLink.__table__,
    RepairAttestation.__table__,
    StagedMaterialPlant.__table__,
]

#: A faulty unit declared in the visit (option B, 27-Oct-2026), as the
#: conversation's form keys it. Three fields since 3-Nov-2026.
DECLARED = {
    "quantity": "1",
    "fault_category": "BEARING_FAILURE",
    "recommendation": "REPAIRABLE",
}

#: The fields the form asked until 3-Nov-2026, as a draft saved before then
#: still sends them: accepted and not kept.
RETIRED = {
    "condition_description": "Bearing seized, shaft scored.",
    "attestor_name": "Typed Name",
    "evidence_reference": "PHOTO-12",
}


# --- the materials ---------------------------------------------------------------

#: OAR, 4 in stock, 1 a month, 12 issues: target 12, so 8 suggested.
OAR_NORMAL = "1000000123"
#: Same figures; the requester asks for 10.
OAR_ABOVE = "1000000124"
#: Two issues in a year: no suggestion can be made.
OAR_NO_HISTORY = "1000000125"
OAR_NOT_NEEDED = "1000000126"
#: 20 in stock against a target of 12: 0 suggested.
OAR_COVERED = "1000000127"
REPAIR_EXISTING = "8000005632"
REPAIR_NEW = "8000005633"
REPAIR_NONE = "8000005634"
CONSUMABLE = "3000001122"
OAR_NO_DATA = "1000000999"


def _routed(material: str) -> RoutedFlow:
    if material.startswith("8"):
        return RoutedFlow(Flow.I08, material, PLANT, True, MaterialScope.EXCLUDED, "ND")
    if material == CONSUMABLE:
        return RoutedFlow(Flow.NONE, material, PLANT, False, MaterialScope.EXCLUDED, "VB")
    return RoutedFlow(Flow.I13, material, PLANT, False, MaterialScope.OAR, "PD")


def _assessment(material: str):
    if material == OAR_NO_DATA:
        raise SessionError(f"{material} at plant {PLANT} is OAR but has no WATCH row.")
    if material.startswith("8"):
        lines = [] if material == REPAIR_NONE else [repair_line(material_id=material)]
        return build_i08(
            material_id=material,
            plant=PLANT,
            universe_rows=[universe_row(material_id=material)],
            repair_lines=lines,
            today=TODAY,
        )
    history = 2 if material == OAR_NO_HISTORY else 12
    stock = Decimal("20") if material == OAR_COVERED else Decimal("4")
    return build_i13(
        material=material,
        plant=PLANT,
        metric=watch_metric(material=material, consumption_count_12m=history, stock_on_hand=stock),
        cross_plant_stock=(),
        requested_quantity=None,
    )


@pytest.fixture
def factory(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=_TABLES)
    monkeypatch.setattr(request_service, "route", lambda db, material, plant: _routed(material))
    monkeypatch.setattr(
        request_service, "_assessment_for", lambda db, routed, **kw: _assessment(routed.material_id)
    )
    # Used by the conversation itself, when it is not handed an assessment.
    monkeypatch.setattr(
        session_module, "_assessment_for", lambda db, routed, **kw: _assessment(routed.material_id)
    )
    monkeypatch.setattr(session_module, "route", lambda db, material, plant: _routed(material))
    return sessionmaker(bind=engine)


@pytest.fixture
def settings():
    return get_settings().model_copy(
        update={
            "assistant_requests_enabled": True,
            "assistant_department_check_enabled": False,
            "assistant_request_max_lines": 20,
        }
    )


def reason(text: str = "Shutdown scope", category: str = "OTHER") -> dict:
    return {"reason_category": category, "free_text": text}


def oar(material: str, quantity: str, *, seen: str | None = "8", decision: str = "proceed", **extra):
    return request_service.LineAnswers(
        material_id=material,
        plant=PLANT,
        decision=decision,
        quantity=quantity,
        window_start="2026-08-01",
        window_end="2027-03-31",
        purpose="Mill 3 shutdown",
        seen_suggested_quantity=seen,
        check_seen=True,
        **extra,
    )


def repair(material: str, decision: str | None, **extra):
    return request_service.LineAnswers(material_id=material, plant=PLANT, decision=decision, **extra)


def every_case() -> list[request_service.LineAnswers]:
    return [
        oar(OAR_NORMAL, "8"),
        oar(OAR_ABOVE, "10", **{"reason_category": "OTHER", "free_text": "Two spares for the rebuild"}),
        CONSUMABLE_LINE,
        oar(OAR_NO_HISTORY, "3", seen=None, **{"reason_category": "OTHER", "free_text": "New conveyor"}),
        oar(OAR_NOT_NEEDED, "", decision="not_needed"),
        repair(REPAIR_EXISTING, "use_existing"),
        repair(REPAIR_NEW, "proceed_new", reason_category="URGENT_BREAKDOWN", free_text="Line 2 down"),
        repair(REPAIR_NONE, None),
        request_service.LineAnswers(material_id=OAR_NO_DATA, plant=PLANT, decision="proceed"),
    ]


CONSUMABLE_LINE = request_service.LineAnswers(material_id=CONSUMABLE, plant=PLANT)


def create(db, lines, settings, key="draft-0001", department="10100"):
    return request_service.create(
        db,
        plant=PLANT,
        lines=lines,
        idempotency_key=key,
        requester=ACTOR,
        requester_name="J Miller",
        requested_for="J Miller",
        department=department,
        today=TODAY,
        settings=settings,
    )


def settings_categories() -> list[str]:
    return get_settings().assistant_justification_reason_category_list


def count(db, model) -> int:
    return db.execute(select(func.count()).select_from(model)).scalar_one()


# --- the whole request ------------------------------------------------------------


class TestEveryCase:
    @pytest.fixture
    def created(self, factory, settings):
        with factory() as db:
            result = create(db, every_case(), settings)
            request_id = result.request.id
            keys = result.downstream_keys
        with factory() as db:
            yield db, request_id, keys

    def test_one_request_one_line_per_material_that_needs_the_assistant(self, created) -> None:
        db, request_id, _ = created
        request = db.get(AssistantRequest, request_id)
        assert request_id.startswith("R") and len(request_id) == 10
        assert request.plant == PLANT and request.requester == ACTOR and request.line_count == 7
        lines = request_service.lines_of(db, request_id)
        assert [(s.line_no, s.material_id) for s in lines] == [
            (1, OAR_NORMAL), (2, OAR_ABOVE), (3, OAR_NO_HISTORY), (4, OAR_NOT_NEEDED),
            (5, REPAIR_EXISTING), (6, REPAIR_NEW), (7, REPAIR_NONE),
        ]
        assert [s.reference for s in lines] == [f"{request_id}/{n}" for n in range(1, 8)]
        assert all(s.requested_for == "J Miller" and s.requester == ACTOR for s in lines)

    def test_materials_that_open_no_session_are_kept_with_their_reason(self, created) -> None:
        db, request_id, _ = created
        skipped = json.loads(db.get(AssistantRequest, request_id).skipped)
        assert [(s["materialId"], s["kind"]) for s in skipped] == [
            (CONSUMABLE, "out_of_scope"), (OAR_NO_DATA, "data_gap"),
        ]

    def test_every_closing_message_names_the_request_reference(self, created) -> None:
        """28-Oct-2026: a request is one reservation, so every line's closing
        message names the request reference and the header text, never the
        line's own session ID and the item text."""
        db, request_id, _ = created
        for line in request_service.lines_of(db, request_id):
            last = session_module.turns(db, line.id)[-1]
            assert last.step_kind == "terminal", line.material_id
            assert last.question.endswith(
                f"Type the request reference {request_id} once into the reservation's "
                "header text in SAP; SAP copies it to every item."
            )
            assert line.id not in last.question

    def test_every_line_carries_the_request_department(self, created) -> None:
        """One request, one department (UAT, 21 Oct): picked once, on every line."""
        db, request_id, _ = created
        assert {s.department for s in request_service.lines_of(db, request_id)} == {"10100"}
        assert request_service.departments_by_request(db, [request_id])[request_id] == ["10100"]

    def test_every_line_finished_its_conversation(self, created) -> None:
        db, request_id, _ = created
        records = request_service.line_records(db, request_service.lines_of(db, request_id))
        assert {r.outcome for r in records} == {"COMPLETED"}

    def test_what_each_line_recorded(self, created) -> None:
        db, request_id, _ = created
        by_material = {r.session.material_id: r for r in request_service.line_records(
            db, request_service.lines_of(db, request_id)
        )}

        normal = by_material[OAR_NORMAL]
        assert normal.plan.planned_quantity == Decimal("8")
        assert (normal.suggestion.suggested_quantity, normal.suggestion.accepted_quantity) == (Decimal("8"), Decimal("8"))
        assert normal.justification is None

        above = by_material[OAR_ABOVE]
        assert above.suggestion.accepted_quantity == Decimal("10")
        assert above.suggestion.is_override
        assert above.justification.kind == "QUANTITY_OVERRIDE"

        no_history = by_material[OAR_NO_HISTORY]
        assert no_history.plan.planned_quantity == Decimal("3")
        assert no_history.suggestion.suggested_quantity is None
        assert no_history.suggestion.accepted_quantity == Decimal("3")
        assert no_history.justification.free_text == "New conveyor"

        declined = by_material[OAR_NOT_NEEDED]
        assert (declined.decision, declined.plan, declined.suggestion) == ("not_needed", None, None)

        assert by_material[REPAIR_EXISTING].decision == "use_existing"
        assert by_material[REPAIR_EXISTING].justification is None
        assert by_material[REPAIR_NEW].justification.kind == "NEW_ACQUISITION"
        assert by_material[REPAIR_NONE].decision == "proceed_new"
        assert by_material[REPAIR_NONE].justification is None

    def test_the_refresh_covers_every_oar_line_that_captured_a_plan(self, created) -> None:
        _, _, keys = created
        assert [k[0] for k in keys] == [OAR_NORMAL, OAR_ABOVE, OAR_NO_HISTORY]


# --- all or nothing ----------------------------------------------------------------


def _nothing_written(factory) -> None:
    with factory() as db:
        for model in (AssistantRequest, AssistantSession, AssistantTurn, Justification,
                      ConsumptionPlanRecord, QuantitySuggestionRecord):
            assert count(db, model) == 0, model.__tablename__


class TestAllOrNothing:
    def test_a_missing_reason_refuses_the_request_and_names_the_line(self, factory, settings) -> None:
        lines = [oar(OAR_NORMAL, "8"), oar(OAR_ABOVE, "10")]  # 10 > 8, no reason
        with factory() as db, pytest.raises(request_service.RequestError) as error:
            create(db, lines, settings)
        assert error.value.line == 2
        assert "reason" in str(error.value)
        _nothing_written(factory)

    def test_the_line_named_is_the_one_on_screen_not_the_session_count(self, factory, settings) -> None:
        """A consumable on line 1 opens no session; the bad line is still 2."""
        with factory() as db, pytest.raises(request_service.RequestError) as error:
            create(db, [CONSUMABLE_LINE, repair(REPAIR_NEW, "proceed_new")], settings)
        assert error.value.line == 2

    def test_a_repairable_line_with_no_decision_says_what_to_choose(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestError, match="existing unit") as error:
            create(db, [repair(REPAIR_EXISTING, None)], settings)
        assert error.value.line == 1
        _nothing_written(factory)

    def test_no_suggestion_needs_a_reason_too(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestError) as error:
            create(db, [oar(OAR_NO_HISTORY, "3", seen=None)], settings)
        assert error.value.line == 1
        _nothing_written(factory)

    def test_a_bad_answer_refuses_the_request(self, factory, settings) -> None:
        bad = request_service.LineAnswers(
            material_id=OAR_NORMAL, plant=PLANT, decision="proceed", quantity="8",
            window_start="2027-03-31", window_end="2026-08-01", purpose="x",
            seen_suggested_quantity="8", check_seen=True,
        )
        with factory() as db, pytest.raises(request_service.RequestError) as error:
            create(db, [bad], settings)
        assert "ends" in str(error.value)
        _nothing_written(factory)

    def test_a_suggestion_that_moved_since_the_preview_is_a_conflict(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestConflict) as error:
            create(db, [oar(OAR_NORMAL, "8", seen="9")], settings)
        assert error.value.changed == [
            {"materialId": OAR_NORMAL, "seenSuggestedQuantity": "9", "suggestedQuantity": "8"}
        ]
        _nothing_written(factory)

    def test_a_suggestion_that_appeared_since_is_a_conflict(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestConflict):
            create(db, [oar(OAR_NORMAL, "8", seen=None)], settings)


class TestShape:
    @pytest.mark.parametrize(
        "lines, line, words",
        [
            ([], None, "at least one"),
            ([oar(OAR_NORMAL, "8"), oar("0" + OAR_NORMAL, "8")], 2, "twice"),
            ([request_service.LineAnswers(material_id=OAR_NORMAL, plant="1500")], 1, "one plant"),
        ],
    )
    def test_refused_before_anything_is_written(self, factory, settings, lines, line, words) -> None:
        with factory() as db, pytest.raises(request_service.RequestError) as error:
            create(db, lines, settings)
        assert error.value.line == line
        assert words in str(error.value)
        _nothing_written(factory)

    def test_the_line_cap(self, factory, settings) -> None:
        tight = settings.model_copy(update={"assistant_request_max_lines": 2})
        lines = [oar(OAR_NORMAL, "8"), oar(OAR_ABOVE, "8"), oar(OAR_NOT_NEEDED, "", decision="not_needed")]
        with factory() as db, pytest.raises(request_service.RequestError, match="up to 2"):
            create(db, lines, tight)

    def test_the_cap_never_exceeds_the_hard_maximum(self, settings) -> None:
        loose = settings.model_copy(update={"assistant_request_max_lines": 500})
        assert request_service.max_lines(loose) == request_service.HARD_MAX_LINES

    def test_nothing_that_needs_the_assistant_is_refused(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestError, match="nothing to record"):
            create(db, [CONSUMABLE_LINE], settings)

    def test_a_department_that_is_not_a_code_is_refused(self, factory, settings) -> None:
        checked = settings.model_copy(update={"assistant_department_check_enabled": True})
        lines = [oar(OAR_NORMAL, "8"), repair(REPAIR_EXISTING, "use_existing")]
        with factory() as db, pytest.raises(request_service.RequestError, match="not a department code"):
            create(db, lines, checked, department="Mechanical")

    def test_a_request_needs_a_department(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestError, match="Pick the department"):
            create(db, [oar(OAR_NORMAL, "8")], settings, department=None)

    def test_two_departments_on_one_request_are_refused(self, factory, settings) -> None:
        lines = [oar(OAR_NORMAL, "8"), repair(REPAIR_EXISTING, "use_existing", department="10300")]
        with factory() as db, pytest.raises(request_service.RequestError, match="one department"):
            create(db, lines, settings, department="10100")

    def test_older_screens_per_line_departments_are_accepted_when_they_agree(self, factory, settings) -> None:
        lines = [oar(OAR_NORMAL, "8", department="10300"), repair(REPAIR_EXISTING, "use_existing", department="10300")]
        with factory() as db:
            created = create(db, lines, settings, department=None)
            assert {s.department for s in created.sessions} == {"10300"}


class TestIdempotency:
    def test_the_same_draft_twice_is_one_request(self, factory, settings) -> None:
        with factory() as db:
            first = create(db, [oar(OAR_NORMAL, "8")], settings, key="draft-same")
        with factory() as db:
            again = create(db, [oar(OAR_NORMAL, "8")], settings, key="draft-same")
            assert again.replayed and again.request.id == first.request.id
            assert again.downstream_keys == []
            assert count(db, AssistantRequest) == 1 and count(db, AssistantSession) == 1


# --- preview ----------------------------------------------------------------------


class TestPreview:
    def test_what_each_material_would_ask(self, factory) -> None:
        with factory() as db:
            lines = request_service.preview(
                db,
                [(OAR_NORMAL, PLANT), (OAR_NO_HISTORY, PLANT), (REPAIR_EXISTING, PLANT), (REPAIR_NONE, PLANT),
                 (CONSUMABLE, PLANT), (OAR_NO_DATA, PLANT), (OAR_NORMAL, "9999")],
                today=TODAY,
            )
        kinds = [(l.material_id, l.kind) for l in lines]
        assert kinds == [
            (OAR_NORMAL, "i13"), (OAR_NO_HISTORY, "i13"), (REPAIR_EXISTING, "i08"), (REPAIR_NONE, "i08"),
            (CONSUMABLE, "out_of_scope"), (OAR_NO_DATA, "data_gap"), (OAR_NORMAL, "invalid"),
        ]
        normal, no_history, existing, none = lines[:4]
        assert normal.suggestion.quantity == Decimal("8")
        assert (normal.suggestion.window_start, normal.suggestion.window_end, normal.suggestion.window_months) == (
            TODAY, date(2027, 3, 31), 8,
        )
        assert no_history.suggestion.quantity is None and no_history.suggestion.window_start is None
        assert "No quantity is suggested" in no_history.suggestion.reason
        assert (existing.unit_exists, none.unit_exists) == (True, False)
        assert normal.facts["stockOnHand"] == "4"

    def test_the_suggestion_is_not_capped_by_any_quantity(self, factory) -> None:
        with factory() as db:
            [line] = request_service.preview(db, [(OAR_NORMAL, PLANT)], today=TODAY)
        assert line.suggestion.quantity == Decimal("8")


class TestBlockedAtPlant:
    """23 Dec 2026: a material with MARC-MMSTA set stays OAR / repairable, but
    the assistant flags it and creates no reservation until SAP unblocks it."""

    @pytest.fixture
    def blocked(self, monkeypatch):
        statuses = {OAR_ABOVE: "01", REPAIR_NEW: "01"}
        monkeypatch.setattr(
            request_service, "plant_status", lambda db, material, plant: statuses.get(material)
        )
        return statuses

    def test_preview_flags_blocked_lines_and_still_assesses_them(self, factory, blocked) -> None:
        with factory() as db:
            lines = request_service.preview(
                db, [(OAR_NORMAL, PLANT), (OAR_ABOVE, PLANT), (REPAIR_NEW, PLANT), (CONSUMABLE, PLANT)], today=TODAY
            )
        assert [(l.material_id, l.kind, l.plant_status) for l in lines] == [
            (OAR_NORMAL, "i13", None),
            (OAR_ABOVE, "i13", "01"),
            (REPAIR_NEW, "i08", "01"),
            (CONSUMABLE, "out_of_scope", None),
        ]
        assert lines[1].suggestion.quantity == Decimal("8")

    def test_submit_refuses_a_blocked_line_and_writes_nothing(self, factory, settings, blocked) -> None:
        with factory() as db:
            with pytest.raises(request_service.RequestError) as refused:
                create(db, [oar(OAR_NORMAL, "8"), oar(OAR_ABOVE, "8")], settings)
            assert refused.value.line == 2
            assert "at plant 1300: blocked in SAP" in str(refused.value)
            assert "To continue, unblock it in SAP first." in str(refused.value)
            assert count(db, AssistantRequest) == 0 and count(db, AssistantSession) == 0

    def test_submit_refuses_a_blocked_repairable_line(self, factory, settings, blocked) -> None:
        with factory() as db:
            with pytest.raises(request_service.RequestError) as refused:
                create(
                    db,
                    [repair(REPAIR_NEW, "proceed_new", reason_category="URGENT_BREAKDOWN", free_text="Line 2 down")],
                    settings,
                )
            assert refused.value.line == 1

    def test_unblocked_lines_submit_as_before(self, factory, settings, blocked) -> None:
        with factory() as db:
            assert create(db, [oar(OAR_NORMAL, "8")], settings).request.line_count == 1


class TestPreviewCountsRepairRequests:
    """The real ``_assessment_for``: open repair PRs count in the verdict only
    while I8_REPAIR_REQUESTS_ENABLED is on (27-Oct-2026)."""

    @pytest.fixture
    def preview_pr_only(self, monkeypatch):
        from types import SimpleNamespace

        from app.initiatives.i8.config import get_i8_settings

        snapshot = SimpleNamespace(
            universe=[universe_row(material_id=REPAIR_NONE, stock_on_hand=Decimal("0"))],
            lines=[],
            repair_requests=(repair_request(material_id=REPAIR_NONE),),
        )
        monkeypatch.setattr(request_service, "route", lambda db, material, plant: _routed(material))
        monkeypatch.setattr(session_module, "get_snapshot", lambda db: snapshot)
        monkeypatch.setattr(departments, "_names", {"10305": "Engineering"})

        def run(enabled: bool):
            cfg = get_i8_settings().model_copy(update={"repair_requests_enabled": enabled})
            monkeypatch.setattr(session_module, "get_i8_settings", lambda: cfg)
            [line] = request_service.preview(None, [(REPAIR_NONE, PLANT)], today=TODAY)
            return line

        return run

    def test_switched_on_a_pr_only_part_has_a_unit(self, preview_pr_only) -> None:
        line = preview_pr_only(True)
        assert line.kind == "i08"
        assert line.unit_exists is True
        assert line.facts["openRepairRequestLines"] == 1
        [request] = line.facts["openRepairRequests"]
        assert request["purchaseRequisition"] == "2000029113"
        assert request["departmentName"] == "Engineering"
        assert line.facts["openRepairLines"] == 0

    def test_switched_off_it_does_not(self, preview_pr_only) -> None:
        line = preview_pr_only(False)
        assert line.unit_exists is False
        assert line.facts["openRepairRequestLines"] == 0
        assert line.facts["openRepairRequests"] == []


class TestPreviewNeedDateAdvice:
    """The real ``_assessment_for`` passes I8_NEED_DATE_ADVICE_ENABLED through
    (27-Oct-2026); off, the stored facts carry a null line."""

    @pytest.fixture
    def preview_with_repair(self, monkeypatch):
        from types import SimpleNamespace

        from app.initiatives.i8.config import get_i8_settings

        snapshot = SimpleNamespace(
            universe=[universe_row(material_id=REPAIR_NONE, stock_on_hand=Decimal("0"))],
            lines=[repair_line(material_id=REPAIR_NONE, due_date=date(2026, 8, 10))],
            repair_requests=(),
        )
        monkeypatch.setattr(request_service, "route", lambda db, material, plant: _routed(material))
        monkeypatch.setattr(session_module, "get_snapshot", lambda db: snapshot)

        def run(enabled: bool):
            cfg = get_i8_settings().model_copy(update={"need_date_advice_enabled": enabled})
            monkeypatch.setattr(session_module, "get_i8_settings", lambda: cfg)
            [line] = request_service.preview(None, [(REPAIR_NONE, PLANT)], today=TODAY)
            return line

        return run

    def test_switched_on_the_facts_carry_the_line(self, preview_with_repair) -> None:
        line = preview_with_repair(True)
        assert line.facts["needDateAdvice"] == (
            "A repaired unit is due back on 2026-08-10. If your job can wait, set "
            "the need date after that, and no new unit is bought."
        )

    def test_switched_off_they_do_not(self, preview_with_repair) -> None:
        line = preview_with_repair(False)
        assert line.unit_exists is True
        assert line.facts["needDateAdvice"] is None


def test_the_window_runs_until_the_quantity_is_used_up() -> None:
    assert request_service.suggested_window(Decimal("4"), Decimal("0.5"), date(2026, 10, 15)) == (
        date(2026, 10, 15), date(2027, 6, 15), 8,
    )
    assert request_service.suggested_window(Decimal("100"), Decimal("1"), TODAY)[2] == 12
    assert request_service.suggested_window(Decimal("1"), Decimal("1"), date(2026, 1, 31))[1] == date(2026, 2, 28)
    assert request_service.suggested_window(None, Decimal("1"), TODAY) is None
    assert request_service.suggested_window(Decimal("4"), Decimal("0"), TODAY) is None


# --- the conversation the request replays through -----------------------------------


class TestTheConversation:
    def test_no_suggestion_asks_a_reason_then_records_the_suggestion(self, factory, settings) -> None:
        with factory() as db:
            started = session_module.start(
                db, material_id=OAR_NO_HISTORY, plant=PLANT, requester=ACTOR, today=TODAY, settings=settings
            )
            sid = started.session.id
            turn_module.answer(db, sid, {"choice": "proceed"}, actor=ACTOR, today=TODAY,
                               settings=settings, downstream=False)
            step, _ = turn_module.answer(
                db, sid,
                {"purpose": "x", "planned_quantity": "3", "window_start": "2026-08-01", "window_end": "2026-12-31"},
                actor=ACTOR, today=TODAY, settings=settings, downstream=False,
            )
            assert step.id == script.I13_QUANTITY_JUSTIFICATION
            assert count(db, QuantitySuggestionRecord) == 0  # not final yet
            step, _ = turn_module.answer(db, sid, reason(), actor=ACTOR, today=TODAY,
                                         settings=settings, downstream=False)
            assert step.is_terminal
            [record] = db.execute(select(QuantitySuggestionRecord)).scalars().all()
            assert (record.suggested_quantity, record.accepted_quantity) == (None, Decimal("3"))

    def test_a_finished_conversation_is_never_reopened(self, factory, settings) -> None:
        """A session that ended under the old script (nothing asked when no
        suggestion could be made) must not accept the step the script has
        since gained."""
        with factory() as db:
            started = session_module.start(
                db, material_id=OAR_NO_HISTORY, plant=PLANT, requester=ACTOR, today=TODAY, settings=settings
            )
            db.add(AssistantTurn(session_id=started.session.id, sequence=0, step_id=script.I13_DONE,
                                 step_kind="terminal", question="Plan recorded.", answer=None, actor=ACTOR))
            db.commit()
            with pytest.raises(turn_module.AnswerError, match="already finished"):
                turn_module.answer(db, started.session.id, reason(), actor=ACTOR, today=TODAY,
                                   settings=settings, downstream=False)

    def test_a_stand_alone_session_is_its_own_reference(self, factory, settings) -> None:
        with factory() as db:
            started = session_module.start(
                db, material_id=OAR_NORMAL, plant=PLANT, requester=ACTOR, today=TODAY, settings=settings
            )
            assert started.session.reference == started.session.id
            assert started.session.request_id is None


# --- the routes ----------------------------------------------------------------------


class TestDeclaringInTheVisit:
    """Option B: the faulty unit is declared in the same visit, recorded as an
    unbound attestation carrying the session id."""

    def _start(self, db, settings, material=REPAIR_NONE):
        return session_module.start(
            db, material_id=material, plant=PLANT, requester=ACTOR, today=TODAY, settings=settings
        )

    def _answer(self, db, sid, payload, settings):
        step, _ = turn_module.answer(db, sid, payload, actor=ACTOR, actor_name="J Miller",
                                     today=TODAY, settings=settings, downstream=False)
        return step

    def test_no_unit_asks_the_declaration_instead_of_ending(self, factory, settings) -> None:
        with factory() as db:
            started = self._start(db, settings)
            assert started.step.id == script.I08_DECLARE_CHOICE
            step = self._answer(db, started.session.id, {"choice": "skip"}, settings)
            assert step.is_terminal and "go ahead" in step.prompt
            assert count(db, RepairAttestation) == 0

    def test_the_turn_records_an_attestation_with_the_session_id(self, factory, settings) -> None:
        with factory() as db:
            started = self._start(db, settings)
            sid = started.session.id
            step = self._answer(db, sid, {"choice": "declare"}, settings)
            assert step.id == script.I08_DECLARATION
            assert count(db, RepairAttestation) == 0  # not until the form is answered
            step = self._answer(db, sid, DECLARED, settings)
            assert step.is_terminal
            [row] = db.execute(select(RepairAttestation)).scalars().all()
            assert (row.session_id, row.material_id, row.plant) == (sid, REPAIR_NONE, PLANT)
            assert (row.repair_document, row.repair_item, row.repair_document_type) == (None, None, None)
            # The declarer is the requester, not a typed name (3-Nov-2026).
            assert (row.attestor, row.attestor_name) == (ACTOR, "J Miller")
            assert (row.recommendation, row.fault_category) == ("REPAIRABLE", "BEARING_FAILURE")
            assert (row.condition_description, row.evidence_reference) == ("", None)
            assert row.quantity == Decimal("1")

    def test_an_older_draft_with_the_retired_fields_still_declares(self, factory, settings) -> None:
        """Accepted and not kept: the typed name loses to the requester's."""
        with factory() as db:
            started = self._start(db, settings)
            sid = started.session.id
            self._answer(db, sid, {"choice": "declare"}, settings)
            assert self._answer(db, sid, {**DECLARED, **RETIRED}, settings).is_terminal
            [row] = db.execute(select(RepairAttestation)).scalars().all()
            assert row.attestor_name == "J Miller"
            assert (row.condition_description, row.evidence_reference) == ("", None)

    def test_a_bad_declaration_is_an_answer_error_and_writes_nothing(self, factory, settings) -> None:
        with factory() as db:
            started = self._start(db, settings)
            sid = started.session.id
            self._answer(db, sid, {"choice": "declare"}, settings)
            with pytest.raises(turn_module.AnswerError):
                self._answer(db, sid, {**DECLARED, "fault_category": "NOT_A_FAULT"}, settings)
            db.rollback()
            assert count(db, RepairAttestation) == 0
            assert self._answer(db, sid, DECLARED, settings).is_terminal

    def test_a_request_line_with_a_declaration_records_it(self, factory, settings) -> None:
        with factory() as db:
            created = create(
                db,
                [
                    repair(REPAIR_EXISTING, "use_existing", declaration=dict(DECLARED)),
                    repair(REPAIR_NONE, None),
                ],
                settings,
            )
            sessions = {s.material_id: s.id for s in request_service.lines_of(db, created.request.id)}
            [row] = db.execute(select(RepairAttestation)).scalars().all()
            assert (row.session_id, row.material_id) == (sessions[REPAIR_EXISTING], REPAIR_EXISTING)
            assert row.attestor_name == "J Miller"

    def test_a_request_without_one_records_none(self, factory, settings) -> None:
        with factory() as db:
            create(db, every_case(), settings)
            assert count(db, RepairAttestation) == 0

    def test_a_bad_declaration_refuses_the_whole_request(self, factory, settings) -> None:
        with factory() as db:
            with pytest.raises(request_service.RequestError, match=REPAIR_NONE):
                create(db, [repair(REPAIR_NONE, None, declaration={**DECLARED, "recommendation": "MAYBE"})],
                       settings)
            db.rollback()
            assert count(db, RepairAttestation) == 0


class TestRoutes:
    @pytest.fixture
    def client(self, factory, settings, monkeypatch):
        from app.api.assistant import requests_router
        from app.main import create_app

        refreshed: list = []
        monkeypatch.setattr(requests_router, "_names", lambda materials: {})
        monkeypatch.setattr(request_service, "apply_downstream", lambda keys: refreshed.extend(keys))
        app = create_app()

        def _db():
            with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_settings] = lambda: settings
        client = TestClient(app)  # no `with`: the lifespan would reach the real database
        client.refreshed = refreshed
        yield client
        app.dependency_overrides.clear()

    def _body(self, key="draft-route-1", lines=None):
        return {
            "idempotencyKey": key,
            "plant": PLANT,
            "requestedFor": "J Miller",
            "department": "10100",
            "departmentNote": "  Shaft 2 conveyor crew  ",
            "lines": lines or [
                {"materialId": OAR_NORMAL, "plant": PLANT, "decision": "proceed",
                 "quantity": "8", "windowStart": "2026-08-01", "windowEnd": "2027-03-31",
                 "purpose": "Mill 3", "seenSuggestedQuantity": "8"},
                {"materialId": REPAIR_NEW, "plant": PLANT, "decision": "proceed_new",
                 "reasonCategory": "URGENT_BREAKDOWN", "freeText": "Line 2 down"},
                {"materialId": CONSUMABLE, "plant": PLANT},
            ],
        }

    def test_off_by_default(self, client, settings) -> None:
        client.app.dependency_overrides[get_settings] = lambda: settings.model_copy(
            update={"assistant_requests_enabled": False}
        )
        assert client.get("/api/assistant/requests").status_code == 404
        assert client.post("/api/assistant/requests", json=self._body()).status_code == 404

    def test_preview(self, client) -> None:
        response = client.post("/api/assistant/requests/preview", json={
            "materials": [{"materialId": OAR_NORMAL, "plant": PLANT}, {"materialId": CONSUMABLE, "plant": PLANT}],
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["maxLines"] == 20
        assert body["reasonCategories"][0] == {"value": "URGENT_BREAKDOWN", "label": "Urgent Breakdown"}
        assert [c["value"] for c in body["reasonCategories"]] == settings_categories()
        from app.initiatives.i8.config import get_i8_settings

        assert body["faultCategories"] == list(get_i8_settings().fault_category_list)
        assert body["recommendations"] == [
            {"value": "REPAIRABLE", "label": "Repairable"},
            {"value": "BEYOND_ECONOMICAL_REPAIR", "label": "Beyond economical repair"},
            {"value": "SCRAP", "label": "Scrap"},
        ]
        oar_line, consumable = body["lines"]
        assert oar_line["kind"] == "i13" and oar_line["suggestion"]["quantity"] == "8"
        assert consumable["kind"] == "out_of_scope"

    def test_preview_carries_the_plant_status(self, client, monkeypatch) -> None:
        monkeypatch.setattr(
            request_service, "plant_status", lambda db, material, plant: "01" if material == OAR_ABOVE else None
        )
        response = client.post("/api/assistant/requests/preview", json={
            "materials": [{"materialId": OAR_NORMAL, "plant": PLANT}, {"materialId": OAR_ABOVE, "plant": PLANT}],
        })
        assert response.status_code == 200, response.text
        normal, blocked = response.json()["lines"]
        assert normal["plantStatus"] is None and blocked["plantStatus"] == "01"

    def test_submit_of_a_blocked_line_is_refused_on_the_wire(self, client, monkeypatch) -> None:
        monkeypatch.setattr(
            request_service, "plant_status", lambda db, material, plant: "01" if material == OAR_NORMAL else None
        )
        response = client.post("/api/assistant/requests", json=self._body(key="draft-blocked"))
        assert response.status_code == 422, response.text
        assert "blocked in SAP" in response.text

    def test_a_line_declaration_is_recorded_from_the_wire(self, client, factory) -> None:
        """A draft saved before 3-Nov-2026 still sends the description and a
        typed name: accepted, not kept. The declarer is who submitted."""
        response = client.post("/api/assistant/requests", headers={"X-Actor-Id": "J Miller"}, json=self._body(
            key="draft-declare", lines=[
                {"materialId": REPAIR_NONE, "plant": PLANT, "declaration": {
                    "quantity": 2, "conditionDescription": "Seal leaking.", "faultCategory": "SEAL_LEAK",
                    "recommendation": "REPAIRABLE", "attestorName": "Typed Name",
                }},
            ],
        ))
        assert response.status_code == 201, response.text
        sid = response.json()["lines"][0]["sessionId"]
        with factory() as db:
            [row] = db.execute(select(RepairAttestation)).scalars().all()
        assert (row.session_id, row.quantity, row.fault_category) == (sid, Decimal("2"), "SEAL_LEAK")
        assert (row.attestor_name, row.condition_description, row.evidence_reference) == ("J Miller", "", None)

    def test_the_session_trace_and_log_show_the_declaration(self, client) -> None:
        """Contract 1 + 2 (28-Oct-2026): the trace lists the declaration made in
        the visit; the log says which sessions declared and what."""
        response = client.post("/api/assistant/requests", headers={"X-Actor-Id": "J Miller"}, json=self._body(
            key="draft-trace", lines=[
                {"materialId": REPAIR_NONE, "plant": PLANT, "declaration": {
                    "quantity": 1, "faultCategory": "SEAL_LEAK", "recommendation": "SCRAP",
                }},
                {"materialId": REPAIR_EXISTING, "plant": PLANT, "decision": "use_existing"},
            ],
        ))
        assert response.status_code == 201, response.text
        declared_sid, other_sid = (line["sessionId"] for line in response.json()["lines"])

        trace = client.get(f"/api/assistant/sessions/{declared_sid}").json()
        [declaration] = trace["declarations"]
        assert declaration["id"].startswith("ATT-")
        assert (declaration["recommendation"], declaration["faultCategory"]) == ("SCRAP", "SEAL_LEAK")
        assert declaration["conditionDescription"] == ""
        assert Decimal(declaration["quantity"]) == Decimal("1")
        assert (declaration["attestorName"], declaration["evidenceReference"]) == ("J Miller", None)
        assert (declaration["repairDocument"], declaration["repairItem"], declaration["repairDocumentType"]) == (
            None, None, None,
        )
        assert declaration["attestedAt"]
        assert client.get(f"/api/assistant/sessions/{other_sid}").json()["declarations"] == []

        rows = {row["sessionId"]: row for row in client.get("/api/assistant/sessions").json()["items"]}
        assert (rows[declared_sid]["declared"], rows[declared_sid]["declarationRecommendation"]) == (True, "SCRAP")
        assert (rows[other_sid]["declared"], rows[other_sid]["declarationRecommendation"]) == (False, None)

    def test_a_repairable_line_carries_its_declaration_and_an_oar_line_does_not(self, client) -> None:
        """4-Nov-2026: the request page shows a repairable line's declaration
        where an OAR line shows its window and purpose."""
        response = client.post("/api/assistant/requests", headers={"X-Actor-Id": "J Miller"}, json=self._body(
            key="draft-request-declaration", lines=[
                {"materialId": REPAIR_NONE, "plant": PLANT, "declaration": {
                    "quantity": 2, "faultCategory": "SEAL_LEAK", "recommendation": "REPAIRABLE",
                }},
                {"materialId": REPAIR_EXISTING, "plant": PLANT, "decision": "use_existing"},
            ],
        ))
        assert response.status_code == 201, response.text
        request_id = response.json()["requestId"]
        for body in (response.json(), client.get(f"/api/assistant/requests/{request_id}").json()):
            declared, plain = body["lines"]
            assert declared["declaration"]["recommendation"] == "REPAIRABLE"
            assert declared["declaration"]["faultCategory"] == "SEAL_LEAK"
            assert Decimal(declared["declaration"]["quantity"]) == Decimal("2")
            assert declared["declaration"]["attestorName"] == "J Miller"
            assert plain["declaration"] is None
            assert (declared["windowStart"], declared["purpose"]) == (None, None)

    def test_create_then_read_back(self, client, monkeypatch) -> None:
        monkeypatch.setattr(departments, "_names", {"10100": "FINANCE-COMMERCIAL DEPARTMENT"})
        response = client.post("/api/assistant/requests", json=self._body())
        assert response.status_code == 201, response.text
        body = response.json()
        request_id = body["requestId"]
        assert [l["reference"] for l in body["lines"]] == [f"{request_id}/1", f"{request_id}/2"]
        assert body["department"] == "10100"
        assert body["departments"] == ["10100"]
        # The name is the list's, looked up on read; the note is as typed, trimmed.
        assert body["departmentName"] == "FINANCE-COMMERCIAL DEPARTMENT"
        assert body["departmentNote"] == "Shaft 2 conveyor crew"
        assert {(l["departmentName"], l["departmentNote"]) for l in body["lines"]} == {
            ("FINANCE-COMMERCIAL DEPARTMENT", "Shaft 2 conveyor crew")
        }
        assert body["skipped"][0]["materialId"] == CONSUMABLE
        first = body["lines"][0]
        assert (first["plannedQuantity"], first["suggestedQuantity"], first["acceptedQuantity"]) == ("8", "8", "8")
        assert body["lines"][1]["justification"]["kind"] == "NEW_ACQUISITION"
        assert [k[0] for k in client.refreshed] == [OAR_NORMAL]

        again = client.get(f"/api/assistant/requests/{request_id.lower()}")
        assert again.status_code == 200 and again.json()["lines"] == body["lines"]
        listed = client.get("/api/assistant/requests").json()["items"]
        assert listed[0]["requestId"] == request_id and listed[0]["lineCount"] == 2

        session = client.get(f"/api/assistant/sessions/{first['sessionId']}").json()
        assert (session["requestId"], session["lineNo"], session["reference"]) == (request_id, 1, f"{request_id}/1")

    def test_a_resubmitted_draft_is_the_same_request(self, client) -> None:
        first = client.post("/api/assistant/requests", json=self._body(key="draft-twice")).json()
        again = client.post("/api/assistant/requests", json=self._body(key="draft-twice"))
        assert again.status_code == 201
        assert again.json()["requestId"] == first["requestId"] and again.json()["replayed"] is True

    def test_a_refused_line_is_a_422_naming_it(self, client) -> None:
        body = self._body(lines=[
            {"materialId": REPAIR_NEW, "plant": PLANT, "decision": "proceed_new"},  # no reason
        ])
        response = client.post("/api/assistant/requests", json=body)
        assert response.status_code == 422
        assert response.json()["detail"]["line"] == 1

    def test_a_moved_suggestion_is_a_409_with_the_fresh_figure(self, client) -> None:
        body = self._body(lines=[
            {"materialId": OAR_NORMAL, "plant": PLANT, "decision": "proceed", "quantity": "8",
             "windowStart": "2026-08-01", "windowEnd": "2027-03-31", "purpose": "x",
             "seenSuggestedQuantity": "5"},
        ])
        response = client.post("/api/assistant/requests", json=body)
        assert response.status_code == 409
        assert response.json()["detail"]["changed"][0]["suggestedQuantity"] == "8"

    def test_an_unknown_or_mistyped_reference_is_a_404(self, client) -> None:
        assert client.get("/api/assistant/requests/R00000000X").status_code == 404
        assert client.get("/api/assistant/requests/nonsense").status_code == 404


# --- what the suggestion saved (3 Nov 2026) ----------------------------------------


def price(db, material: str, unit_price: str | None, currency: str | None = "ZAR", missing: str | None = None) -> None:
    """I07's staged price for ``material`` at the plant (MBEW VERPR / PEINH)."""
    db.add(StagedMaterialPlant(
        sap_material_number=material, sap_plant_code=PLANT,
        unit_price=None if unit_price is None else Decimal(unit_price),
        currency=currency, price_missing_reason=missing, price_valuation_type="NEW",
        source_table="n_mbew", staging_run_id=1,
    ))
    db.commit()


def locked(material: str, required: str, choice: str | None, quantity: str | None = None, **extra):
    """A line as the 3 Nov screen sends it: required first, then the lock."""
    return oar(
        material, quantity if quantity is not None else required,
        required_quantity=required, quantity_choice=choice, **extra,
    )


def saving_of(db, request_id: str, material: str):
    records = request_service.line_records(db, request_service.lines_of(db, request_id))
    return next(r for r in records if r.session.material_id == material)


class TestSavings:
    """OAR_NORMAL suggests 8 (4 in stock, 1 a month, 12-month ceiling)."""

    def test_the_price_and_saving_queries_are_valid_on_sql_server(self, factory, settings) -> None:
        # SQLite accepts "is_active IS 1"; SQL Server does not, and every non-prod preview 500'd on it (3 Nov).
        from sqlalchemy import event
        from sqlalchemy.dialects import mssql

        seen: list[str] = []
        with factory() as db:

            @event.listens_for(db.get_bind(), "before_execute")
            def _record(conn, clauseelement, multiparams, params, execution_options):
                try:
                    seen.append(str(clauseelement.compile(dialect=mssql.dialect())))
                except Exception:  # noqa: BLE001 -- statements that cannot be compiled standalone
                    pass

            try:
                price(db, OAR_NORMAL, "250.5")
                request_service.preview(db, [(OAR_NORMAL, PLANT)], today=TODAY)
                request_id = create(db, [locked(OAR_NORMAL, "12", "suggested", quantity="8")], settings).request.id
                request_service.line_records(db, request_service.lines_of(db, request_id))
            finally:
                event.remove(db.get_bind(), "before_execute", _record)
        assert any("i7_staged_material_plant" in s for s in seen)
        assert [s for s in seen if re.search(r"\bIS\s+[01]\b", s, re.IGNORECASE)] == []

    def test_locking_the_suggestion_saves_the_difference_at_the_i07_price(self, factory, settings) -> None:
        with factory() as db:
            price(db, OAR_NORMAL, "250.5")
            request_id = create(db, [locked(OAR_NORMAL, "12", "suggested", quantity="8")], settings).request.id
        with factory() as db:
            record = saving_of(db, request_id, OAR_NORMAL)
            saving = record.saving
            assert (saving.required_quantity, saving.suggested_quantity, saving.final_quantity) == (12, 8, 8)
            assert (saving.quantity_choice, saving.units_saved) == ("suggested", 4)
            assert (saving.unit_price, saving.currency, saving.value_saved) == (
                Decimal("250.5"), "ZAR", Decimal("1002.00")
            )
            assert record.plan.planned_quantity == 8 and record.justification is None

    def test_keeping_your_own_number_above_saves_nothing_and_asks_why(self, factory, settings) -> None:
        with factory() as db:
            request_id = create(db, [locked(OAR_NORMAL, "12", "own", **reason())], settings).request.id
        with factory() as db:
            record = saving_of(db, request_id, OAR_NORMAL)
            assert (record.saving.final_quantity, record.saving.units_saved) == (12, 0)
            assert record.justification.kind == "QUANTITY_OVERRIDE"

    def test_keeping_your_own_number_below_needs_a_reason(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestError) as error:
            create(db, [locked(OAR_NORMAL, "5", "own")], settings)
        assert "why 5 rather than the suggested 8" in str(error.value)
        _nothing_written(factory)

        with factory() as db:
            request_id = create(db, [locked(OAR_NORMAL, "5", "own", **reason("Only one pump"))], settings).request.id
        with factory() as db:
            record = saving_of(db, request_id, OAR_NORMAL)
            assert (record.saving.final_quantity, record.saving.units_saved) == (5, 0)
            assert (record.justification.kind, record.justification.free_text) == (
                "QUANTITY_BELOW_SUGGESTION", "Only one pump"
            )

    def test_no_suggestion_counts_nothing(self, factory, settings) -> None:
        with factory() as db:
            line = locked(OAR_NO_HISTORY, "3", "own", seen=None, **reason("New conveyor"))
            request_id = create(db, [line], settings).request.id
        with factory() as db:
            saving = saving_of(db, request_id, OAR_NO_HISTORY).saving
            assert (saving.suggested_quantity, saving.units_saved, saving.value_saved) == (None, None, None)

    def test_not_needed_when_stock_covers_it_saves_nothing(self, factory, settings) -> None:
        # User review, Dec 2026: 6 asked against 20 in stock raises no PR, so nothing is saved.
        with factory() as db:
            price(db, OAR_COVERED, "10")
            line = locked(OAR_COVERED, "6", "suggested", quantity="", seen="0", decision="not_needed")
            request_id = create(db, [line], settings).request.id
        with factory() as db:
            saving = saving_of(db, request_id, OAR_COVERED).saving
            assert (saving.final_quantity, saving.units_saved, saving.value_saved) == (0, 0, Decimal("0.00"))

    def test_not_needed_when_stock_covers_part_saves_only_the_balance(self, factory, settings) -> None:
        # 30 asked, 20 in stock and 0 on order: only the 10 SAP would have bought is saved.
        with factory() as db:
            price(db, OAR_COVERED, "10")
            line = locked(OAR_COVERED, "30", "suggested", quantity="", seen="0", decision="not_needed")
            request_id = create(db, [line], settings).request.id
        with factory() as db:
            saving = saving_of(db, request_id, OAR_COVERED).saving
            assert (saving.final_quantity, saving.units_saved, saving.value_saved) == (0, 10, Decimal("100.00"))

    def test_not_needed_against_a_positive_suggestion_is_not_the_suggestions_saving(self, factory, settings) -> None:
        with factory() as db:
            line = locked(OAR_NORMAL, "6", "own", quantity="", decision="not_needed")
            request_id = create(db, [line], settings).request.id
        with factory() as db:
            assert saving_of(db, request_id, OAR_NORMAL).saving.units_saved == 0

    def test_the_suggestion_cannot_be_used_when_it_is_zero(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestError, match="mark the line not needed"):
            create(db, [locked(OAR_COVERED, "6", "suggested", quantity="0", seen="0")], settings)

    @pytest.mark.parametrize("staged, note", [
        (None, "not in the I07 price data"),
        ((None, "ZAR", "price_token_value"), "placeholder price"),
        (("40", "USD", None), "not stated in ZAR"),
        (("40", None, None), "not stated in ZAR"),
    ])
    def test_no_price_keeps_the_units_and_leaves_the_value_out(self, factory, settings, staged, note) -> None:
        from app.assistant.savings import UnitPrice

        with factory() as db:
            if staged is not None:
                price(db, OAR_NORMAL, *staged)
            request_id = create(db, [locked(OAR_NORMAL, "12", "suggested", quantity="8")], settings).request.id
        with factory() as db:
            saving = saving_of(db, request_id, OAR_NORMAL).saving
            assert saving.units_saved == 4
            assert saving.value_saved is None and saving.unit_price is None
            assert note in UnitPrice(missing=saving.price_missing_reason).note

    def test_nad_counts_one_for_one(self, factory, settings) -> None:
        with factory() as db:
            price(db, OAR_NORMAL, "100", currency="NAD")
            request_id = create(db, [locked(OAR_NORMAL, "12", "suggested", quantity="8")], settings).request.id
        with factory() as db:
            saving = saving_of(db, request_id, OAR_NORMAL).saving
            assert (saving.currency, saving.value_saved) == ("ZAR", Decimal("400.00"))

    @pytest.mark.parametrize("required, choice, quantity, words", [
        ("12", "suggested", "9", "is not the suggested 8"),
        ("12", "own", "10", "is not the 12 you entered"),
        ("0", "own", None, "must be above 0"),
        ("", "own", "8", "enter the quantity you need"),
        ("12", None, "8", "use the suggested quantity or your own"),
    ])
    def test_a_lock_that_does_not_match_is_refused(self, factory, settings, required, choice, quantity, words) -> None:
        with factory() as db, pytest.raises(request_service.RequestError, match=words):
            create(db, [locked(OAR_NORMAL, required, choice, quantity=quantity)], settings)
        _nothing_written(factory)

    def test_a_screen_without_a_required_quantity_records_no_saving(self, factory, settings) -> None:
        with factory() as db:
            request_id = create(db, [oar(OAR_NORMAL, "8")], settings).request.id
        with factory() as db:
            assert saving_of(db, request_id, OAR_NORMAL).saving is None
            assert count(db, QuantitySavingRecord) == 0

    def test_a_moved_suggestion_is_still_a_conflict_not_a_mismatch(self, factory, settings) -> None:
        with factory() as db, pytest.raises(request_service.RequestConflict):
            create(db, [locked(OAR_NORMAL, "12", "suggested", quantity="7", seen="7")], settings)


class TestSavingsRoutes:
    client = TestRoutes.client
    _body = TestRoutes._body

    def test_preview_carries_the_unit_price(self, client, factory) -> None:
        with factory() as db:
            price(db, OAR_NORMAL, "250.5")
        response = client.post("/api/assistant/requests/preview", json={
            "materials": [{"materialId": OAR_NORMAL, "plant": PLANT}, {"materialId": OAR_ABOVE, "plant": PLANT}],
        })
        priced, unpriced = response.json()["lines"]
        assert priced["unitPrice"] == {"price": "250.5000", "currency": "ZAR", "missing": None, "note": None}
        assert unpriced["unitPrice"]["price"] is None
        assert unpriced["unitPrice"]["note"] == "No price: not in the I07 price data for this plant"

    def test_create_reads_the_saving_back(self, client, factory) -> None:
        with factory() as db:
            price(db, OAR_NORMAL, "250.5")
        line = {"materialId": OAR_NORMAL, "plant": PLANT, "decision": "proceed", "quantity": "8",
                "windowStart": "2026-08-01", "windowEnd": "2027-03-31", "purpose": "Mill 3",
                "seenSuggestedQuantity": "8", "requiredQuantity": "12", "quantityChoice": "suggested"}
        response = client.post("/api/assistant/requests", json=self._body(key="draft-saving-1", lines=[line]))
        assert response.status_code == 201, response.text
        assert response.json()["lines"][0]["saving"] == {
            "requiredQuantity": "12", "suggestedQuantity": "8", "finalQuantity": "8",
            "quantityChoice": "suggested", "unitsSaved": "4", "unitPrice": "250.5000",
            "currency": "ZAR", "valueSaved": "1002.00", "priceNote": None,
        }


# --- the suggestion sized by demand pattern (27 Nov 2026) --------------------------

from app.initiatives.i13 import demand_pattern as _dp  # noqa: E402

#: Real non-prod histories, Apr 2024 - Mar 2026 (see tests/i13/test_demand_pattern.py).
_HISTORIES = {
    "5000021964": [5, 0, 0, 0, 0, 0, 0, 5, 0, 0, 3, 1, 0, 0, 0, 5, 0, 0, 3, 0, 0, 1, 0, 0],  # Intermittent
    "5000021468": [10, 14, 10, 37, 6, 12, 0, 0, 0, 0, 0, 0, 0, 0, 5, 7, 20, 6, 10, 0, 0, 0, 0, 0],  # Lumpy
    "5000014848": [0, 0, 0, 0, 0, 0, 30, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0],  # none
    "5000036928": [15, 4, 17, 5, 1, 7, 13, 12, 17, 12, 8, 9, 10, 12, 11, 14, 7, 13, 5, 9, 10, 9, 7, 5],  # Smooth
}
SEAL, ROLLER, FIRST_AID, FILTER = _HISTORIES


def _pattern_assessment(material: str):
    values = _HISTORIES[material]
    months = [_dp._month_name(2024 * 12 + 3 + i) for i in range(len(values))]
    history = _dp.PatternHistory(series=tuple(_dp.history_window(zip(months, values), "2026-03", 24)), last_month="2026-03")
    stock = Decimal("4") if material == FILTER else Decimal("0")
    return build_i13(
        material=material,
        plant=PLANT,
        metric=watch_metric(material=material, stock_on_hand=stock),
        cross_plant_stock=(),
        requested_quantity=None,
        pattern_history=history,
    )


class TestPatternSuggestion:
    """With I13_QTY_PATTERN_ENABLED the assessment carries the months, and
    preview, submit and the conversation size the suggestion from them."""

    @pytest.fixture
    def pfactory(self, monkeypatch):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine, tables=_TABLES)
        monkeypatch.setattr(request_service, "route", lambda db, material, plant: _routed(material))
        monkeypatch.setattr(request_service, "_assessment_for", lambda db, routed, **kw: _pattern_assessment(routed.material_id))
        monkeypatch.setattr(session_module, "_assessment_for", lambda db, routed, **kw: _pattern_assessment(routed.material_id))
        monkeypatch.setattr(session_module, "route", lambda db, material, plant: _routed(material))
        return sessionmaker(bind=engine)

    @pytest.fixture
    def psettings(self, settings):
        return settings.model_copy(update={"i13_qty_pattern_enabled": True})

    @staticmethod
    def line(material, required, choice, quantity=None, *, end="2027-02-27", seen=None, **extra):
        return request_service.LineAnswers(
            material_id=material, plant=PLANT, decision="proceed",
            quantity=quantity if quantity is not None else required,
            window_start="2026-11-27", window_end=end, purpose="Loader cab",
            required_quantity=required, quantity_choice=choice,
            seen_suggested_quantity=seen, check_seen=True, **extra,
        )

    def test_preview_sends_the_months_and_sizes_nothing_before_the_window(self, pfactory, psettings) -> None:
        with pfactory() as db:
            lines = {
                line.material_id: line
                for line in request_service.preview(db, [(SEAL, PLANT), (FILTER, PLANT)], today=TODAY, settings=psettings)
            }
        seal, filt = lines[SEAL], lines[FILTER]
        assert seal.pattern["pattern"] == "INTERMITTENT" and seal.pattern["lastMonth"] == "2026-03"
        assert len(seal.pattern["series"]) == 24 and seal.suggestion.quantity is None
        # Smooth is sized to the window too (30-Nov-2026), so nothing yet.
        assert filt.pattern["pattern"] == "SMOOTH" and filt.suggestion.quantity is None

    def test_preview_sends_the_high_value_rule_and_open_po_lines(self, pfactory, psettings, monkeypatch) -> None:
        from datetime import date as _date

        from app.initiatives.i13.open_po_lines import OpenPoLine

        found = [OpenPoLine("4500000001", "00010", Decimal("6"), _date(2027, 1, 15))]
        monkeypatch.setattr(request_service, "_open_po_lines", lambda db, material, plant: found)
        with pfactory() as db:
            (line,) = request_service.preview(db, [(FILTER, PLANT)], today=TODAY, settings=psettings)
        assert line.open_po_lines == found
        assert line.high_value == {"item": Decimal("50000"), "procurement": Decimal("200000")}
        off = psettings.model_copy(update={"i13_high_value_item_zar": None, "i13_high_value_pr_zar": None})
        with pfactory() as db:
            (line,) = request_service.preview(db, [(FILTER, PLANT)], today=TODAY, settings=off)
        assert line.high_value is None

    def test_use_n_on_smooth_is_checked_against_the_window_and_saves(self, pfactory, psettings) -> None:
        # 3 months: 9.67 x 3 + 9.2 buffer = 39 -- the plan before the 4 in stock
        # (Dec 2026). The saving is in new PR: 50 needs 46, 39 needs 35.
        with pfactory() as db:
            price(db, FILTER, "100")
            request_id = create(db, [self.line(FILTER, "50", "suggested", "39", seen="39")], psettings).request.id
        with pfactory() as db:
            record = saving_of(db, request_id, FILTER)
            assert (record.saving.suggested_quantity, record.saving.units_saved) == (39, 11)
            assert record.saving.value_saved == 1100

    def test_use_suggested_reserves_the_whole_plan_above_the_need(self, pfactory, psettings) -> None:
        """The plan (39) is above the need (20): "Use suggested" reserves the
        39 the window is planned to take (23 Dec 2026), and saves nothing."""
        with pfactory() as db:
            price(db, FILTER, "100")
            request_id = create(db, [self.line(FILTER, "20", "suggested", "39", seen="39")], psettings).request.id
            with pytest.raises(request_service.RequestError, match="not the suggested 39"):
                create(db, [self.line(FILTER, "20", "suggested", "20", seen="39")], psettings, key="k2")
        with pfactory() as db:
            record = saving_of(db, request_id, FILTER)
            assert (record.saving.suggested_quantity, record.saving.units_saved) == (39, 0)
            assert record.plan.planned_quantity == 39

    def test_below_the_plan_needs_no_reason(self, pfactory, psettings) -> None:
        """Only a number above the plan needs a reason now -- the 3 Nov rule
        for one below was about a net suggestion, which this no longer is."""
        with pfactory() as db:
            price(db, FILTER, "100")
            request_id = create(db, [self.line(FILTER, "10", "own", seen="39")], psettings).request.id
        with pfactory() as db:
            record = saving_of(db, request_id, FILTER)
            assert record.justification is None and record.saving.units_saved == 0

    def test_smooths_old_full_year_number_is_a_conflict(self, pfactory, psettings) -> None:
        with pfactory() as db, pytest.raises(request_service.RequestConflict):
            create(db, [self.line(FILTER, "120", "suggested", "108", seen="108")], psettings)

    def test_use_n_on_intermittent_is_checked_against_the_window_and_saves(self, pfactory, psettings) -> None:
        with pfactory() as db:
            price(db, SEAL, "434.14")
            request_id = create(db, [self.line(SEAL, "10", "suggested", "7", seen="7")], psettings).request.id
        with pfactory() as db:
            record = saving_of(db, request_id, SEAL)
            assert (record.saving.suggested_quantity, record.saving.units_saved) == (7, 3)
            assert record.plan.planned_quantity == 7 and record.justification is None

    def test_a_number_from_another_window_is_a_conflict(self, pfactory, psettings) -> None:
        # The screen showed 7 (3 months); the window submitted is 6 months: 10.
        with pfactory() as db, pytest.raises(request_service.RequestConflict):
            create(db, [self.line(SEAL, "10", "suggested", "7", end="2027-05-27", seen="7")], psettings)

    def test_above_an_intermittent_suggestion_still_needs_a_reason(self, pfactory, psettings) -> None:
        with pfactory() as db, pytest.raises(request_service.RequestError) as error:
            create(db, [self.line(SEAL, "10", "own", seen="7")], psettings)
        assert "reason" in str(error.value).lower()

    def test_lumpy_is_a_guide_no_reason_either_way_and_no_saving(self, pfactory, psettings) -> None:
        with pfactory() as db:
            price(db, ROLLER, "44.03")
            above = create(db, [self.line(ROLLER, "60", "own", end="2027-05-27", seen="40")], psettings, key="k1").request.id
            below = create(db, [self.line(ROLLER, "10", "own", end="2027-05-27", seen="40")], psettings, key="k2").request.id
            guide = create(db, [self.line(ROLLER, "60", "suggested", "40", end="2027-05-27", seen="40")], psettings, key="k3").request.id
        with pfactory() as db:
            for request_id in (above, below, guide):
                record = saving_of(db, request_id, ROLLER)
                assert record.justification is None
                assert record.saving.suggested_quantity is None and record.saving.units_saved is None
            suggestion = db.execute(select(QuantitySuggestionRecord)).scalars().first()
            assert suggestion.suggested_quantity is None and "Rough guide" in suggestion.suggestion_reason

    def test_no_pattern_takes_the_requesters_number_without_a_reason(self, pfactory, psettings) -> None:
        with pfactory() as db:
            request_id = create(db, [self.line(FIRST_AID, "20", "own", end="2027-05-27")], psettings).request.id
        with pfactory() as db:
            record = saving_of(db, request_id, FIRST_AID)
            assert record.justification is None and record.plan.planned_quantity == 20
            assert record.saving.units_saved is None


class TestBalanceToBuy:
    """User review, Dec 2026: only what stock and open PO do not cover is bought."""

    def test_covered_request_buys_nothing(self) -> None:
        assert savings.balance_to_buy(Decimal("30000"), Decimal("73150")) == 0

    def test_partly_covered_request_buys_the_balance(self) -> None:
        assert savings.balance_to_buy(Decimal("100000"), Decimal("73150")) == Decimal("26850")

    def test_unknown_holding_is_not_read_as_zero_cover(self) -> None:
        assert savings.balance_to_buy(Decimal("8"), None) == 8

    def test_not_needed_against_zero_suggestion_saves_the_balance_only(self) -> None:
        held = Decimal("73150")
        assert savings.units_saved(Decimal("30000"), Decimal("0"), Decimal("0"), not_needed=True, held=held) == 0
        assert savings.units_saved(Decimal("100000"), Decimal("0"), Decimal("0"), not_needed=True, held=held) == Decimal(
            "26850"
        )

    def test_gross_saving_is_the_new_pr_avoided(self) -> None:
        """The suggestion is a reservation before stock and open PO (Dec 2026):
        the saving is your new PR less the suggestion's, never stock."""
        held = Decimal("5")
        # Need 25, plan 12: your PR 20, the suggestion's 7 -> 13 saved.
        assert savings.units_saved(Decimal("25"), Decimal("12"), Decimal("12"), held=held, gross=True) == 13
        # Need 4, all covered by stock: nothing bought either way.
        assert savings.units_saved(Decimal("4"), Decimal("12"), Decimal("4"), held=held, gross=True) == 0
        # Your own number: nothing saved.
        assert savings.units_saved(Decimal("25"), Decimal("12"), Decimal("25"), held=held, gross=True) == 0
        # The net rule (gross off) is unchanged.
        assert savings.units_saved(Decimal("25"), Decimal("7"), Decimal("7"), held=held) == 18
