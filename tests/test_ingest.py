"""Live-SAP ingestion: manifest, fetch and load.

No network and no database. The SAP client is stubbed and storage is a dict,
which is the same bargain the rest of this suite makes: the parts worth testing
are the decisions, not whether requests can reach the internet.
"""

from __future__ import annotations

import contextlib
import io
import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.core.storage import ObjectNotFoundError, validate_key
from app.ingest import fetch as fetch_mod
from app.ingest import load as load_mod
from app.ingest.manifest import (
    KNOWN_EMPTY,
    LITERAL_DATS,
    LITERAL_DOTTED,
    Delta,
    check_delta_filters,
    spec_for,
    specs,
    table_name,
)
from app.ingest.watermarks import as_day, highest


# --- Test doubles -----------------------------------------------------------


class MemoryStorage:
    """The Storage port, backed by a dict.

    Every key and prefix goes through the port's own ``validate_key``. That is
    not pedantry: the first version of this fake accepted anything, so a
    listing prefix with a trailing slash passed here and raised
    ``InvalidKeyError`` against the real Data Lake. A fake that is more
    permissive than the thing it stands in for does not reduce risk, it hides
    it until deployment.
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    @contextlib.contextmanager
    def open_write(self, key: str):
        validate_key(key)
        buffer = io.BytesIO()
        yield buffer
        self.objects[key] = buffer.getvalue()

    @contextlib.contextmanager
    def open_read(self, key: str):
        validate_key(key)
        if key not in self.objects:
            raise ObjectNotFoundError(key)
        yield io.BytesIO(self.objects[key])

    def list(self, prefix: str = ""):
        if prefix:
            validate_key(prefix)
        return iter(sorted(k for k in self.objects if k.startswith(prefix)))


class StubExtract:
    """Mirrors paging.ExtractResult: ``counted`` is whether $count answered,
    ``expected`` what it said. The stub once set ``counted`` to the row count,
    which is how a check comparing rows against ``counted`` -- a bool in the
    real thing -- passed here for a month while catching nothing live."""

    def __init__(self, rows, *, duplicate_keys=0, order_by=("Matnr", "Werks"),
                 degraded=False, unknown=(), expected=None, truncated=False):
        self.rows = rows
        self.duplicate_keys = duplicate_keys
        self.order_by = order_by
        self.order_by_degraded = degraded
        self.unknown_properties = list(unknown)
        self.expected = len(rows) if expected is None else expected
        self.counted = True
        self.truncated = truncated

    @property
    def stable(self) -> bool:
        return self.duplicate_keys == 0

    def __len__(self) -> int:
        return len(self.rows)


class StubClient:
    """Records what was asked for, and answers from a fixture or a function."""

    def __init__(self, extract=None, raises=None, answer=None):
        self._extract = extract
        self._raises = raises
        self._answer = answer
        self.calls: list[tuple[str, str | None]] = []

    def read_all(self, name, **kwargs):
        self.calls.append((name, kwargs.get("filter")))
        if self._raises:
            raise self._raises
        if self._answer is not None:
            return self._answer(name, kwargs)
        return self._extract

    @property
    def filters(self) -> list[str | None]:
        return [f for _, f in self.calls]


ROWS = [
    {"Matnr": "000000000011", "Werks": "1500", "Eisbe": "   0.000"},
    {"Matnr": "000000000012", "Werks": "1300", "Eisbe": "   2.000"},
]

RUN_DATE = date(2026, 9, 21)


@pytest.fixture
def spec():
    return spec_for("MaterialPlantSet")


@pytest.fixture
def storage():
    return MemoryStorage()


# --- Manifest ---------------------------------------------------------------


def test_table_name_strips_the_set_suffix() -> None:
    assert table_name("MaterialPlantSet") == "material_plant"


def test_table_name_handles_runs_of_capitals() -> None:
    """POHistorySet must not become p_o_history."""
    assert table_name("POHistorySet") == "po_history"
    assert table_name("POScheduleLineSet") == "po_schedule_line"


def test_every_discovered_set_has_a_spec() -> None:
    """Derived, not written down -- a set added to discovery appears here
    (DepartmentCodeSet did, on 23 Oct 2026; the reservation request sets, the
    approval matrix and the release-code names on 4 Dec 2026)."""
    assert len(specs()) == 31
    assert {s.service for s in specs()} == {
        "ZMM_KPI02_ADD_SRV",
        "ZMM_KPI02_TAB_SRV",
        "ZMM_KPI02_GP_SRV",
    }


def test_tables_are_prefixed_apart_from_the_seed() -> None:
    """raw_* is the workbook route; the two carry different column names."""
    assert all(s.raw_table.startswith("odata_") for s in specs())


def test_spec_lookup_is_case_insensitive(spec) -> None:
    assert spec_for("materialplantset").name == "MaterialPlantSet"
    assert spec_for("material_plant").name == "MaterialPlantSet"


def test_unknown_set_names_the_known_ones() -> None:
    with pytest.raises(KeyError, match="MaterialPlantSet"):
        spec_for("NoSuchSet")


def test_sets_known_empty_are_still_ingested() -> None:
    """An empty table is a fact; the day SAP fills one we are already pointed at it."""
    empty = [s for s in specs() if not s.expects_rows]
    assert {s.name for s in empty} == KNOWN_EMPTY


# --- Fetch ------------------------------------------------------------------


def test_fetch_lands_jsonl_one_object_per_line(spec, storage) -> None:
    result = fetch_mod.fetch_set(
        spec, root="odata", client=StubClient(StubExtract(ROWS)),
        storage=storage, run_date=RUN_DATE,
    )

    assert result.ok
    body = storage.objects[result.data_key].decode("utf-8")
    lines = [json.loads(line) for line in body.splitlines()]
    assert lines == ROWS


def test_fetch_path_is_dated_so_a_rerun_keeps_the_evidence(spec, storage) -> None:
    result = fetch_mod.fetch_set(
        spec, root="odata", client=StubClient(StubExtract(ROWS)),
        storage=storage, run_date=RUN_DATE,
    )

    assert result.prefix == (
        "odata/ZMM_KPI02_ADD_SRV/MaterialPlantSet/2026-09-21"
    )


def test_fetch_writes_a_manifest_carrying_the_integrity_verdict(spec, storage) -> None:
    fetch_mod.fetch_set(
        spec, root="odata", client=StubClient(StubExtract(ROWS, degraded=True)),
        storage=storage, run_date=RUN_DATE,
    )

    manifest = fetch_mod.read_manifest(
        storage, "odata/ZMM_KPI02_ADD_SRV/MaterialPlantSet/2026-09-21"
    )
    assert manifest["rows"] == 2
    assert manifest["duplicate_keys"] == 0
    assert manifest["order_by_degraded"] is True
    assert manifest["usable"] is True
    assert manifest["keys"] == ["Matnr", "Werks"]


def test_columns_follow_the_contract_order(spec) -> None:
    columns = fetch_mod.columns_of(spec, ROWS)
    declared = [p.name for p in spec.entity_set.properties]

    assert columns[: len(declared)] == declared


def test_a_column_sap_added_is_appended_not_dropped(spec) -> None:
    """Silently discarding it is how a new field goes unnoticed for a month."""
    columns = fetch_mod.columns_of(spec, [{**ROWS[0], "Zznewfield": "x"}])

    assert columns[-1] == "Zznewfield"


def test_a_declared_column_missing_from_the_pull_is_still_a_column(spec) -> None:
    """Keeps the table shape stable across runs."""
    columns = fetch_mod.columns_of(spec, [{"Matnr": "1"}])

    assert "Werks" in columns


def test_an_unstable_pull_is_landed_but_marked_unusable(spec, storage) -> None:
    """The file is the evidence; the manifest is what stops it being loaded."""
    repeated = [ROWS[0], dict(ROWS[0]), ROWS[1]]
    result = fetch_mod.fetch_set(
        spec, root="odata", client=StubClient(StubExtract(repeated)),
        storage=storage, run_date=RUN_DATE,
    )

    assert result.ok is False
    assert result.data_key in storage.objects, "the bytes must survive for diagnosis"
    manifest = fetch_mod.read_manifest(storage, result.prefix)
    assert manifest["usable"] is False
    assert manifest["duplicate_keys"] == 1


def test_duplicates_are_measured_from_the_rows_not_taken_on_trust(spec, storage) -> None:
    """The client counts per request; a chunked fetch needs the whole picture."""
    repeated = [ROWS[0], dict(ROWS[0])]
    result = fetch_mod.fetch_set(
        spec, root="odata",
        client=StubClient(StubExtract(repeated, duplicate_keys=0)),
        storage=storage, run_date=RUN_DATE,
    )

    assert result.duplicate_keys == 1, "counted from the rows, not from the stub"


def test_a_failed_fetch_is_returned_not_raised(spec, storage) -> None:
    """--all must not stop at set 7 of 21."""
    result = fetch_mod.fetch_set(
        spec, root="odata", client=StubClient(raises=RuntimeError("CPI is down")),
        storage=storage, run_date=RUN_DATE,
    )

    assert result.ok is False
    assert "CPI is down" in result.error
    assert storage.objects == {}


# --- Load -------------------------------------------------------------------


def _land(storage, spec, rows=ROWS, *, usable=True, run_date=RUN_DATE):
    # Unusable means genuinely duplicated keys: fetch measures them from the
    # rows rather than believing what the client reported per request.
    landed = list(rows) if usable else [rows[0], dict(rows[0])]
    return fetch_mod.fetch_set(
        spec, root="odata", client=StubClient(StubExtract(landed)),
        storage=storage, run_date=run_date,
    )


def test_latest_prefix_picks_the_most_recent_run(spec, storage) -> None:
    _land(storage, spec, run_date=date(2026, 9, 19))
    _land(storage, spec, run_date=date(2026, 9, 21))
    _land(storage, spec, run_date=date(2026, 9, 20))

    assert load_mod.latest_prefix(storage, spec, root="odata").endswith("2026-09-21")


def test_latest_prefix_is_none_when_nothing_landed(spec, storage) -> None:
    assert load_mod.latest_prefix(storage, spec, root="odata") is None


def test_latest_prefix_asks_for_a_prefix_the_port_accepts(spec, storage) -> None:
    """A trailing slash is an empty path segment, which validate_key refuses.

    This shipped: --list on the App Service reported InvalidKeyError for all
    21 sets, because the original fake accepted a prefix the Data Lake does not.
    """
    seen: list[str] = []
    real_list = storage.list
    storage.list = lambda prefix="": (seen.append(prefix), real_list(prefix))[1]

    load_mod.latest_prefix(storage, spec, root="odata")

    assert seen and not seen[0].endswith("/")
    validate_key(seen[0])


def test_latest_prefix_does_not_pick_up_a_similarly_named_set(spec, storage) -> None:
    """MaterialSet must not see MaterialPlantSet's runs."""
    _land(storage, spec)
    material = spec_for("MaterialSet")

    assert load_mod.latest_prefix(storage, material, root="odata") is None


def test_latest_prefixes_answers_for_every_set_in_one_listing(spec, storage) -> None:
    """--list asked per set: 21 round trips to the Data Lake for one question."""
    _land(storage, spec, run_date=date(2026, 9, 19))
    _land(storage, spec, run_date=date(2026, 9, 21))
    _land(storage, spec_for("VendorSet"), rows=[{"Lifnr": "1"}])

    calls: list[str] = []
    real_list = storage.list
    storage.list = lambda prefix="": (calls.append(prefix), real_list(prefix))[1]

    found = load_mod.latest_prefixes(storage, root="odata")

    assert len(calls) == 1
    assert found["MaterialPlantSet"].endswith("2026-09-21")
    assert "VendorSet" in found


def test_latest_prefixes_is_empty_before_anything_lands(storage) -> None:
    assert load_mod.latest_prefixes(storage, root="odata") == {}


def test_load_refuses_an_unstable_fetch(spec, storage) -> None:
    """The rows would look complete and not be."""
    _land(storage, spec, usable=False)

    result = load_mod.load_set(spec, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_FAILED
    assert "unusable" in result.error


def test_a_refused_raw_merge_leaves_the_odata_table_untouched(spec, storage, monkeypatch) -> None:
    """The merge runs first. Loading odata_ before a refused baseline merge
    left a table the next cycle took for a baseline, and merged a window
    into the pages' table past the mismatch guard."""
    from app.ingest import raw_merge

    _land(storage, spec)
    monkeypatch.setattr(
        raw_merge, "merge_landed",
        lambda *a, **k: raw_merge.MergeResult("raw_marc", raw_merge.REFUSED, detail="keys differ"),
    )
    monkeypatch.setattr(load_mod, "_record", lambda *a, **k: None)

    def no_database():
        raise AssertionError("odata_ must not be touched after a refused merge")

    monkeypatch.setattr(load_mod, "get_engine", no_database)

    result = load_mod.load_set(spec, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_FAILED
    assert "raw_marc refused -- keys differ" in result.error


class _FakeWriter:
    """RawTableWriter without a database: records what the load asked for."""

    created: list[tuple[str, list[str]]] = []
    loaded: list[tuple[str, int]] = []

    def __init__(self, *args, **kwargs) -> None:
        pass

    def create_table(self, cursor, table, columns) -> None:
        self.created.append((table, list(columns)))

    def bulk_load(self, cursor, table, columns, rows) -> int:
        count = sum(1 for _ in rows)
        self.loaded.append((table, count))
        return count

    def create_index(self, cursor, table, column) -> None:
        pass


class _FakeEngine:
    """Enough of an Engine for load_set's cursor dance; no SQL is run."""

    class _Cursor:
        def close(self) -> None:
            pass

    class _Conn:
        def __init__(self) -> None:
            self.connection = self
            self.driver_connection = self

        def cursor(self):
            return _FakeEngine._Cursor()

    @contextlib.contextmanager
    def begin(self):
        yield self._Conn()


def _land_increment(storage, monkeypatch, rows=({"Ebeln": "4500000001", "Aedat": "20261010"},)):
    """A PurchaseOrderSet delta landed with load_strategy=merge, and the
    database stubbed out: no odata_ table, merge into raw_ekko MERGED."""
    from app.ingest import raw_merge

    po = spec_for("PurchaseOrderSet")
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: "2026-10-08")
    monkeypatch.setattr(fetch_mod, "set_watermark", lambda *a, **k: None)
    landed = fetch_mod.fetch_set(
        po, root="odata", client=StubClient(StubExtract(list(rows))),
        storage=storage, run_date=RUN_DATE, mode="delta", parent_keys=[],
    )
    assert fetch_mod.read_manifest(storage, landed.prefix)["load_strategy"] == "merge"

    recorded: list[tuple] = []
    _FakeWriter.created, _FakeWriter.loaded = [], []
    monkeypatch.setattr(load_mod, "RawTableWriter", _FakeWriter)
    monkeypatch.setattr(load_mod, "get_engine", lambda: _FakeEngine())
    monkeypatch.setattr(load_mod, "_table_exists", lambda cursor, table: False)
    monkeypatch.setattr(load_mod, "_record", lambda spec, rows, status, *a, **k: recorded.append((rows, status)))
    monkeypatch.setattr(
        raw_merge, "merge_landed",
        lambda *a, **k: raw_merge.MergeResult("raw_ekko", raw_merge.MERGED, updated=0, inserted=1, matched=0),
    )
    return po, recorded


def test_an_increment_with_a_csv_baseline_creates_the_odata_table_from_itself(storage, monkeypatch) -> None:
    """raw_ekko holds the CSV extract and took the increment; odata_purchase_order
    does not exist. The load used to fail here ("nothing to merge into") and
    the sweep then full-pulled the set every cycle. The archive table starts
    from this increment instead."""
    po, recorded = _land_increment(storage, monkeypatch)

    result = load_mod.load_set(po, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_SUCCEEDED, result.error
    assert _FakeWriter.created == [("odata_purchase_order", [p.name for p in po.entity_set.properties])]
    assert _FakeWriter.loaded == [("odata_purchase_order", 1)]
    assert "raw_ekko: 0 changed of 0 matched, 1 inserted" in result.raw
    assert recorded == [(1, load_mod.STATUS_SUCCEEDED)]


def test_an_empty_increment_loads_without_a_data_file(storage, monkeypatch) -> None:
    """The Data Lake writes no object for an empty upload (POHistorySet,
    2026-10-13). A fetch that found nothing must still load cleanly: the
    odata_ table is created empty and nothing is read."""
    po, recorded = _land_increment(storage, monkeypatch, rows=())
    for key in [k for k in storage.objects if k.endswith("/data.jsonl")]:
        del storage.objects[key]  # what ADLS left: a manifest, no data file

    result = load_mod.load_set(po, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_SUCCEEDED, result.error
    assert result.rows == 0
    assert _FakeWriter.loaded == [("odata_purchase_order", 0)]
    assert recorded == [(0, load_mod.STATUS_SUCCEEDED)]


def test_with_the_archive_off_an_increment_goes_into_the_raw_table_only(storage, monkeypatch) -> None:
    """ODATA_ARCHIVE_ENABLED=false: the increment is merged into raw_ekko and
    odata_purchase_order is neither created nor written."""
    po, recorded = _land_increment(storage, monkeypatch)
    monkeypatch.setattr(load_mod, "get_settings", lambda: type("S", (), {"odata_archive_enabled": False})())

    result = load_mod.load_set(po, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_SUCCEEDED, result.error
    assert result.rows == 1
    assert _FakeWriter.created == [] and _FakeWriter.loaded == []
    assert "raw_ekko: 0 changed of 0 matched, 1 inserted" in result.raw
    assert recorded == [(1, load_mod.STATUS_SUCCEEDED)]


def _land_whole(storage, monkeypatch, name, rows, raw_table):
    """One set read whole (load_strategy=replace), the database stubbed out
    and the merge into ``raw_table`` MERGED."""
    from app.ingest import raw_merge

    spec = spec_for(name)
    landed = fetch_mod.fetch_set(
        spec, root="odata", client=StubClient(StubExtract(list(rows))),
        storage=storage, run_date=RUN_DATE, mode="full", advance_watermark=False,
    )
    assert fetch_mod.read_manifest(storage, landed.prefix)["load_strategy"] == "replace"

    recorded: list[tuple] = []
    _FakeWriter.created, _FakeWriter.loaded = [], []
    monkeypatch.setattr(load_mod, "RawTableWriter", _FakeWriter)
    monkeypatch.setattr(load_mod, "get_engine", lambda: _FakeEngine())
    monkeypatch.setattr(load_mod, "_table_exists", lambda cursor, table: False)
    monkeypatch.setattr(load_mod, "_record", lambda spec, rows, status, *a, **k: recorded.append((rows, status)))
    monkeypatch.setattr(load_mod, "get_settings", lambda: type("S", (), {"odata_archive_enabled": False})())
    monkeypatch.setattr(
        raw_merge, "merge_landed",
        lambda *a, **k: raw_merge.MergeResult(raw_table, raw_merge.MERGED, updated=1, inserted=0, matched=1),
    )
    return spec, recorded


def test_with_the_archive_off_the_weekly_full_pull_goes_into_the_raw_table_only(storage, monkeypatch) -> None:
    """ODATA_ARCHIVE_ENABLED=false covers a whole set too: MBEW is merged into
    raw_mbew and odata_material_valuation is neither created nor replaced."""
    mbew, recorded = _land_whole(storage, monkeypatch, "MaterialValuationSet",
                                 [{"Matnr": "M1", "Bwkey": "1300", "Bwtar": "", "Verpr": "1.00"}], "raw_mbew")

    result = load_mod.load_set(mbew, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_SUCCEEDED, result.error
    assert _FakeWriter.created == [] and _FakeWriter.loaded == []
    assert "raw_mbew: 1 changed of 1 matched, 0 inserted" in result.raw
    assert recorded == [(1, load_mod.STATUS_SUCCEEDED)]


def test_with_the_archive_off_the_copy_i07_reads_is_still_written(storage, monkeypatch) -> None:
    """odata_material_plant is read by I07 for the MRP fields, so a whole
    MaterialPlantSet still replaces it whatever the setting."""
    marc, _ = _land_whole(storage, monkeypatch, "MaterialPlantSet",
                          [{"Matnr": "M1", "Werks": "1300", "Dismm": "PD"}], "raw_marc")

    result = load_mod.load_set(marc, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_SUCCEEDED, result.error
    assert _FakeWriter.loaded == [("odata_material_plant", 1)]


def test_with_the_archive_off_a_skipped_merge_fails_the_load(storage, monkeypatch) -> None:
    """No raw table and no archive: the delta has nowhere to go, and the load
    says so rather than succeeding on nothing."""
    from app.ingest import raw_merge

    po, recorded = _land_increment(storage, monkeypatch)
    monkeypatch.setattr(load_mod, "get_settings", lambda: type("S", (), {"odata_archive_enabled": False})())
    monkeypatch.setattr(
        raw_merge, "merge_landed",
        lambda *a, **k: raw_merge.MergeResult("raw_ekko", raw_merge.SKIPPED, detail="raw_ekko does not exist yet"),
    )

    result = load_mod.load_set(po, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_FAILED
    assert "nowhere to go" in result.error
    assert _FakeWriter.created == [] and recorded == []


def test_an_increment_with_no_baseline_anywhere_is_still_refused(storage, monkeypatch) -> None:
    from app.ingest import raw_merge

    po, recorded = _land_increment(storage, monkeypatch)
    monkeypatch.setattr(
        raw_merge, "merge_landed",
        lambda *a, **k: raw_merge.MergeResult("raw_ekko", raw_merge.SKIPPED, detail="raw_ekko does not exist yet"),
    )

    result = load_mod.load_set(po, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_FAILED
    assert "nothing to merge into" in result.error
    assert _FakeWriter.created == []


def test_load_says_what_to_do_when_nothing_landed(spec, storage) -> None:
    result = load_mod.load_set(spec, root="odata", storage=storage)

    assert result.status == load_mod.STATUS_FAILED
    assert "--fetch" in result.error


def test_rows_stream_in_column_order_preserving_nulls(spec, storage) -> None:
    """None means SAP sent no value, which is not the same as a blank."""
    _land(storage, spec, rows=[{"Matnr": "11", "Werks": "1500"}])
    key = "odata/ZMM_KPI02_ADD_SRV/MaterialPlantSet/2026-09-21/data.jsonl"

    rows = list(load_mod._iter_rows(storage, key, ["Werks", "Matnr", "Eisbe"]))

    assert rows == [("1500", "11", None)]


# --- Deltas: declaration ----------------------------------------------------


def test_a_delta_needs_a_window_or_parents_and_may_have_both() -> None:
    """Both is the common case: EKPO reads its own Aedat window AND every
    purchase order whose new history a goods receipt wrote."""
    both = Delta(field="Aedat", via="POHistorySet", via_key="Ebeln")
    assert both.direct and both.derived and both.via == ("POHistorySet",)
    with pytest.raises(ValueError):
        Delta()
    with pytest.raises(ValueError):
        Delta(via=("POHistorySet",))  # parents with no key to hand over
    with pytest.raises(ValueError):
        Delta(field="Aedat", literal="yyyy/mm/dd")


def test_every_declared_delta_filter_is_measured_honoured() -> None:
    """The bar is higher than check_filter's: unprobed is not good enough.

    An unprobed filter that turns out to be ignored returns HTTP 200 with the
    whole set, so a 'delta' would silently pull everything and be both wrong
    and slow. This test is what stops one being added on a guess.
    """
    assert check_delta_filters() == []


def test_cdhdr_deltas_on_udate_as_text() -> None:
    """Udate is a DATS SAP re-typed to Edm.String: `ge '20261001'` works next
    to the Objectclas predicate, and the datetime literal this used to send is
    HTTP 400. The evidence is the delta probe's, for that exact shape."""
    from app.ingest.manifest import delta_support

    delta = spec_for("ChangeDocHeaderSet").delta

    assert (delta.field, delta.literal) == ("Udate", LITERAL_DATS)
    assert delta_support()[("ChangeDocHeaderSet", "Udate", LITERAL_DATS)] == "HONOURED"


def test_eban_deltas_on_badat_as_text() -> None:
    """New requisitions by Badat, a DATS exposed as Edm.String(10): the text
    shape is honoured, the dotted and ISO shapes compare as text and the
    datetime literal is HTTP 400 (measured 2026-10-13 on QA and DEV)."""
    from app.ingest.manifest import delta_support

    delta = spec_for("PurchaseRequisitionSet").delta

    assert (delta.field, delta.literal) == ("Badat", LITERAL_DATS)
    assert delta_support()[("PurchaseRequisitionSet", "Badat", LITERAL_DATS)] == "HONOURED"
    assert spec_for("PurchaseRequisitionSet").runnable_delta is not None


def test_cdpos_reads_its_own_date_not_its_parents_keys() -> None:
    """`Changenr eq 'a' or ...` is REJECTED_HTTP_400 on this set, so until
    SAP joined the header's Udate onto the items (2026-10 transport) CDPOS
    had no delta at all. Now it reads its own window, like CDHDR, under the
    same Objectclas predicate -- and never a key chain."""
    from app.ingest.manifest import delta_support

    delta = spec_for("ChangeDocItemSet").delta

    assert (delta.field, delta.literal, delta.via) == ("Udate", LITERAL_DATS, ())
    assert delta_support()[("ChangeDocItemSet", "Udate", LITERAL_DATS)] == "HONOURED"
    assert spec_for("ChangeDocItemSet").required_filter == "Objectclas eq 'MATERIAL'"


def test_the_sets_sap_dated_in_october_read_the_dates_they_were_given(monkeypatch, request) -> None:
    """Measured on DEV 2026-10-15 (delta_support.csv): each field answers 0
    for an impossible day, its rows for a real one, and a complete window."""
    from app.core.config import get_settings
    from app.ingest.manifest import LITERAL_MONTH, delta_support

    # Whether a set is switched off (INGEST_DISABLED_SETS -- gate pass is, by
    # default) is a separate question from whether SAP honours its date; this
    # test asks the second one, so every set is on for its duration. The
    # cached Settings built under this env must not outlive the test.
    monkeypatch.setenv("INGEST_DISABLED_SETS", "")
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)

    expected = {
        "StockMovementStatisticSet": ("Letztbew", LITERAL_DATS),
        "MonthlyMovementStatisticSet": ("Spmon", LITERAL_MONTH),
        "MaterialSet": ("Ersda", LITERAL_DATS),
        "MaterialDescriptionSet": ("Ersda", LITERAL_DATS),
        "MaterialPlantSet": ("Ersda", LITERAL_DATS),
        "StorageLocationStockSet": ("Ersda", LITERAL_DATS),
        "BatchStockSet": ("Ersda", LITERAL_DATS),
        "InfoRecordSet": ("Erdat", LITERAL_DATS),
        "InfoRecordOrgSet": ("Erdat", LITERAL_DATS),
        "VendorSet": ("Erdat", LITERAL_DATS),
        "ReservationItemSet": ("Crdat", LITERAL_DATS),
        # Gate pass, back in scope 2026-10-16.
        "GatePassHeaderSet": ("ZzdeltaDate", LITERAL_DATS),
        "GatePassItemSet": ("ZzdeltaDate", LITERAL_DATS),
        "GatePassReturnSet": ("ZzdeltaDate", LITERAL_DATS),
    }
    measured = delta_support()
    for name, (field, literal) in expected.items():
        delta = spec_for(name).delta
        assert (delta.field, delta.literal) == (field, literal), name
        assert measured[(name, field, literal)] == "HONOURED", name
        assert spec_for(name).runnable_delta is not None, name


def test_stock_and_reservations_are_re_read_for_what_the_movements_touched() -> None:
    """A goods movement changes MARD and MCHB quantities and a reservation's
    withdrawn quantity without moving any of their dates, and every movement
    line names its material and its reservation. So the three read their
    own creation-date window AND every key MSEG's window hands over."""
    for name, key in (("StorageLocationStockSet", "Matnr"), ("BatchStockSet", "Matnr"),
                      ("ReservationItemSet", "Rsnum")):
        delta = spec_for(name).delta
        assert (delta.via, delta.via_key) == (("GoodsMovementItemSet",), key), name
    assert spec_for("MaterialValuationSet").delta is None, "MBEW has no date: weekly full pull"


def test_a_set_this_snapshot_does_not_verify_is_left_out_not_run(monkeypatch) -> None:
    """The gate is per set and per system: a field SAP exposed on DEV and has
    not yet transported to QA is left out on QA, named, and the others run.
    A child reading through an unverified parent is left out with it."""
    from app.ingest import manifest as manifest_mod
    from app.ingest.manifest import verified_deltas

    monkeypatch.setitem(manifest_mod.DELTAS, "VendorSet", Delta(field="NeverProbedProperty"))
    monkeypatch.setitem(manifest_mod.DELTAS, "MaterialSet", Delta(via=("VendorSet",), via_key="Matnr"))
    chosen = [spec_for("VendorSet"), spec_for("MaterialSet"), spec_for("POHistorySet")]

    runnable, left_out = verified_deltas(chosen)

    assert [s.name for s in runnable] == ["POHistorySet"]
    assert "never probed" in left_out["VendorSet"]
    assert "VendorSet" in left_out["MaterialSet"] and "not verified" in left_out["MaterialSet"]


def test_a_delta_without_a_honoured_filter_or_a_citation_is_refused() -> None:
    """The citation is a place to record evidence, not a way around the check."""
    from app.ingest import manifest as manifest_mod

    original = dict(manifest_mod.DELTAS)
    try:
        manifest_mod.DELTAS["VendorSet"] = Delta(field="NeverProbedProperty")
        problems = check_delta_filters()
        assert any("NeverProbedProperty" in p for p in problems)
        assert any("never probed" in p for p in problems)
    finally:
        manifest_mod.DELTAS.clear()
        manifest_mod.DELTAS.update(original)


def test_movement_items_read_their_own_entry_date_in_display_shape() -> None:
    """MSEG filters on CpudtMkpf since October -- only as DD.MM.YYYY. The
    YYYYMMDD shape answers HTTP 200 with all 68,618 rows, which is exactly
    the silent full pull the gate exists to stop."""
    delta = spec_for("GoodsMovementItemSet").delta

    assert (delta.field, delta.literal, delta.via) == ("CpudtMkpf", LITERAL_DOTTED, ())


def test_the_purchase_order_family_reads_through_the_sets_that_record_its_changes() -> None:
    """EKKO.Aedat is the creation date; EKPO.Aedat moves with every item and
    schedule-line change; a goods receipt moves only EKBE (measured
    2026-10-07, see manifest.DELTAS)."""
    assert spec_for("PurchaseOrderSet").delta.via == ("PurchaseOrderItemSet",)
    assert spec_for("PurchaseOrderItemSet").delta.via == ("POHistorySet",)
    assert spec_for("POScheduleLineSet").delta.via == ("PurchaseOrderItemSet", "POHistorySet")
    assert spec_for("POHistorySet").delta.field == "Cpudt"
    assert spec_for("MaterialDocumentHeaderSet").delta.field == "Cpudt"


def test_a_parent_must_have_a_window_of_its_own() -> None:
    from app.ingest import manifest as manifest_mod

    original = dict(manifest_mod.DELTAS)
    try:
        manifest_mod.DELTAS["VendorSet"] = Delta(via=("MaterialValuationSet",), via_key="Lifnr")
        assert any("no window of its own" in p for p in check_delta_filters())
    finally:
        manifest_mod.DELTAS.clear()
        manifest_mod.DELTAS.update(original)


# --- Deltas: literals and serialisation -------------------------------------


def test_datetime_literals_use_odata_syntax() -> None:
    """A date written as a plain string is a type mismatch SAP reports as 500."""
    literal = fetch_mod.odata_literal("2026-09-01T00:00:00", "Edm.DateTime")

    assert literal == "datetime'2026-09-01T00:00:00'"


def test_datetime_literals_drop_the_offset() -> None:
    """SAP rejects a literal carrying one."""
    moment = datetime(2026, 9, 1, 12, 30, tzinfo=timezone.utc)

    assert fetch_mod.odata_literal(moment, "Edm.DateTime") == (
        "datetime'2026-09-01T12:30:00'"
    )


def test_string_literals_escape_the_quote() -> None:
    assert fetch_mod.odata_literal("O'Brien", "Edm.String") == "'O''Brien'"


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("datetime", "datetime'2026-09-15T00:00:00'"),
        ("dats", "'20260915'"),
        ("dotted", "'15.09.2026'"),
        ("month", "'202609'"),
    ],
)
def test_a_mark_is_written_in_the_shape_its_field_accepts(literal, expected) -> None:
    assert fetch_mod.delta_literal("2026-09-15", literal) == expected


def test_a_month_mark_re_reads_the_whole_month() -> None:
    """S031 is keyed by month and its newest row is rewritten all month. The
    mark is the first day of the newest month seen, and the window asks for
    that month again -- `Spmon ge '202609'` -- until a newer one appears."""
    assert highest([{"Spmon": "202608"}, {"Spmon": "202609"}], "Spmon", today=date(2026, 10, 7)) == "2026-09-01"
    assert fetch_mod.delta_literal("2026-09-01", "month") == "'202609'"


def test_legacy_marks_are_read_as_the_day_they_stand_for() -> None:
    """Stored before marks were days: a decoded SAP midnight (22:00 UTC the
    evening before) and a seed at midnight."""
    assert fetch_mod.delta_literal("2026-09-14 22:00:00+00:00", "dats") == "'20260915'"
    assert fetch_mod.delta_literal("2026-10-05 00:00:00", "datetime") == "datetime'2026-10-05T00:00:00'"


def test_decoded_datetimes_survive_serialisation() -> None:
    """The envelope decodes Edm.DateTime to a real datetime, which json.dumps
    cannot write. Without a default, any set carrying a date would crash."""
    assert fetch_mod._json_default(datetime(2026, 9, 1)) == "2026-09-01T00:00:00"
    assert fetch_mod._json_default(Decimal("2.000")) == "2.000"


# --- Deltas: fetching -------------------------------------------------------


@pytest.fixture
def no_watermark_io(monkeypatch):
    """Keep the watermark table out of these tests; record what was written."""
    written: list[tuple] = []
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: None)
    monkeypatch.setattr(
        fetch_mod, "set_watermark", lambda *args: written.append(args)
    )
    return written


def test_a_direct_delta_filters_on_its_date(storage, no_watermark_io) -> None:
    po = spec_for("PurchaseOrderSet")
    client = StubClient(StubExtract([{"Ebeln": "4500001", "Aedat": "20260910"}]))

    fetch_mod.fetch_set(
        po, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", since="2026-09-01T00:00:00", parent_keys=[],
    )

    # EKKO.Aedat is Edm.String since the 2026-10 transport: a datetime literal
    # is HTTP 400, the DATS text is honoured (delta_support.csv).
    assert client.filters == ["Aedat ge '20260901'"]


def test_a_text_date_delta_sends_its_measured_shape(storage, no_watermark_io) -> None:
    """EKBE's Cpudt is text; a datetime literal on it is HTTP 400."""
    history = spec_for("POHistorySet")
    client = StubClient(StubExtract([]))

    fetch_mod.fetch_set(
        history, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", since="2026-09-15",
    )

    assert client.filters == ["Cpudt ge '20260915'"]


def test_own_window_and_parent_keys_are_read_and_unioned(storage, no_watermark_io) -> None:
    """EKPO: its own changes, plus every item of a purchase order with new
    history. An item in both is one row, not a paging loss."""
    items = spec_for("PurchaseOrderItemSet")
    changed = {"Ebeln": "4500000001", "Ebelp": "00010", "Aedat": "2026-09-15"}
    received = {"Ebeln": "4500000002", "Ebelp": "00010", "Aedat": "2024-01-01"}

    def answer(name, kwargs):
        if kwargs["filter"].startswith("Aedat"):
            return StubExtract([changed])
        return StubExtract([dict(changed), received])

    client = StubClient(answer=answer)
    result = fetch_mod.fetch_set(
        items, root="odata", client=client, storage=storage, run_date=RUN_DATE,
        mode="delta", since="2026-09-14", parent_keys=["4500000001", "4500000002"],
        advance_watermark=False,
    )

    assert client.filters == [
        "Aedat ge datetime'2026-09-14T00:00:00'",
        "Ebeln eq '4500000001' or Ebeln eq '4500000002'",
    ]
    assert result.ok and result.rows == 2 and result.duplicate_keys == 0
    assert result.watermark == "2026-09-15"


def test_extra_keys_are_read_by_the_named_property_and_unioned_with_the_window(storage, no_watermark_io) -> None:
    """The refresh: the last year of requisitions by Badat, plus the open ones
    older than that by their own key. A requisition in both is one row."""
    requisitions = spec_for("PurchaseRequisitionSet")
    recent = {"Banfn": "1000000001", "Bnfpo": "00010", "Badat": "20260301", "Ebeln": ""}
    old_open = {"Banfn": "1000000002", "Bnfpo": "00010", "Badat": "20240101", "Ebeln": "4500000009"}

    def answer(name, kwargs):
        if kwargs["filter"].startswith("Badat"):
            return StubExtract([recent], order_by=("Banfn", "Bnfpo"))
        return StubExtract([dict(recent), old_open], order_by=("Banfn", "Bnfpo"))

    client = StubClient(answer=answer)
    result = fetch_mod.fetch_set(
        requisitions, root="odata/refresh", client=client, storage=storage, run_date=RUN_DATE,
        mode="delta", since="2025-11-20", parent_keys=[], advance_watermark=False,
        extra_keys=("Banfn", ["1000000001", "1000000002"]),
    )

    assert client.filters == [
        "Badat ge '20251120'",
        "Banfn eq '1000000001' or Banfn eq '1000000002'",
    ]
    assert result.ok and result.rows == 2 and result.duplicate_keys == 0
    # The mark candidate still comes from the window alone, and is only logged.
    assert result.watermark == "2026-03-01"


def test_extra_keys_with_no_values_read_nothing_extra(storage, no_watermark_io) -> None:
    requisitions = spec_for("PurchaseRequisitionSet")
    client = StubClient(answer=lambda name, kwargs: StubExtract([], order_by=("Banfn", "Bnfpo")))
    fetch_mod.fetch_set(
        requisitions, root="odata/refresh", client=client, storage=storage, run_date=RUN_DATE,
        mode="delta", since="2025-11-20", parent_keys=[], advance_watermark=False, extra_keys=("Banfn", []),
    )
    assert client.filters == ["Badat ge '20251120'"]


def test_the_mark_comes_from_the_own_window_and_never_moves_back(storage, no_watermark_io) -> None:
    """MARD, 2026-10-16: its own window held nothing, and the two rows MSEG's
    keys brought in were materials created on 15 September -- a month before
    the window. Taken over the union, the mark would have moved back; a
    material created in 2013 that moves today would have moved it back to
    2013, and the next cycle would read the whole set every hour."""
    stock = spec_for("StorageLocationStockSet")
    moved = {"Matnr": "000000000010000001", "Werks": "1300", "Lgort": "0001", "Ersda": "20260915"}
    created = {"Matnr": "000000000010000002", "Werks": "1300", "Lgort": "0001", "Ersda": "20261012"}

    def fetch(own_rows):
        client = StubClient(answer=lambda name, kwargs: StubExtract(
            own_rows if kwargs["filter"].startswith("Ersda") else [moved]
        ))
        return fetch_mod.fetch_set(
            stock, root="odata", client=client, storage=storage, run_date=RUN_DATE,
            mode="delta", since="2026-10-06", parent_keys=["000000000010000001"],
            advance_watermark=False,
        )

    # Own window empty, parents handed a row over: nothing measured, no mark.
    assert fetch([]).watermark is None
    # Own window has a row: its day, not the older row the parents brought.
    assert fetch([created]).watermark == "2026-10-12"
    # Own rows no later than the window (day rounding): the window itself.
    assert fetch([dict(created, Ersda="20261005")]).watermark == "2026-10-06"


# --- Look-back: a base date set in the past ----------------------------------


def test_reservations_reach_back_fourteen_days_and_nothing_else_does() -> None:
    """RESB's Crdat is a base date an interface can set days in the past
    (PRD, 18 Nov: 19 reservations dated 8-10 Nov, created later, never read).
    Reservation request headers reach back a month, so their items -- where
    approvals are written -- are re-read for a month after the request."""
    assert spec_for("ReservationItemSet").delta.lookback_days == 14
    assert spec_for("ReservationRequestDetailsSet").delta.lookback_days == 30
    others = [s.name for s in specs() if s.delta is not None and s.delta.lookback_days
              and s.name not in ("ReservationItemSet", "ReservationRequestDetailsSet")]
    assert others == []


def test_a_lookback_needs_a_window_and_whole_days() -> None:
    with pytest.raises(ValueError, match="whole number"):
        Delta(field="Crdat", literal="dats", lookback_days=-1)
    with pytest.raises(ValueError, match="field="):
        Delta(via=("GoodsMovementItemSet",), via_key="Rsnum", lookback_days=3)


def test_window_start_reaches_back_but_never_forward() -> None:
    resb = spec_for("ReservationItemSet")
    today = date(2026, 11, 18)

    assert fetch_mod.window_start(resb, "2026-11-18", today=today) == "2026-11-04"
    # A mark already behind the look-back is left where it is.
    assert fetch_mod.window_start(resb, "2026-10-01", today=today) == "2026-10-01"
    # No mark is still no mark: a look-back widens a window, it does not invent one.
    assert fetch_mod.window_start(resb, None, today=today) is None


def test_a_set_without_a_lookback_gets_its_mark_back_untouched() -> None:
    history = spec_for("POHistorySet")
    assert fetch_mod.window_start(history, "2026-11-18T00:00:00", today=date(2026, 11, 18)) == "2026-11-18T00:00:00"


def test_the_sweep_window_for_reservations_reaches_back(monkeypatch) -> None:
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: "2026-11-18")
    monkeypatch.setattr(fetch_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: datetime(2026, 11, 18, 12, tzinfo=timezone.utc))}))

    windows = fetch_mod.resolve_windows([spec_for("ReservationItemSet")])

    assert windows["ReservationItemSet"] == "2026-11-04"
    # Its parent, MSEG, has no look-back: its window is its mark.
    assert windows["GoodsMovementItemSet"] == "2026-11-18"
    # An explicit --since is taken as given, look-back or not.
    assert fetch_mod.resolve_windows([spec_for("ReservationItemSet")], since="2026-10-01")["ReservationItemSet"] == "2026-10-01"


def test_a_reservation_window_starts_fourteen_days_back(storage, no_watermark_io, monkeypatch) -> None:
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: "2026-09-21")
    client = StubClient(StubExtract([]))

    fetch_mod.fetch_set(
        spec_for("ReservationItemSet"), root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", parent_keys=[], advance_watermark=False,
    )

    assert client.filters == ["Crdat ge '20260907'"]


def test_a_lookback_never_moves_the_mark_back(storage, no_watermark_io, monkeypatch) -> None:
    """Two quiet weeks must not drag the stored mark back to the look-back day."""
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: "2026-09-21")
    resb = spec_for("ReservationItemSet")

    def fetch(rows):
        return fetch_mod.fetch_set(
            resb, root="odata", client=StubClient(StubExtract(rows)), storage=storage,
            run_date=RUN_DATE, mode="delta", parent_keys=[], advance_watermark=False,
        )

    older = {"Rsnum": "0002067451", "Rspos": "0001", "Crdat": "20260915"}
    newer = {"Rsnum": "0002067999", "Rspos": "0001", "Crdat": "20260922"}
    # Only rows from inside the look-back: the mark stays at its stored day.
    assert fetch([older]).watermark == "2026-09-21"
    # A row past the mark moves it forward, as always.
    assert fetch([older, newer]).watermark == "2026-09-22"


def test_a_window_that_lost_rows_is_refused(storage, no_watermark_io) -> None:
    """M1 and M2: a delta read 19 rows of the 20 its own $count promised used
    to land as ok. The check compared rows against a flag, not the count."""
    history = spec_for("POHistorySet")
    client = StubClient(StubExtract([{"Ebeln": "1", "Cpudt": "20260916"}], expected=2))

    result = fetch_mod.fetch_set(
        history, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", since="2026-09-15",
    )

    assert not result.ok
    assert "$count of 2" in result.error
    assert fetch_mod.read_manifest(storage, result.prefix)["usable"] is False
    assert no_watermark_io == []


def test_a_full_pull_short_of_its_count_is_refused(spec, storage) -> None:
    client = StubClient(StubExtract(ROWS, expected=len(ROWS) + 1))

    result = fetch_mod.fetch_set(spec, root="odata", client=client, storage=storage, run_date=RUN_DATE)

    assert not result.ok and "read 2 row(s) against a $count of 3" in result.error


def test_a_read_stopped_at_the_safety_limit_is_refused(spec, storage) -> None:
    client = StubClient(StubExtract(ROWS, truncated=True))

    result = fetch_mod.fetch_set(spec, root="odata", client=client, storage=storage, run_date=RUN_DATE)

    assert not result.ok and "safety row limit" in result.error


def test_a_first_delta_with_no_watermark_pulls_in_full(storage, no_watermark_io) -> None:
    """There is nothing to be incremental from yet, and it says so.

    Marked as a FULL pull, not a delta that happened to read everything: the
    file then replaces the table instead of merging into one that may not
    exist, and the short-read check against $count applies to it.
    """
    po = spec_for("PurchaseOrderSet")
    client = StubClient(StubExtract([{"Ebeln": "4500001", "Aedat": "2026-09-10"}]))

    result = fetch_mod.fetch_set(
        po, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta",
    )

    assert client.filters == [None]
    assert result.ok
    assert result.mode == "full"
    assert fetch_mod.read_manifest(storage, result.prefix)["load_strategy"] == "replace"
    assert no_watermark_io == [("PurchaseOrderSet", "Aedat", "2026-09-10", 1)], (
        "it read every row, so it knows exactly where the next increment starts"
    )


def test_a_derived_child_whose_parent_has_no_mark_pulls_in_full(
    storage, no_watermark_io
) -> None:
    """No parent window, no increment. The old path read the parent whole and
    then asked for its children fifty keys at a time -- the whole child set
    in sixty requests, reported as a delta."""
    items = spec_for("PurchaseOrderItemSet")
    client = StubClient(StubExtract([{"Ebeln": "1", "Ebelp": "00010"}]))

    result = fetch_mod.fetch_set(
        items, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta",
    )

    assert client.filters == [None]
    assert result.mode == "full"


def test_collecting_parent_keys_without_a_window_is_refused() -> None:
    with pytest.raises(ValueError, match="no watermark"):
        fetch_mod.collect_parent_keys(StubClient(StubExtract([])), "PurchaseOrderItemSet", "Ebeln", None)


def test_collecting_keys_from_a_parent_with_no_date_is_refused() -> None:
    with pytest.raises(ValueError, match="no window"):
        fetch_mod.collect_parent_keys(StubClient(StubExtract([])), "MaterialValuationSet", "Matnr", "2026-09-01")


def test_parent_keys_come_from_the_parents_own_window(no_watermark_io) -> None:
    client = StubClient(StubExtract([{"Ebeln": "2"}, {"Ebeln": "1"}, {"Ebeln": "2"}]))

    keys = fetch_mod.collect_parent_keys(client, "POHistorySet", "Ebeln", "2026-09-15")

    assert keys == ["2", "1"]
    assert client.filters == ["Cpudt ge '20260915'"]


def test_saps_initial_value_is_not_a_key(no_watermark_io) -> None:
    """A movement line with no reservation carries Rsnum '0000000000'. Handed
    over, a child would ask for it in every run and get nothing."""
    client = StubClient(StubExtract([
        {"Rsnum": "0000000000"}, {"Rsnum": "0000000123"}, {"Rsnum": ""}, {"Rsnum": None}, {"Rsnum": "0"},
    ]))

    keys = fetch_mod.collect_parent_keys(client, "GoodsMovementItemSet", "Rsnum", "2026-09-15")

    assert keys == ["0000000123"]


def test_one_window_read_serves_every_via_key(no_watermark_io) -> None:
    """GoodsMovementItemSet used to be read three times a cycle: its own
    fetch, once for Matnr (MARD and MCHB) and once for Rsnum (RESB). With the
    sweep's window cache it is read once and the keys come from the rows."""
    client = StubClient(StubExtract(
        [{"Matnr": "000000000011", "Rsnum": "0000000123"},
         {"Matnr": "000000000012", "Rsnum": "0000000000"}],
        order_by=("Mblnr", "Mjahr", "Zeile"),
    ))
    reads = fetch_mod.WindowReads()

    materials = fetch_mod.collect_parent_keys(
        client, "GoodsMovementItemSet", "Matnr", "2026-09-15", window_reads=reads)
    reservations = fetch_mod.collect_parent_keys(
        client, "GoodsMovementItemSet", "Rsnum", "2026-09-15", window_reads=reads)

    assert materials == ["000000000011", "000000000012"]
    assert reservations == ["0000000123"]
    assert client.filters == ["CpudtMkpf ge '15.09.2026'"], "one read, not one per via_key"


def test_the_parents_own_fetch_fills_the_window_cache(storage, no_watermark_io) -> None:
    """POHistorySet's fetch reads its window; EKPO's key collection reuses
    that read instead of asking SAP for the same rows again."""
    history = spec_for("POHistorySet")
    client = StubClient(StubExtract(
        [{"Ebeln": "4500000001", "Cpudt": "20260915"}],
        order_by=("Ebeln", "Ebelp", "Zekkn", "Vgabe", "Gjahr", "Belnr", "Buzei"),
    ))
    reads = fetch_mod.WindowReads()

    result = fetch_mod.fetch_set(
        history, root="odata", client=client, storage=storage, run_date=RUN_DATE,
        mode="delta", since="2026-09-15", advance_watermark=False, window_reads=reads,
    )
    keys = fetch_mod.collect_parent_keys(
        client, "POHistorySet", "Ebeln", "2026-09-15", window_reads=reads)

    assert result.ok and keys == ["4500000001"]
    assert client.filters == ["Cpudt ge '20260915'"], "the fetch's read was reused"


class TestParentWindowMemory:
    ROWS = [{"Ebeln": "1", "Menge": "5"}, {"Ebeln": "2", "Menge": "7"}]

    def test_settled_rows_are_not_handed_again(self) -> None:
        memory = fetch_mod.ParentWindowMemory()
        assert memory.begin("POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS)) == self.ROWS
        memory.settle("POHistorySet", "Ebeln")
        assert memory.begin("POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS)) == []

    def test_a_changed_row_is_new_whatever_its_key(self) -> None:
        """Same Ebeln, new values -- EKPO's window re-serves an item changed
        again the same day, and its children must be re-read for it."""
        memory = fetch_mod.ParentWindowMemory()
        memory.begin("POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS))
        memory.settle("POHistorySet", "Ebeln")
        changed = [dict(self.ROWS[0], Menge="9"), self.ROWS[1]]
        assert memory.begin("POHistorySet", "Ebeln", "2026-09-15", changed) == [changed[0]]

    def test_an_unsettled_batch_is_handed_again(self) -> None:
        """A failed child discards the batch; nothing is remembered."""
        memory = fetch_mod.ParentWindowMemory()
        memory.begin("POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS))
        memory.discard("POHistorySet", "Ebeln")
        assert memory.begin("POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS)) == self.ROWS

    def test_a_moved_window_starts_a_new_slate(self) -> None:
        memory = fetch_mod.ParentWindowMemory()
        memory.begin("POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS))
        memory.settle("POHistorySet", "Ebeln")
        assert memory.begin("POHistorySet", "Ebeln", "2026-09-16", list(self.ROWS)) == self.ROWS

    def test_settling_also_forgets_rows_that_left_the_window(self) -> None:
        """The settled set is always the whole last window read, so the memory
        cannot grow past one window and never carries rows out of it."""
        memory = fetch_mod.ParentWindowMemory()
        memory.begin("POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS))
        memory.settle("POHistorySet", "Ebeln")
        memory.begin("POHistorySet", "Ebeln", "2026-09-15", [self.ROWS[1]])
        memory.settle("POHistorySet", "Ebeln")
        # The first row fell out of the window and was forgotten with it.
        assert memory.begin(
            "POHistorySet", "Ebeln", "2026-09-15", list(self.ROWS)) == [self.ROWS[0]]

    def test_the_memory_filters_what_collect_hands_over(self, no_watermark_io) -> None:
        client = StubClient(StubExtract([{"Ebeln": "1"}, {"Ebeln": "2"}]))
        memory = fetch_mod.ParentWindowMemory()
        assert fetch_mod.collect_parent_keys(
            client, "POHistorySet", "Ebeln", "2026-09-15", memory=memory) == ["1", "2"]
        memory.settle("POHistorySet", "Ebeln")
        assert fetch_mod.collect_parent_keys(
            client, "POHistorySet", "Ebeln", "2026-09-15", memory=memory) == []


def test_a_requested_full_pull_seeds_the_mark_too(storage, no_watermark_io) -> None:
    """--full on a set with a direct delta reads every row; the highest date
    seen is exactly where the next increment should start."""
    po = spec_for("PurchaseOrderSet")
    client = StubClient(StubExtract([{"Ebeln": "1", "Aedat": "2026-09-10"}]))

    fetch_mod.fetch_set(
        po, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="full",
    )

    assert no_watermark_io == [("PurchaseOrderSet", "Aedat", "2026-09-10", 1)]


def test_the_candidate_mark_is_recorded_even_when_not_advanced(
    storage, no_watermark_io
) -> None:
    """A sweep advances marks itself, after the load. The fetch still says
    where the next increment would start, in the result and the manifest."""
    po = spec_for("PurchaseOrderSet")
    client = StubClient(StubExtract([{"Ebeln": "1", "Aedat": "2026-09-10"}]))

    result = fetch_mod.fetch_set(
        po, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", since="2026-09-01T00:00:00",
        advance_watermark=False,
    )

    assert result.watermark == "2026-09-10"
    assert fetch_mod.read_manifest(storage, result.prefix)["watermark"] == "2026-09-10"
    assert no_watermark_io == []


def test_windows_are_resolved_once_for_a_whole_family(monkeypatch) -> None:
    """The child's window is its parent's mark, and the parent's mark is read
    before anything can advance it."""
    reads: list[tuple[str, str]] = []

    def stored(entity_set, field):
        reads.append((entity_set, field))
        return "2026-09-01 22:00:00+00:00"

    monkeypatch.setattr(fetch_mod, "get_watermark", stored)
    chosen = (spec_for("POScheduleLineSet"), spec_for("PurchaseOrderSet"),
              spec_for("MaterialValuationSet"))

    windows = fetch_mod.resolve_windows(chosen)

    # EKET reads through EKPO and EKBE, EKKO through EKPO: three owners, each
    # read once, whichever of them is in `chosen`. A mark stored as a decoded
    # SAP midnight is the day it stands for.
    assert windows == {
        "PurchaseOrderItemSet": "2026-09-02",
        "POHistorySet": "2026-09-02",
        "PurchaseOrderSet": "2026-09-02",
    }
    assert sorted(reads) == [
        ("POHistorySet", "Cpudt"), ("PurchaseOrderItemSet", "Aedat"), ("PurchaseOrderSet", "Aedat"),
    ], "one read per owner, however many sets read through it"


def test_fetch_order_puts_parents_first() -> None:
    chosen = (spec_for("PurchaseOrderSet"), spec_for("ChangeDocHeaderSet"),
              spec_for("POScheduleLineSet"), spec_for("PurchaseOrderItemSet"),
              spec_for("POHistorySet"))
    order = [s.name for s in fetch_mod.fetch_order(chosen)]
    assert set(order[:2]) == {"PurchaseOrderItemSet", "POHistorySet"}


def test_only_deltas_that_can_run_are_runnable(monkeypatch, request) -> None:
    """Every declared delta runs today: the purchase-order family, MKPF and
    MSEG by entry date, CDHDR and CDPOS by change date, EBAN by requisition
    date, and the sets SAP dated in the 2026-10 transport. MBEW, with no
    date, does not: it is the weekly full pull."""
    from app.core.config import get_settings
    from app.ingest import manifest as manifest_mod

    monkeypatch.setattr(manifest_mod, "READ_BROKEN_SETS", {})
    # Which deltas SAP can serve is the question here; which ones an operator
    # has switched off (INGEST_DISABLED_SETS, gate pass by default) is not.
    monkeypatch.setenv("INGEST_DISABLED_SETS", "")
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)
    runnable = {s.name for s in specs() if s.runnable_delta is not None}
    assert runnable == {
        "PurchaseOrderSet", "PurchaseOrderItemSet", "POScheduleLineSet", "POHistorySet",
        "MaterialDocumentHeaderSet", "GoodsMovementItemSet", "ChangeDocHeaderSet",
        "PurchaseRequisitionSet",
        "ChangeDocItemSet", "StockMovementStatisticSet", "MonthlyMovementStatisticSet",
        "MaterialSet", "MaterialDescriptionSet", "MaterialPlantSet",
        "StorageLocationStockSet", "BatchStockSet", "InfoRecordSet", "InfoRecordOrgSet",
        "VendorSet", "ReservationItemSet",
        "GatePassHeaderSet", "GatePassItemSet", "GatePassReturnSet",
        "ReservationRequestDetailsSet", "ReservationRequestItemSet",
    }
    assert spec_for("MaterialValuationSet").runnable_delta is None
    assert spec_for("RequestApprovalSet").runnable_delta is None
    assert spec_for("ReleaseCodeDescriptionSet").runnable_delta is None
    assert spec_for("UserDetailsSet").runnable_delta is None
    assert spec_for("DOAApprovalSet").runnable_delta is None


def test_a_declared_parent_with_no_window_makes_the_child_unrunnable(monkeypatch) -> None:
    from app.ingest import manifest as manifest_mod

    monkeypatch.setitem(manifest_mod.DELTAS, "VendorSet", Delta(via=("MaterialValuationSet",), via_key="Lifnr"))
    assert spec_for("VendorSet").runnable_delta is None
    assert spec_for("VendorSet").why_not_runnable == "via MaterialValuationSet (no window: full)"


def test_a_set_sap_cannot_serve_has_no_runnable_delta(monkeypatch) -> None:
    """Every row read HTTP 500, $count fine: measured on three sets on
    2026-09-26. A sweep leaves such a set out with the reason, rather than
    spending nine requests per cycle proving it again."""
    from app.ingest import manifest as manifest_mod

    monkeypatch.setattr(
        manifest_mod, "READ_BROKEN_SETS",
        {"PurchaseOrderItemSet": "every row read is HTTP 500"},
    )
    items = spec_for("PurchaseOrderItemSet")
    assert items.delta is not None
    assert items.runnable_delta is None
    assert items.why_not_runnable == "blocked: every row read is HTTP 500"
    # Nor can anything read through it: it has no keys to hand over.
    assert spec_for("PurchaseOrderSet").runnable_delta is None
    assert spec_for("POScheduleLineSet").runnable_delta is None
    assert spec_for("POHistorySet").runnable_delta is not None


def test_the_listing_explains_every_set_without_an_increment() -> None:
    for spec in specs():
        if spec.runnable_delta is None:
            assert spec.why_not_runnable, spec.name
        else:
            assert spec.why_not_runnable is None, spec.name


def test_a_derived_delta_batches_the_parent_keys(storage, no_watermark_io) -> None:
    """The filter is a chain of `or`s in a URL, so it has to be chunked."""
    items = spec_for("POScheduleLineSet")
    keys = [f"45000{n:05d}" for n in range(fetch_mod.KEY_BATCH + 10)]
    client = StubClient(StubExtract([]))

    fetch_mod.fetch_set(
        items, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", parent_keys=keys,
    )

    assert len(client.calls) == 2, "60 keys at 50 per request is two requests"
    assert client.filters[0].count(" or ") == fetch_mod.KEY_BATCH - 1


def test_a_derived_delta_with_no_changed_parents_asks_sap_nothing(
    storage, no_watermark_io
) -> None:
    items = spec_for("POScheduleLineSet")
    client = StubClient(StubExtract([]))

    result = fetch_mod.fetch_set(
        items, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", parent_keys=[],
    )

    assert client.calls == []
    assert result.rows == 0
    assert result.ok


def test_duplicates_are_counted_across_chunks_not_within_them(
    storage, no_watermark_io
) -> None:
    """No single request would notice the same row arriving from two chunks."""
    items = spec_for("POScheduleLineSet")
    same = {"Ebeln": "4500001", "Ebelp": "00010", "Etenr": "0001"}
    client = StubClient(StubExtract([same]))
    keys = [f"45000{n:05d}" for n in range(fetch_mod.KEY_BATCH + 1)]

    result = fetch_mod.fetch_set(
        items, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", parent_keys=keys,
    )

    assert result.duplicate_keys == 1
    assert result.ok is False


def test_a_delta_file_is_marked_for_merging_not_replacing(
    storage, no_watermark_io
) -> None:
    """Replacing the table with an increment would leave it looking complete."""
    po = spec_for("PurchaseOrderSet")
    client = StubClient(StubExtract([{"Ebeln": "4500001", "Aedat": "20260910"}]))

    result = fetch_mod.fetch_set(
        po, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", since="2026-09-01T00:00:00", parent_keys=[],
    )

    assert fetch_mod.read_manifest(storage, result.prefix)["load_strategy"] == "merge"


def test_a_full_file_is_marked_for_replacing(spec, storage) -> None:
    result = _land(storage, spec)

    assert fetch_mod.read_manifest(storage, result.prefix)["load_strategy"] == "replace"


# --- Deltas: the watermark --------------------------------------------------


def test_the_watermark_advances_to_the_highest_value_seen(
    storage, no_watermark_io
) -> None:
    po = spec_for("PurchaseOrderSet")
    client = StubClient(StubExtract([
        {"Ebeln": "1", "Aedat": "2026-09-10"},
        {"Ebeln": "2", "Aedat": "2026-09-14"},
        {"Ebeln": "3", "Aedat": "2026-09-12"},
    ]))

    fetch_mod.fetch_set(
        po, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", since="2026-09-01T00:00:00",
    )

    assert no_watermark_io == [("PurchaseOrderSet", "Aedat", "2026-09-14", 3)]


def test_the_watermark_does_not_advance_on_an_unstable_pull(
    storage, no_watermark_io
) -> None:
    """Advancing past rows that were never landed loses them silently."""
    po = spec_for("PurchaseOrderSet")
    duplicated = {"Ebeln": "4500001", "Aedat": "2026-09-14"}
    client = StubClient(StubExtract([duplicated, dict(duplicated)]))

    fetch_mod.fetch_set(
        po, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", since="2026-09-01T00:00:00",
    )

    assert no_watermark_io == []


def test_a_derived_child_never_advances_a_watermark(storage, no_watermark_io) -> None:
    """It was filtered by its parents' keys, so it measured no position of its own."""
    items = spec_for("POScheduleLineSet")
    client = StubClient(StubExtract([{"Ebeln": "1", "Ebelp": "00010", "Etenr": "0001"}]))

    fetch_mod.fetch_set(
        items, root="odata", client=client, storage=storage,
        run_date=RUN_DATE, mode="delta", parent_keys=["4500001"],
    )

    assert no_watermark_io == []


# --- Sets SAP will not serve bare ------------------------------------------


def test_change_documents_declare_a_required_filter() -> None:
    """A bare read of either returns HTTP 400 -- measured, see probes.csv."""
    assert spec_for("ChangeDocHeaderSet").required_filter == (
        "Objectclas eq 'MATERIAL'"
    )
    assert spec_for("ChangeDocItemSet").required_filter == (
        "Objectclas eq 'MATERIAL'"
    )


def test_most_sets_need_no_predicate(spec) -> None:
    assert spec.required_filter is None


def test_a_required_filter_is_sent_on_a_full_pull(storage) -> None:
    """Without it the sweep 400s on these two and loses them."""
    cdhdr = spec_for("ChangeDocHeaderSet")
    client = StubClient(StubExtract([{"Objectclas": "MATERIAL", "Changenr": "1"}]))

    fetch_mod.fetch_set(
        cdhdr, root="odata", client=client, storage=storage, run_date=RUN_DATE
    )

    assert client.filters == ["Objectclas eq 'MATERIAL'"]


def test_the_required_filter_is_recorded_as_provenance(storage) -> None:
    """The table holds MATERIAL-class documents, not every change document."""
    cdhdr = spec_for("ChangeDocHeaderSet")
    client = StubClient(StubExtract([{"Objectclas": "MATERIAL", "Changenr": "1"}]))

    result = fetch_mod.fetch_set(
        cdhdr, root="odata", client=client, storage=storage, run_date=RUN_DATE
    )

    manifest = fetch_mod.read_manifest(storage, result.prefix)
    assert manifest["required_filter"] == "Objectclas eq 'MATERIAL'"


def test_predicates_are_bracketed_when_combined() -> None:
    """An unbracketed `or` in either half would quietly widen the result."""
    combined = fetch_mod.combine("Objectclas eq 'MATERIAL'", "A eq 1 or B eq 2")

    assert combined == "(Objectclas eq 'MATERIAL') and (A eq 1 or B eq 2)"


def test_combining_one_predicate_leaves_it_alone() -> None:
    assert fetch_mod.combine(None, "A eq 1") == "A eq 1"
    assert fetch_mod.combine(None, None) is None


def test_highest_ignores_blanks() -> None:
    rows = [{"A": "2026-09-01"}, {"A": None}, {"A": ""}, {"A": "2026-09-09"}]

    assert highest(rows, "A") == "2026-09-09"
    assert highest([{"A": None}], "A") is None


def test_highest_compares_days_not_text() -> None:
    """As text, '31.12.2018' beats '01.01.2026' and the mark goes back years."""
    rows = [{"A": "31.12.2018"}, {"A": "01.01.2026"}, {"A": "00.00.0000"}]

    assert highest(rows, "A") == "2026-01-01"


def test_highest_reads_a_decoded_sap_midnight_as_its_own_day() -> None:
    """SAP's 15-Sep midnight arrives as 22:00 UTC on the 14th."""
    rows = [{"A": datetime(2026, 9, 14, 22, 0, tzinfo=timezone.utc)}, {"A": "20260913"}]

    assert highest(rows, "A") == "2026-09-15"


def test_a_future_value_never_becomes_the_mark() -> None:
    """A mark in the future would skip every change until that day."""
    rows = [{"A": "2026-09-15"}, {"A": "2099-01-01"}]

    assert highest(rows, "A", today=date(2026, 10, 7)) == "2026-09-15"


@pytest.mark.parametrize(
    ("value", "day"),
    [
        ("20260915", date(2026, 9, 15)),
        ("15.09.2026", date(2026, 9, 15)),
        ("2026-09-15", date(2026, 9, 15)),
        ("2026-09-14T22:00:00+00:00", date(2026, 9, 15)),
        ("2026-09-15 00:00:00", date(2026, 9, 15)),
        ("202609", date(2026, 9, 1)),
        ("000000", None),
        ("00000000", None),
        ("", None),
        ("not a date", None),
    ],
)
def test_as_day(value, day) -> None:
    assert as_day(value) == day
