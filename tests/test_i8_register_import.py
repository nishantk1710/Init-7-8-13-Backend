"""The gate in front of an imported register, and the values it carries.

These are the parts that decide whether another environment's data is served
at all, and they are checked without a database on purpose: the question
"would this ever serve prod's register here by accident?" should be answerable
on any machine, not only one with SQL Server configured.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.initiatives.i8 import register_import


@pytest.fixture
def flag(monkeypatch):
    def set_to(value: bool):
        from app.core import config

        settings = config.get_settings()
        monkeypatch.setattr(settings, "i8_register_import_enabled", value, raising=False)

    return set_to


class TestTheGate:
    """Nothing is served unless it was asked for AND switched on."""

    def test_no_source_asked_for_serves_live(self, flag):
        flag(True)
        # db is None: a request that names no source must be answered before
        # anything touches the database.
        assert register_import.ready_run(None, None) is None
        assert register_import.ready_run(None, "") is None

    def test_flag_off_serves_live_even_when_asked(self, flag):
        flag(False)
        assert register_import.ready_run(None, "prod") is None

    def test_snapshot_for_follows_the_same_gate(self, flag):
        flag(False)
        assert register_import.snapshot_for(None, "prod") is None

    def test_no_keys_needs_no_query(self):
        # The register asks for a page's worth of verdicts; an empty page must
        # not become a query, let alone one with an empty IN list.
        assert register_import.verdicts_for(None, object(), []) == {}


class TestValuesSurviveTheTrip:
    """A verdict's figures are money and quantities. They go as strings."""

    @pytest.mark.parametrize(
        "value",
        [
            Decimal("1234.56"),
            Decimal("0.001"),
            date(2026, 12, 2),
            datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc),
            None,
            "ZMNP",
            7,
            True,
        ],
    )
    def test_round_trip(self, value):
        assert register_import._decode_value(register_import.encode_value(value)) == value

    def test_a_decimal_is_not_a_float(self):
        encoded = register_import.encode_value(Decimal("1234.56"))
        assert encoded == {"__dec__": "1234.56"}
        assert isinstance(register_import._decode_value(encoded), Decimal)
