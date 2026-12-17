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

