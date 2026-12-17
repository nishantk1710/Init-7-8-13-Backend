"""Reservations with no date at all (Crdat '00000000'), re-read by key in the
nightly refresh, open or closed (ODATA_REFRESH_UNDATED_ROWS, refresh.py).

No window reaches these rows and SAP cannot be asked for a missing date, so a
closed one kept whatever it held when it closed -- 5,798 closed undated rows on
PRD on 14 Dec 2026. Off by default; the open-documents pass is not widened."""

from __future__ import annotations

from datetime import date

import pytest

from app.core.config import Settings
from app.ingest import open_docs, refresh
from app.ingest.manifest import spec_for
from app.ingest.refresh import OPEN_ROWS, parse_entry

RESB = spec_for("ReservationItemSet")
EBAN = spec_for("PurchaseRequisitionSet")
TODAY = date(2026, 12, 17)


class _Engine:
    """Answers any query with ``rows``; remembers the SQL it was given."""

    def __init__(self, rows):
        self.rows = rows
        self.sql: list[str] = []

    def connect(self):
        engine = self

        class _Conn:
            def __enter__(self): return self
            def __exit__(self, *a): return False

            def execute(self, statement, *a, **k):
                engine.sql.append(str(statement))

                class _R:
                    @staticmethod
                    def fetchall():
                        return engine.rows
                return _R()
        return _Conn()


# --- Which rows ----------------------------------------------------------------------------------


class TestWhichRows:
    def test_off_by_default(self) -> None:
        assert Settings(_env_file=None).odata_refresh_undated_rows is False

    def test_only_reservations_re_read_their_undated_rows(self) -> None:
        assert {name for name, rule in OPEN_ROWS.items() if rule.undated} == {"ReservationItemSet"}

    def test_the_query_takes_every_undated_row_open_or_closed(self) -> None:
        sql = refresh.undated_rows_sql(RESB, OPEN_ROWS["ReservationItemSet"], "raw_resb")
        assert sql.startswith("SELECT DISTINCT [RSNUM] FROM [raw_resb]")
        assert "TRY_CONVERT(date, [CRDAT], 104)" in sql and "IS NULL" in sql
        # Not limited to open rows, and no window.
        assert "XLOEK" not in sql and "KZEAR" not in sql and ":start" not in sql

    def test_keys_come_back_padded_distinct_sorted_and_without_saps_none(self) -> None:
        engine = _Engine([("0000000000",), ("2061710",), ("0002061710",), ("0000004838",), (None,), ("",)])
        assert refresh.undated_row_keys(RESB, engine=engine) == ["0000004838", "0002061710"]
        assert "IS NULL" in engine.sql[0]

    def test_a_set_whose_rule_does_not_ask_has_none(self) -> None:
        assert refresh.undated_row_keys(EBAN, engine=object()) == []
        assert refresh.undated_row_keys(spec_for("MaterialSet"), engine=object()) == []

    def test_the_open_documents_pass_is_not_widened(self) -> None:
        """Three times a day stays open reservations only."""
        sql = open_docs._open_reservations_sql()
        assert "XLOEK" in sql and "KZEAR" in sql and "CRDAT" not in sql


# --- In the nightly cycle -------------------------------------------------------------------------


class _Fake:
    def __init__(self, monkeypatch, *, open_keys=(), undated=None, undated_rows=False, undated_error=None):
        from app.ingest import fetch, load, sap_system
        from app.ingest.fetch import FetchResult
        from app.ingest.load import STATUS_SUCCEEDED, LoadResult

        self.fetch_kwargs: list[dict] = []
        self.undated_asked: list[str] = []

        def fetch_set(spec, **kw):
            self.fetch_kwargs.append(kw)
            return FetchResult(entity_set=spec.name, prefix="p", mode=kw.get("mode"), rows=12, requests=2)

        def load_set(spec, **kw):
            return LoadResult(spec.name, spec.raw_table, STATUS_SUCCEEDED, rows=12, raw="raw_x: 0 changed")

        def undated_row_keys(spec, **kw):
            self.undated_asked.append(spec.name)
            if undated_error:
                raise RuntimeError(undated_error)
            return list(undated or [])

        monkeypatch.setattr(fetch, "fetch_set", fetch_set)
        monkeypatch.setattr(load, "load_set", load_set)
        monkeypatch.setattr(sap_system, "recorded", lambda: None)
        monkeypatch.setattr(refresh, "_record_completion", lambda outcome: None)
        monkeypatch.setattr(refresh, "verified_deltas", lambda chosen: (list(chosen), {}))
        monkeypatch.setattr(refresh, "open_row_keys", lambda spec, start, **kw: list(open_keys))
        monkeypatch.setattr(refresh, "undated_row_keys", undated_row_keys)
        monkeypatch.setattr(refresh, "get_settings", lambda: type("S", (), {
            "ingest_prefix": "odata", "odata_refresh_sets": "", "odata_refresh_open_rows": True,
            "odata_refresh_undated_rows": undated_rows,
        })())


def _run(*names: str) -> dict:
    return refresh.run_odata_refresh_cycle([parse_entry(n) for n in names], today=TODAY)


class TestNightly:
    def test_off_reads_open_rows_only_as_before(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch, open_keys=["0002000001"], undated=["0001000001"])

        summary = _run("ReservationItemSet:12m")

        assert fake.undated_asked == []
        assert fake.fetch_kwargs[0]["extra_keys"] == ("Rsnum", ["0002000001"])
        assert summary["sets"][0]["undated_keys"] == 0

    def test_on_adds_the_undated_rows_to_the_open_ones(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch, open_keys=["0002000001", "0002000002"],
                     undated=["0001000001", "0002000002"], undated_rows=True)

        summary = _run("ReservationItemSet:12m")

        assert fake.fetch_kwargs[0]["extra_keys"] == ("Rsnum", ["0001000001", "0002000001", "0002000002"])
        outcome = summary["sets"][0]
        # Counted apart: the undated ones the open read did not already bring.
        assert outcome["open_keys"] == 2 and outcome["undated_keys"] == 1 and outcome["error"] is None

    def test_on_with_open_rows_off_still_reads_the_undated(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch, open_keys=["0002000001"], undated=["0001000001"], undated_rows=True)

        refresh.run_odata_refresh_cycle([parse_entry("ReservationItemSet:12m")], today=TODAY, open_rows=False)

        assert fake.fetch_kwargs[0]["extra_keys"] == ("Rsnum", ["0001000001"])

    def test_requisitions_are_never_asked(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch, open_keys=["1000000001"], undated_rows=True)
        _run("PurchaseRequisitionSet:12m")
        assert fake.undated_asked == []

    def test_a_whole_or_undated_entry_is_never_asked(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch, undated_rows=True)
        _run("MaterialSet")
        assert fake.undated_asked == []

    def test_too_many_keys_leaves_the_undated_out_and_the_refresh_runs(self, monkeypatch) -> None:
        monkeypatch.setattr(refresh, "OPEN_ROWS_KEY_LIMIT", 3)
        fake = _Fake(monkeypatch, open_keys=["0002000001", "0002000002"],
                     undated=["0001000001", "0001000002"], undated_rows=True)

        summary = _run("ReservationItemSet:12m")

        assert fake.fetch_kwargs[0]["extra_keys"] == ("Rsnum", ["0002000001", "0002000002"])
        assert summary["sets"][0]["undated_keys"] == 0 and summary["pulled"] == 1

    def test_a_failed_undated_read_leaves_them_out_and_the_refresh_runs(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch, open_keys=["0002000001"], undated_rows=True, undated_error="timeout")

        summary = _run("ReservationItemSet:12m")

        assert fake.fetch_kwargs[0]["extra_keys"] == ("Rsnum", ["0002000001"])
        assert summary["pulled"] == 1 and summary["failed"] == 0

    def test_can_be_switched_for_one_run(self, monkeypatch) -> None:
        fake = _Fake(monkeypatch, undated=["0001000001"], undated_rows=False)
        refresh.run_odata_refresh_cycle([parse_entry("ReservationItemSet:12m")], today=TODAY, undated_rows=True)
        assert fake.fetch_kwargs[0]["extra_keys"] == ("Rsnum", ["0001000001"])
