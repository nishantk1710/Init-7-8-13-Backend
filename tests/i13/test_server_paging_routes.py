"""The routes behind server-side paging (20 Oct 2026): filters as query
parameters, totals in ``X-Total-Count``, and the ``/counts`` endpoints the
dashboard's bars read instead of loading rows.

The stored snapshot is the SQLite one from ``test_server_paging``; the ACT
queue is its own SQLite table. No Azure SQL needed.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i13.deps import snapshot_or_live
from app.core.config import get_settings
from app.core.db import get_db
from app.main import create_app
from app.models.base import Base
from app.models.i13_act_exception import ActExceptionRecord
from tests.i13.test_server_paging import stored  # noqa: F401 -- the fixture

API = f"{get_settings().api_prefix}/i13"


@pytest.fixture
def client(stored, monkeypatch):  # noqa: F811
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[ActExceptionRecord.__table__])
    factory = sessionmaker(bind=engine)
    with factory() as session:
        for i, (status, owner) in enumerate(
            [("OPEN", None), ("OPEN", "u1"), ("AWAITING_REQUESTER", "u2"), ("RESOLVED", None)]
        ):
            session.add(
                ActExceptionRecord(
                    exception_id=f"ACT-{i}", exception_type="NO_PLAN", status=status, material="M1",
                    plant="1300", owner_requester_id=owner, detected_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
                    reason="r", evidence_json="{}",
                )
            )
        session.commit()

    def _db():
        with factory() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[snapshot_or_live] = lambda: stored
    monkeypatch.setattr("app.initiatives.i13.snapshot.served_info", lambda: None)
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_ledger_filters_and_total_header(client):
    response = client.get(f"{API}/ledger", params={"procurement_status": "RECEIVED", "limit": 1})
    assert response.status_code == 200, response.text
    assert response.headers["X-Total-Count"] == "2"
    assert [r["ledger_id"] for r in response.json()] == ["P2"]


def test_ledger_counts_route_is_not_taken_for_a_ledger_id(client):
    response = client.get(f"{API}/ledger/counts", params={"delivery_status": "NO_PO"})
    assert response.status_code == 200, response.text
    assert response.json() == {"total": 1, "by_linkage_status": {"UNMATCHED": 1}}


def test_ledger_takes_reservation_created_and_pr_po_search(client):
    # No line here was raised by a reservation, and no chain holds this PO.
    response = client.get(f"{API}/ledger", params={"has_reservation": "false", "limit": 2})
    assert response.status_code == 200, response.text
    assert response.headers["X-Total-Count"] == "5"
    assert client.get(f"{API}/ledger/counts", params={"has_reservation": "true"}).json()["total"] == 0
    searched = client.get(f"{API}/ledger/counts", params={"document": "4500000001"})
    assert searched.status_code == 200, searched.text
    assert searched.json() == {"total": 0, "by_linkage_status": {}}


def test_utilisation_defaults_to_most_recent_activity(client):
    response = client.get(f"{API}/act/utilisation", params={"limit": 2})
    assert response.status_code == 200, response.text
    assert response.headers["X-Total-Count"] == "4"
    assert [r["material"] for r in response.json()] == ["W3", "W4"]
    by_number = client.get(f"{API}/act/utilisation", params={"limit": 2, "sort": "material"})
    assert [r["material"] for r in by_number.json()] == ["W1", "W2"]


def test_utilisation_counts(client):
    response = client.get(f"{API}/act/utilisation/counts", params={"aging_band": "NON_MOVING"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2 and body["by_aging_band"] == {"NON_MOVING": 2}


def test_exception_counts_cover_the_whole_queue(client):
    response = client.get(f"{API}/act/exceptions/counts")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "total": 4,
        "by_status": {"OPEN": 2, "AWAITING_REQUESTER": 1, "RESOLVED": 1},
        "with_requester": 2,
    }


def test_open_only_leaves_closed_exceptions_out(client):
    """24-Nov-2026: the Exceptions screen opens on the open queue; closed ones
    are a choice in the Status filter."""
    response = client.get(f"{API}/act/exceptions", params={"open_only": "true"})
    assert response.status_code == 200, response.text
    assert response.headers["X-Total-Count"] == "3"
    assert {r["status"] for r in response.json()} == {"OPEN", "AWAITING_REQUESTER"}
    counts = client.get(f"{API}/act/exceptions/counts", params={"open_only": "true"}).json()
    assert counts == {"total": 3, "by_status": {"OPEN": 2, "AWAITING_REQUESTER": 1}, "with_requester": 2}
    # A status picked in the filter wins: Closed still lists the closed ones.
    closed = client.get(f"{API}/act/exceptions", params={"open_only": "true", "status": "RESOLVED"})
    assert closed.headers["X-Total-Count"] == "1"


def _work_po(stored, rows):  # noqa: F811
    from sqlalchemy import text

    stored.db.execute(text("CREATE TABLE i13_w1_po (purchasing_document TEXT, item TEXT, order_quantity TEXT)"))
    for row in rows:
        stored.db.execute(text("INSERT INTO i13_w1_po VALUES (:d, :i, :q)"), dict(zip("diq", row)))


def test_a_ledger_line_carries_what_its_po_line_ordered(client, stored):  # noqa: F811
    """UAT, 29 Oct: "Open PO 6" on the assistant and "Not delivered" on the
    ledger, with no 6 anywhere on the ledger. The line now says it: 0 of 6."""
    _work_po(stored, [("POP1", "10", "6.000"), ("POP1", "20", "9.000")])
    response = client.get(f"{API}/ledger", params={"delivery_status": "NOT_DELIVERED"})
    assert response.status_code == 200, response.text
    assert [(r["ledger_id"], r["ordered_quantity"]) for r in response.json()] == [("P1", "6.000")]

    detail = client.get(f"{API}/ledger/P1").json()
    assert detail["ordered_quantity"] == "6.000"
    # No PO line, nothing ordered to show.
    assert client.get(f"{API}/ledger/P3").json()["ordered_quantity"] is None


def test_the_ledger_still_answers_without_the_work_table(client):
    """The quantity is a nicety: a version whose work table cannot be read
    still serves its lines, without it."""
    response = client.get(f"{API}/ledger", params={"delivery_status": "NOT_DELIVERED"})
    assert response.status_code == 200, response.text
    assert [r["ordered_quantity"] for r in response.json()] == [None]


def test_the_in_memory_snapshot_answers_the_same_ordered_quantity() -> None:
    """The stored and in-memory snapshots must answer every route alike
    (test_snapshot_store); the in-memory one reads its procurement chain."""
    from decimal import Decimal
    from types import SimpleNamespace

    from app.initiatives.i13.snapshot import I13Snapshot

    chain = (
        SimpleNamespace(po_number="POP1", po_item="10", ordered_quantity=Decimal("6.000")),
        SimpleNamespace(po_number=None, po_item=None, ordered_quantity=Decimal("2")),
        SimpleNamespace(po_number="POP2", po_item="10", ordered_quantity=None),
    )
    snapshot = SimpleNamespace(procurement_chain=chain)
    found = I13Snapshot.ordered_quantities_for.__get__(snapshot)  # the method, on a stand-in
    snapshot._ordered_by_po_line = I13Snapshot._ordered_by_po_line.func(snapshot)
    assert found([("POP1", "10"), ("POP2", "10"), ("POX", "10")]) == {("POP1", "10"): Decimal("6.000")}


def _work_pr(stored, rows, *, with_creator=True):  # noqa: F811
    from sqlalchemy import text

    columns = "purchase_requisition TEXT, item_of_requisition TEXT, requisition_date TEXT"
    stored.db.execute(text(f"CREATE TABLE i13_w1_pr ({columns}{', created_by TEXT' if with_creator else ''})"))
    for row in rows:
        values = ":p, :i, :d" + (", :u" if with_creator else "")
        stored.db.execute(text(f"INSERT INTO i13_w1_pr VALUES ({values})"), dict(zip("pidu", row)))


def test_a_procurement_line_carries_its_pr_date_and_creator(client, stored):  # noqa: F811
    """8 Dec 2026: the procurement lines show PR created on (EBAN-BADAT) and
    PR created by (EBAN-ERNAM, the code as SAP holds it)."""
    _work_pr(stored, [("P1", "10", "2026-11-03", "KKUNDERU"), ("P1", "20", "2026-11-04", "OTHER")])
    response = client.get(f"{API}/ledger", params={"delivery_status": "NOT_DELIVERED"})
    assert response.status_code == 200, response.text
    assert [(r["ledger_id"], r["pr_created_on"], r["pr_created_by"]) for r in response.json()] == [
        ("P1", "2026-11-03", "KKUNDERU")
    ]
    detail = client.get(f"{API}/ledger/P1").json()
    assert (detail["pr_created_on"], detail["pr_created_by"]) == ("2026-11-03", "KKUNDERU")


def test_a_build_from_before_the_creator_column_still_gives_the_date(client, stored):  # noqa: F811
    """A version built before 8 Dec has no created_by in its PR work table:
    the date still shows, the creator waits for the next build."""
    _work_pr(stored, [("P1", "10", "2026-11-03")], with_creator=False)
    detail = client.get(f"{API}/ledger/P1").json()
    assert (detail["pr_created_on"], detail["pr_created_by"]) == ("2026-11-03", None)


def test_the_ledger_still_answers_without_the_pr_work_table(client):
    response = client.get(f"{API}/ledger", params={"delivery_status": "NOT_DELIVERED"})
    assert response.status_code == 200, response.text
    assert [(r["pr_created_on"], r["pr_created_by"]) for r in response.json()] == [(None, None)]


def test_the_in_memory_snapshot_answers_the_same_pr_details() -> None:
    from datetime import date
    from types import SimpleNamespace

    from app.initiatives.i13.ledger_compat import PrDetails, pr_details_by_line
    from app.initiatives.i13.snapshot import I13Snapshot

    rows = [
        {"Banfn": "P1", "Bnfpo": "10", "Badat": date(2026, 11, 3), "Ernam": "KKUNDERU"},
        {"Banfn": "P2", "Bnfpo": "10", "Badat": None},
    ]
    snapshot = SimpleNamespace(pr_details_by_line=pr_details_by_line(rows))
    found = I13Snapshot.pr_details_for.__get__(snapshot)
    assert found([("P1", "10"), ("P2", "10"), ("PX", "10")]) == {
        ("P1", "10"): PrDetails(date(2026, 11, 3), "KKUNDERU"),
        ("P2", "10"): PrDetails(None, None),
    }


def test_the_reservation_step_gets_its_date(stored):  # noqa: F811
    """8 Dec 2026: a procurement line a reservation raised shows the
    reservation's RESB-CRDAT on its tracker's Reservation step."""
    from datetime import date
    from types import SimpleNamespace

    from sqlalchemy import text

    from app.api.i13.ledger import _with_reservation_dates
    from app.schemas.i13 import UtilisationLedgerEntryResponse
    from tests.i13.test_server_paging import _legacy

    stored.db.execute(
        text("CREATE TABLE i13_w1_resb (reservation TEXT, item_no_stock_transfer_reserv TEXT, created_on TEXT)")
    )
    for row in [("R1", "1", "2026-11-03"), ("R1", "2", "2026-11-05"), ("R2", "1", None)]:
        stored.db.execute(text("INSERT INTO i13_w1_resb VALUES (:r, :i, :d)"), dict(zip("rid", row)))
    assert stored.reservation_dates_for([("R1", "1"), ("R2", "1"), ("RX", "1")]) == {
        ("R1", "1"): date(2026, 11, 3),
        ("R2", "1"): None,
    }

    rows = [
        UtilisationLedgerEntryResponse.model_validate(_legacy("A", reservation_number="R1", reservation_item="1")),
        UtilisationLedgerEntryResponse.model_validate(_legacy("B")),
    ]
    filled = _with_reservation_dates(rows, stored)
    assert [r.reservation_created_on for r in filled] == [date(2026, 11, 3), None]
    # A failed read leaves the page as it is.
    broken = SimpleNamespace(reservation_dates_for=lambda lines: 1 / 0)
    assert _with_reservation_dates(rows[:1], broken)[0].reservation_created_on == date(2026, 11, 3)


def test_the_in_memory_snapshot_answers_the_same_reservation_dates() -> None:
    from datetime import date
    from types import SimpleNamespace

    from app.initiatives.i13.snapshot import I13Snapshot

    snapshot = SimpleNamespace(reservation_created_by_line={("R1", "1"): date(2026, 11, 3), ("R2", "1"): None})
    found = I13Snapshot.reservation_dates_for.__get__(snapshot)
    assert found([("R1", "1"), ("R2", "1"), ("RX", "1")]) == {("R1", "1"): date(2026, 11, 3), ("R2", "1"): None}


def test_a_procurement_line_carries_its_po_date_and_creator(client, stored):  # noqa: F811
    """8 Dec 2026: the tracker's PO step shows EKKO-AEDAT and EKKO-ERNAM."""
    from sqlalchemy import text

    stored.db.execute(text(
        "CREATE TABLE i13_w1_po (purchasing_document TEXT, item TEXT, order_quantity TEXT, "
        "po_created_by TEXT, po_created_on TEXT)"
    ))
    stored.db.execute(text("INSERT INTO i13_w1_po VALUES ('POP1', '10', '6.000', 'BINCO', '2026-11-20')"))
    from app.shared import sap_user_names

    sap_user_names.set_for_tests({"BINCO": "Bin Co"})
    try:
        detail = client.get(f"{API}/ledger/P1").json()
    finally:
        sap_user_names.clear_cache()
    assert (detail["po_created_on"], detail["po_created_by"]) == ("2026-11-20", "BINCO")
    # The name from SAP's user master (UserDetailsSet), 8 Dec 2026.
    assert detail["po_created_by_name"] == "Bin Co"
    assert detail["ordered_quantity"] == "6.000"


def test_the_po_header_table_gives_every_item_its_date_and_creator(client, stored):  # noqa: F811
    """9 Dec 2026: EKKO-AEDAT / ERNAM come from their own work table, one row
    per PO -- folded into the PO query they made the build hang."""
    from datetime import date

    from sqlalchemy import text

    from app.initiatives.i13.ledger_compat import PoDetails

    _work_po(stored, [("POP1", "10", "6.000")])
    stored.db.execute(text(
        "CREATE TABLE i13_w1_pohead (purchasing_document TEXT, po_created_by TEXT, po_created_on TEXT)"
    ))
    stored.db.execute(text("INSERT INTO i13_w1_pohead VALUES ('POP1', 'BINCO', '2026-11-20')"))
    stored.db.execute(text("INSERT INTO i13_w1_pohead VALUES ('POP2', NULL, NULL)"))

    assert stored.po_details_for([("POP1", "10"), ("POP1", "20"), ("POP2", "10"), ("POX", "10")]) == {
        ("POP1", "10"): PoDetails(date(2026, 11, 20), "BINCO"),
        ("POP1", "20"): PoDetails(date(2026, 11, 20), "BINCO"),
        ("POP2", "10"): PoDetails(None, None),
    }
    detail = client.get(f"{API}/ledger/P1").json()
    assert (detail["po_created_on"], detail["po_created_by"]) == ("2026-11-20", "BINCO")
    assert detail["ordered_quantity"] == "6.000"


def test_a_build_from_before_the_po_creator_columns_gives_none(client, stored):  # noqa: F811
    _work_po(stored, [("POP1", "10", "6.000")])
    detail = client.get(f"{API}/ledger/P1").json()
    assert (detail["po_created_on"], detail["po_created_by"]) == (None, None)
    assert detail["ordered_quantity"] == "6.000"


def test_the_in_memory_snapshot_answers_the_same_po_details() -> None:
    from datetime import date
    from types import SimpleNamespace

    from app.initiatives.i13.ledger_compat import PoDetails, po_details_by_line
    from app.initiatives.i13.snapshot import I13Snapshot

    rows = [{"Ebeln": "PO1", "Ebelp": "10", "PoAedat": date(2026, 11, 20), "PoErnam": "BINCO"}]
    snapshot = SimpleNamespace(po_details_by_line=po_details_by_line(rows))
    found = I13Snapshot.po_details_for.__get__(snapshot)
    assert found([("PO1", "10"), ("PO2", "10")]) == {("PO1", "10"): PoDetails(date(2026, 11, 20), "BINCO")}


def test_the_reservations_tab_filters_ai_and_non_ai(client, stored, monkeypatch):  # noqa: F811
    """8 Dec 2026: AI = the item text names an assistant session."""
    from app.api.i13 import reservation_ledger as route

    stored.run.meta = "{}"  # the route reads the history start from the build's meta

    monkeypatch.setattr(route, "_session_links", lambda db: ({("219937", "1"): "S1", ("2044900", "1"): "S3"}, {}, {}))
    monkeypatch.setattr(route, "_signed_in", lambda db, entries, sessions: {})

    class _NoDates:
        def __init__(self, *args):
            pass

        def fields(self, entry, session_id):
            return {}

    monkeypatch.setattr(route, "_Dates", _NoDates)

    def numbers(**params):
        response = client.get(f"{API}/utilisation-ledger", params=params)
        assert response.status_code == 200, response.text
        return [r["reservation_number"] for r in response.json()], response.headers["X-Total-Count"]

    # Newest reservation number first in every view; 2044900/2 was raised in SAP.
    assert numbers(ai="true") == (["2044900", "219937"], "2")
    assert numbers(ai="false") == (["2044900", "999999", "829155"], "3")
    assert numbers() == (["2044900", "2044900", "999999", "829155", "219937"], "5")
    # With a session: AI keeps it, Non-AI has nothing.
    assert numbers(session_id="S1", ai="true") == (["219937"], "1")
    assert numbers(session_id="S1", ai="false") == ([], "0")
