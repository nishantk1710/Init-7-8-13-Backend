"""The Ledger tabs' created-date range (10 Dec 2026).

Reservations are filtered and ordered on RESB-CRDAT; procurement lines are
filtered on their PR's date (EBAN-BADAT), or their PO's (EKKO-AEDAT) for a PO
raised without a PR. Both are stored in ``d2`` beside the payload
(``kinds.RECORD_LAYOUT`` 13), and the in-memory and live paths apply the same
rules in Python.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i13.deps import CREATED_DATES_HEADER, CreatedRange, created_range, mark_created_dates
from app.initiatives.i13.ledger_compat import LinkageStatus
from app.initiatives.i13.ordering import newest_created_first
from app.initiatives.i13.snapshot_store import kinds
from app.initiatives.i13.snapshot_store.reader import SqlSnapshot
from app.models.i13_snapshot_store import I13SnapshotRecord
from tests.i13.test_server_paging import _legacy, _reservation

# In build order. By number 2044900 leads; by created date 219937 does.
RESERVATIONS = [
    _reservation("219937", date(2016, 1, 1), created_on=date(2026, 12, 9)),
    _reservation("829155", date(2027, 1, 1), created_on=None),  # SAP planning: no CRDAT
    _reservation("2044900", date(2026, 12, 3), created_on=date(2026, 12, 1)),
    _reservation("2044900", date(2026, 12, 3), created_on=date(2026, 12, 1),
                 ledger_id="RESCHAIN-2044900-2", reservation_item="2"),
    _reservation("999999", None, created_on=date(2026, 12, 1)),
]

# (line, PR date, PO header date) in build order.
LINES = [
    (_legacy("L1"), date(2026, 11, 3), date(2026, 11, 20)),  # PR line: dated by its PR
    (_legacy("L2", pr_number=None, pr_item=None, po_number="4500000002",
             linkage_status=LinkageStatus.UNMATCHED), None, date(2026, 12, 2)),  # direct PO
    (_legacy("L3"), None, date(2026, 12, 5)),  # PR with no date: undated, not dated by its PO
    (_legacy("L4", po_number=None, po_item=None), date(2026, 12, 8), None),
]


def _store(records: list[kinds.Record]) -> SqlSnapshot:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    I13SnapshotRecord.__table__.create(engine)
    session = Session(engine)
    for seq, r in enumerate(records, start=1):
        session.add(
            I13SnapshotRecord(
                id=seq, version=1, kind=r.kind, seq=seq, material=r.material, plant=r.plant,
                rec_key=r.rec_key, oar=r.oar, f1=r.f1, f2=r.f2, f3=r.f3, n1=r.n1, d1=r.d1, d2=r.d2,
                text1=r.text1, payload=r.payload,
            )
        )
    session.commit()
    return SqlSnapshot(session, SimpleNamespace(version=1))


@pytest.fixture
def stored():
    snapshot = _store(
        [kinds.rledger(e, None) for e in RESERVATIONS]
        + [kinds.lledger(e, True, pr, po) for e, pr, po in LINES]
    )
    yield snapshot
    snapshot.db.close()


def _keys(rows) -> list[tuple[str, str]]:
    return [(e.reservation_number, e.reservation_item) for e, _ in rows]


# --- what is stored --------------------------------------------------------------


def test_rledger_stores_crdat_and_lledger_its_created_date():
    assert kinds.rledger(RESERVATIONS[0], None).d2 == date(2026, 12, 9)
    assert [kinds.lledger(e, True, pr, po).d2 for e, pr, po in LINES] == [
        date(2026, 11, 3), date(2026, 12, 2), None, date(2026, 12, 8),
    ]


def test_a_line_with_neither_pr_nor_po_is_undated():
    line = _legacy("L9", pr_number=None, pr_item=None, po_number=None, po_item=None)
    assert kinds.line_created_on(line, date(2026, 1, 1), date(2026, 1, 2)) is None


# --- Reservations: order and range ------------------------------------------------


def test_reservations_come_newest_created_first(stored):
    rows, total = stored.reservation_ledger()
    assert total == 5
    # One created day by newest number; no created date last.
    assert _keys(rows) == [
        ("219937", "1"), ("2044900", "1"), ("2044900", "2"), ("999999", "1"), ("829155", "1"),
    ]


def test_the_unstored_paths_order_reservations_the_same_way(stored):
    rows, _ = stored.reservation_ledger()
    assert [(e.reservation_number, e.reservation_item) for e in newest_created_first(RESERVATIONS)] == _keys(rows)


def test_the_session_filter_orders_by_created_date_too(stored):
    rows, total = stored.reservation_ledger(reservation_keys={("219937", "1"), ("999999", "1"), ("829155", "1")})
    assert total == 3 and _keys(rows) == [("219937", "1"), ("999999", "1"), ("829155", "1")]


def test_the_reservation_range_is_inclusive_and_drops_undated(stored):
    rows, total = stored.reservation_ledger(created_from=date(2026, 12, 1), created_to=date(2026, 12, 1))
    assert total == 3 and {k[0] for k in _keys(rows)} == {"2044900", "999999"}
    rows, total = stored.reservation_ledger(created_from=date(2026, 12, 2))
    assert total == 1 and _keys(rows) == [("219937", "1")]
    rows, total = stored.reservation_ledger(created_to=date(2030, 1, 1))
    assert total == 4  # 829155 has no CRDAT


def test_the_range_combines_with_the_other_filters(stored):
    rows, total = stored.reservation_ledger(
        created_from=date(2026, 12, 1), reservation_keys={("219937", "1"), ("999999", "1")}
    )
    assert total == 2
    rows, total = stored.reservation_ledger(created_from=date(2026, 12, 1), reservation_number="2044900", limit=1)
    assert total == 2 and _keys(rows) == [("2044900", "1")]


# --- Procurement lines: range -----------------------------------------------------


def test_the_line_range_reads_the_pr_date_else_a_direct_pos(stored):
    rows, total = stored.legacy_ledger(created_from=date(2026, 12, 1), created_to=date(2026, 12, 31))
    assert total == 2 and {r.ledger_id for r in rows} == {"L2", "L4"}
    rows, total = stored.legacy_ledger(created_to=date(2026, 11, 30))
    assert total == 1 and [r.ledger_id for r in rows] == ["L1"]


def test_line_counts_follow_the_range(stored):
    assert stored.legacy_ledger_counts(created_from=date(2026, 12, 1)) == {
        "total": 2, "by_linkage_status": {"UNMATCHED": 1, "PR_ONLY": 1},
    }
    assert stored.legacy_ledger_counts()["total"] == 4


# --- the API's range ----------------------------------------------------------------


def test_created_range_rejects_the_wrong_way_round():
    with pytest.raises(HTTPException) as raised:
        created_range(date(2026, 12, 2), date(2026, 12, 1))
    assert raised.value.status_code == 422
    assert created_range(date(2026, 12, 1), date(2026, 12, 1)) == CreatedRange(date(2026, 12, 1), date(2026, 12, 1))


def test_created_range_holds():
    assert not CreatedRange() and CreatedRange().holds(None)
    december = CreatedRange(date(2026, 12, 1), date(2026, 12, 31))
    assert december.holds(date(2026, 12, 1)) and december.holds(date(2026, 12, 31))
    assert not december.holds(date(2026, 11, 30)) and not december.holds(None)
    assert CreatedRange(end=date(2026, 1, 1)).holds(date(2000, 1, 1))


def test_the_header_says_whether_the_version_holds_created_dates(stored):
    response = SimpleNamespace(headers={})
    mark_created_dates(response, stored, kinds.RLEDGER, CreatedRange(date(2026, 1, 1)))
    assert response.headers[CREATED_DATES_HEADER] == "stored"

    old = _store([kinds.rledger(e, None) for e in RESERVATIONS])
    old.db.execute(I13SnapshotRecord.__table__.update().values(d2=None))
    response = SimpleNamespace(headers={})
    mark_created_dates(response, old, kinds.RLEDGER, CreatedRange(date(2026, 1, 1)))
    assert response.headers[CREATED_DATES_HEADER] == "missing"
    old.db.close()

    response = SimpleNamespace(headers={})
    mark_created_dates(response, stored, kinds.RLEDGER, CreatedRange())
    assert response.headers == {}


# --- Reservations: requirement-date range (user review, Dec 2026) ------------------


def test_the_required_range_follows_future_lines(stored):
    # 829155 is required in 2027 -- a future line, even with no CRDAT.
    rows, total = stored.reservation_ledger(required_from=date(2027, 1, 1))
    assert total == 1 and _keys(rows) == [("829155", "1")]
    rows, total = stored.reservation_ledger(required_from=date(2026, 12, 1), required_to=date(2026, 12, 31))
    assert total == 2 and {k[0] for k in _keys(rows)} == {"2044900"}
    # 999999 has no requirement date, so no range holds it.
    rows, total = stored.reservation_ledger(required_to=date(2030, 1, 1))
    assert total == 4


def test_the_required_range_combines_with_the_created_one(stored):
    rows, total = stored.reservation_ledger(
        created_from=date(2026, 12, 1), required_from=date(2026, 12, 1), required_to=date(2026, 12, 31)
    )
    assert total == 2 and {k[0] for k in _keys(rows)} == {"2044900"}


def test_required_range_rejects_the_wrong_way_round():
    from app.api.i13.deps import required_range

    with pytest.raises(HTTPException) as raised:
        required_range(date(2027, 2, 1), date(2027, 1, 1))
    assert raised.value.status_code == 422
    assert required_range(None, date(2027, 1, 31)) == CreatedRange(None, date(2027, 1, 31))
