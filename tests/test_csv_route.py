"""The CSV full-pull route: request shape, windows, and the completeness gate.

What is covered here is what has no other safety net. The request string is
tested character by character because four details in it are load-bearing and
each was learned by firing a request that acknowledged and delivered nothing.
The completeness verdict is tested because it is the only thing standing
between a short file and the serving layer.

Nothing here touches CPI, storage or a database.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.ingest import csv_pull
from app.ingest.csv_tables import (
    BY_TABLE,
    CSV_TABLES,
    Reconcile,
    configured_window,
    csv_table,
    requested_window,
)
from app.models.csv_extract import (
    STATUS_COMPLETE,
    STATUS_FAILED,
    CsvExtractRequest,
)


# --- The request string -----------------------------------------------------


class TestExtractPath:
    """The shape SAP actually answered. Every assertion here is a measurement."""

    def test_matches_the_call_that_delivered(self) -> None:
        assert csv_pull.extract_path(
            "EKPO114002", "EKPO", "20130101", "20131231", ""
        ) == (
            "sap/opu/odata/SAP/ZMM_GET_CSV_SRV/TableExtractSet("
            "RequestId='EKPO114002',TabName='EKPO',"
            "FromDate='20130101',ToDate='20131231',"
            "IsDelta='',MaxRows='')/$value"
        )

    def test_the_service_segment_is_upper_case(self) -> None:
        """/SAP/ here, against /sap/ everywhere else in this codebase.

        The working call used upper case and nothing has tested the other form.
        """
        path = csv_pull.extract_path("R1", "MARA", "19000101", "20270101")
        assert "/SAP/ZMM_GET_CSV_SRV/" in path
        assert "/sap/ZMM_GET_CSV_SRV/" not in path

    def test_dates_are_bare_dats_not_odata_literals(self) -> None:
        """These are key predicates. datetime'...' belongs to $filter."""
        path = csv_pull.extract_path("R1", "MKPF", "20230101", "20260101")
        assert "FromDate='20230101'" in path
        assert "datetime" not in path

    def test_it_asks_for_the_value_stream(self) -> None:
        """GET_ENTITY and GET_ENTITYSET both answer 501 on this service."""
        assert csv_pull.extract_path("R1", "MARA", "1", "2").endswith("/$value")

    def test_is_delta_is_sent_empty(self) -> None:
        """The field exists and may work. A full pull is not where to find out."""
        assert "IsDelta=''" in csv_pull.extract_path("R1", "MARA", "1", "2")

    def test_max_rows_is_carried_when_given(self) -> None:
        assert "MaxRows='100'" in csv_pull.extract_path("R1", "EKPO", "1", "2", "100")


class TestRequestId:
    def test_every_id_is_unique(self) -> None:
        """SAP dedupes on it: a reused id acknowledges and delivers nothing."""
        ids = {csv_pull.new_request_id("EKPO") for _ in range(200)}
        assert len(ids) == 200

    def test_it_fits_the_column(self) -> None:
        assert len(csv_pull.new_request_id("MaterialDocument")) <= 32


# --- Windows ----------------------------------------------------------------


class TestWindows:
    def test_transaction_tables_are_pulled_whole_by_default(self) -> None:
        """The full history, since 2026-11-02 (three years before that)."""
        start, end = csv_table("EKPO").window(date(2026, 9, 25))
        assert start == "19000101"
        assert end > "20260925", "the window must reach past today"

    def test_master_tables_get_everything(self) -> None:
        """Three years of MARA is not a meaningful request: a material created
        in 2009 and still stocked today has to be in the dimension."""
        start, end = csv_table("MARA").window(date(2026, 9, 25))
        assert start == "19000101"
        assert end > "20260925", "the window must reach past today"

    def test_no_table_ever_sends_a_blank_date(self) -> None:
        """Every request we fired with blank dates delivered nothing."""
        for spec in CSV_TABLES:
            start, end = spec.window(date(2026, 9, 25))
            assert start and end, f"{spec.sap_table} produced a blank date"
            assert len(start) == 8 and len(end) == 8

    def test_dates_are_chronological(self) -> None:
        for spec in CSV_TABLES:
            start, end = spec.window(date(2026, 9, 25))
            assert start < end, f"{spec.sap_table} window runs backwards"


# --- The table register -----------------------------------------------------


class TestTableRegister:
    def test_all_21_sets_and_the_three_gate_pass_tables_are_covered(self) -> None:
        assert len(CSV_TABLES) == 24
        gate_pass = {t.sap_table for t in CSV_TABLES if t.count_service}
        assert gate_pass == {"ZMM_GP_HDR", "ZMM_GP_ITEM", "ZMM_GP_IN"}

    def test_gate_pass_is_counted_on_its_own_service(self) -> None:
        """The recorded contract covers only the KPI02 services, so the GP
        $count has to name ZMM_KPI02_GP_SRV or every delivery loads unverified."""

        class Client:
            def count(self, name, *, filter=None, service=None):
                self.asked = (name, service)
                return 304

        client = Client()
        assert csv_pull._expected_rows(csv_table("ZMM_GP_HDR"), client) == 304
        assert client.asked == ("GatePassHeaderSet", "ZMM_KPI02_GP_SRV")

    def test_gate_pass_takes_the_wide_window_and_an_exact_check(self) -> None:
        for name in ("ZMM_GP_HDR", "ZMM_GP_ITEM", "ZMM_GP_IN"):
            assert csv_table(name).window(date(2026, 10, 6))[0] == "19000101"
            assert csv_table(name).reconcile.value == "exact"

    def test_every_entity_set_is_named_once(self) -> None:
        sets = [t.entity_set for t in CSV_TABLES]
        assert len(set(sets)) == len(sets)

    def test_csv_lands_beside_the_seed_not_on_the_odata_tables(self) -> None:
        """EKPO is 277 columns here and 19 over OData. One shared table would
        mean the delta nulling 258 columns on every row it touched."""
        assert csv_table("EKPO").raw_table == "raw_ekpo"
        assert not csv_table("EKPO").raw_table.startswith("odata_")

    def test_windowed_tables_reconcile_loosely_and_master_exactly(self) -> None:
        assert csv_table("MKPF").reconcile is Reconcile.BOUNDED
        assert csv_table("MARA").reconcile is Reconcile.EXACT

    def test_lookup_is_case_insensitive(self) -> None:
        assert csv_table("ekpo") is BY_TABLE["EKPO"]

    def test_an_unknown_table_says_what_is_known(self) -> None:
        with pytest.raises(KeyError, match="EKPO"):
            csv_table("NOSUCHTABLE")


# --- The completeness gate --------------------------------------------------


def request(**kwargs) -> CsvExtractRequest:
    defaults = dict(
        request_id="R1",
        sap_table="EKPO",
        entity_set="PurchaseOrderItemSet",
        from_date="20230101",
        to_date="20260101",
        max_rows="",
        reconcile="bounded",
        expected_rows=1000,
        received_rows=500,
        received_chunks=1,
    )
    return CsvExtractRequest(**{**defaults, **kwargs})


class TestVerdict:
    """What decides whether a landed file reaches Azure SQL."""

    def test_a_whole_table_extract_must_match_the_count_exactly(self) -> None:
        verdict, _ = csv_pull._verdict(
            request(reconcile="exact", expected_rows=2183, received_rows=2183)
        )
        assert verdict == STATUS_COMPLETE

    def test_a_short_whole_table_extract_is_refused(self) -> None:
        """The failure this gate exists for: a lost chunk reads as a whole file."""
        verdict, detail = csv_pull._verdict(
            request(reconcile="exact", expected_rows=2183, received_rows=1200)
        )
        assert verdict == STATUS_FAILED
        assert "1200" in detail and "2183" in detail

    def test_a_windowed_extract_may_be_smaller_than_the_set(self) -> None:
        """A transaction table can be windowed (or, like CDPOS, delivered as a
        subset), so the count is a ceiling."""
        verdict, _ = csv_pull._verdict(
            request(reconcile="bounded", expected_rows=40651, received_rows=9000)
        )
        assert verdict == STATUS_COMPLETE

    def test_more_rows_than_the_table_holds_is_refused(self) -> None:
        """A window cannot return more than the whole set -- chunks arrived twice."""
        verdict, detail = csv_pull._verdict(
            request(reconcile="bounded", expected_rows=40651, received_rows=81302)
        )
        assert verdict == STATUS_FAILED
        assert "twice" in detail

    def test_chunks_carrying_no_rows_are_refused(self) -> None:
        verdict, detail = csv_pull._verdict(request(received_rows=0))
        assert verdict == STATUS_FAILED
        assert "no data rows" in detail

    def test_no_count_loads_but_says_it_is_unproven(self) -> None:
        """Several sets answer HTTP 500 to $count while serving rows fine. That
        weakens the check to "something arrived", which is recorded, not hidden.
        """
        verdict, detail = csv_pull._verdict(
            request(expected_rows=None, received_rows=500)
        )
        assert verdict == STATUS_COMPLETE
        assert "unverified" in detail


# --- Landing keys -----------------------------------------------------------


class TestLandingKeys:
    """Where chunks are assembled. Two bugs lived here; both lost rows."""

    def test_keys_are_scoped_to_the_request_not_the_day(self, monkeypatch) -> None:
        """A date-keyed path split an extract running across midnight UTC into
        two files. The row tally counted every chunk, so reconciliation passed
        while the loader read only the first file -- a short load reporting
        success, which is the one failure this route exists to prevent.
        """
        from app.ingest import csv_receipt

        monkeypatch.setattr(csv_receipt, "_open_request_id", lambda table: "EKPOABC123")
        data_key, header_key = csv_receipt.landing_keys("EKPO")

        assert data_key == "csv/EKPO/EKPOABC123/EKPO.csv"
        assert header_key == "csv/EKPO/EKPOABC123/_header.csv"

    def test_two_requests_for_one_table_never_share_a_file(self, monkeypatch) -> None:
        """A retry must carry a new RequestId because SAP dedupes on it, so a
        date key would have merged two requests into one indistinguishable file.
        """
        from app.ingest import csv_receipt

        monkeypatch.setattr(csv_receipt, "_open_request_id", lambda table: "FIRST")
        first, _ = csv_receipt.landing_keys("EKPO")
        monkeypatch.setattr(csv_receipt, "_open_request_id", lambda table: "SECOND")
        second, _ = csv_receipt.landing_keys("EKPO")

        assert first != second

    def test_a_chunk_with_nothing_open_is_still_kept(self, monkeypatch) -> None:
        """Unattributable bytes are real bytes. Stored and flagged, not dropped."""
        from app.ingest import csv_receipt

        monkeypatch.setattr(csv_receipt, "_open_request_id", lambda table: None)
        data_key, _ = csv_receipt.landing_keys("EKPO")

        assert data_key.startswith("csv/EKPO/unattributed-")

    def test_everything_lands_under_one_prefix(self, monkeypatch) -> None:
        """STORAGE_URL points at the landing container root."""
        from app.ingest import csv_receipt

        monkeypatch.setattr(csv_receipt, "_open_request_id", lambda table: "R1")
        for table in ("EKPO", "MARA", "CDPOS"):
            assert csv_receipt.landing_keys(table)[0].startswith("csv/")


# --- What the timer actually runs -------------------------------------------


class TestScheduledScope:
    def test_only_sets_with_a_delta_are_scheduled(self) -> None:
        """Fifteen of twenty-one have no delta, and in delta mode each falls
        back to a FULL pull. ChangeDocItemSet is 939,970 rows; an hourly timer
        would have pulled all of them every hour. The CSV route covers those.
        """
        from app.ingest.manifest import specs

        schedulable = [s for s in specs() if s.delta is not None]

        assert 0 < len(schedulable) < len(specs())
        assert all(s.delta is not None for s in schedulable)

    def test_the_sets_the_timer_skips_are_covered_by_another_route(self) -> None:
        """Skipping them is only safe because another path reaches them: the
        CSV route, or -- for a set no CSV extract carries (the department
        codes) -- the weekly OData full pull, which fills its raw table itself."""
        from app.core.config import Settings
        from app.ingest.csv_tables import BY_ENTITY_SET
        from app.ingest.manifest import specs
        from app.ingest.odata_tables import BY_ENTITY_SET as ODATA_ONLY

        weekly = {s.strip() for s in Settings.model_fields["odata_full_pull_sets"].default.split(",")}
        skipped = [s.name for s in specs() if s.delta is None]
        uncovered = [
            name for name in skipped
            if name not in BY_ENTITY_SET and not (name in ODATA_ONLY and name in weekly)
        ]

        assert not uncovered, f"no route reaches {uncovered}"


class TestCappedVerdict:
    """MaxRows is a probe. Judging it against the whole table calls a working
    delivery broken -- which is how every master table got reported as failed
    on the first live sweep."""

    def test_a_capped_master_table_is_not_failed_for_being_capped(self) -> None:
        verdict, detail = csv_pull._verdict(
            request(sap_table="MARA", reconcile="exact",
                    max_rows="100", expected_rows=2040, received_rows=100)
        )
        assert verdict == STATUS_COMPLETE
        assert "probe" in detail and "2,040" in detail

    def test_more_than_the_cap_is_still_refused(self) -> None:
        verdict, detail = csv_pull._verdict(
            request(max_rows="100", expected_rows=2040, received_rows=250)
        )
        assert verdict == STATUS_FAILED
        assert "twice" in detail

    def test_an_uncapped_pull_still_reconciles_exactly(self) -> None:
        verdict, _ = csv_pull._verdict(
            request(sap_table="MARA", reconcile="exact",
                    max_rows="", expected_rows=2040, received_rows=1200)
        )
        assert verdict == STATUS_FAILED


class TestWindowOverride:
    """A run can choose its own window: 99.3% of this client's purchase orders
    predate 2026, so a window built from today asks SAP for a period the data
    does not occupy. The window has to be steerable per run."""

    def test_explicit_dates_win_over_everything(self) -> None:
        assert csv_table("EKPO").window(
            date(2026, 9, 25), from_date="20130101", to_date="20181231"
        ) == ("20130101", "20181231")

    def test_explicit_dates_override_master_tables_too(self) -> None:
        assert csv_table("MARA").window(
            date(2026, 9, 25), from_date="20130101", to_date="20181231"
        ) == ("20130101", "20181231")

    def test_years_widens_the_span_without_pinning_the_end(self) -> None:
        start, end = csv_table("EKPO").window(date(2026, 9, 25), years=15)
        assert start == "20110925"
        assert end == "20260925"

    def test_years_zero_is_the_whole_table(self) -> None:
        assert csv_table("EKPO").window(date(2026, 9, 25), years=0)[0] == "19000101"

    def test_years_never_narrows_master_data(self) -> None:
        assert csv_table("MARA").window(date(2026, 9, 25), years=3)[0] == "19000101"

    def test_years_back_from_29_february_lands_on_the_28th(self) -> None:
        assert csv_table("EKPO").window(date(2028, 2, 29), years=3) == ("20250228", "20280229")

    def test_a_half_given_override_is_ignored_not_half_applied(self) -> None:
        """A start with no end must fall back to the computed window rather
        than pairing a real start with a missing end."""
        assert csv_table("EKPO").window(
            date(2026, 9, 25), from_date="20130101"
        )[0] == "19000101"


class TestConfiguredWindow:
    """CSV_PULL_WINDOW_YEARS / CSV_PULL_FROM_DATE + CSV_PULL_TO_DATE: a window
    for the transaction tables on every pull, set without touching code."""

    TODAY = date(2026, 11, 2)

    @pytest.fixture(autouse=True)
    def _fresh_settings(self, monkeypatch):
        for name in ("CSV_PULL_WINDOW_YEARS", "CSV_PULL_FROM_DATE", "CSV_PULL_TO_DATE"):
            monkeypatch.delenv(name, raising=False)
        get_settings.cache_clear()
        yield
        get_settings.cache_clear()

    def _set(self, monkeypatch, **values: str) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    def test_unset_means_every_table_whole(self) -> None:
        assert configured_window() == (None, None, None)
        for spec in CSV_TABLES:
            assert requested_window(spec, self.TODAY)[0] == "19000101", spec.sap_table

    def test_blank_years_is_unset_not_a_startup_crash(self, monkeypatch) -> None:
        self._set(monkeypatch, CSV_PULL_WINDOW_YEARS="")
        assert configured_window() == (None, None, None)

    def test_years_limit_the_transaction_tables_only(self, monkeypatch) -> None:
        self._set(monkeypatch, CSV_PULL_WINDOW_YEARS="3")
        assert requested_window(csv_table("MSEG"), self.TODAY) == ("20231102", "20261102")
        assert requested_window(csv_table("MARA"), self.TODAY)[0] == "19000101"

    def test_a_fixed_range_limits_the_transaction_tables_only(self, monkeypatch) -> None:
        self._set(monkeypatch, CSV_PULL_FROM_DATE="20200101", CSV_PULL_TO_DATE="20261231")
        assert requested_window(csv_table("CDPOS"), self.TODAY) == ("20200101", "20261231")
        assert requested_window(csv_table("MAKT"), self.TODAY)[0] == "19000101"

    def test_a_run_choice_beats_the_settings(self, monkeypatch) -> None:
        self._set(monkeypatch, CSV_PULL_WINDOW_YEARS="3")
        # --years 0 pulls whole whatever the setting says; --years 5 widens it.
        assert requested_window(csv_table("EKPO"), self.TODAY, years=0)[0] == "19000101"
        assert requested_window(csv_table("EKPO"), self.TODAY, years=5)[0] == "20211102"
        assert requested_window(
            csv_table("EKPO"), self.TODAY, from_date="20130101", to_date="20181231"
        ) == ("20130101", "20181231")

    @pytest.mark.parametrize(
        "values, reason",
        [
            ({"CSV_PULL_FROM_DATE": "20200101"}, "set together"),
            ({"CSV_PULL_FROM_DATE": "2020-01-01", "CSV_PULL_TO_DATE": "20261231"}, "not a YYYYMMDD"),
            ({"CSV_PULL_FROM_DATE": "20261231", "CSV_PULL_TO_DATE": "20200101"}, "is after"),
            ({"CSV_PULL_WINDOW_YEARS": "3", "CSV_PULL_FROM_DATE": "20200101",
              "CSV_PULL_TO_DATE": "20261231"}, "not both"),
            ({"CSV_PULL_WINDOW_YEARS": "-1"}, "negative"),
        ],
    )
    def test_an_unusable_setting_is_refused_not_guessed(self, monkeypatch, values, reason) -> None:
        self._set(monkeypatch, **values)
        with pytest.raises(ValueError, match=reason):
            configured_window()
        # Master data never reads the settings, so it still has its window.
        assert requested_window(csv_table("MARA"), self.TODAY)[0] == "19000101"

    def test_fire_reports_an_unusable_setting_as_a_failed_table(self, monkeypatch) -> None:
        self._set(monkeypatch, CSV_PULL_FROM_DATE="20200101")
        result = csv_pull.fire("EKPO", today=self.TODAY)
        assert result.status == STATUS_FAILED
        assert "CSV_PULL_TO_DATE" in (result.error or "")


class TestLoadAllCoversTheOdataOnlyTables:
    """Department Codes has no CSV extract; --csv-load --all reads it whole over
    OData after the CSV tables, so a full load leaves no raw table behind."""

    def _run(self, monkeypatch, argv: list[str]) -> list[list[str]]:
        from app.ingest import __main__ as cli
        from app.ingest import csv_load, scheduler

        asked: list[list[str]] = []
        monkeypatch.setattr(csv_load, "load_all", lambda names, **kw: [])
        monkeypatch.setattr(csv_load, "load_table", lambda name, **kw: _Loaded(name))

        def cycle(names=None):
            asked.append(list(names))
            return {"pulled": len(names), "failed": 0, "errors": []}

        monkeypatch.setattr(scheduler, "run_odata_full_pull_cycle", cycle)
        assert cli.main(argv) == 0
        return asked

    def test_load_all_merges_department_codes(self, monkeypatch) -> None:
        """And the other small reference sets; never the reservation requests,
        which only --first-load reads whole."""
        assert self._run(monkeypatch, ["--csv-load", "--all"]) == [
            ["DepartmentCodeSet", "RequestApprovalSet", "ReleaseCodeDescriptionSet",
             "UserDetailsSet", "DOAApprovalSet"]]

    def test_one_table_does_not(self, monkeypatch) -> None:
        assert self._run(monkeypatch, ["--csv-load", "--table", "MARA"]) == []


class _Loaded:
    def __init__(self, name: str) -> None:
        self.sap_table, self.rows, self.columns = name, 0, 0
        self.table, self.watermark, self.error, self.ok = f"raw_{name.lower()}", None, None, True


class TestTableIdentification:
    """Every header here was copied from SAP's live delivery on 25-Sep.

    The first signature table was written from memory of SAP's key structure
    and got four tables wrong: MBEW's rows were appended into MARA's file and
    MCHB's into MARD's, because a prefix match falls into whichever shorter
    signature a table happens to begin with. CDHDR and CDPOS matched nothing at
    all -- they spell the client column MANDANT, not MANDT.
    """

    OBSERVED = {
        "MARA": ["MANDT", "MATNR", "ERSDA", "ERNAM", "LAEDA"],
        "MAKT": ["MANDT", "MATNR", "SPRAS", "MAKTX", "MAKTG"],
        "MARC": ["MANDT", "MATNR", "WERKS", "", "UMLMC"],
        "MARD": ["MANDT", "MATNR", "WERKS", "LGORT", "PSTAT"],
        "MBEW": ["MANDT", "MATNR", "BWKEY", "BWTAR", "LVORM"],
        "MCHB": ["MANDT", "MATNR", "WERKS", "LGORT", "CHARG"],
        "EINA": ["MANDT", "INFNR", "MATNR", "MATKL", "LIFNR"],
        "EINE": ["MANDT", "INFNR", "EKORG", "ESOKZ", "WERKS"],
        "LFA1": ["MANDT", "LIFNR", "LAND1", "NAME1", "NAME2"],
        "S031": ["MANDT", "SSOUR", "VRSIO", "SPMON", "SPTAG"],
        "S032": ["MANDT", "SSOUR", "VRSIO", "WERKS", "LGORT"],
        "EKPO": ["MANDT", "EBELN", "EBELP", "LOEKZ", "STATU"],
        "EKBE": ["MANDT", "EBELN", "EBELP", "ZEKKN", "VGABE"],
        "EBAN": ["MANDT", "BANFN", "BNFPO", "BSART", "BSTYP"],
        "MKPF": ["MANDT", "MBLNR", "MJAHR", "VGART", "BLART"],
        "MSEG": ["MANDT", "MBLNR", "MJAHR", "ZEILE", "LINE_ID"],
        "RESB": ["MANDT", "RSNUM", "RSPOS", "RSART", "BDART"],
        "CDHDR": ["MANDANT", "OBJECTCLAS", "OBJECTID", "CHANGENR", "USERNAME"],
        "CDPOS": ["MANDANT", "OBJECTCLAS", "OBJECTID", "CHANGENR", "TABNAME"],
    }

    @pytest.mark.parametrize("table", sorted(OBSERVED))
    def test_the_live_header_resolves_to_its_own_table(self, table: str) -> None:
        from app.api.events.csv_upload import table_of

        assert table_of(self.OBSERVED[table]) == table

    def test_no_two_tables_resolve_to_the_same_file(self) -> None:
        """The failure mode, stated directly: two tables sharing one file."""
        from app.api.events.csv_upload import table_of

        resolved = [table_of(h) for h in self.OBSERVED.values()]
        assert len(set(resolved)) == len(resolved)

    def test_change_documents_are_not_missed_for_spelling_mandant(self) -> None:
        from app.api.events.csv_upload import table_of

        assert not table_of(self.OBSERVED["CDHDR"]).startswith("UNKNOWN")
        assert not table_of(self.OBSERVED["CDPOS"]).startswith("UNKNOWN")

    # The narrow layout SAP switched to on 30-Sep: exactly the OData projection,
    # no client column. These three were copied from the landed files; every
    # one went to UNKNOWN_<hash> while the signatures demanded MANDT.
    NARROW_OBSERVED = {
        "MARA": ["MATNR", "MTART", "MATKL", "MEINS", "BISMT", "LVORM", "MSTAE"],
        "EKKO": ["EBELN", "BSART", "BEDAT", "AEDAT", "LIFNR", "EKORG", "EKGRP", "WAERS"],
        "EKET": ["EBELN", "EBELP", "ETENR", "EINDT", "MENGE", "WEMNG"],
    }

    # Tables SAP says are moving to the narrow layout, written in OData key
    # order. Not observed yet -- they pin the rule, not a delivery.
    NARROW_EXPECTED = {
        "MARC": ["MATNR", "WERKS", "LVORM", "DISMM"],
        "MARD": ["MATNR", "WERKS", "LGORT", "LABST"],
        "MCHB": ["MATNR", "WERKS", "LGORT", "CHARG", "CLABS"],
        "MBEW": ["MATNR", "BWKEY", "BWTAR", "LBKUM"],
        "MAKT": ["MATNR", "SPRAS", "MAKTX"],
        "EKPO": ["EBELN", "EBELP", "LOEKZ", "AEDAT"],
        "EKBE": ["EBELN", "EBELP", "ZEKKN", "VGABE"],
        "MKPF": ["MBLNR", "MJAHR", "BUDAT"],
        "MSEG": ["MBLNR", "MJAHR", "ZEILE", "BWART"],
        "EBAN": ["BANFN", "BNFPO", "BSART"],
        "RESB": ["RSNUM", "RSPOS", "XLOEK"],
        "EINA": ["INFNR", "MATNR", "LIFNR"],
        "EINE": ["INFNR", "EKORG", "ESOKZ", "WERKS"],
        "LFA1": ["LIFNR", "NAME1"],
        "CDHDR": ["OBJECTCLAS", "OBJECTID", "CHANGENR", "USERNAME"],
        "CDPOS": ["OBJECTCLAS", "OBJECTID", "CHANGENR", "TABNAME", "TABKEY"],
        "S031": ["SPMON", "WERKS", "MATNR", "LGORT"],
        "S032": ["WERKS", "LGORT", "MATNR", "DISPO"],
    }

    @pytest.mark.parametrize("table", sorted(NARROW_OBSERVED))
    def test_the_narrow_header_resolves_to_its_own_table(self, table: str) -> None:
        from app.api.events.csv_upload import table_of

        assert table_of(self.NARROW_OBSERVED[table]) == table

    @pytest.mark.parametrize("table", sorted(NARROW_EXPECTED))
    def test_a_table_converted_to_narrow_keeps_its_name(self, table: str) -> None:
        from app.api.events.csv_upload import table_of

        assert table_of(self.NARROW_EXPECTED[table]) == table

    def test_wide_and_narrow_of_one_table_land_in_one_file(self) -> None:
        from app.api.events.csv_upload import table_of

        for table, narrow in self.NARROW_OBSERVED.items():
            wide = ["MANDT", *narrow]
            assert table_of(wide) == table_of(narrow) == table

    def test_no_two_tables_collide_across_both_layouts(self) -> None:
        from app.api.events.csv_upload import table_of

        seen: dict[str, str] = {}
        for headers in (self.OBSERVED, self.NARROW_OBSERVED, self.NARROW_EXPECTED):
            for table, header in headers.items():
                resolved = table_of(header)
                assert resolved == table, f"{header[:4]} resolved to {resolved}, not {table}"
                seen.setdefault(table, resolved)
        assert len(set(seen.values())) == len(seen)

    def test_the_gate_pass_header_seen_on_06_oct_resolves(self) -> None:
        from app.api.events.csv_upload import table_of

        header = ["MANDT", "ZZGP_NO", "ZZYEAR", "ZZGP_TYPE", "ZZSY_CREATED_BY"]
        assert table_of(header) == "ZMM_GP_HDR"

    def test_gate_pass_items_and_returns_are_told_apart_by_their_key(self) -> None:
        """Item adds ZZPOSNR, return adds ZCOUNT too -- wherever they sit."""
        from app.api.events.csv_upload import table_of

        assert table_of(["MANDT", "ZZGP_NO", "ZZYEAR", "ZZPOSNR", "ZZDELETED"]) == "ZMM_GP_ITEM"
        assert table_of(["MANDT", "ZZGP_NO", "ZZYEAR", "ZZPOSNR", "ZCOUNT", "ZZIN_FLAG"]) == "ZMM_GP_IN"
        assert table_of(["mandt", "zzgp_no", "zzyear", "zcount", "zzposnr"]) == "ZMM_GP_IN"


class TestRequestIdLength:
    """$metadata says MaxLength=20. Live SAP disagrees.

    Measured 25-Sep: ids of 16 characters acknowledged and delivered nothing,
    every time; ids of 9 to 11 delivered in seconds, every time. This was the
    single cause of every failed CSV pull that day, and it surfaces as a
    15-minute timeout rather than an error, so nothing points at it.
    """

    def test_ids_never_begin_with_the_table_name(self) -> None:
        """Every id SAP ever went silent on began with its table name."""
        from app.ingest.csv_pull import new_request_id

        for table in ("MARA", "EKPO", "CDPOS"):
            assert not new_request_id(table).startswith(table)

    def test_ids_are_letters_then_digits_only(self) -> None:
        """Every id SAP ever delivered on was letters followed only by digits;
        every silent one mixed letters back in after the digits began."""
        import re

        from app.ingest.csv_pull import new_request_id

        for table in ("MARA", "EKPO", "CDPOS"):
            assert re.fullmatch(r"[A-Z]+[0-9]+", new_request_id(table))

    def test_five_letter_tables_still_fit(self) -> None:
        """FEINA90357571 (13) delivered; FEINA790357145 (14) never did. CDHDR
        and CDPOS would reach 14 with their full name, so they lose a letter."""
        from app.ingest.csv_pull import new_request_id

        assert len(new_request_id("CDPOS")) == 13
        assert len(new_request_id("CDHDR")) == 13
        assert new_request_id("CDPOS", now=1)[:5] != new_request_id("CDHDR", now=1)[:5]

    def test_ids_stay_within_the_declared_and_verified_length(self) -> None:
        from app.ingest.csv_pull import REQUEST_ID_MAX, new_request_id

        for table in ("MARA", "EKPO", "CDPOS"):
            assert len(new_request_id(table)) <= REQUEST_ID_MAX
        assert REQUEST_ID_MAX == 13, "13 delivered, 14 went silent -- measured 25-Sep"

    def test_a_daily_sweep_at_the_same_second_gets_a_fresh_id(self) -> None:
        """SAP dedupes on the id, so a scheduler that fires at 02:00:00 every
        night must not produce yesterday's id again. Six wall-clock digits
        would have."""
        from app.ingest.csv_pull import new_request_id

        today = 1_790_000_000
        assert new_request_id("MARA", now=today) != new_request_id(
            "MARA", now=today + 86_400
        )

    def test_one_sweep_gives_every_table_its_own_id(self) -> None:
        """All 21 fire within seconds; the table name is what keeps them
        apart, not the clock."""
        from app.ingest.csv_pull import new_request_id
        from app.ingest.csv_tables import CSV_TABLES

        ids = {new_request_id(t.sap_table, now=1_790_000_000) for t in CSV_TABLES}
        assert len(ids) == len(CSV_TABLES)

    def test_gate_pass_ids_drop_the_zmm_prefix_and_the_underscore(self) -> None:
        """table[:4] gave FZMM_..., acknowledged and never delivered. The GP
        stems below are the ones SAP delivered on 30-Sep."""
        import re

        from app.ingest.csv_pull import REQUEST_ID_MAX, new_request_id

        expected = {"ZMM_GP_HDR": "FGPHD", "ZMM_GP_ITEM": "FGPIT", "ZMM_GP_IN": "FGPIN"}
        for table, stem in expected.items():
            rid = new_request_id(table, now=1_790_000_000)
            assert rid.startswith(stem)
            assert re.fullmatch(r"[A-Z]+[0-9]+", rid)
            assert len(rid) == REQUEST_ID_MAX

    def test_the_kpi02_ids_are_unchanged(self) -> None:
        from app.ingest.csv_pull import new_request_id

        for table, stem in {"MARA": "FMARA", "CDHDR": "FCDHD", "S031": "FS031", "LFA1": "FLFA1"}.items():
            assert new_request_id(table, now=1_790_000_000).startswith(stem)


# --- Firing the sweep as a batch --------------------------------------------


@pytest.fixture
def db(monkeypatch):
    """An in-memory csv_extract_request table, wired into both modules.

    csv_pull and csv_receipt each imported get_sessionmaker by name, so both
    bindings have to be replaced or half the test runs against the real one.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.ingest import csv_receipt

    engine = create_engine("sqlite://", future=True)
    CsvExtractRequest.__table__.create(engine)
    maker = sessionmaker(bind=engine, future=True)

    monkeypatch.setattr(csv_pull, "get_sessionmaker", lambda: maker)
    monkeypatch.setattr(csv_receipt, "get_sessionmaker", lambda: maker)
    # No $count call: these tests are about firing order and attribution,
    # and a real SapClient would reach for CPI credentials.
    monkeypatch.setattr(csv_pull, "_default_client", lambda: None)
    return maker


def _open_row(maker, table: str, request_id: str) -> None:
    spec = csv_table(table)
    with maker() as session:
        session.add(
            CsvExtractRequest(
                request_id=request_id,
                sap_table=spec.sap_table,
                entity_set=spec.entity_set,
                from_date="20230101",
                to_date="20260101",
                fired_at=datetime.now(timezone.utc),
            )
        )
        session.commit()


class _Acks:
    """A transport that acknowledges everything and remembers what it was sent."""

    def __init__(self) -> None:
        self.paths: list[str] = []

    def get(self, path: str, context: str = "") -> str:
        self.paths.append(path)
        return "Success: extraction started in background chunks of 50,000"


WINDOW = {"from_date": "20230101", "to_date": "20260101"}


class TestBatchFiring:
    """Tables in flight together; with batching off (0), all 21 at once.

    Serialised -- fire, wait, fire the next -- this route delivered nothing, a
    dozen attempts running, while every batch fire delivered: 21 tables twice
    over plus two smaller runs, 43 deliveries against a dozen silences. The
    request id, the window, MaxRows, the preceding $count, the transport class
    and the calling host were each varied alone and each cleared.
    """

    def test_another_table_in_flight_does_not_block(self, db) -> None:
        """The reason serialisation existed is gone: a chunk names its own
        table in its header, so two tables in flight are separable."""
        _open_row(db, "MARA", "MARAAAAA")

        result = csv_pull.fire("EKPO", transport=_Acks(), client=None, **WINDOW)

        assert result.status == csv_pull.STATUS_OPEN

    def test_the_same_table_twice_is_still_refused(self, db) -> None:
        """Two extracts of one table push chunks with identical headers and
        nothing else to tell them apart. That case stays impossible."""
        _open_row(db, "EKPO", "EKPOAAAA")

        result = csv_pull.fire("EKPO", transport=_Acks(), client=None, **WINDOW)

        assert result.status == STATUS_FAILED
        assert "EKPOAAAA" in result.error

    def test_every_table_is_fired_before_any_is_waited_on(
        self, db, monkeypatch
    ) -> None:
        """With batching off, the shape that delivered 38 of 38. A wait that
        begins before the last fire is the serialised shape under a different
        name."""
        real_fire = csv_pull.fire
        transport = _Acks()
        order: list[str] = []

        def spy_fire(name, **kwargs):
            order.append(f"fire:{name}")
            return real_fire(name, transport=transport, client=None, **WINDOW)

        monkeypatch.setattr(csv_pull, "fire", spy_fire)
        monkeypatch.setattr(
            csv_pull, "wait_for_all", lambda ids, **kw: order.append("wait") or []
        )

        csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO"], gap=0, sleeper=lambda s: None,
            batch_size=0,
        )

        assert order == ["fire:MARA", "fire:MAKT", "fire:EKPO", "wait"]

    def test_a_refused_table_does_not_stop_the_rest(self, db, monkeypatch) -> None:
        """A partial refresh beats no refresh, and one table failing used to be
        reported as if the whole sweep had."""
        _open_row(db, "MAKT", "MAKTAAAA")
        monkeypatch.setattr(csv_pull, "wait_for_all", lambda ids, **kw: [])

        results = csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO"],
            gap=0,
            sleeper=lambda s: None,
            wait_for_open=False,
            transport=_Acks(),
            client=None,
            **WINDOW,
        )

        by_table = {r.sap_table: r.status for r in results}
        assert by_table["MAKT"] == STATUS_FAILED
        assert by_table["MARA"] == csv_pull.STATUS_OPEN
        assert by_table["EKPO"] == csv_pull.STATUS_OPEN

    def test_no_wait_fires_and_returns(self, db, monkeypatch) -> None:
        """For firing a sweep whose deliveries are watched on the receiving
        side -- the App Service's own log -- rather than from here."""
        waited: list[str] = []
        monkeypatch.setattr(
            csv_pull, "wait_for_all", lambda ids, **kw: waited.extend(ids) or []
        )

        results = csv_pull.pull_all(
            tables=["MARA", "MAKT"],
            wait=False,
            gap=0,
            sleeper=lambda s: None,
            transport=_Acks(),
            client=None,
            **WINDOW,
        )

        assert waited == []
        assert [r.status for r in results] == [csv_pull.STATUS_OPEN] * 2

    def test_a_sweep_leaves_one_open_request_per_table(self, db, monkeypatch) -> None:
        """With batching off, twenty-one open rows at once, and each must name
        a different table for the receiver to resolve chunks against."""
        monkeypatch.setattr(csv_pull, "wait_for_all", lambda ids, **kw: [])

        csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO"],
            gap=0,
            sleeper=lambda s: None,
            batch_size=0,
            transport=_Acks(),
            client=None,
            **WINDOW,
        )

        with db() as session:
            open_tables = [
                r.sap_table
                for r in session.scalars(select(CsvExtractRequest)).all()
                if r.status == csv_pull.STATUS_OPEN
            ]
        assert sorted(open_tables) == ["EKPO", "MAKT", "MARA"]
        assert len(open_tables) == len(set(open_tables))


class TestBatchesOfTwo:
    """Two tables fired, both delivered and reconciled, then the next two."""

    def _spy(self, monkeypatch, order, verdicts=None):
        """fire and wait_for_all, recording the order they ran in.

        wait_for_all answers with ``verdicts`` (table -> status, COMPLETE by
        default) so a batch can be made to fail or time out.
        """
        real_fire = csv_pull.fire
        transport = _Acks()
        table_of: dict[str, str] = {}

        def spy_fire(name, **kwargs):
            order.append(f"fire:{name}")
            result = real_fire(name, transport=transport, client=None, **WINDOW)
            table_of[result.request_id] = name
            return result

        def spy_wait(ids, **kwargs):
            tables = [table_of[i] for i in ids]
            order.append("wait:" + "+".join(tables))
            return [
                csv_pull.PullResult(
                    table, i, (verdicts or {}).get(table, STATUS_COMPLETE), received_rows=10
                )
                for table, i in zip(tables, ids)
            ]

        monkeypatch.setattr(csv_pull, "fire", spy_fire)
        monkeypatch.setattr(csv_pull, "wait_for_all", spy_wait)

    def test_each_batch_is_collected_before_the_next_is_fired(
        self, db, monkeypatch
    ) -> None:
        order: list[str] = []
        self._spy(monkeypatch, order)

        csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO", "MSEG", "MKPF"],
            gap=0,
            sleeper=lambda s: None,
            batch_size=2,
        )

        assert order == [
            "fire:MARA", "fire:MAKT", "wait:MARA+MAKT",
            "fire:EKPO", "fire:MSEG", "wait:EKPO+MSEG",
            "fire:MKPF", "wait:MKPF",
        ]

    def test_two_is_the_default(self, db, monkeypatch) -> None:
        from types import SimpleNamespace

        from app.core import config

        assert config.Settings.model_fields["csv_pull_batch_size"].default == 2
        monkeypatch.setattr(
            config, "get_settings", lambda: SimpleNamespace(csv_pull_batch_size=2)
        )
        order: list[str] = []
        self._spy(monkeypatch, order)

        csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO"], gap=0, sleeper=lambda s: None
        )

        assert order == [
            "fire:MARA", "fire:MAKT", "wait:MARA+MAKT", "fire:EKPO", "wait:EKPO",
        ]

    def test_an_unreadable_setting_fires_everything_at_once(self, monkeypatch) -> None:
        """The proven shape, rather than no sweep at all."""
        from app.core import config

        def broken():
            raise ValueError("CSV_PULL_BATCH_SIZE=two")

        monkeypatch.setattr(config, "get_settings", broken)

        assert csv_pull._batch_size() == 0

    def test_the_gap_is_kept_between_fires_not_after_a_batch(
        self, db, monkeypatch
    ) -> None:
        """The wait already separates one batch from the next."""
        order: list[str] = []
        self._spy(monkeypatch, order)

        csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO", "MSEG"],
            gap=3,
            sleeper=lambda s: order.append(f"sleep:{s}"),
            batch_size=2,
        )

        assert order == [
            "fire:MARA", "sleep:3", "fire:MAKT", "wait:MARA+MAKT",
            "fire:EKPO", "sleep:3", "fire:MSEG", "wait:EKPO+MSEG",
        ]

    def test_a_failed_batch_does_not_stop_the_next(self, db, monkeypatch) -> None:
        """A partial refresh beats no refresh, batch by batch as table by table."""
        from app.models.csv_extract import STATUS_TIMEOUT

        order: list[str] = []
        self._spy(
            monkeypatch, order, verdicts={"MARA": STATUS_TIMEOUT, "MAKT": STATUS_FAILED}
        )

        results = csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO"], gap=0, sleeper=lambda s: None, batch_size=2
        )

        assert order[-2:] == ["fire:EKPO", "wait:EKPO"]
        assert [(r.sap_table, r.status) for r in results] == [
            ("MARA", STATUS_TIMEOUT), ("MAKT", STATUS_FAILED), ("EKPO", STATUS_COMPLETE),
        ]

    def test_a_refused_batch_is_not_waited_on(self, db, monkeypatch) -> None:
        """Nothing was accepted, so there is nothing to wait for."""
        _open_row(db, "MARA", "MARAAAAA")
        _open_row(db, "MAKT", "MAKTAAAA")
        order: list[str] = []
        self._spy(monkeypatch, order)

        results = csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO"],
            gap=0,
            sleeper=lambda s: None,
            wait_for_open=False,
            batch_size=2,
        )

        assert order == ["fire:MARA", "fire:MAKT", "fire:EKPO", "wait:EKPO"]
        assert [r.status for r in results] == [STATUS_FAILED, STATUS_FAILED, STATUS_COMPLETE]

    def test_no_wait_fires_everything_whatever_the_batch_size(
        self, db, monkeypatch
    ) -> None:
        """There is no delivery to wait between, so batches would mean nothing."""
        order: list[str] = []
        self._spy(monkeypatch, order)

        results = csv_pull.pull_all(
            tables=["MARA", "MAKT", "EKPO"],
            wait=False,
            gap=0,
            sleeper=lambda s: None,
            batch_size=2,
        )

        assert order == ["fire:MARA", "fire:MAKT", "fire:EKPO"]
        assert [r.status for r in results] == [csv_pull.STATUS_OPEN] * 3

    def test_a_batch_as_large_as_the_list_is_one_fire_and_one_wait(
        self, db, monkeypatch
    ) -> None:
        order: list[str] = []
        self._spy(monkeypatch, order)

        csv_pull.pull_all(
            tables=["MARA", "MAKT"], gap=0, sleeper=lambda s: None, batch_size=2
        )

        assert order == ["fire:MARA", "fire:MAKT", "wait:MARA+MAKT"]


class TestCountReached:
    """A table whose rows reach its $count is judged after a minute, not five.

    Twelve batches each waiting out five minutes of silence would add an hour
    to a sweep. Only a delivery that has provably arrived in full is judged
    early; everything else waits the whole quiet period as before.
    """

    NOW = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)

    def _judged(self, silence: int, **kwargs) -> CsvExtractRequest:
        record = request(
            status=csv_pull.STATUS_OPEN,
            fired_at=self.NOW - timedelta(minutes=30),
            last_chunk_at=self.NOW - timedelta(seconds=silence),
            **kwargs,
        )
        csv_pull._judge(
            record,
            self.NOW,
            csv_pull.FIRST_CHUNK_TIMEOUT_SECONDS,
            csv_pull.QUIET_PERIOD_SECONDS,
        )
        return record

    def test_a_full_delivery_is_judged_after_a_minute(self) -> None:
        record = self._judged(90, reconcile="exact", expected_rows=2183, received_rows=2183)
        assert record.status == STATUS_COMPLETE
        assert record.completed_at == self.NOW

    def test_a_full_delivery_still_gets_its_minute(self) -> None:
        """A table that grew during the extract can reach its count on a chunk
        boundary with one more chunk on the way."""
        record = self._judged(30, reconcile="exact", expected_rows=2183, received_rows=2183)
        assert record.status == csv_pull.STATUS_OPEN

    def test_a_short_delivery_waits_the_whole_quiet_period(self) -> None:
        """A windowed table's count is the whole set, so it never gets here
        early -- and a whole-table extract still short may have chunks to come."""
        assert self._judged(90, expected_rows=40651, received_rows=9000).status == csv_pull.STATUS_OPEN
        assert self._judged(301, expected_rows=40651, received_rows=9000).status == STATUS_COMPLETE

    def test_a_capped_extract_waits_the_whole_quiet_period(self) -> None:
        """MaxRows makes the count the wrong yardstick."""
        record = self._judged(
            90, max_rows="100", reconcile="exact", expected_rows=100, received_rows=100
        )
        assert record.status == csv_pull.STATUS_OPEN

    def test_no_count_waits_the_whole_quiet_period(self) -> None:
        record = self._judged(90, expected_rows=None, received_rows=500)
        assert record.status == csv_pull.STATUS_OPEN

    def test_judging_early_still_refuses_a_double_delivery(self) -> None:
        """Early only changes when the verdict is taken, never what it is."""
        record = self._judged(90, expected_rows=40651, received_rows=81302)
        assert record.status == STATUS_FAILED
        assert "twice" in record.error


class TestChunkAttribution:
    """A chunk goes to the request for the table its own header names."""

    def test_a_chunk_is_counted_against_its_own_table(self, db) -> None:
        """Not against the newest open request. During a sweep those differ,
        and taking the newest credited one table's rows to another -- while the
        bytes went to the right table's file, so the tally and the file
        disagreed silently.
        """
        from app.ingest import csv_receipt

        _open_row(db, "MARA", "MARAAAAA")
        _open_row(db, "EKPO", "EKPOAAAA")     # newest

        csv_receipt.record_chunk(
            "MARA", "csv/MARA/MARAAAAA/MARA.csv", rows=40, raw_bytes=900
        )

        with db() as session:
            assert session.get(CsvExtractRequest, "MARAAAAA").received_rows == 40
            assert session.get(CsvExtractRequest, "EKPOAAAA").received_rows == 0

    def test_a_chunk_for_a_table_with_nothing_open_is_not_counted(self, db) -> None:
        """The bytes are already landed by the caller; there is simply no row to
        tally them against, and crediting the nearest one would hide it."""
        from app.ingest import csv_receipt

        _open_row(db, "EKPO", "EKPOAAAA")

        csv_receipt.record_chunk(
            "MARA", "csv/MARA/unattributed-x/MARA.csv", rows=40, raw_bytes=900
        )

        with db() as session:
            assert session.get(CsvExtractRequest, "EKPOAAAA").received_rows == 0

    def test_the_tally_and_the_file_use_the_same_request(self, db) -> None:
        """landing_keys picks the file by table; record_chunk has to pick the
        row the same way, or a file and its counter drift apart."""
        from app.ingest import csv_receipt

        _open_row(db, "MARA", "MARAAAAA")
        _open_row(db, "EKPO", "EKPOAAAA")

        data_key, _ = csv_receipt.landing_keys("MARA")
        csv_receipt.record_chunk("MARA", data_key, rows=7, raw_bytes=100)

        with db() as session:
            record = session.get(CsvExtractRequest, "MARAAAAA")
            assert record.received_rows == 7
            assert record.data_key == data_key == "csv/MARA/MARAAAAA/MARA.csv"


class TestBatchWaiting:
    """wait_for_all judges each request on the same two clocks as wait_for."""

    def test_a_silent_request_times_out_without_holding_up_the_others(
        self, db
    ) -> None:
        from app.models.csv_extract import STATUS_TIMEOUT

        _open_row(db, "MARA", "MARAAAAA")
        _open_row(db, "EKPO", "EKPOAAAA")
        long_ago = datetime.now(timezone.utc) - timedelta(hours=2)
        with db() as session:
            silent = session.get(CsvExtractRequest, "MARAAAAA")
            silent.fired_at = long_ago
            delivered = session.get(CsvExtractRequest, "EKPOAAAA")
            delivered.fired_at = long_ago
            delivered.last_chunk_at = long_ago
            delivered.received_rows = 500
            delivered.received_chunks = 2
            session.commit()

        results = csv_pull.wait_for_all(
            ["MARAAAAA", "EKPOAAAA"], sleeper=lambda s: None
        )

        by_id = {r.request_id: r.status for r in results}
        assert by_id["MARAAAAA"] == STATUS_TIMEOUT
        assert by_id["EKPOAAAA"] == STATUS_COMPLETE

    def test_one_poll_covers_the_whole_batch(self, db) -> None:
        """Waiting per table would charge a five-minute quiet period each and
        stretch a 21-table sweep past two hours."""
        ids = []
        long_ago = datetime.now(timezone.utc) - timedelta(hours=2)
        for table in ("MARA", "MAKT", "EKPO"):
            request_id = f"{table}AAAA"
            _open_row(db, table, request_id)
            ids.append(request_id)
        with db() as session:
            for request_id in ids:
                record = session.get(CsvExtractRequest, request_id)
                record.fired_at = long_ago
                record.last_chunk_at = long_ago
                record.received_rows = 10
            session.commit()

        sleeps: list[int] = []
        results = csv_pull.wait_for_all(ids, sleeper=sleeps.append)

        assert [r.status for r in results] == [STATUS_COMPLETE] * 3
        assert sleeps == [], "all three resolved in the first pass"

    def test_results_come_back_in_the_order_fired(self, db) -> None:
        """The CLI prints them as a table against the order it announced."""
        ids = []
        long_ago = datetime.now(timezone.utc) - timedelta(hours=2)
        for table in ("EKPO", "MARA", "MAKT"):
            request_id = f"{table}AAAA"
            _open_row(db, table, request_id)
            ids.append(request_id)
        with db() as session:
            for request_id in ids:
                record = session.get(CsvExtractRequest, request_id)
                record.fired_at = long_ago
                record.last_chunk_at = long_ago
                record.received_rows = 1
            session.commit()

        results = csv_pull.wait_for_all(ids, sleeper=lambda s: None)

        assert [r.request_id for r in results] == ids


# --- Counting the way the CSV job extracts ----------------------------------


class TestCountFilter:
    def test_makt_is_counted_in_english_only(self) -> None:
        """The CSV job delivers the 2,040 English descriptions whatever it is
        asked; OData counts 2,042 across three languages. Reconciling EXACT
        against the all-language total failed a correct file every time."""
        assert csv_table("MAKT").count_filter == "Spras eq 'E'"

    def test_the_count_filter_reaches_the_client(self) -> None:
        asked: list[tuple] = []

        class Client:
            def count(self, name, *, filter=None, **_):
                asked.append((name, filter))
                return 2040

        assert csv_pull._expected_rows(csv_table("MAKT"), Client()) == 2040
        assert asked == [("MaterialDescriptionSet", "Spras eq 'E'")]

    def test_tables_without_a_subset_are_counted_whole(self) -> None:
        asked: list[tuple] = []

        class Client:
            def count(self, name, *, filter=None, **_):
                asked.append((name, filter))
                return 2040

        csv_pull._expected_rows(csv_table("MARA"), Client())
        assert asked == [("MaterialSet", None)]


# --- Tables SAP will not deliver --------------------------------------------


class TestUndeliveredTables:
    def test_ekko_and_eket_deliver_since_the_job_was_rebuilt(self) -> None:
        """Sixty requests across every shape the key allowed, none delivered,
        25-26 Sep -- until SAP rebuilt the job on 30 Sep. Both now deliver in
        the narrow layout with exact counts (EKKO 3,140, EKET 3,631)."""
        assert csv_table("EKKO").blocked is None
        assert csv_table("EKET").blocked is None
        assert csv_table("EKPO").blocked is None

    def test_a_sweep_fires_them_anyway_so_the_request_is_on_record(self, db, monkeypatch) -> None:
        """Every table gets its query. The two SAP does not deliver cost the
        sweep a timeout, and the day the job is fixed they simply land."""
        fired: list[str] = []
        monkeypatch.setattr(
            csv_pull, "fire",
            lambda name, **kw: fired.append(name) or csv_pull.PullResult(name, "", STATUS_FAILED),
        )
        monkeypatch.setattr(csv_pull, "wait_for_all", lambda ids, **kw: [])

        csv_pull.pull_all(gap=0, sleeper=lambda s: None, wait_for_open=False)

        from app.ingest.csv_tables import enabled_tables

        assert "EKKO" in fired and "EKET" in fired
        # Every ENABLED table: the undelivered ones are still asked for; the
        # switched-off ones (INGEST_DISABLED_SETS -- gate pass, by default)
        # are not, because nothing reads what they would deliver.
        assert len(fired) == len(enabled_tables())
        assert len(enabled_tables()) < len(CSV_TABLES)
        assert "ZMM_GP_HDR" not in fired and "ZMM_GP_ITEM" not in fired and "ZMM_GP_IN" not in fired

    def test_asked_for_by_name_it_still_fires(self, db) -> None:
        """That is how the condition gets re-tested once SAP fixes the job."""
        result = csv_pull.fire("EKKO", transport=_Acks(), client=None, **WINDOW)
        assert result.status == csv_pull.STATUS_OPEN

    def test_cdhdr_is_counted_over_its_five_classes(self) -> None:
        """$count over these classes is 17,796, the delivery exactly; the whole
        table is 241,959 and the job never sends the rest."""
        flt = csv_table("CDHDR").count_filter
        assert flt and flt.count("Objectclas eq") == 5
