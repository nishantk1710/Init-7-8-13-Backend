"""Following a request through SAP's HOD approval -- app/assistant/rr_approval.py and the screens.

The rules are pure functions and tested as such, with the cases measured on QA
(11 Dec 2026). The sync runs on SQLite against stand-in ``n_zmm_*`` tables holding
what the views hand over (keys zero-stripped, dates ISO text, values decimal text),
on a real request built by ``test_requests``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.api.assistant import approval_view
from app.assistant import requests as request_service
from app.assistant import rr_approval, rr_approvers
from app.assistant.rr_approval import (
    APPROVED,
    CANCELLED,
    NOT_RAISED,
    PENDING,
    REJECTED,
    RESERVED,
    LevelRecord,
    line_status,
    parse_bands,
    request_status,
)
from app.core.config import get_settings
from app.core.db import get_db
from app.models.base import Base
from app.models.reservation_request_link import ReservationRequestLink
from tests.assistant.test_requests import (  # noqa: F401 -- pytest fixtures
    OAR_ABOVE,
    OAR_NORMAL,
    PLANT,
    REPAIR_NEW,
    create,
    every_case,
    factory,
    settings,
)

BANDS = parse_bands("50000:1,200000:2,*:3")
CREATED = date(2026, 11, 3)


def lv(*marks: str, on: date | None = None) -> list[LevelRecord]:
    return [LevelRecord(m or None, "HOD" if m else None, on if m else None) for m in marks]


# --- the bands ---------------------------------------------------------------------------


class TestBands:
    @pytest.mark.parametrize(
        ("value", "levels"),
        [
            ("0", 1),
            ("50000", 1),  # "up to R 50,000": the limit itself is HOD 1 only
            ("50000.001", 2),
            ("200000", 2),
            ("200000.01", 3),
            ("385548", 3),
            ("9999999", 3),
        ],
    )
    def test_the_measured_bands(self, value, levels) -> None:
        assert BANDS.levels_for(Decimal(value)) == levels

    def test_an_unknown_value_needs_one_level(self) -> None:
        assert BANDS.levels_for(None) == 1

    @pytest.mark.parametrize(
        "raw",
        ["", "abc", "50000", "50000:5", "x:1", "200000:2,50000:1", "50000:2,200000:1", "50000:2,*:1"],
    )
    def test_a_malformed_setting_is_refused(self, raw) -> None:
        with pytest.raises(ValueError):
            parse_bands(raw)

    def test_without_a_star_the_last_band_covers_everything_above(self) -> None:
        assert parse_bands("50000:1,200000:2").levels_for(Decimal("1e9")) == 2

    def test_a_malformed_setting_falls_back_to_the_default_rather_than_failing(self, caplog) -> None:
        bad = get_settings().model_copy(update={"assistant_rr_bands": "fifty thousand"})
        assert rr_approval.bands(bad) == BANDS
        assert "ASSISTANT_RR_BANDS" in caplog.text


# --- one line ------------------------------------------------------------------------------


class TestLineStatus:
    def test_nothing_approved_waits_on_hod_1_since_the_rr_was_raised(self) -> None:
        s = line_status(lv("", "", "", ""), value=Decimal("514.41"), bands=BANDS, created_on=CREATED)
        assert (s.status, s.current_level, s.levels_needed, s.pending_since) == (PENDING, 1, 1, CREATED)
        assert s.states == ("pending", "not_required", "not_required", "not_required")

    def test_a_mid_value_line_waits_on_hod_2_since_hod_1_approved(self) -> None:
        s = line_status(lv("A", "", "", "", on=date(2026, 11, 4)), value=Decimal("65794"), bands=BANDS, created_on=CREATED)
        assert (s.status, s.current_level, s.levels_needed, s.pending_since) == (PENDING, 2, 2, date(2026, 11, 4))
        assert s.states == ("approved", "pending", "not_required", "not_required")

    def test_a_high_value_line_shows_hod_3_still_to_come(self) -> None:
        s = line_status(lv("A", "", "", ""), value=Decimal("385548"), bands=BANDS)
        assert s.states == ("approved", "pending", "waiting", "not_required")

    def test_every_level_approved_and_no_reservation_yet_is_approved(self) -> None:
        s = line_status(lv("A", "A", "A", ""), value=Decimal("385548"), bands=BANDS)
        assert (s.status, s.current_level, s.pending_since) == (APPROVED, None, None)

    def test_the_reservation_makes_it_reserved(self) -> None:
        s = line_status(lv("A", "A", "A", ""), value=Decimal("385548"), bands=BANDS, reservation="2041345")
        assert (s.status, s.levels_needed) == (RESERVED, 3)

    def test_sap_reserving_after_fewer_levels_than_the_band_means_they_were_enough(self) -> None:
        s = line_status(lv("A", "", "", ""), value=Decimal("120000"), bands=BANDS, reservation="2041345")
        assert (s.status, s.levels_needed) == (RESERVED, 1)
        assert s.states == ("approved", "not_required", "not_required", "not_required")

    def test_an_approval_beyond_the_band_raises_the_levels_needed(self) -> None:
        s = line_status(lv("A", "A", "", ""), value=Decimal("5000"), bands=BANDS)
        assert (s.status, s.levels_needed) == (APPROVED, 2)

    def test_a_blank_level_below_one_with_a_status_is_skipped_not_pending(self) -> None:
        s = line_status(lv("", "A", "", ""), value=Decimal("150000"), bands=BANDS)
        assert s.status == APPROVED
        assert s.states == ("skipped", "approved", "not_required", "not_required")

    def test_skipped_then_waiting_on_the_next(self) -> None:
        s = line_status(lv("", "A", "", "", on=date(2026, 11, 9)), value=Decimal("300000"), bands=BANDS)
        assert (s.status, s.current_level, s.pending_since) == (PENDING, 3, date(2026, 11, 9))
        assert s.states == ("skipped", "approved", "pending", "not_required")

    def test_a_rejection_stops_the_chain(self) -> None:
        s = line_status(lv("A", "R", "", ""), value=Decimal("300000"), bands=BANDS)
        assert (s.status, s.current_level) == (REJECTED, 2)
        assert s.states == ("approved", "rejected", "not_required", "not_required")

    def test_a_deleted_item_is_cancelled(self) -> None:
        s = line_status(lv("A", "", "", ""), value=Decimal("65794"), bands=BANDS, deleted=True)
        assert (s.status, s.current_level) == (CANCELLED, None)
        assert "waiting" not in s.states and "pending" not in s.states

    def test_level_4_counts_when_sap_fills_it_in(self) -> None:
        s = line_status(lv("A", "A", "A", "A"), value=Decimal("2000000"), bands=BANDS)
        assert (s.status, s.levels_needed) == (APPROVED, 4)

    def test_statuses_are_read_as_sap_pads_them(self) -> None:
        s = line_status([LevelRecord(" a "), LevelRecord(" ")], value=Decimal("65794"), bands=BANDS)
        assert s.states[:2] == ("approved", "pending")

    def test_an_unknown_status_code_is_not_taken_for_an_approval(self) -> None:
        s = line_status([LevelRecord("X")], value=Decimal("100"), bands=BANDS)
        assert (s.status, s.current_level) == (PENDING, 1)


class TestRequestStatus:
    @pytest.mark.parametrize(
        ("lines", "status"),
        [
            ([], NOT_RAISED),
            ([RESERVED, PENDING, REJECTED], REJECTED),
            ([RESERVED, PENDING, APPROVED], PENDING),
            ([RESERVED, APPROVED], APPROVED),
            ([RESERVED, CANCELLED], RESERVED),
            ([CANCELLED, CANCELLED], CANCELLED),
        ],
    )
    def test_the_line_most_needing_attention_wins(self, lines, status) -> None:
        assert request_status(lines) == status


# --- the sync -----------------------------------------------------------------------------

_HEADER_COLUMNS = ("request", "text", "department_code", "created_on", "created_by")
_ITEM_COLUMNS = (
    "request", "request_item", "material", "plant", "item_value", "deleted", "reservation",
    *(f"approval_{n}_{part}" for n in range(1, 5) for part in ("status", "by", "on")),
)
_RESAPPR_COLUMNS = ("approver", "approval_level", "department_code", "company_code", "valid_from", "valid_to")


@pytest.fixture(autouse=True)
def _no_sap_names(monkeypatch):
    names = {"HOD1A": "Thandi Hod", "HODX": "Pieter Approver"}
    monkeypatch.setattr(approval_view, "name_for", lambda user: names.get((user or "").upper()))
    monkeypatch.setattr(rr_approvers, "name_for", lambda user: names.get((user or "").upper()))
    rr_approvers.clear_cache()
    yield
    rr_approvers.clear_cache()


@pytest.fixture
def sap(factory):
    """Stand-ins for the views, and the link table."""
    engine = factory.kw["bind"]
    Base.metadata.create_all(engine, tables=[ReservationRequestLink.__table__])
    with engine.begin() as c:
        c.execute(text(f"CREATE TABLE n_zmm_resreq ({', '.join(f'{col} TEXT' for col in _HEADER_COLUMNS)})"))
        c.execute(text(f"CREATE TABLE n_zmm_resreq_itm ({', '.join(f'{col} TEXT' for col in _ITEM_COLUMNS)})"))
        c.execute(text(f"CREATE TABLE n_zmm_resappr ({', '.join(f'{col} TEXT' for col in _RESAPPR_COLUMNS)})"))
    return engine


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def header(engine, rr: str, sgtxt: str, *, created_on: str | None = None, department: str = "10100") -> None:
    with engine.begin() as c:
        c.execute(
            text("INSERT INTO n_zmm_resreq VALUES (:r, :t, :d, :c, 'REQUESTER1')"),
            {"r": rr, "t": sgtxt, "d": department, "c": created_on or today()},
        )


def item(engine, rr: str, no: str, material: str, value: str, *marks: str, reservation: str = "", deleted: str = "",
         on: str | None = None) -> None:
    row = dict.fromkeys(_ITEM_COLUMNS)
    row.update(request=rr, request_item=no, material=material, plant=PLANT, item_value=value, deleted=deleted,
               reservation=reservation)
    for n in range(1, 5):
        mark = marks[n - 1] if n <= len(marks) else ""
        row[f"approval_{n}_status"] = mark
        row[f"approval_{n}_by"] = "HODX" if mark else ""
        row[f"approval_{n}_on"] = (on or today()) if mark else None
    with engine.begin() as c:
        c.execute(text(f"DELETE FROM n_zmm_resreq_itm WHERE request = :r AND request_item = :i"), {"r": rr, "i": no})
        c.execute(
            text(f"INSERT INTO n_zmm_resreq_itm VALUES ({', '.join(':' + col for col in _ITEM_COLUMNS)})"), row
        )


def approver(engine, user: str, level: int, department: str = "10100", company: str = "", valid_to: str = "") -> None:
    with engine.begin() as c:
        c.execute(
            text("INSERT INTO n_zmm_resappr VALUES (:u, :l, :d, :c, '', :v)"),
            {"u": user, "l": str(level), "d": department, "c": company, "v": valid_to},
        )


@pytest.fixture
def request_id(factory, settings, sap) -> str:
    with factory() as db:
        return create(db, every_case(), settings).request.id


def run(factory, settings, **kw):
    with factory() as db:
        result = rr_approval.sync(db, settings=settings, **kw)
        db.commit()
        return result


def rows(factory) -> dict[tuple[str, str], ReservationRequestLink]:
    with factory() as db:
        found = db.execute(select(ReservationRequestLink)).scalars().all()
        db.expunge_all()
        return {(r.rr_number, r.rr_item): r for r in found}


def line_of(factory, request_id: str, material: str):
    with factory() as db:
        return next(s for s in request_service.lines_of(db, request_id) if s.material_id == material)


class TestSync:
    def test_ties_each_rr_item_to_its_line_by_material_and_plant(self, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "10", OAR_NORMAL, "514.410", "A", reservation="2041345")
        item(sap, "RR10235775", "20", REPAIR_NEW, "65794.000", "A")
        item(sap, "RR10235775", "30", "4000009999", "10.000")  # not on the request

        result = run(factory, settings)

        assert (result.sap_requests, result.items, result.added, result.unmatched) == (1, 2, 2, 1)
        found = rows(factory)
        oar, repair = found[("RR10235775", "10")], found[("RR10235775", "20")]
        assert (oar.request_id, oar.session_id, oar.status) == (request_id, line_of(factory, request_id, OAR_NORMAL).id, RESERVED)
        assert oar.reservation_number == "2041345"
        assert (repair.line_no, repair.status, repair.current_level, repair.levels_needed) == (
            line_of(factory, request_id, REPAIR_NEW).line_no, PENDING, 2, 2)
        assert repair.item_value == Decimal("65794.000") and repair.department_code == "10100"
        assert (repair.level1_status, repair.level1_by, repair.level2_status) == ("A", "HODX", None)
        assert repair.is_current

    def test_the_request_id_is_found_among_other_words_and_sap_padded_materials_still_match(
        self, factory, settings, request_id, sap
    ) -> None:
        header(sap, "RR10235776", f"Shaft 2 crew {request_id.lower()} urgent")
        item(sap, "RR10235776", "10", "00000000" + OAR_NORMAL, "514.41")
        assert run(factory, settings).items == 1

    def test_an_rr_raised_before_the_request_cannot_name_it(self, factory, settings, request_id, sap) -> None:
        header(sap, "RR10000001", request_id, created_on=(datetime.now(timezone.utc).date() - timedelta(days=5)).isoformat())
        item(sap, "RR10000001", "10", OAR_NORMAL, "514.41")
        assert run(factory, settings).items == 0

    def test_a_second_pass_follows_sap_and_says_what_moved(self, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "20", REPAIR_NEW, "65794.000", "A")
        run(factory, settings)
        first = rows(factory)[("RR10235775", "20")]

        again = run(factory, settings, now=datetime.now(timezone.utc) + timedelta(minutes=15))
        assert (again.added, again.changed, again.removed) == (0, 0, 0)

        item(sap, "RR10235775", "20", REPAIR_NEW, "65794.000", "A", "A", reservation="2041345")
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        moved = run(factory, settings, now=later)
        assert (moved.added, moved.changed) == (0, 1)
        row = rows(factory)[("RR10235775", "20")]
        assert (row.status, row.reservation_number, row.id) == (RESERVED, "2041345", first.id)
        assert row.status_changed_at.replace(tzinfo=timezone.utc) == later

    def test_an_rr_that_stops_naming_the_request_is_unlinked(self, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "10", OAR_NORMAL, "514.41")
        run(factory, settings)
        with sap.begin() as c:
            c.execute(text("UPDATE n_zmm_resreq SET text = 'Test Reservation'"))
        assert run(factory, settings).removed == 1
        assert rows(factory) == {}

    def test_a_line_raised_again_reads_the_newer_rr_and_keeps_the_older_as_earlier(
        self, factory, settings, request_id, sap
    ) -> None:
        header(sap, "RR10235770", request_id)
        item(sap, "RR10235770", "10", OAR_ABOVE, "120000", "R")
        header(sap, "RR10235790", request_id)
        item(sap, "RR10235790", "10", OAR_ABOVE, "120000")
        run(factory, settings)
        found = rows(factory)
        assert not found[("RR10235770", "10")].is_current and found[("RR10235790", "10")].is_current
        with factory() as db:
            approvals = approval_view.line_approvals(db, [line_of(factory, request_id, OAR_ABOVE).id], settings=settings)
        line = next(iter(approvals.by_session.values()))
        assert (line.rr_number, line.status) == ("RR10235790", "pending")
        assert [(e.rr_number, e.status) for e in line.earlier] == [("RR10235770", "rejected")]
        assert approvals.rr_numbers == ["RR10235770", "RR10235790"]

    def test_scoped_to_one_request(self, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "10", OAR_NORMAL, "514.41")
        assert run(factory, settings, request_ids=["RNOTHING01"]).note == "no request to follow"
        assert run(factory, settings, request_ids=[request_id]).items == 1

    def test_unreadable_views_change_nothing(self, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "10", OAR_NORMAL, "514.41")
        run(factory, settings)
        with sap.begin() as c:
            c.execute(text("DROP TABLE n_zmm_resreq_itm"))
        result = run(factory, settings)
        assert "not readable" in result.note
        assert len(rows(factory)) == 1

    def test_off_reads_nothing(self, factory, settings, request_id, sap) -> None:
        off = settings.model_copy(update={"assistant_rr_approval_enabled": False})
        assert "off" in run(factory, off).note

    def test_the_scheduled_job_commits(self, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "10", OAR_NORMAL, "514.41")
        assert "1 item(s)" in rr_approval.run_job(settings, session_factory=factory)
        assert len(rows(factory)) == 1


# --- the screens ---------------------------------------------------------------------------


class TestApprovers:
    def test_the_departments_listed_approvers_for_the_pending_level(self, factory, settings, sap) -> None:
        approver(sap, "hod1a", 1)
        approver(sap, "HOD1B", 1)
        approver(sap, "HOD1A", 1)  # listed twice: shown once
        approver(sap, "HOD2", 2)
        approver(sap, "OTHER", 1, department="20602")
        approver(sap, "EXPIRED", 1, valid_to="2020-12-31")
        with factory() as db:
            found = rr_approvers.approvers_for(db, department="10100", level=1, plant=PLANT, today=date(2026, 12, 11),
                                               settings=settings)
        assert [(a.user_id, a.name) for a in found] == [("HOD1A", "Thandi Hod"), ("HOD1B", None)]

    def test_a_plants_company_code_picks_between_two_listings_of_one_department(self, factory, settings, sap) -> None:
        approver(sap, "IN1000", 1, department="20602", company="1000")
        approver(sap, "IN1050", 1, department="20602", company="1050")
        mapped = settings.model_copy(update={"assistant_rr_plant_company_codes": "1300:1050, bad"})
        with factory() as db:
            found = rr_approvers.approvers_for(db, department="20602", level=1, plant="1300", today=date(2026, 12, 11),
                                               settings=mapped)
        assert [a.user_id for a in found] == ["IN1050"]

    def test_an_unreadable_matrix_lists_nobody(self, factory, settings) -> None:
        with factory() as db:
            assert rr_approvers.approvers_for(db, department="10100", level=1, plant=PLANT, today=date(2026, 12, 11),
                                              settings=settings) == []


class TestRoutes:
    @pytest.fixture
    def client(self, factory, settings, monkeypatch, sap):
        from app.api.assistant import requests_router
        from app.main import create_app

        monkeypatch.setattr(requests_router, "_names", lambda materials: {})
        app = create_app()

        def _db():
            with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_settings] = lambda: settings
        yield TestClient(app)
        app.dependency_overrides.clear()

    def test_each_line_carries_its_approval(self, client, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "20", REPAIR_NEW, "65794.000", "A", on="2026-11-04")
        approver(sap, "HODX", 2)
        run(factory, settings)

        body = client.get(f"/api/assistant/requests/{request_id}").json()
        assert body["approvalStatus"] == "pending" and body["sapRequests"] == ["RR10235775"]
        lines = {line["materialId"]: line for line in body["lines"]}
        assert lines[OAR_NORMAL]["approval"] is None
        approval = lines[REPAIR_NEW]["approval"]
        assert approval["status"] == "pending" and approval["rrNumber"] == "RR10235775"
        assert (approval["currentLevel"], approval["levelsNeeded"], approval["itemValue"]) == (2, 2, "65794.000")
        assert approval["pendingSince"] == "2026-11-04" and approval["overdue"] is True
        assert approval["approvers"] == [{"userId": "HODX", "name": "Pieter Approver"}]
        assert [(lvl["state"], lvl["by"], lvl["byName"]) for lvl in approval["levels"]] == [
            ("approved", "HODX", "Pieter Approver"), ("pending", None, None),
            ("not_required", None, None), ("not_required", None, None),
        ]

    def test_the_session_trace_carries_its_lines_approval(self, client, factory, settings, request_id, sap) -> None:
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "20", REPAIR_NEW, "65794.000", "A", "A", reservation="2041345")
        run(factory, settings)
        session_id = line_of(factory, request_id, REPAIR_NEW).id
        response = client.get(f"/api/assistant/sessions/{session_id}")
        assert response.status_code == 200, response.text
        assert response.json()["approval"]["status"] == "reserved"
        assert response.json()["approval"]["reservationNumber"] == "2041345"

    def test_the_list_shows_and_filters_by_approval(self, client, factory, settings, request_id, sap) -> None:
        with factory() as db:
            other = create(db, every_case(), settings, key="draft-other").request.id
        header(sap, "RR10235775", request_id)
        item(sap, "RR10235775", "10", OAR_NORMAL, "514.41", "R")
        run(factory, settings)

        listed = {r["requestId"]: r["approvalStatus"] for r in client.get("/api/assistant/requests").json()["items"]}
        assert listed == {request_id: "rejected", other: "not_raised"}
        rejected = client.get("/api/assistant/requests", params={"approvalStatus": "rejected"}).json()["items"]
        assert [r["requestId"] for r in rejected] == [request_id]
        not_raised = client.get("/api/assistant/requests", params={"approvalStatus": "not_raised"}).json()["items"]
        assert [r["requestId"] for r in not_raised] == [other]
        assert client.get("/api/assistant/requests", params={"approvalStatus": "bogus"}).status_code == 422

    def test_without_the_table_the_screens_leave_approval_out_rather_than_fail(
        self, client, factory, settings, request_id, sap
    ) -> None:
        with sap.begin() as c:
            c.execute(text("DROP TABLE reservation_request_link"))
        detail = client.get(f"/api/assistant/requests/{request_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["approvalStatus"] is None
        assert all(line["approval"] is None for line in detail.json()["lines"])
        listed = client.get("/api/assistant/requests", params={"approvalStatus": "pending"})
        assert listed.status_code == 200 and listed.json()["items"][0]["approvalStatus"] is None

    def test_off_hides_it_and_ignores_the_filter(self, client, factory, settings, request_id, sap) -> None:
        client.app.dependency_overrides[get_settings] = lambda: settings.model_copy(
            update={"assistant_rr_approval_enabled": False}
        )
        body = client.get("/api/assistant/requests", params={"approvalStatus": "rejected"}).json()
        assert [r["approvalStatus"] for r in body["items"]] == [None]
