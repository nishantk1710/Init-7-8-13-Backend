"""SAP user ID -> name for the Reservations tab's requester (6 Dec 2026).

RESB-USNAM is an ID; SAP's December transport sends the user's name beside it
(RESB NAME_TEXT). ``load_all`` runs its real query against in-memory SQLite;
the map is per user, so a reservation without a name takes the one the same
user carries on another reservation."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.shared import sap_user_names as users


def _engine(*, user_details=()):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as c:
        c.execute(text("CREATE TABLE n_user_details (user_id TEXT, full_name TEXT, first_name TEXT, last_name TEXT)"))
        if user_details:
            c.execute(
                text("INSERT INTO n_user_details VALUES (:u, :full, :first, :last)"),
                [dict(zip(("u", "full", "first", "last"), row)) for row in user_details],
            )
        c.execute(text("CREATE TABLE n_resb (reservation TEXT, created_by TEXT, created_by_name TEXT)"))
        c.execute(
            text("INSERT INTO n_resb VALUES (:r, :u, :n)"),
            [
                {"r": "2041345", "u": "KKUNDERU", "n": "K Kunderu"},
                {"r": "1012388", "u": "KKUNDERU", "n": None},  # loaded before SAP sent NAME_TEXT
                {"r": "2039763", "u": "SSURAPANENI", "n": "S Surapaneni"},
                {"r": "2039764", "u": "SSURAPANENI", "n": "S Surapaneni"},
                {"r": "1900001", "u": "SSURAPANENI", "n": "Old Name"},  # renamed in SAP
                {"r": "2040001", "u": "5121286", "n": ""},  # an interface user SAP has no name for
                {"r": "954745", "u": None, "n": None},  # no USNAM at all
            ],
        )
    return engine


@pytest.fixture(autouse=True)
def _clean():
    users.clear_cache()
    yield
    users.clear_cache()


def test_load_all_maps_each_user_to_the_name_on_most_rows():
    names, complete = users.load_all(Session(_engine()))
    assert complete
    assert names == {"KKUNDERU": "K Kunderu", "SSURAPANENI": "S Surapaneni"}


def test_user_details_name_every_user_and_the_reservation_names_fill_the_gaps():
    """8 Dec 2026: UserDetailsSet is the source; RESB NAME_TEXT only for a
    user it does not name."""
    engine = _engine(user_details=[
        ("KKUNDERU", "Kagiso Kunderu", "Kagiso", "Kunderu"),  # beats the reservation's "K Kunderu"
        ("6038084", "", "Chardon", "Links"),  # no NAME_TEXT: first and last joined
        ("BINCO", None, None, None),  # nothing to show
    ])
    names, complete = users.load_all(Session(engine))
    assert complete
    assert names == {"KKUNDERU": "Kagiso Kunderu", "6038084": "Chardon Links", "SSURAPANENI": "S Surapaneni"}


def test_a_system_before_the_user_details_transport_keeps_the_reservation_names():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE n_resb (reservation TEXT, created_by TEXT, created_by_name TEXT)"))
        c.execute(text("INSERT INTO n_resb VALUES ('1', 'KKUNDERU', 'K Kunderu')"))
    names, complete = users.load_all(Session(engine))
    assert names == {"KKUNDERU": "K Kunderu"}
    # Tried again soon, so the names arrive once the transport has.
    assert not complete


def test_names_from_user_details_prefers_the_full_name_and_trims():
    assert users.names_from_user_details(
        [(" vzi1 ", " Vee Zed ", "V", "Z"), ("VZI2", None, " Ann ", None), ("VZI3", "", "", ""), ("", "Nobody", "", "")]
    ) == {"VZI1": "Vee Zed", "VZI2": "Ann"}


def test_a_view_without_the_columns_is_skipped_not_raised():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE n_resb (reservation TEXT, created_by TEXT)"))
    assert users.load_all(Session(engine)) == ({}, False)


def test_names_from_trims_ignores_blanks_and_breaks_ties_the_same_way_every_time():
    assert users.names_from(
        [(" kkunderu ", " K Kunderu ", 1), ("X1", "", 5), ("", "Nobody", 3), ("T", "Beta", 2), ("T", "Alpha", 2)]
    ) == {"KKUNDERU": "K Kunderu", "T": "Alpha"}


def test_attach_fills_the_name_from_the_id_on_rows_that_have_both_fields():
    users.set_for_tests({"KKUNDERU": "K Kunderu"})
    known = SimpleNamespace(created_by="kkunderu", created_by_name=None)
    unknown = SimpleNamespace(created_by="5121286", created_by_name="stale")
    no_id = SimpleNamespace(created_by=None, created_by_name=None)
    other = SimpleNamespace(material="8000005632")

    users.attach_sap_user_names([known, unknown, no_id, other])

    assert known.created_by_name == "K Kunderu"
    assert unknown.created_by_name is None
    assert no_id.created_by_name is None
    assert not hasattr(other, "created_by_name")


def test_the_reservation_routes_fill_the_name_on_the_response():
    from app.api.i13 import reservation_ledger as route
    from app.schemas.i13 import ReservationLedgerEntryResponse
    from tests.i13.test_act_service import _ledger_entry

    users.set_for_tests({"VZI1234": "Vee Zed"})
    response = ReservationLedgerEntryResponse.model_validate(
        _ledger_entry(reservation_number="219937", reservation_item="2")
    ).model_copy(update={"created_by": "VZI1234"})

    @route.with_sap_user_names()
    def page():
        return [response]

    @route.with_sap_user_names()
    def one():
        return response

    assert page()[0].created_by_name == "Vee Zed"
    response.created_by_name = None
    assert one().created_by_name == "Vee Zed"
