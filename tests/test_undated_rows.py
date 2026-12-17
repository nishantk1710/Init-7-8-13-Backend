"""Rows with no date of their own: the refresh's ``NAME:undated`` entry.

PRD, 15 Dec 2026, every key compared: SAP holds 75,063 S032 rows with no
storage location, ours 75,033. The 30 missing are plant-level rows created
since 18 Nov, every one with Letztbew '00000000'. The hourly delta reads S032
by Letztbew, so no window ever returned them, and no full extract of S032 has
run since 5 Nov. ``Letztbew eq '00000000'`` is honoured on PRD (74,622 rows,
ours 74,592 -- the same 30). These tests pin the read that takes them: named
in the refresh list, only where the manifest declares it, landed as an
increment that inserts and updates and never moves a mark.
"""

from __future__ import annotations

import contextlib
import io
import json

import pytest

from app.core.config import Settings
from app.core.storage import ObjectNotFoundError, validate_key
from app.ingest import fetch as fetch_mod
from app.ingest import refresh
from app.ingest.manifest import LITERAL_DATETIME, LITERAL_DATS, Delta, spec_for, specs
from app.ingest.refresh import parse_entry

S032 = "StockMovementStatisticSet"
WHERE = "Letztbew eq '00000000'"
ROW = {"Werks": "1500", "Lgort": "", "Matnr": "000000005000099240", "Letztbew": "00000000", "Mbwbest": "0.000"}
OTHER = {"Werks": "1820", "Lgort": "", "Matnr": "000000004000002707", "Letztbew": "00000000", "Mbwbest": "0.000"}


class _Storage:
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


class _Extract:
    def __init__(self, rows, *, expected=None) -> None:
        self.rows = rows
        self.expected = len(rows) if expected is None else expected
        self.duplicate_keys = 0
        self.order_by = ("Werks", "Lgort", "Matnr")
        self.order_by_degraded = False
        self.unknown_properties: list[str] = []
        self.truncated = False


class _Client:
    def __init__(self, rows=(), *, expected=None, raises=None) -> None:
        self.rows = list(rows)
        self.expected = expected
        self.raises = raises
        self.calls: list[tuple[str | None, bool]] = []

    def read_all(self, name, **kwargs):
        self.calls.append((kwargs.get("filter"), kwargs.get("allow_unsupported_filter", False)))
        if self.raises:
            raise self.raises
        return _Extract(self.rows, expected=self.expected)


@pytest.fixture
def marks(monkeypatch):
    """Fail loudly if the read so much as looks at a watermark."""
    touched: list[str] = []
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: touched.append("get"))
    monkeypatch.setattr(fetch_mod, "set_watermark", lambda *a, **k: touched.append("set"))
    return touched


def _fetch(client, storage=None):
    return fetch_mod.fetch_set(
        spec_for(S032), root="odata/refresh", client=client, storage=storage or _Storage(),
        mode="delta", where=WHERE, advance_watermark=False,
    )


# --- The declaration ----------------------------------------------------------


def test_only_stock_statistics_declare_an_undated_read() -> None:
    assert spec_for(S032).delta.undated_filter == WHERE
    others = [s.name for s in specs() if s.delta is not None and s.delta.undated and s.name != S032]
    assert others == []


def test_an_undated_read_needs_a_dats_field() -> None:
    with pytest.raises(ValueError, match="DATS"):
        Delta(field="Aedat", literal=LITERAL_DATETIME, undated=True)
    with pytest.raises(ValueError, match="DATS"):
        Delta(via=("GoodsMovementItemSet",), via_key="Matnr", undated=True)
    assert Delta(field="Letztbew", literal=LITERAL_DATS).undated_filter is None


def test_it_is_not_in_the_default_refresh_list() -> None:
    """An addition: on only when the setting names it."""
    assert "undated" not in Settings.model_fields["odata_refresh_sets"].default


# --- The refresh list ---------------------------------------------------------


def test_the_entry_is_named_in_the_list() -> None:
    entry = parse_entry(f"{S032}:undated")
    assert entry.undated and not entry.whole and entry.error is None
    assert entry.describe() == f"{S032} undated"
    assert parse_entry(f" {S032} : UNDATED ").undated


def test_a_set_without_the_measured_read_is_refused_by_name() -> None:
    entry = parse_entry("ReservationItemSet:undated")
    assert entry.error and "Delta.undated" in entry.error
    assert not entry.undated


def test_the_other_entries_read_as_before() -> None:
    assert parse_entry("MaterialSet").scope == "whole"
    assert parse_entry("PurchaseRequisitionSet:12m").scope == "last 12m"


def test_the_cycle_reads_the_undated_rows_and_merges_them(monkeypatch) -> None:
    from app.ingest import fetch, load, sap_system
    from app.ingest.fetch import FetchResult
    from app.ingest.load import STATUS_SUCCEEDED, LoadResult

    calls: list[tuple[str, dict]] = []

    def fetch_set(spec, **kw):
        calls.append(("fetch", kw))
        return FetchResult(entity_set=spec.name, prefix="p", mode=kw.get("mode"), rows=74_622, requests=15)

    def load_set(spec, **kw):
        calls.append(("load", kw))
        return LoadResult(spec.name, spec.raw_table, STATUS_SUCCEEDED, rows=74_622,
                          raw="raw_s032: 0 changed of 74,592 matched, 30 inserted")

    def no_open_rows(*a, **k):
        raise AssertionError("an undated read has no window, so no older open rows")

    monkeypatch.setattr(fetch, "fetch_set", fetch_set)
    monkeypatch.setattr(load, "load_set", load_set)
    monkeypatch.setattr(sap_system, "recorded", lambda: None)
    monkeypatch.setattr(refresh, "open_row_keys", no_open_rows)
    monkeypatch.setattr(refresh, "_record_completion", lambda outcome: None)
    monkeypatch.setattr(refresh, "get_settings", lambda: type("S", (), {
        "ingest_prefix": "odata", "odata_refresh_sets": "", "odata_refresh_open_rows": True, "odata_refresh_undated_rows": False,
    })())

    summary = refresh.run_odata_refresh_cycle([parse_entry(f"{S032}:undated")])

    assert [c[0] for c in calls] == ["fetch", "load"]
    kw = calls[0][1]
    assert kw["mode"] == "delta" and kw["where"] == WHERE and kw["advance_watermark"] is False
    assert kw["root"] == "odata/refresh"
    assert summary["pulled"] == 1 and summary["failed"] == 0
    assert summary["sets"][0]["window"] == f"undated ({WHERE})"
    assert summary["sets"][0]["rows"] == 74_622


# --- The read -------------------------------------------------------------------


def test_the_read_sends_the_filter_and_lands_an_increment(marks) -> None:
    storage = _Storage()
    client = _Client([ROW, OTHER])

    result = _fetch(client, storage)

    assert client.calls == [(WHERE, True)]
    assert result.ok and result.mode == "delta" and result.rows == 2 and result.counted == 2
    assert result.watermark is None and marks == []
    with storage.open_read(result.data_key) as handle:
        landed = [json.loads(line) for line in handle.read().decode().splitlines() if line]
    assert [r["Matnr"] for r in landed] == [ROW["Matnr"], OTHER["Matnr"]]
    assert fetch_mod.read_manifest(storage, result.prefix)["usable"] is True


def test_a_short_read_is_landed_unusable(marks) -> None:
    storage = _Storage()

    result = _fetch(_Client([ROW], expected=2), storage)

    assert not result.ok and "$count of 2" in result.error
    assert fetch_mod.read_manifest(storage, result.prefix)["usable"] is False


def test_repeated_keys_are_landed_unusable(marks) -> None:
    result = _fetch(_Client([ROW, dict(ROW)]))

    assert result.duplicate_keys == 1 and not result.ok


def test_a_failed_read_is_returned_not_raised(marks) -> None:
    result = _fetch(_Client(raises=RuntimeError("HTTP 500")))

    assert result.error and "HTTP 500" in result.error
    assert marks == []
