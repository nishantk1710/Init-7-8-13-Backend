"""SAP's second December 2026 transport (QA 8 Dec 2026): UserDetailsSet (user ID ->
name and e-mail) and DOAApprovalSet (the DOA approver matrix), two small OData-only
reference tables read whole weekly, the same way as RequestApprovalSet.

The merges run on SQLite (as tests/test_raw_merge.py and
tests/test_reservation_requests.py). Names here are invented.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, inspect, text

from app.ingest import raw_merge
from app.ingest.manifest import spec_for
from app.ingest.odata_tables import BY_ENTITY_SET, ODATA_TABLES
from app.shared import sap_normalise

USERS = spec_for("UserDetailsSet")
DOA = spec_for("DOAApprovalSet")


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine("sqlite://", future=True)
    rebuilt: list[str] = []
    monkeypatch.setattr(sap_normalise, "refresh_after_load", lambda t: rebuilt.append(t) or True)
    engine.rebuilt = rebuilt  # type: ignore[attr-defined]
    return engine


def fetch(engine, sql: str) -> list[tuple]:
    with engine.connect() as c:
        return c.execute(text(sql)).fetchall()


def user(bname: str, name: str, email: str = "") -> dict:
    first, _, last = name.partition(" ")
    return {"Bname": bname, "name_first": first, "name_last": last, "name_text": name, "smpt_addr": email}


def doa(loc: str, unit: str, dept: str, section: str, grade: str, approver: str, primary=True, name="") -> dict:
    return {"Mandt": "110", "LocCode": loc, "UnitCode": unit, "Department": dept, "SectionName": section,
            "EmpGrade": grade, "ApprId": approver, "IsPrimaryuser": primary, "ApprName": name}


# --- Where they land ------------------------------------------------------------------------


class TestTables:
    def test_each_set_has_an_odata_only_table(self) -> None:
        assert BY_ENTITY_SET["UserDetailsSet"].raw_table == "raw_user_details"
        assert BY_ENTITY_SET["DOAApprovalSet"].raw_table == "raw_doa_approval"
        for spec in (USERS, DOA):
            assert raw_merge.raw_table_for(spec) is BY_ENTITY_SET[spec.name]

    def test_neither_waits_for_a_first_load_nor_is_scoped_by_plant(self) -> None:
        for name in ("UserDetailsSet", "DOAApprovalSet"):
            assert not BY_ENTITY_SET[name].first_load
            assert BY_ENTITY_SET[name].plant_property is None

    def test_the_keys_are_what_sap_declares(self) -> None:
        assert USERS.identity_keys == ("Bname",)
        assert set(DOA.identity_keys) == {"LocCode", "UnitCode", "Department", "SectionName", "EmpGrade", "ApprId"}

    def test_each_has_a_view_over_what_the_set_writes(self) -> None:
        for spec in (USERS, DOA):
            table = BY_ENTITY_SET[spec.name].table
            written = {raw_merge.sap_field(p.name) for p in spec.entity_set.properties}
            read = {s for col in sap_normalise.TABLES[table] for s in col.sap}
            assert read <= written, (spec.name, sorted(read - written))
            assert {raw_merge.sap_field(k) for k in spec.identity_keys} <= read, spec.name

    def test_the_user_id_is_kept_as_sap_sends_it(self) -> None:
        """Matched against ERNAM / USNAM / CRNAM as written: never stripped of zeros."""
        cols = {c.label: c for c in sap_normalise.TABLES["user_details"]}
        assert cols["user_id"].sap == ("BNAME",) and cols["user_id"].kind == "text"
        assert cols["email"].sap == ("SMPT_ADDR",)

    @pytest.mark.parametrize("table", ["user_details", "doa_approval"])
    def test_a_view_exists_before_its_table_does(self, table) -> None:
        dialect = sap_normalise._Dialect("mssql", lambda name: f"[{name}]")
        sql = sap_normalise.view_sql(table, None, dialect)
        assert sql.startswith(f"CREATE OR ALTER VIEW n_{table} AS") and "WHERE 1 = 0" in sql


# --- How they are kept current --------------------------------------------------------------


class TestSync:
    def test_neither_is_read_by_the_hourly_delta(self) -> None:
        assert USERS.runnable_delta is None and DOA.runnable_delta is None

    def test_both_are_in_the_weekly_full_pull_by_default(self) -> None:
        from app.core.config import Settings

        weekly = [s.strip() for s in Settings.model_fields["odata_full_pull_sets"].default.split(",")]
        assert {"UserDetailsSet", "DOAApprovalSet"} <= set(weekly)

    def test_the_existing_tables_are_unchanged(self) -> None:
        assert [(t.entity_set, t.table, t.first_load) for t in ODATA_TABLES[:5]] == [
            ("DepartmentCodeSet", "dept_codes", False),
            ("ReservationRequestDetailsSet", "zmm_resreq", True),
            ("ReservationRequestItemSet", "zmm_resreq_itm", True),
            ("RequestApprovalSet", "zmm_resappr", False),
            ("ReleaseCodeDescriptionSet", "t16fd", False),
        ]


# --- The merge ------------------------------------------------------------------------------


class TestMerge:
    def test_the_first_pull_creates_the_user_table_keyed_and_indexed_on_the_user_id(self, engine) -> None:
        result = raw_merge.merge(USERS, [user("6000001", "Ann Example", "ann@example.com"),
                                         user("ABC", "Bob Sample", "x@example.com")], engine=engine, full=True)

        assert result.status == raw_merge.MERGED and result.created and result.inserted == 2
        indexes = {i["name"]: i["column_names"] for i in inspect(engine).get_indexes("raw_user_details")}
        assert indexes == {"ix_raw_user_details_key": ["BNAME"]}
        assert fetch(engine, "SELECT BNAME, NAME_TEXT, SMPT_ADDR FROM raw_user_details ORDER BY BNAME") == [
            ("6000001", "Ann Example", "ann@example.com"), ("ABC", "Bob Sample", "x@example.com")]
        assert engine.rebuilt == ["user_details"]

    def test_a_changed_e_mail_is_updated_in_place(self, engine) -> None:
        raw_merge.merge(USERS, [user("6000001", "Ann Example", "")], engine=engine, full=True)
        again = raw_merge.merge(USERS, [user("6000001", "Ann Example", "ann@example.com")], engine=engine)
        assert (again.matched, again.updated, again.inserted) == (1, 1, 0)
        assert fetch(engine, "SELECT COUNT(*), MAX(SMPT_ADDR) FROM raw_user_details") == [(1, "ann@example.com")]

    def test_the_doa_table_is_keyed_on_all_six_fields_and_takes_stars(self, engine) -> None:
        rows = [doa("BM", "BMM", "*", "*", "DM", "6000002", name="Cara Test"),
                doa("BM", "BMM", "*", "*", "DM", "6000003", primary=False, name="Dan Test"),
                doa("*", "*", "*", "*", "CEO", "6000004", name="Eve Test")]
        result = raw_merge.merge(DOA, rows, engine=engine, full=True)

        assert result.status == raw_merge.MERGED and result.inserted == 3
        keys = [raw_merge.sap_field(k) for k in DOA.identity_keys]
        indexes = {i["name"]: i["column_names"] for i in inspect(engine).get_indexes("raw_doa_approval")}
        assert indexes == {"ix_raw_doa_approval_key": keys}
        assert fetch(engine, "SELECT COUNT(*) FROM raw_doa_approval WHERE DEPARTMENT = '*'") == [(3,)]
        assert engine.rebuilt == ["doa_approval"]
