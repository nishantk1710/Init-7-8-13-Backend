"""MARC-MMSTA lookup for the reservation assistant (app.shared.material_scope.blocked).

Runs against in-memory SQLite tables shaped like ``n_marc``. A view without the
MMSTA column (built before SAP's December transport) must report "not blocked"
rather than fail.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.shared.material_scope import blocked


@pytest.fixture(autouse=True)
def _fresh_cache():
    blocked.clear_cache()
    yield
    blocked.clear_cache()


def _session(with_status: bool = True) -> Session:
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        status = ", plant_material_status TEXT" if with_status else ""
        c.execute(text(f"CREATE TABLE n_marc (material TEXT, plant TEXT, mrp_type TEXT{status})"))
        rows = [
            ("1000000001", "1300", "ND", ""),
            ("1000000002", "1300", "ND", "01"),
            ("1000000002", "1500", "PD", None),
            ("1000000003", "1300", "PD", " 02 "),
            ("1000000004", "1300", "ND", "   "),
        ]
        if with_status:
            c.execute(text("INSERT INTO n_marc VALUES (:m, :p, :t, :s)"), [dict(zip("mpts", r)) for r in rows])
        else:
            c.execute(text("INSERT INTO n_marc VALUES (:m, :p, :t)"), [dict(zip("mpt", r[:3])) for r in rows])
    return Session(engine)


def test_status_is_read_per_plant_and_trimmed():
    with _session() as db:
        assert blocked.plant_status(db, "1000000002", "1300") == "01"
        assert blocked.plant_status(db, "1000000002", "1500") is None
        assert blocked.plant_status(db, "1000000003", "1300") == "02"


def test_blank_whitespace_and_missing_rows_are_not_blocked():
    with _session() as db:
        assert blocked.plant_status(db, "1000000001", "1300") is None
        assert blocked.plant_status(db, "1000000004", "1300") is None
        assert blocked.plant_status(db, "1999999999", "1300") is None


def test_a_view_without_the_column_reports_nothing_blocked():
    with _session(with_status=False) as db:
        assert blocked.status_column_available(db) is False
        assert blocked.plant_status(db, "1000000002", "1300") is None


def test_no_n_marc_at_all_reports_nothing_blocked():
    with Session(create_engine("sqlite://")) as db:
        assert blocked.plant_status(db, "1000000002", "1300") is None


def test_the_check_keeps_the_callers_open_transaction():
    with _session() as db:
        db.execute(text("INSERT INTO n_marc VALUES ('1000000009', '1300', 'ND', '01')"))
        assert blocked.plant_status(db, "1000000009", "1300") == "01"
        assert db.execute(text("SELECT COUNT(*) FROM n_marc")).scalar_one() == 6


def test_the_message_says_blocked_and_how_to_proceed():
    message = blocked.blocked_message("1000000002", "1300", "01")
    assert "blocked at plant 1300" in message and "status 01" in message
    assert "unblocked in SAP" in message and "next data refresh" in message
