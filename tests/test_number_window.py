"""The number window: reservations with no date (``Delta.number_key``).

PRD, 15 Dec 2026, every key compared: SAP 993,308 RESB rows, ours 993,284.
The 24 missing carried Crdat '00000000', had nothing issued against them and
no MSEG line, so no date window and no parent key ever named them. Their
numbers sit just below the top of the range we hold, and ``Rsnum ge`` is
honoured on PRD. These tests pin the read that takes them by number: off by
default, an addition to the delta and never a replacement, and skipped --
never fatal -- when it cannot be sized or read cleanly.
"""

from __future__ import annotations

import contextlib
import io
import logging

import pytest

from app.core.storage import ObjectNotFoundError, validate_key
from app.ingest import fetch as fetch_mod
from app.ingest.manifest import LITERAL_DATS, Delta, spec_for, specs

RESB = "ReservationItemSet"
OWN = {"Rsnum": "0002079100", "Rspos": "0001", "Crdat": "20261214"}
UNDATED = {"Rsnum": "0002077590", "Rspos": "0001", "Crdat": "00000000"}
WINDOW = "Crdat ge '20261201'"
NUMBERS = "Rsnum ge '0002069234'"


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
    def __init__(self, rows, *, expected=None, duplicate_keys=0) -> None:
        self.rows = rows
        self.expected = len(rows) if expected is None else expected
        self.duplicate_keys = duplicate_keys
        self.order_by = ("Rsnum", "Rspos")
        self.order_by_degraded = False
        self.unknown_properties: list[str] = []
        self.truncated = False


class _Client:
    """Answers the own window with ``own`` and the number window with
    ``numbered``; records every read and every $count asked."""

    def __init__(self, *, own=(), numbered=(), counted=None, numbered_expected=None, read_raises=None):
        self.own = list(own)
        self.numbered = list(numbered)
        self.counted = len(self.numbered) if counted is None else counted
        self.numbered_expected = numbered_expected
        self.read_raises = read_raises
        self.reads: list[str | None] = []
        self.counts: list[str | None] = []

    def count(self, name, *, filter=None, allow_unsupported_filter=False, service=None):
        self.counts.append(filter)
        return None if self.counted == "none" else self.counted

    def read_all(self, name, **kwargs):
        expression = kwargs.get("filter")
        self.reads.append(expression)
        if expression and expression.startswith("Rsnum ge"):
            if self.read_raises:
                raise self.read_raises
            return _Extract(self.numbered, expected=self.numbered_expected)
        return _Extract(self.own)


@pytest.fixture
def storage():
    return _Storage()


@pytest.fixture
def held(monkeypatch):
    """No watermark table, and our highest reservation number as on PRD."""
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: "2026-12-15")
    monkeypatch.setattr(fetch_mod, "set_watermark", lambda *a, **k: None)
    state = {"highest": 2_079_234}
    monkeypatch.setattr(fetch_mod, "highest_number", lambda spec, key, **kw: state["highest"])
    return state


def _fetch(client, storage, *, number_window=10_000, spec=RESB, since="2026-12-01"):
    return fetch_mod.fetch_set(
        spec_for(spec), root="odata", client=client, storage=storage, mode="delta",
        since=since, parent_keys=[], advance_watermark=False, number_window=number_window,
    )


def _rows(storage, result) -> list[str]:
    import json

    with storage.open_read(result.data_key) as handle:
        return sorted(json.loads(line)["Rsnum"] for line in handle.read().decode().splitlines() if line)


# --- The declaration ----------------------------------------------------------


def test_only_reservations_declare_a_number_key() -> None:
    assert spec_for(RESB).delta.number_key == "Rsnum"
    others = [s.name for s in specs() if s.delta is not None and s.delta.number_key and s.name != RESB]
    assert others == []


def test_a_number_key_needs_a_window_of_its_own_and_a_name() -> None:
    with pytest.raises(ValueError, match="field="):
        Delta(via=("GoodsMovementItemSet",), via_key="Rsnum", number_key="Rsnum")
    with pytest.raises(ValueError, match="number_key"):
        Delta(field="Crdat", literal=LITERAL_DATS, number_key=" ")


def test_the_window_starts_padded_as_odata_spells_the_key() -> None:
    resb = spec_for(RESB)
    assert fetch_mod.number_window_start(resb, 2_079_234, 10_000) == "0002069234"
    # Never below the first number of the range.
    assert fetch_mod.number_window_start(resb, 500, 10_000) == "0000000001"


def test_the_highest_number_is_read_from_the_raw_table_as_a_number() -> None:
    seen: list[str] = []

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, statement, *a, **k):
            seen.append(str(statement))
            return type("R", (), {"scalar": staticmethod(lambda: 2079234)})()

    class _Engine:
        def connect(self): return _Conn()

    assert fetch_mod.highest_number(spec_for(RESB), "Rsnum", engine=_Engine()) == 2_079_234
    assert "TRY_CAST([RSNUM] AS bigint)" in seen[0]
    assert "raw_resb" in seen[0]


def test_an_empty_table_has_no_highest_number() -> None:
    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k):
            return type("R", (), {"scalar": staticmethod(lambda: None)})()

    class _Engine:
        def connect(self): return _Conn()

    assert fetch_mod.highest_number(spec_for(RESB), "Rsnum", engine=_Engine()) is None


# --- Off: nothing changes -------------------------------------------------------


def test_off_by_default_reads_exactly_as_before(storage, held) -> None:
    client = _Client(own=[OWN], numbered=[UNDATED])

    result = _fetch(client, storage, number_window=0)

    assert client.reads == [WINDOW]
    assert client.counts == []
    assert result.ok and result.number_from is None and result.number_rows is None
    assert _rows(storage, result) == ["0002079100"]


def test_a_set_without_a_number_key_ignores_the_span(storage, held) -> None:
    client = _Client(own=[{"Ebeln": "4500000001", "Aedat": "20261214"}])

    result = _fetch(client, storage, spec="PurchaseOrderSet")

    assert client.counts == []
    assert all(not (f or "").startswith("Rsnum") for f in client.reads)
    assert result.number_from is None


def test_a_full_pull_reads_no_number_window(storage, held, monkeypatch) -> None:
    """No mark: the read is the whole set, which holds every number already."""
    monkeypatch.setattr(fetch_mod, "get_watermark", lambda *a, **k: None)
    client = _Client(own=[OWN, UNDATED])

    result = _fetch(client, storage, since=None)

    assert result.mode == "full"
    assert client.counts == []


# --- On ------------------------------------------------------------------------


def test_an_undated_reservation_arrives_by_its_number(storage, held) -> None:
    client = _Client(own=[OWN], numbered=[OWN, UNDATED])

    result = _fetch(client, storage)

    assert client.counts == [NUMBERS]
    assert client.reads == [WINDOW, NUMBERS]
    assert result.ok
    assert (result.number_from, result.number_rows) == ("0002069234", 2)
    # One copy of the row both reads returned.
    assert _rows(storage, result) == ["0002077590", "0002079100"]


def test_the_mark_is_measured_on_the_own_window_alone(storage, held) -> None:
    """A row the number window brings, dated past everything in the own
    window, must not move the mark: the mark says how far the DATE window
    has read, and the number window reads no dates."""
    later = {"Rsnum": "0002079200", "Rspos": "0001", "Crdat": "20270301"}
    client = _Client(own=[OWN], numbered=[later])

    result = _fetch(client, storage)

    assert result.watermark == "2026-12-15"


def test_a_window_above_its_size_is_skipped_not_read(storage, held, caplog) -> None:
    """SAP ignoring the filter answers 993,308 rows: never read every hour."""
    client = _Client(own=[OWN], numbered=[UNDATED], counted=993_308)

    with caplog.at_level(logging.WARNING):
        result = _fetch(client, storage)

    assert client.reads == [WINDOW]
    assert result.ok and result.number_from is None
    assert _rows(storage, result) == ["0002079100"]
    assert "not honouring the filter" in caplog.text


def test_no_count_means_no_window(storage, held) -> None:
    client = _Client(own=[OWN], numbered=[UNDATED], counted="none")

    result = _fetch(client, storage)

    assert client.reads == [WINDOW]
    assert result.ok and result.number_from is None


def test_no_number_held_means_no_window(storage, held) -> None:
    held["highest"] = None
    client = _Client(own=[OWN], numbered=[UNDATED])

    result = _fetch(client, storage)

    assert client.counts == []
    assert result.ok and result.number_from is None


def test_a_failed_number_read_costs_only_itself(storage, held, caplog) -> None:
    client = _Client(own=[OWN], numbered=[UNDATED], read_raises=RuntimeError("HTTP 500"))

    with caplog.at_level(logging.WARNING):
        result = _fetch(client, storage)

    assert result.ok
    assert _rows(storage, result) == ["0002079100"]
    assert "number window not read" in caplog.text


def test_a_database_error_costs_only_the_number_window(storage, held, monkeypatch) -> None:
    def broken(*a, **k):
        raise RuntimeError("login timeout")

    monkeypatch.setattr(fetch_mod, "highest_number", broken)
    client = _Client(own=[OWN], numbered=[UNDATED])

    result = _fetch(client, storage)

    assert result.ok
    assert _rows(storage, result) == ["0002079100"]


def test_a_short_number_read_is_dropped_and_the_rest_lands(storage, held, caplog) -> None:
    """Fewer rows than its $count: rows lost in paging. Dropped, where the
    same defect in the own window would condemn the file -- the number window
    is an addition and must not cost the read it was added to."""
    client = _Client(own=[OWN], numbered=[UNDATED], numbered_expected=5)

    with caplog.at_level(logging.WARNING):
        result = _fetch(client, storage)

    assert result.ok and result.stable
    assert result.number_from is None
    assert _rows(storage, result) == ["0002079100"]
    assert "number window dropped" in caplog.text


def test_a_number_read_with_repeated_rows_is_dropped(storage, held) -> None:
    client = _Client(own=[OWN], numbered=[UNDATED, dict(UNDATED)])

    result = _fetch(client, storage)

    assert result.ok and result.stable and result.duplicate_keys == 0
    assert _rows(storage, result) == ["0002079100"]
