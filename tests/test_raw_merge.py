"""OData rows into the raw table: matching, updating in place, no duplicates.

Run against SQLite. The merge is written in portable SQL for exactly this
reason: the statements that decide correctness -- the correlated UPDATE, the
NOT EXISTS insert, the key match -- behave the same here as on SQL Server,
and a database is the only honest way to test them.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text

from app.ingest import raw_merge
from app.ingest.manifest import spec_for

EKPO = spec_for("PurchaseOrderItemSet")
EKKO = spec_for("PurchaseOrderSet")
EKBE = spec_for("POHistorySet")
MARC = spec_for("MaterialPlantSet")
MBEW = spec_for("MaterialValuationSet")
DEPT = spec_for("DepartmentCodeSet")


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine("sqlite://", future=True)
    # Column additions rebuild the normalise view; that is a database call
    # against the real layer, so here it is only recorded.
    from app.shared import sap_normalise
    rebuilt: list[str] = []
    monkeypatch.setattr(sap_normalise, "refresh_after_load", lambda t: rebuilt.append(t) or True)
    engine.rebuilt = rebuilt  # type: ignore[attr-defined]
    return engine


def csv_shaped_ekpo(engine, rows):
    """raw_ekpo as the CSV route creates it: SAP field names, DD.MM.YYYY, and
    columns the OData set never carries (ZZKTWRT stands in for the other 257)."""
    with engine.begin() as c:
        c.execute(text(
            "CREATE TABLE raw_ekpo (EBELN TEXT, EBELP TEXT, LOEKZ TEXT, AEDAT TEXT, TXZ01 TEXT, "
            "MATNR TEXT, WERKS TEXT, LGORT TEXT, BEDNR TEXT, MENGE TEXT, MEINS TEXT, NETPR TEXT, "
            "PEINH TEXT, NETWR TEXT, ELIKZ TEXT, PSTYP TEXT, KNTTP TEXT, PLIFZ TEXT, BANFN TEXT, "
            "BNFPO TEXT, ZZKTWRT TEXT)"))
        for r in rows:
            c.execute(text(
                "INSERT INTO raw_ekpo (EBELN, EBELP, AEDAT, MATNR, MENGE, NETPR, ZZKTWRT) "
                "VALUES (:e, :p, :a, :m, :q, :n, :z)"), r)


def fetch(engine, sql):
    with engine.connect() as c:
        return c.execute(text(sql)).fetchall()


def count(engine, table):
    return fetch(engine, f"SELECT COUNT(*) FROM {table}")[0][0]


# --- Names and values -------------------------------------------------------


class TestNames:
    def test_odata_property_to_sap_field(self) -> None:
        assert raw_merge.sap_field("Ebeln") == "EBELN"
        assert raw_merge.sap_field("Txz01") == "TXZ01"
        assert raw_merge.sap_field("BudatMkpf") == "BUDAT_MKPF"
        assert raw_merge.sap_field("XblnrMkpf") == "XBLNR_MKPF"

    def test_every_csv_route_set_has_a_raw_table(self) -> None:
        from app.ingest.manifest import specs
        assert all(raw_merge.raw_table_for(s) is not None for s in specs())


class TestShape:
    def test_a_sap_date_lands_on_its_calendar_day_not_the_utc_one(self) -> None:
        """SAP serialises 15-Sep midnight local; the envelope decodes 14-Sep 22:00 UTC."""
        decoded = datetime(2026, 9, 14, 22, 0, tzinfo=timezone.utc)
        assert raw_merge.shape(decoded, "Edm.DateTime", raw_merge.VOCAB_SAP) == "15.09.2026"
        assert raw_merge.shape(decoded, "Edm.DateTime", raw_merge.VOCAB_WORKBOOK) == "2026-09-15"

    def test_a_landed_iso_string_is_shaped_the_same_way(self) -> None:
        assert raw_merge.shape("2026-09-14T22:00:00+00:00", "Edm.DateTime", raw_merge.VOCAB_SAP) == "15.09.2026"

    def test_booleans_become_sap_flags(self) -> None:
        assert raw_merge.shape(True, "Edm.Boolean", raw_merge.VOCAB_SAP) == "X"
        assert raw_merge.shape(False, "Edm.Boolean", raw_merge.VOCAB_SAP) == ""
        assert raw_merge.shape("true", "Edm.Boolean", raw_merge.VOCAB_SAP) == "X"

    def test_decimals_are_text_without_exponent(self) -> None:
        assert raw_merge.shape(Decimal("12.500"), "Edm.Decimal", raw_merge.VOCAB_SAP) == "12.500"
        assert raw_merge.shape(Decimal("2E+3"), "Edm.Decimal", raw_merge.VOCAB_SAP) == "2000"

    def test_a_number_column_is_written_as_odata_sent_it(self) -> None:
        """Decimal point, no grouping, leading minus -- the shape the CSV
        extract writes too (803.70, 2,490.00; measured 2026-10-15), so one
        column holds one shape. Until 2026-10-15 this wrote the German shape
        (12,500 / 5,000-) to match the view's rule for these columns, which
        put two shapes in every column a delta touched. A string-typed amount
        SAP pads with spaces is trimmed; a value that is not a number is
        kept verbatim, never guessed."""
        for vocabulary in (raw_merge.VOCAB_SAP, raw_merge.VOCAB_WORKBOOK):
            assert raw_merge.shape(Decimal("12.500"), "Edm.Decimal", vocabulary, numeric=True) == "12.500"
            assert raw_merge.shape(Decimal("-5"), "Edm.Decimal", vocabulary, numeric=True) == "-5"
            assert raw_merge.shape(Decimal("0.989"), "Edm.Decimal", vocabulary, numeric=True) == "0.989"
            assert raw_merge.shape(Decimal("2E+3"), "Edm.Decimal", vocabulary, numeric=True) == "2000"
            assert raw_merge.shape("                 79.00", "Edm.String", vocabulary, numeric=True) == "79.00"
            assert raw_merge.shape("n/a", "Edm.String", vocabulary, numeric=True) == "n/a"

    def test_what_is_written_is_the_number_that_was_sent(self) -> None:
        """No shape is guessed from a value, and nothing is lost in writing it."""
        for value in (Decimal("-1234.5"), Decimal("0.000"), Decimal("92710.24"), Decimal("1E+2")):
            written = raw_merge.shape(value, "Edm.Decimal", raw_merge.VOCAB_SAP, numeric=True)
            assert Decimal(written) == value and "," not in written and "E" not in written

    def test_resolve_marks_the_columns_the_view_reads_as_numbers(self) -> None:
        _, resolved, _ = raw_merge.resolve(EKPO, "ekpo", ["EBELN", "EBELP", "AEDAT", "MENGE", "NETPR"])
        by_prop = {r.prop: r for r in resolved}
        assert by_prop["Menge"].numeric and by_prop["Netpr"].numeric
        assert not by_prop["Aedat"].numeric and not by_prop["Ebeln"].numeric

    def test_none_stays_none(self) -> None:
        assert raw_merge.shape(None, "Edm.String", raw_merge.VOCAB_SAP) is None


# --- Resolution -------------------------------------------------------------


class TestResolve:
    def test_csv_shaped_table_resolves_to_sap_fields(self) -> None:
        vocab, resolved, missing = raw_merge.resolve(EKPO, "ekpo", ["EBELN", "EBELP", "AEDAT", "MATNR"])
        assert vocab == raw_merge.VOCAB_SAP and missing == []
        by_prop = {r.prop: r for r in resolved}
        assert by_prop["Ebeln"].column == "EBELN" and by_prop["Ebeln"].is_key
        assert by_prop["Aedat"].column == "AEDAT" and not by_prop["Aedat"].added
        assert by_prop["Menge"].column == "MENGE" and by_prop["Menge"].added

    def test_workbook_shaped_table_resolves_to_labels(self) -> None:
        present = ["purchasing_document", "created_on", "currency", "supplier"]
        vocab, resolved, missing = raw_merge.resolve(EKKO, "ekko", present)
        assert vocab == raw_merge.VOCAB_WORKBOOK and missing == []
        by_prop = {r.prop: r for r in resolved}
        assert by_prop["Ebeln"].column == "purchasing_document"
        assert by_prop["Aedat"].column == "created_on"
        assert by_prop["Lifnr"].column == "supplier"
        assert by_prop["Ekorg"].column == "EKORG" and by_prop["Ekorg"].added

    def test_matching_is_case_insensitive_and_keeps_the_table_spelling(self) -> None:
        _, resolved, _ = raw_merge.resolve(EKPO, "ekpo", ["ebeln", "Ebelp"])
        assert {r.prop: r.column for r in resolved if r.is_key} == {"Ebeln": "ebeln", "Ebelp": "Ebelp"}

    def test_a_missing_key_column_is_reported_not_added(self) -> None:
        vocab, resolved, missing = raw_merge.resolve(EKPO, "ekpo", ["EBELN", "AEDAT"])
        assert missing == ["Ebelp"] and resolved == []


# --- The merge --------------------------------------------------------------


class TestMerge:
    def test_existing_rows_are_updated_in_place_and_wide_columns_survive(self, engine) -> None:
        csv_shaped_ekpo(engine, [
            {"e": "4100001503", "p": "00010", "a": "01.01.2019", "m": "000000000010000001",
             "q": "5.000", "n": "100.00", "z": "kept"},
        ])
        result = raw_merge.merge(EKPO, [{
            "Ebeln": "4100001503", "Ebelp": "00010", "Aedat": datetime(2026, 9, 14, 22, 0, tzinfo=timezone.utc),
            "Matnr": "000000000010000001", "Menge": Decimal("7.000"), "Netpr": Decimal("120.00"),
        }], engine=engine)

        assert result.status == raw_merge.MERGED
        assert (result.updated, result.inserted) == (1, 0)
        row = fetch(engine, "SELECT AEDAT, MENGE, NETPR, ZZKTWRT FROM raw_ekpo")[0]
        # Numbers as OData sent them, which is the CSV extract's shape too
        # ("5.000" sits in the row the CSV wrote).
        assert tuple(row) == ("15.09.2026", "7.000", "120.00", "kept")
        assert count(engine, "raw_ekpo") == 1

    def test_new_rows_are_inserted(self, engine) -> None:
        csv_shaped_ekpo(engine, [{"e": "4100001503", "p": "00010", "a": "01.01.2019",
                                  "m": "M", "q": "1", "n": "1", "z": "kept"}])
        result = raw_merge.merge(EKPO, [
            {"Ebeln": "4100001503", "Ebelp": "00020", "Menge": Decimal("2")},
            {"Ebeln": "4100009999", "Ebelp": "00010", "Menge": Decimal("3")},
        ], engine=engine)

        assert (result.updated, result.inserted) == (0, 2)
        assert count(engine, "raw_ekpo") == 3
        assert fetch(engine, "SELECT ZZKTWRT FROM raw_ekpo WHERE EBELP='00020'")[0][0] is None

    def test_running_the_same_delta_twice_changes_nothing(self, engine) -> None:
        """The property every incremental load needs: idempotent on the key."""
        csv_shaped_ekpo(engine, [])
        rows = [{"Ebeln": "1", "Ebelp": "00010", "Menge": Decimal("2")},
                {"Ebeln": "1", "Ebelp": "00020", "Menge": Decimal("3")}]

        first = raw_merge.merge(EKPO, rows, engine=engine)
        second = raw_merge.merge(EKPO, rows, engine=engine)

        assert (first.updated, first.inserted) == (0, 2)
        # Matched and rewritten, but nothing CHANGED -- the count that decides
        # whether the snapshots rebuild, so an hourly re-read of the boundary
        # day does not rebuild them every hour.
        assert (second.matched, second.updated, second.inserted) == (2, 0, 0)
        assert not second.changed_anything
        assert count(engine, "raw_ekpo") == 2

    def test_only_rows_whose_values_differ_count_as_changed(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010", "Menge": Decimal("2")},
                               {"Ebeln": "1", "Ebelp": "00020", "Menge": None}], engine=engine)

        again = raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010", "Menge": Decimal("5")},
                                       {"Ebeln": "1", "Ebelp": "00020", "Menge": None}], engine=engine)

        assert (again.matched, again.updated) == (2, 1), "a NULL equal to a NULL is no change"

    def test_a_row_repeated_within_one_batch_is_inserted_once(self, engine) -> None:
        """A chunked read can return the same row from two chunks."""
        csv_shaped_ekpo(engine, [])
        result = raw_merge.merge(EKPO, [
            {"Ebeln": "1", "Ebelp": "00010", "Menge": Decimal("2")},
            {"Ebeln": "1", "Ebelp": "00010", "Menge": Decimal("9")},   # later wins
        ], engine=engine)

        assert result.inserted == 1
        assert fetch(engine, "SELECT MENGE FROM raw_ekpo")[0][0] == "9"

    def test_rows_without_a_complete_key_are_skipped_and_counted(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        result = raw_merge.merge(EKPO, [
            {"Ebeln": "1", "Ebelp": None, "Menge": Decimal("2")},
            {"Ebeln": "", "Ebelp": "00010"},
            {"Ebeln": "2", "Ebelp": "00010"},
        ], engine=engine)

        assert result.inserted == 1 and result.rows_without_key == 2

    def test_a_property_the_table_lacks_gets_a_column_and_the_view_is_rebuilt(self, engine) -> None:
        """raw_marc over CSV has no DISMM/PLIFZ; the OData MaterialPlantSet does."""
        with engine.begin() as c:
            # The CSV writes the material number unpadded; OData pads it to 18.
            c.execute(text("CREATE TABLE raw_marc (MATNR TEXT, WERKS TEXT, ZZCRITIC TEXT)"))
            c.execute(text("INSERT INTO raw_marc VALUES ('10000001', '1300', 'A')"))

        result = raw_merge.merge(MARC, [{
            "Matnr": "000000000010000001", "Werks": "1300", "Dismm": "PD", "Plifz": "14",
            "Lvorm": False, "Minbe": Decimal("2.000"),
        }], engine=engine)

        assert result.status == raw_merge.MERGED and result.updated == 1
        assert "DISMM" in result.columns_added and "PLIFZ" in result.columns_added
        row = fetch(engine, "SELECT DISMM, PLIFZ, LVORM, MINBE, ZZCRITIC FROM raw_marc")[0]
        assert tuple(row) == ("PD", "14", "", "2.000", "A"), "MINBE is a number column: written as sent"
        assert engine.rebuilt == ["marc"]

    def test_a_workbook_shaped_table_is_updated_in_its_own_vocabulary(self, engine) -> None:
        """EKKO comes from the fallback workbook: labels and ISO dates."""
        with engine.begin() as c:
            # The labels the July EKKO workbook carries for the OData set's fields;
            # EKORG has no label there, so it is the one column the merge must add.
            c.execute(text("CREATE TABLE raw_ekko (purchasing_document TEXT, purchasing_doc_type TEXT, "
                           "created_on TEXT, document_date TEXT, supplier TEXT, purchasing_group TEXT, "
                           "currency TEXT, extra_label TEXT)"))
            c.execute(text("INSERT INTO raw_ekko VALUES ('4100001503', 'NB', '2019-01-01', '2019-01-01', "
                           "'V1', '001', 'ZAR', 'kept')"))

        result = raw_merge.merge(EKKO, [{
            "Ebeln": "4100001503", "Aedat": datetime(2026, 9, 14, 22, 0, tzinfo=timezone.utc),
            "Waers": "USD", "Lifnr": "V2", "Ekorg": "1000",
        }], engine=engine)

        assert result.vocabulary == raw_merge.VOCAB_WORKBOOK
        # EKORG, plus the release-strategy fields SAP added to the set in the
        # December 2026 transport (none of which the workbook ever carried).
        release = [raw_merge.sap_field(p.name) for p in EKKO.entity_set.properties if p.name.lower().startswith("frg")]
        assert result.updated == 1 and result.columns_added[0] == "EKORG"
        assert set(release) <= set(result.columns_added) and "SPRAS" in result.columns_added
        row = fetch(engine, "SELECT created_on, currency, supplier, EKORG, extra_label FROM raw_ekko")[0]
        assert tuple(row) == ("2026-09-15", "USD", "V2", "1000", "kept")

    def test_no_table_yet_is_skipped_with_the_command_to_build_it(self, engine) -> None:
        result = raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010"}], engine=engine)

        assert result.status == raw_merge.SKIPPED and result.ok
        assert "--csv-pull" in result.detail and "EKPO" in result.detail

    def test_a_table_without_the_key_columns_is_refused(self, engine) -> None:
        with engine.begin() as c:
            c.execute(text("CREATE TABLE raw_ekpo (EBELN TEXT, MENGE TEXT)"))

        result = raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010"}], engine=engine)

        assert result.status == raw_merge.REFUSED and not result.ok
        assert "Ebelp" in result.detail
        assert count(engine, "raw_ekpo") == 0

    def test_no_staging_table_is_left_behind(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010"}], engine=engine)
        from sqlalchemy import inspect
        assert not inspect(engine).has_table("raw_ekpo__odata_stg")


# --- Keys the CSV left blank ---------------------------------------------------


def csv_shaped_ekbe(engine, rows):
    """raw_ekbe as the CSV route delivered it on 2026-10-06: GJAHR, one of
    seven key fields, blank on a fifth of the rows."""
    with engine.begin() as c:
        c.execute(text(
            "CREATE TABLE raw_ekbe (EBELN TEXT, EBELP TEXT, ZEKKN TEXT, VGABE TEXT, GJAHR TEXT, "
            "BELNR TEXT, BUZEI TEXT, MENGE TEXT, LOGSY TEXT)"))
        for r in rows:
            c.execute(text(
                "INSERT INTO raw_ekbe VALUES (:e, '00010', '00', '1', :g, :b, '0001', :q, 'kept')"), r)


def ekbe_row(belnr, gjahr, menge="1.000"):
    return {"Ebeln": "4000000000", "Ebelp": "00010", "Zekkn": "00", "Vgabe": "1",
            "Gjahr": gjahr, "Belnr": belnr, "Buzei": "0001", "Menge": menge}


class TestBlankKeys:
    def test_a_blank_key_is_filled_from_its_odata_twin_not_duplicated(self, engine) -> None:
        csv_shaped_ekbe(engine, [{"e": "4000000000", "g": "", "b": "5000000005", "q": "1.000"},
                                 {"e": "4000000000", "g": "2013", "b": "5000000006", "q": "2.000"}])

        result = raw_merge.merge(EKBE, [ekbe_row("5000000005", "2013"), ekbe_row("5000000006", "2013", "2.000")],
                                 engine=engine)

        assert (result.keys_repaired, result.inserted) == (1, 0)
        assert count(engine, "raw_ekbe") == 2
        assert fetch(engine, "SELECT GJAHR, LOGSY FROM raw_ekbe WHERE BELNR='5000000005'") == [("2013", "kept")]

    def test_an_ambiguous_blank_key_is_left_alone(self, engine) -> None:
        """Two incoming rows could own it: grafting either year on would be a guess."""
        csv_shaped_ekbe(engine, [{"e": "4000000000", "g": "", "b": "5000000005", "q": "1.000"}])

        result = raw_merge.merge(EKBE, [ekbe_row("5000000005", "2013"), ekbe_row("5000000005", "2014")],
                                 engine=engine)

        assert result.keys_repaired == 0
        assert fetch(engine, "SELECT GJAHR FROM raw_ekbe WHERE GJAHR = '' OR GJAHR IS NULL") == [("",)]

    def test_two_identical_blank_rows_are_never_given_one_key(self, engine) -> None:
        csv_shaped_ekbe(engine, [{"e": "4000000000", "g": "", "b": "5000000005", "q": "1.000"},
                                 {"e": "4000000000", "g": "", "b": "5000000005", "q": "1.000"}])

        result = raw_merge.merge(EKBE, [ekbe_row("5000000005", "2013")], engine=engine)

        assert result.keys_repaired == 0


# --- The guard against a key mismatch -------------------------------------------


class TestFullMergeGuard:
    def test_a_whole_set_that_finds_itself_missing_is_refused_and_rolled_back(self, engine) -> None:
        """The CSV wrote the item as '10', OData as '00010': every row looks new."""
        csv_shaped_ekpo(engine, [{"e": str(n), "p": "10", "a": "", "m": "", "q": "1", "n": "", "z": "kept"}
                                 for n in range(100)])

        result = raw_merge.merge(EKPO, [{"Ebeln": str(n), "Ebelp": "00010", "Menge": "1"} for n in range(100)],
                                 engine=engine, full=True)

        assert result.status == raw_merge.REFUSED
        assert "match no row" in result.detail
        assert count(engine, "raw_ekpo") == 100
        from sqlalchemy import inspect
        columns = {c["name"] for c in inspect(engine).get_columns("raw_ekpo")}
        assert "NETWR" in columns and not inspect(engine).has_table("raw_ekpo__odata_stg")

    def test_a_whole_set_with_a_few_new_rows_merges(self, engine) -> None:
        csv_shaped_ekpo(engine, [{"e": str(n), "p": "00010", "a": "", "m": "", "q": "1", "n": "", "z": "kept"}
                                 for n in range(100)])

        rows = [{"Ebeln": str(n), "Ebelp": "00010", "Menge": "1"} for n in range(103)]
        result = raw_merge.merge(EKPO, rows, engine=engine, full=True)

        assert result.status == raw_merge.MERGED and result.inserted == 3

    def test_a_window_is_not_held_to_it(self, engine) -> None:
        """An increment is mostly new rows by design."""
        csv_shaped_ekpo(engine, [{"e": "1", "p": "00010", "a": "", "m": "", "q": "1", "n": "", "z": "kept"}])

        rows = [{"Ebeln": str(n), "Ebelp": "00010"} for n in range(2, 200)]
        result = raw_merge.merge(EKPO, rows, engine=engine)

        assert result.status == raw_merge.MERGED and result.inserted == 198


# --- What the snapshots watch ------------------------------------------------------


class TestAuditRow:
    @pytest.fixture
    def audited(self, engine):
        from app.models.ingestion import IngestionRun

        IngestionRun.__table__.create(engine)
        return engine

    def runs(self, engine):
        return fetch(engine, "SELECT target_table, row_count, source_file FROM ingestion_run")

    def test_a_merge_that_changed_rows_leaves_an_ingestion_run(self, audited) -> None:
        csv_shaped_ekpo(audited, [{"e": "1", "p": "00010", "a": "", "m": "", "q": "1", "n": "", "z": "kept"}])

        raw_merge.merge(EKPO, [{"Ebeln": "2", "Ebelp": "00010"}], engine=audited, source="odata:p")

        assert self.runs(audited) == [("raw_ekpo", 2, "odata:p")], "the table's rows, not the batch's"

    def test_a_merge_that_changed_nothing_leaves_none(self, audited) -> None:
        csv_shaped_ekpo(audited, [])
        rows = [{"Ebeln": "1", "Ebelp": "00010", "Menge": "2"}]
        raw_merge.merge(EKPO, rows, engine=audited)

        raw_merge.merge(EKPO, rows, engine=audited)

        assert len(self.runs(audited)) == 1


# --- From a landed fetch -----------------------------------------------------


class _Storage:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def open_read(self, key):
        import contextlib, io
        @contextlib.contextmanager
        def cm():
            yield io.BytesIO(self.objects[key])
        return cm()


class TestMergeLanded:
    def test_rows_from_the_jsonl_are_merged(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        manifest = {"usable": True, "data_file": "data.jsonl"}
        rows = [{"Ebeln": "1", "Ebelp": "00010", "Aedat": "2026-09-14T22:00:00+00:00", "Menge": "2.000"}]
        storage = _Storage({
            "p/_manifest.json": json.dumps(manifest).encode(),
            "p/data.jsonl": "\n".join(json.dumps(r) for r in rows).encode(),
        })

        result = raw_merge.merge_landed(EKPO, "p", storage=storage, engine=engine)

        assert result.inserted == 1
        assert fetch(engine, "SELECT AEDAT FROM raw_ekpo")[0][0] == "15.09.2026"

    def test_a_fetch_of_no_rows_is_merged_without_a_data_file(self, engine) -> None:
        """POHistorySet, 2026-10-13: the window was empty, the manifest said
        rows=0, and the Data Lake had written no data.jsonl for the empty
        upload. Opening it crashed the whole load run."""
        csv_shaped_ekpo(engine, [])
        manifest = {"usable": True, "rows": 0, "data_file": "data.jsonl", "load_strategy": "merge"}
        storage = _Storage({"p/_manifest.json": json.dumps(manifest).encode()})

        result = raw_merge.merge_landed(EKPO, "p", storage=storage, engine=engine)

        assert result.status == raw_merge.MERGED
        assert not result.changed_anything
        assert count(engine, "raw_ekpo") == 0

    def test_an_unusable_fetch_is_refused_before_any_row_is_read(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        storage = _Storage({"p/_manifest.json": json.dumps({"usable": False, "duplicate_keys": 3}).encode()})

        result = raw_merge.merge_landed(EKPO, "p", storage=storage, engine=engine)

        assert result.status == raw_merge.REFUSED and "unusable" in result.detail
        assert count(engine, "raw_ekpo") == 0


# --- Only what changed is written ----------------------------------------------------


def log_writes(engine, table, key):
    """Record every row an UPDATE touches, so a test can see what was written."""
    with engine.begin() as c:
        c.execute(text("CREATE TABLE writes (k TEXT)"))
        c.execute(text(f"CREATE TRIGGER log_writes AFTER UPDATE ON {table} "
                       f"BEGIN INSERT INTO writes VALUES (NEW.{key}); END"))


class TestOnlyChangesAreWritten:
    def test_a_row_that_comes_back_unchanged_is_not_rewritten(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010", "Menge": Decimal("2")},
                               {"Ebeln": "2", "Ebelp": "00010", "Menge": Decimal("3")}], engine=engine)
        log_writes(engine, "raw_ekpo", "EBELN")

        again = raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010", "Menge": Decimal("2")},
                                       {"Ebeln": "2", "Ebelp": "00010", "Menge": Decimal("4")}], engine=engine)

        assert (again.matched, again.updated, again.inserted) == (2, 1, 0)
        assert fetch(engine, "SELECT k FROM writes") == [("2",)], "only the row whose value changed is written"
        assert fetch(engine, "SELECT MENGE FROM raw_ekpo ORDER BY EBELN") == [("2",), ("4",)]

    def test_a_whole_set_read_again_unchanged_writes_nothing(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        rows = [{"Ebeln": str(n), "Ebelp": "00010", "Menge": "1"} for n in range(60)]
        raw_merge.merge(EKPO, rows, engine=engine)
        log_writes(engine, "raw_ekpo", "EBELN")

        again = raw_merge.merge(EKPO, rows, engine=engine, full=True)

        assert (again.matched, again.updated, again.inserted) == (60, 0, 0)
        assert count(engine, "writes") == 0 and not again.changed_anything

    def test_a_change_of_letter_case_is_a_change(self, engine) -> None:
        csv_shaped_ekpo(engine, [])
        raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010", "Txz01": "Main store"}], engine=engine)

        again = raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010", "Txz01": "MAIN STORE"}], engine=engine)

        assert again.updated == 1
        assert fetch(engine, "SELECT TXZ01 FROM raw_ekpo")[0][0] == "MAIN STORE"

    def test_sql_server_compares_under_a_binary_collation(self) -> None:
        """Its default collation ignores case ('Main store' = 'MAIN STORE'),
        which would leave a re-cased value unwritten."""
        from types import SimpleNamespace

        mssql = SimpleNamespace(dialect=SimpleNamespace(name="mssql"))
        sql = raw_merge._differs(["TXZ01"], "s", "t", mssql)
        assert sql == ("EXISTS (SELECT s.[TXZ01] COLLATE Latin1_General_100_BIN2 "
                       "EXCEPT SELECT t.[TXZ01] COLLATE Latin1_General_100_BIN2)")


# --- A key SAP leaves blank on purpose (MBEW's valuation type) -----------------------


def csv_shaped_mbew(engine, rows):
    """raw_mbew as the CSV route creates it: BWTAR is '' for a material valued
    as a whole; a workbook load leaves it NULL instead."""
    with engine.begin() as c:
        c.execute(text(
            "CREATE TABLE raw_mbew (MATNR TEXT, BWKEY TEXT, BWTAR TEXT, LBKUM TEXT, SALK3 TEXT, VPRSV TEXT, "
            "VERPR TEXT, STPRS TEXT, PEINH TEXT, BKLAS TEXT, WAERS TEXT, ZZOTHER TEXT)"))
        for r in rows:
            c.execute(text("INSERT INTO raw_mbew (MATNR, BWKEY, BWTAR, VERPR, PEINH, WAERS, ZZOTHER) "
                           "VALUES (:m, :b, :t, :v, '1', 'ZAR', 'kept')"), r)


def mbew_row(matnr, bwtar, verpr):
    return {"Matnr": matnr, "Bwkey": "1300", "Bwtar": bwtar, "Verpr": verpr, "Peinh": "1", "Waers": "ZAR"}


class TestBlankValuationType:
    def test_the_spec_says_bwtar_may_be_blank(self) -> None:
        assert MBEW.blank_allowed_keys == frozenset({"Bwtar"})
        assert EKBE.blank_allowed_keys == frozenset()

    def test_rows_with_no_valuation_type_are_merged_not_skipped(self, engine) -> None:
        """Before 23 Oct every one of them counted as 'without a key'."""
        csv_shaped_mbew(engine, [{"m": "M1", "b": "1300", "t": "", "v": "10.00"}])

        result = raw_merge.merge(MBEW, [mbew_row("M1", "", "12.00"), mbew_row("M2", "", "5.00")],
                                 engine=engine, full=True)

        assert (result.rows_without_key, result.matched, result.updated, result.inserted) == (0, 1, 1, 1)
        assert fetch(engine, "SELECT MATNR, BWTAR, VERPR, ZZOTHER FROM raw_mbew ORDER BY MATNR") == [
            ("M1", "", "12.00", "kept"), ("M2", "", "5.00", None)]

    def test_a_null_valuation_type_matches_a_blank_one(self, engine) -> None:
        csv_shaped_mbew(engine, [{"m": "M1", "b": "1300", "t": None, "v": "10.00"}])

        result = raw_merge.merge(MBEW, [mbew_row("M1", "", "12.00")], engine=engine)

        assert (result.matched, result.updated, result.inserted) == (1, 1, 0)
        assert count(engine, "raw_mbew") == 1

    def test_the_blank_row_of_a_split_valued_material_is_never_repaired(self, engine) -> None:
        """M1 is valued per valuation type: its blank-type row is a record of
        its own, and a new valuation type must not be grafted onto it."""
        csv_shaped_mbew(engine, [{"m": "M1", "b": "1300", "t": "", "v": "10.00"},
                                 {"m": "M1", "b": "1300", "t": "NEW", "v": "11.00"}])

        result = raw_merge.merge(MBEW, [mbew_row("M1", "", "10.00"), mbew_row("M1", "NEW", "11.00"),
                                        mbew_row("M1", "USED", "4.00")], engine=engine)

        assert (result.keys_repaired, result.updated, result.inserted) == (0, 0, 1)
        assert fetch(engine, "SELECT BWTAR FROM raw_mbew ORDER BY BWTAR") == [("",), ("NEW",), ("USED",)]

    def test_a_blank_in_any_other_key_field_still_skips_the_row(self, engine) -> None:
        csv_shaped_mbew(engine, [])

        result = raw_merge.merge(MBEW, [mbew_row("", "", "1.00"), mbew_row("M1", "", "1.00")], engine=engine)

        assert (result.rows_without_key, result.inserted) == (1, 1)


EINE = spec_for("InfoRecordOrgSet")
S032 = spec_for("StockMovementStatisticSet")


def csv_shaped_eine(engine, rows):
    """raw_eine as the 5 Nov CSV load left it: no ERDAT, WERKS '' on the
    purchasing-org rows that hold for every plant."""
    with engine.begin() as c:
        c.execute(text("CREATE TABLE raw_eine (INFNR TEXT, EKORG TEXT, ESOKZ TEXT, WERKS TEXT, LOEKZ TEXT, "
                       "WAERS TEXT, APLFZ TEXT, NETPR TEXT, PEINH TEXT, EFFPR TEXT)"))
        for r in rows:
            c.execute(text("INSERT INTO raw_eine (INFNR, EKORG, ESOKZ, WERKS, NETPR, PEINH, WAERS) "
                           "VALUES (:i, '1000', '0', :w, :n, '1', 'ZAR')"), r)


def eine_row(infnr, werks, netpr):
    return {"Infnr": infnr, "Ekorg": "1000", "Esokz": "0", "Werks": werks, "Netpr": netpr,
            "Peinh": "1", "Waers": "ZAR", "Erdat": "20261110"}


def csv_shaped_s032(engine, rows):
    """raw_s032 with a plant-level row: LGORT '' holds the plant's total."""
    with engine.begin() as c:
        c.execute(text("CREATE TABLE raw_s032 (WERKS TEXT, LGORT TEXT, MATNR TEXT, MBWBEST TEXT, LETZTBEW TEXT)"))
        for r in rows:
            c.execute(text("INSERT INTO raw_s032 (WERKS, LGORT, MATNR, MBWBEST, LETZTBEW) "
                           "VALUES ('1300', :l, :m, :q, '01.11.2026')"), r)


def s032_row(lgort, matnr, mbwbest):
    return {"Werks": "1300", "Lgort": lgort, "Matnr": matnr, "Mbwbest": mbwbest, "Letztbew": "20261112"}


class TestBlankPlantAndStorageLocation:
    """PRD, 18 Nov 2026: 93,399 EINE rows have no plant and 75,033 S032 rows no
    storage location in SAP itself. Until then the merge skipped each one as
    'without key' -- 70 new info records and 40 S032 rows never arrived."""

    def test_the_specs_say_which_key_may_be_blank(self) -> None:
        assert EINE.blank_allowed_keys == frozenset({"Werks"})
        assert S032.blank_allowed_keys == frozenset({"Lgort"})

    def test_info_records_without_a_plant_are_merged_not_skipped(self, engine) -> None:
        csv_shaped_eine(engine, [{"i": "5300000001", "w": "", "n": "10.00"}])

        result = raw_merge.merge(EINE, [eine_row("5300000001", "", "12.00"), eine_row("5300000002", "", "5.00")],
                                 engine=engine)

        assert (result.rows_without_key, result.matched, result.updated, result.inserted) == (0, 1, 1, 1)
        assert fetch(engine, "SELECT INFNR, WERKS, NETPR FROM raw_eine ORDER BY INFNR") == [
            ("5300000001", "", "12.00"), ("5300000002", "", "5.00")]

    def test_a_plant_row_and_the_org_row_stay_two_records(self, engine) -> None:
        csv_shaped_eine(engine, [{"i": "5300000001", "w": "", "n": "10.00"}])

        result = raw_merge.merge(EINE, [eine_row("5300000001", "1300", "11.00")], engine=engine)

        assert (result.keys_repaired, result.inserted) == (0, 1)
        assert fetch(engine, "SELECT WERKS, NETPR FROM raw_eine ORDER BY WERKS") == [("", "10.00"), ("1300", "11.00")]

    def test_the_plant_level_s032_row_is_updated_in_place(self, engine) -> None:
        csv_shaped_s032(engine, [{"l": "", "m": "M1", "q": "1,000"}, {"l": "0001", "m": "M1", "q": "1,000"}])

        result = raw_merge.merge(S032, [s032_row("", "M1", "2.000"), s032_row("", "M2", "7.000")], engine=engine)

        assert (result.rows_without_key, result.updated, result.inserted) == (0, 1, 1)
        assert fetch(engine, "SELECT LGORT, MATNR, MBWBEST FROM raw_s032 ORDER BY MATNR, LGORT") == [
            ("", "M1", "2.000"), ("0001", "M1", "1,000"), ("", "M2", "7.000")]

    def test_a_blank_in_any_other_key_field_still_skips_the_row(self, engine) -> None:
        csv_shaped_s032(engine, [])

        result = raw_merge.merge(S032, [s032_row("", "", "1.000"), s032_row("", "M1", "1.000")], engine=engine)

        assert (result.rows_without_key, result.inserted) == (1, 1)


# --- Material numbers: OData pads them, the raw tables do not -------------------------


class TestMaterialNumbers:
    def test_the_padding_comes_off_a_numeric_material_only(self) -> None:
        assert raw_merge.external_material_number("000000000011251001") == "11251001"
        assert raw_merge.external_material_number("1000000000") == "1000000000"
        assert raw_merge.external_material_number("ABC-0012") == "ABC-0012"
        assert raw_merge.external_material_number("000000000000000000") == "0"
        assert raw_merge.external_material_number(None) is None

    def test_a_padded_odata_row_finds_its_unpadded_csv_row(self, engine) -> None:
        """Nonprod, 23 Oct 2026: raw_mbew holds '11251001', OData sends
        '000000000011251001', and the weekly pull matched 0 of 130,368."""
        csv_shaped_mbew(engine, [{"m": "11251001", "b": "1500", "t": "", "v": "10.00"}])

        result = raw_merge.merge(MBEW, [mbew_row("000000000011251001", "", "12.00") | {"Bwkey": "1500"}],
                                 engine=engine, full=True)

        assert (result.matched, result.updated, result.inserted) == (1, 1, 0)
        assert fetch(engine, "SELECT MATNR, VERPR FROM raw_mbew") == [("11251001", "12.00")]

    def test_an_increment_updates_the_stock_row_instead_of_adding_a_twin(self, engine) -> None:
        """raw_mard held 8 padded twins of CSV rows, each stock counted twice."""
        mard = spec_for("StorageLocationStockSet")
        with engine.begin() as c:
            c.execute(text("CREATE TABLE raw_mard (MATNR TEXT, WERKS TEXT, LGORT TEXT, LABST TEXT, ZZOTHER TEXT)"))
            c.execute(text("INSERT INTO raw_mard VALUES ('5000092261', '1300', 'S001', '4.000', 'kept')"))

        result = raw_merge.merge(mard, [{"Matnr": "000000005000092261", "Werks": "1300", "Lgort": "S001",
                                         "Labst": Decimal("3.000")}], engine=engine)

        assert (result.matched, result.inserted) == (1, 0)
        assert fetch(engine, "SELECT MATNR, LABST, ZZOTHER FROM raw_mard") == [("5000092261", "3.000", "kept")]

    def test_a_material_outside_the_key_is_written_unpadded_too(self, engine) -> None:
        csv_shaped_ekpo(engine, [])

        raw_merge.merge(EKPO, [{"Ebeln": "1", "Ebelp": "00010", "Matnr": "000000005000092261"}], engine=engine)

        assert fetch(engine, "SELECT MATNR FROM raw_ekpo")[0][0] == "5000092261"


# --- A set no CSV extract carries: the department codes ------------------------------


def dept_row(plant, code, name):
    return {"Werks": plant, "DeptCode": code, "DeptName": name}


def workbook_dept_codes(engine, rows):
    """raw_dept_codes as uploaded from 'Plant Dept Codes 1.XLSX' on 21 Oct 2026:
    the workbook's own headers, spaces and all."""
    with engine.begin() as c:
        c.execute(text('CREATE TABLE raw_dept_codes ("Plant" TEXT, "Department code" TEXT, "Department" TEXT)'))
        for plant, code, name in rows:
            c.execute(text("INSERT INTO raw_dept_codes VALUES (:p, :c, :n)"), {"p": plant, "c": code, "n": name})


class TestDepartmentCodes:
    def test_the_set_has_a_raw_table_of_its_own(self) -> None:
        target = raw_merge.raw_table_for(DEPT)
        assert target is not None and target.raw_table == "raw_dept_codes"
        assert target.plant_property == "Werks"

    def test_the_weekly_full_pull_includes_it_by_default(self) -> None:
        from app.core.config import Settings

        default = Settings.model_fields["odata_full_pull_sets"].default
        assert [s.strip() for s in default.split(",")] == [
            "MaterialValuationSet", "DepartmentCodeSet", "RequestApprovalSet", "ReleaseCodeDescriptionSet",
            "DOAApprovalSet", "UserDetailsSet"]

    def test_the_first_pull_creates_the_table_in_sap_field_names(self, engine) -> None:
        result = raw_merge.merge(DEPT, [dept_row("1300", "10100", "FINANCE"), dept_row("1500", "10701", "MINING"),
                                        dept_row("2000", "20001", "ANOTHER COMPANY")], engine=engine, full=True)

        assert result.status == raw_merge.MERGED and result.created
        assert (result.inserted, result.rows_out_of_scope) == (2, 1)
        from sqlalchemy import inspect
        assert [c["name"] for c in inspect(engine).get_columns("raw_dept_codes")] == ["WERKS", "DEPT_CODE", "DEPT_NAME"]
        assert engine.rebuilt == ["dept_codes"], "the n_dept_codes view is built over the new table"
        assert fetch(engine, "SELECT WERKS, DEPT_CODE FROM raw_dept_codes ORDER BY WERKS") == [
            ("1300", "10100"), ("1500", "10701")]

    def test_the_hand_loaded_table_is_merged_into_its_own_columns(self, engine) -> None:
        """Names corrected, new codes added, nothing deleted, no column added."""
        workbook_dept_codes(engine, [("1300", "10100", "FINANCE"), ("1500", "10701", "MINING"),
                                     ("1300", "OAR", "STORES")])

        result = raw_merge.merge(DEPT, [
            dept_row("1300", "10100", "FINANCE-COMMERCIAL DEPARTMENT"),   # renamed in SAP
            dept_row("1500", "10701", "MINING"),                          # unchanged
            dept_row("1300", "10102", "SAFETY"),                          # new
            dept_row("3000", "30308", "ANOTHER COMPANY"),                 # out of scope
        ], engine=engine, full=True)

        assert result.status == raw_merge.MERGED and not result.created
        assert (result.matched, result.updated, result.inserted, result.rows_out_of_scope) == (2, 1, 1, 1)
        assert result.columns_added == [] and result.vocabulary == raw_merge.VOCAB_WORKBOOK
        assert fetch(engine, 'SELECT "Plant", "Department code", "Department" FROM raw_dept_codes '
                             'ORDER BY "Plant", "Department code"') == [
            ("1300", "10100", "FINANCE-COMMERCIAL DEPARTMENT"), ("1300", "10102", "SAFETY"),
            ("1300", "OAR", "STORES"), ("1500", "10701", "MINING")]

    def test_the_workbook_spellings_are_only_read_for_this_table(self) -> None:
        """A CSV-route table resolves exactly as before: no alias lookup."""
        present = ["Plant", "Department code", "Department"]
        assert raw_merge.resolve(DEPT, "dept_codes", present)[2] == ["DeptCode"]
        vocab, resolved, missing = raw_merge.resolve(DEPT, "dept_codes", present, aliases=True)
        assert missing == [] and {r.prop: r.column for r in resolved} == {
            "Werks": "Plant", "DeptCode": "Department code", "DeptName": "Department"}

    def test_a_hand_loaded_table_that_matches_nothing_is_refused(self, engine) -> None:
        """The guard still holds: codes written another way would duplicate every row."""
        workbook_dept_codes(engine, [("1300", f"{n}.0", "X") for n in range(10100, 10160)])

        result = raw_merge.merge(DEPT, [dept_row("1300", str(n), "X") for n in range(10100, 10160)],
                                 engine=engine, full=True)

        assert result.status == raw_merge.REFUSED and "match no row" in result.detail
        assert count(engine, "raw_dept_codes") == 60
