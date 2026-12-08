"""The register quotes a declaration's session as the requester saw it.

A declaration made on a line of a request was made in that line's session, whose
ID is internal: the requester only ever saw ``R.../n``. An older
single-material session keeps its own ID. In-memory SQLite, no Azure database.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.i8.router import _with_session_references
from app.api.i8.schemas import RepairChain
from app.assistant.models import AssistantSession
from app.models.app_user import AppUser
from app.models.base import Base

T0 = datetime(2026, 11, 4, tzinfo=timezone.utc)


def session(
    sid: str,
    *,
    request_id: str | None = None,
    line_no: int | None = None,
    requester: str = "UNAUTHENTICATED-FRONTEND",
    requested_for: str | None = None,
) -> AssistantSession:
    return AssistantSession(
        id=sid,
        flow="i08",
        material_id=f"800000459{line_no or 0}",
        plant="1300",
        eighty_series=True,
        material_scope="EXCLUDED",
        routing_reason="80-series",
        requester=requester,
        requested_for=requested_for,
        origin="PLATFORM",
        issued_at=T0,
        expires_at=T0 + timedelta(days=1),
        assessment="{}",
        request_id=request_id,
        line_no=line_no,
    )


def chain(session_id: str | None) -> RepairChain:
    return RepairChain.model_construct(declaration_session_id=session_id)


def test_request_line_old_session_and_none():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[AssistantSession.__table__, AppUser.__table__])
    with sessionmaker(bind=engine)() as db:
        db.add_all([session("SLINE2", request_id="RREQ01", line_no=2), session("SOLD")])
        db.commit()

        rows = _with_session_references(
            db, [chain("SLINE2"), chain("SOLD"), chain("SGONE"), chain(None)]
        )

    assert [r.declaration_session_reference for r in rows] == ["RREQ01/2", "SOLD", "SGONE", None]
    assert rows[0].declaration_session_id == "SLINE2"  # the link still opens the line


def test_an_assistant_line_names_its_typed_requester_and_who_was_signed_in():
    """7 Dec 2026: on a line raised through the assistant, the register's
    Requester is the name typed in the session and Created by is whoever was
    signed in -- a real sign-in only; a test login or placeholder is nobody."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[AssistantSession.__table__, AppUser.__table__])
    with sessionmaker(bind=engine)() as db:
        db.add_all([
            session("SREAL", request_id="RREQ02", line_no=1, requester="oid-mike", requested_for=" Leon Boyce "),
            session("STEST", requester="simone", requested_for="mike"),
            AppUser(oid="oid-mike", name="Mike Smith", email="mike.smith@example.com", recorded_at=T0),
        ])
        db.commit()

        real, test, none = _with_session_references(db, [chain("SREAL"), chain("STEST"), chain(None)])

    assert (real.requested_for, real.created_by_user, real.created_by_user_email) == (
        "Leon Boyce", "Mike Smith", "mike.smith@example.com",
    )
    assert (test.requested_for, test.created_by_user, test.created_by_user_email) == ("mike", None, None)
    assert (none.requested_for, none.created_by_user) == (None, None)
