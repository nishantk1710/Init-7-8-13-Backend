"""The I13 owner match (``act_owner.load_creator_aliases``) leaves out SAP users
the whole read of UserDetailsSet has flagged as no longer in SAP
(``app.ingest.sap_removed``) -- and is what it always was when nothing is
flagged or the tracking table is not there. Real (SQLite) tables."""

from __future__ import annotations

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.initiatives.i13.act_owner import load_creator_aliases
from app.models.app_user import AppUser
from app.models.base import Base
from app.models.sap_removed_row import SapRemovedRow


def _engine(*, tracking: bool = True):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [AppUser.__table__] + ([SapRemovedRow.__table__] if tracking else [])
    Base.metadata.create_all(engine, tables=tables)
    with engine.begin() as c:
        c.execute(text("CREATE TABLE raw_user_details (BNAME TEXT, SMPT_ADDR TEXT)"))
        c.execute(text("CREATE VIEW n_user_details AS SELECT BNAME AS user_id, SMPT_ADDR AS email "
                       "FROM raw_user_details"))
        for user, oid in (("JSMITH", "oid-1"), ("PNAIDOO", "oid-2")):
            c.execute(text("INSERT INTO raw_user_details VALUES (:u, :m)"), {"u": user, "m": f"{user.lower()}@vzi.example"})
            c.execute(AppUser.__table__.insert().values(oid=oid, name=user, email=f"{user.lower()}@vzi.example"))
    return engine


def _flag(engine, row_key: str, status: str = "flagged") -> None:
    with engine.begin() as c:
        c.execute(SapRemovedRow.__table__.insert().values(
            entity_set="UserDetailsSet", raw_table="raw_user_details", row_key=row_key, document_key=row_key,
            key_values="{}", status=status, miss_count=2,
        ))


def test_nothing_flagged_matches_everyone() -> None:
    with Session(_engine()) as db:
        assert load_creator_aliases(db) == {"jsmith": "oid-1", "pnaidoo": "oid-2"}


def test_a_flagged_sap_user_is_left_out() -> None:
    engine = _engine()
    _flag(engine, "PNAIDOO")
    with Session(engine) as db:
        assert load_creator_aliases(db) == {"jsmith": "oid-1"}


def test_only_flagged_counts_not_missing_or_returned() -> None:
    engine = _engine()
    _flag(engine, "PNAIDOO", status="missing")
    _flag(engine, "JSMITH", status="returned")
    with Session(engine) as db:
        assert load_creator_aliases(db) == {"jsmith": "oid-1", "pnaidoo": "oid-2"}


def test_no_tracking_table_is_the_match_as_before() -> None:
    with Session(_engine(tracking=False)) as db:
        assert load_creator_aliases(db) == {"jsmith": "oid-1", "pnaidoo": "oid-2"}
