"""SAP's December 2026 transport: the reservation request sets, their first
load, and the fields it added to sets we already read.

The merges run on SQLite (as tests/test_raw_merge.py); SAP is a fake client
that pages a list the way the real one pages a set.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, text

from app.ingest import first_load as first_load_mod
from app.ingest import open_docs, raw_merge, sweep
from app.ingest.manifest import LITERAL_DATETIME, spec_for
from app.ingest.odata_tables import BY_ENTITY_SET, ODATA_TABLES
from app.shared import sap_normalise

DETAILS = spec_for("ReservationRequestDetailsSet")
ITEMS = spec_for("ReservationRequestItemSet")
APPROVALS = spec_for("RequestApprovalSet")
RELEASE_CODES = spec_for("ReleaseCodeDescriptionSet")
DEPT = spec_for("DepartmentCodeSet")


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine("sqlite://", future=True)
    rebuilt: list[str] = []
    monkeypatch.setattr(sap_normalise, "refresh_after_load", lambda t: rebuilt.append(t) or True)
    engine.rebuilt = rebuilt  # type: ignore[attr-defined]
    return engine


def fetch(engine, sql):
    with engine.connect() as c:
        return c.execute(text(sql)).fetchall()


# --- Where the new sets land ------------------------------------------------------------


class TestTables:
    def test_each_new_set_has_an_odata_only_table(self) -> None:
        assert {s: BY_ENTITY_SET[s].raw_table for s in (
            "ReservationRequestDetailsSet", "ReservationRequestItemSet", "RequestApprovalSet",
            "ReleaseCodeDescriptionSet")} == {
            "ReservationRequestDetailsSet": "raw_zmm_resreq",
            "ReservationRequestItemSet": "raw_zmm_resreq_itm",
            "RequestApprovalSet": "raw_zmm_resappr",
            "ReleaseCodeDescriptionSet": "raw_t16fd",
        }
        for spec in (DETAILS, ITEMS, APPROVALS, RELEASE_CODES):
            assert raw_merge.raw_table_for(spec) is BY_ENTITY_SET[spec.name]

    def test_only_the_two_large_sets_wait_for_a_first_load(self) -> None:
        assert {t.entity_set for t in ODATA_TABLES if t.first_load} == {
            "ReservationRequestDetailsSet", "ReservationRequestItemSet"}

    def test_requests_are_scoped_to_the_platforms_plants_and_the_reference_lists_are_not(self) -> None:
        assert BY_ENTITY_SET["ReservationRequestDetailsSet"].plant_property == "Werks"
        assert BY_ENTITY_SET["ReservationRequestItemSet"].plant_property == "Werks"
        assert BY_ENTITY_SET["RequestApprovalSet"].plant_property is None
        assert BY_ENTITY_SET["ReleaseCodeDescriptionSet"].plant_property is None

    def test_every_table_has_a_view(self) -> None:
        for table in ODATA_TABLES:
            assert table.table in sap_normalise.TABLES, table.table

    def test_every_key_of_the_new_sets_is_mapped_in_the_view(self) -> None:
        """The view names what the merge matches on, so a reader can join on it."""
        for spec in (DETAILS, ITEMS):
            mapped = {s for col in sap_normalise.TABLES[BY_ENTITY_SET[spec.name].table] for s in col.sap}
            assert {raw_merge.sap_field(k) for k in spec.identity_keys} <= mapped, spec.name


# --- How they are kept current ------------------------------------------------------------


class TestDeltas:
    def test_headers_by_creation_date_reaching_back_a_month(self) -> None:
        delta = DETAILS.delta
        assert (delta.field, delta.literal, delta.lookback_days, delta.via) == ("Crdat", LITERAL_DATETIME, 30, ())

    def test_items_through_their_headers_by_request_number(self) -> None:
        delta = ITEMS.delta
        assert (delta.field, delta.via, delta.via_key) == (None, ("ReservationRequestDetailsSet",), "Resreqnr")
        assert ITEMS.runnable_delta is delta

    def test_the_reference_lists_have_no_delta(self) -> None:
        assert APPROVALS.delta is None and RELEASE_CODES.delta is None

    def test_open_requests_are_one_document_across_header_and_items(self) -> None:
        rules = {n: open_docs.OPEN_DOCS[n] for n in ("ReservationRequestDetailsSet", "ReservationRequestItemSet")}
        assert {(r.key, r.group, r.needs_start) for r in rules.values()} == {
            ("Resreqnr", "reservation_requests", True)}

    def test_an_open_request_is_not_deleted_not_rejected_and_not_yet_a_reservation(self) -> None:
        sql = open_docs._open_reservation_requests_sql()
        assert "raw_zmm_resreq_itm" in sql and "JOIN raw_zmm_resreq h" in sql
        assert "[IS_DELETE]" in sql and "[RSNUM]" in sql and "'0000000000'" in sql
        for n in range(1, 5):
            assert f"[APPR{n}STAT]), '') <> 'R'" in sql
        assert ":start" in sql and "h.[CRDAT]" in sql


class TestAwaitingFirstLoad:
    def test_an_empty_table_and_its_childs_wait(self, monkeypatch) -> None:
        monkeypatch.setattr(sweep, "table_has_rows", lambda table: False)
        waiting = sweep.awaiting_first_load([DETAILS, ITEMS, spec_for("MaterialSet")])
        assert set(waiting) == {"ReservationRequestDetailsSet", "ReservationRequestItemSet"}
        assert "--first-load --set ReservationRequestDetailsSet" in waiting["ReservationRequestDetailsSet"]
        assert "raw_zmm_resreq_itm is empty" in waiting["ReservationRequestItemSet"]

    def test_a_filled_header_table_still_holds_back_items_whose_own_table_is_empty(self, monkeypatch) -> None:
        monkeypatch.setattr(sweep, "table_has_rows", lambda table: table == "raw_zmm_resreq")
        assert set(sweep.awaiting_first_load([DETAILS, ITEMS])) == {"ReservationRequestItemSet"}

    def test_items_wait_for_their_parent_too(self, monkeypatch) -> None:
        monkeypatch.setattr(sweep, "table_has_rows", lambda table: table == "raw_zmm_resreq_itm")
        waiting = sweep.awaiting_first_load([ITEMS])
        assert "reads through ReservationRequestDetailsSet" in waiting["ReservationRequestItemSet"]

    def test_once_both_are_filled_nothing_waits(self, monkeypatch) -> None:
        monkeypatch.setattr(sweep, "table_has_rows", lambda table: True)
        assert sweep.awaiting_first_load([DETAILS, ITEMS]) == {}

    def test_a_table_that_cannot_be_checked_counts_as_empty(self, monkeypatch) -> None:
        def broken(table):
            raise RuntimeError("no database")
        monkeypatch.setattr(sweep, "table_has_rows", broken)
        assert set(sweep.awaiting_first_load([DETAILS])) == {"ReservationRequestDetailsSet"}

    def test_other_sets_are_never_checked(self, monkeypatch) -> None:
        asked: list[str] = []
        monkeypatch.setattr(sweep, "table_has_rows", lambda table: asked.append(table) or False)
        assert sweep.awaiting_first_load([spec_for("PurchaseOrderSet"), spec_for("MaterialSet")]) == {}
        assert asked == []

    def test_the_sweep_leaves_them_out_instead_of_pulling_them_whole(self, monkeypatch) -> None:
        monkeypatch.setattr(sweep, "table_has_rows", lambda table: False)
        report = sweep.run_delta_sweep([DETAILS, ITEMS], root="odata", client=object(), storage=object())
        assert set(report.awaiting_first_load) == {"ReservationRequestDetailsSet", "ReservationRequestItemSet"}
        assert report.outcomes == [] and report.baselined == []


# --- The table the merge creates ----------------------------------------------------------


class TestCreatedTable:
    def test_key_columns_are_bounded_and_indexed_in_key_order(self, engine) -> None:
        from app.seed.sqlserver import key_column_chars

        result = raw_merge.merge(DEPT, [{"Werks": "1300", "DeptCode": "10100", "DeptName": "FINANCE"}],
                                 engine=engine, full=True)

        assert result.status == raw_merge.MERGED and result.created
        keys = [raw_merge.sap_field(k) for k in DEPT.identity_keys]
        columns = {c["name"]: c["type"] for c in inspect(engine).get_columns("raw_dept_codes")}
        for key in keys:
            assert columns[key].length == key_column_chars(len(keys)), key
        assert getattr(columns["DEPT_NAME"], "length", None) is None
        indexes = {i["name"]: i["column_names"] for i in inspect(engine).get_indexes("raw_dept_codes")}
        assert indexes == {"ix_raw_dept_codes_key": keys}
        # and no staging table is left behind
        assert inspect(engine).get_table_names() == ["raw_dept_codes"]

    def test_the_next_merge_matches_through_the_bounded_key(self, engine) -> None:
        row = {"Werks": "1300", "DeptCode": "10100", "DeptName": "FINANCE"}
        raw_merge.merge(DEPT, [row], engine=engine, full=True)
        again = raw_merge.merge(DEPT, [dict(row, DeptName="FINANCE-COMMERCIAL")], engine=engine)
        assert (again.matched, again.updated, again.inserted) == (1, 1, 0)
        assert fetch(engine, "SELECT DEPT_NAME FROM raw_dept_codes") == [("FINANCE-COMMERCIAL",)]


# --- The first load -----------------------------------------------------------------------


class PagingClient:
    """Pages ``rows`` the way SapClient.read pages a set: $top from $skip."""

    def __init__(self, rows, *, count="len", fail_at=None, ignore_skip=False) -> None:
        self.rows = rows
        self._count = len(rows) if count == "len" else count
        self.fail_at = fail_at
        self.ignore_skip = ignore_skip
        self.reads: list[dict] = []

    def count(self, name, *, filter=None, allow_unsupported_filter=False):
        return self._count

    def read(self, name, *, filter=None, order_by=None, top=None, skip=None, allow_unsupported_filter=False, **_):
        self.reads.append({"order_by": order_by, "top": top, "skip": skip})
        if self.fail_at is not None and skip >= self.fail_at:
            raise RuntimeError("HTTP 500")
        start = 0 if self.ignore_skip else skip
        return SimpleNamespace(rows=self.rows[start:start + top], unknown_properties=[])


def dept_rows(n, plant="1300"):
    return [{"Werks": plant, "DeptCode": str(10100 + i), "DeptName": f"D{i}"} for i in range(n)]


class TestFirstLoad:
    def test_reads_in_key_order_and_merges_in_blocks(self, engine) -> None:
        client = PagingClient(dept_rows(7))
        lines: list[str] = []

        result = first_load_mod.first_load(DEPT, client=client, block_rows=3, page_size=2, engine=engine,
                                           progress=lines.append)

        assert result.complete and result.error is None
        assert (result.read, result.distinct_keys, result.sap_count, result.inserted) == (7, 7, 7, 7)
        assert result.blocks == 2 and result.next_row == 7
        assert [r["skip"] for r in client.reads] == [0, 2, 4, 6]
        assert all(r["order_by"] == list(DEPT.keys) and r["top"] == 2 for r in client.reads)
        assert fetch(engine, "SELECT COUNT(*) FROM raw_dept_codes") == [(7,)]
        assert any("block 2" in line for line in lines)

    def test_a_second_run_changes_nothing(self, engine) -> None:
        rows = dept_rows(5)
        first_load_mod.first_load(DEPT, client=PagingClient(rows), block_rows=2, page_size=2, engine=engine)
        again = first_load_mod.first_load(DEPT, client=PagingClient(rows), block_rows=2, page_size=2, engine=engine)
        assert again.complete and (again.inserted, again.updated) == (0, 0)
        assert fetch(engine, "SELECT COUNT(*) FROM raw_dept_codes") == [(5,)]

    def test_out_of_scope_plants_are_left_out_and_still_counted_as_read(self, engine) -> None:
        client = PagingClient(dept_rows(3) + dept_rows(2, plant="3000"))
        result = first_load_mod.first_load(DEPT, client=client, block_rows=10, page_size=10, engine=engine)
        assert result.complete and (result.inserted, result.out_of_scope) == (3, 2)

    def test_a_read_that_fails_keeps_the_rows_before_it_and_says_where_to_resume(self, engine) -> None:
        client = PagingClient(dept_rows(9), fail_at=4)
        result = first_load_mod.first_load(DEPT, client=client, block_rows=100, page_size=2, engine=engine)

        assert not result.complete and "read at row 4 failed" in result.error
        assert result.next_row == 4 and result.inserted == 4
        assert "--start-at 4" in result.describe()

        resumed = first_load_mod.first_load(DEPT, client=PagingClient(dept_rows(9)), block_rows=100,
                                            page_size=2, start_at=result.next_row, engine=engine)
        assert resumed.error is None and resumed.inserted == 5 and not resumed.complete
        assert fetch(engine, "SELECT COUNT(*) FROM raw_dept_codes") == [(9,)]

    def test_paging_that_does_not_advance_is_stopped(self, engine) -> None:
        client = PagingClient(dept_rows(6), ignore_skip=True)
        result = first_load_mod.first_load(DEPT, client=client, block_rows=100, page_size=2, engine=engine)
        assert "paging is not advancing" in result.error and len(client.reads) == 2
        assert result.inserted == 2

    def test_keys_read_short_of_sap_count_is_not_complete(self, engine) -> None:
        result = first_load_mod.first_load(DEPT, client=PagingClient(dept_rows(4), count=5),
                                           block_rows=10, page_size=10, engine=engine)
        assert result.error is None and not result.complete
        assert "NOT complete" in result.describe()

    def test_an_unknown_count_is_not_complete(self, engine) -> None:
        result = first_load_mod.first_load(DEPT, client=PagingClient(dept_rows(2), count=None),
                                           block_rows=10, page_size=10, engine=engine)
        assert result.error is None and not result.complete

    def test_a_set_with_no_raw_table_is_refused(self, monkeypatch) -> None:
        monkeypatch.setattr(first_load_mod, "raw_table_for", lambda spec: None)
        result = first_load_mod.first_load(DEPT, client=PagingClient([]))
        assert result.error and not result.complete

    def test_the_cli_needs_a_set(self, capsys) -> None:
        from app.ingest.__main__ import main

        assert main(["--first-load"]) == 2
        assert "--first-load --set NAME" in capsys.readouterr().out


# --- A measured delta window is read past the impossible-word guard -----------------------


class TestMeasuredWindow:
    """The 4 Dec sweep sends 'ZZ~NOPE' to every property; two dates SAP re-typed
    to text answer that with HTTP 500, and the client guard would then refuse
    the hourly delta of MAKT and LFA1 -- both measured HONOURED as deltas."""

    @pytest.mark.parametrize(("name", "field"), [("VendorSet", "Erdat"), ("MaterialDescriptionSet", "Ersda")])
    def test_the_sweep_refuses_them_and_the_delta_probe_passed_them(self, name, field) -> None:
        from app.ingest.manifest import window_measured
        from app.integrations.sap.errors import UnsupportedFilterError
        from app.integrations.sap.filters import check_filter

        with pytest.raises(UnsupportedFilterError):
            check_filter(name, f"{field} ge '20261201'")
        assert window_measured(spec_for(name))

    def test_the_window_read_skips_the_guard_only_when_measured(self, monkeypatch) -> None:
        from app.ingest import fetch

        class Stop(Exception):
            pass

        seen: dict = {}

        class Client:
            def read_all(self, name, **kw):
                seen.update(kw)
                raise Stop

        with pytest.raises(Stop):
            fetch._read_direct(Client(), spec_for("VendorSet"), "2026-12-01")
        assert seen["allow_unsupported_filter"] is True

        monkeypatch.setattr(fetch, "window_measured", lambda spec: False)
        with pytest.raises(Stop):
            fetch._read_direct(Client(), spec_for("VendorSet"), "2026-12-01")
        assert seen["allow_unsupported_filter"] is False

    def test_a_set_without_a_window_of_its_own_is_not_measured(self) -> None:
        from app.ingest.manifest import window_measured

        assert not window_measured(ITEMS)          # reads through its parent's keys
        assert not window_measured(APPROVALS)      # no delta at all


# --- New fields on the tables we already read -----------------------------------------------


class TestNewFields:
    @pytest.mark.parametrize(("table", "label", "field"), [
        ("marc", "abc_indicator", "MAABC"),
        ("marc", "abc_indicator_text", "TMABC"),
        ("marc", "plant_material_status", "MMSTA"),
        ("resb", "created_by", "USNAM"),
        ("resb", "created_by_name", "NAME_TEXT"),
        ("resb", "created_by_email", "SMTP_ADDR"),
        ("eban", "release_group", "FRGGR"),
        ("eban", "release_strategy", "FRGST"),
        ("eban", "release_date", "FRGDT"),
        ("eban", "changed_on", "ERDAT"),
    ])
    def test_each_new_field_has_a_label(self, table, label, field) -> None:
        resolved = {r.label: r.source for r in sap_normalise.resolve(table, [field, "OTHER"])}
        assert resolved[label] == field

    def test_a_field_the_table_does_not_have_yet_reads_null(self) -> None:
        resolved = {r.label: r.source for r in sap_normalise.resolve("marc", ["MATNR", "WERKS"])}
        assert resolved["abc_indicator"] is None

    def test_quantities_on_request_items_are_written_as_numbers(self) -> None:
        assert raw_merge._is_number("zmm_resreq_itm", "QTYREQ")
        assert raw_merge._is_number("zmm_resreq_itm", "ITEMVAL")
        assert not raw_merge._is_number("zmm_resreq_itm", "RESREQNR")

    @pytest.mark.parametrize("table", ["zmm_resreq", "zmm_resreq_itm", "zmm_resappr", "t16fd"])
    def test_a_view_exists_before_its_table_does(self, table) -> None:
        dialect = sap_normalise._Dialect("mssql", lambda name: f"[{name}]")
        sql = sap_normalise.view_sql(table, None, dialect)
        assert sql.startswith(f"CREATE OR ALTER VIEW n_{table} AS") and "WHERE 1 = 0" in sql

    def test_the_sets_snapshot_columns_are_the_views_sap_fields(self) -> None:
        """What the merge writes (SAP field names of the set's properties) is what
        the view reads -- no label points at a column the set cannot fill."""
        for spec in (DETAILS, ITEMS, APPROVALS, RELEASE_CODES):
            written = {raw_merge.sap_field(p.name) for p in spec.entity_set.properties}
            read = {s for col in sap_normalise.TABLES[BY_ENTITY_SET[spec.name].table] for s in col.sap}
            assert read <= written, (spec.name, sorted(read - written))
