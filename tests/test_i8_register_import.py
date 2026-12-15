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


class TestAnImportedVerdictIsShapedLikeALiveOne:
    """The register reads attributes that are not columns.

    ``findings`` is ``findings_json`` parsed and ``rule_codes`` is a string
    split on ``|``; the live store does both on the way out. An import that
    rebuilt rows straight from the columns raised AttributeError the moment a
    JUDGED row reached the page -- and only a JUDGED one, because every other
    status returns before the register reads them. Hence this test.
    """

    @staticmethod
    def _row(**over):
        import json as _json

        from app.initiatives.i8 import register_import as ri

        fields = {
            "requisition": "2000029353",
            "requisition_item": "10",
            "material": "8000004055",
            "plant": "1500",
            "line_type": "REPAIR",
            "status": "JUDGED",
            "outcome": "DISAGREE",
            "reason": "Stock covered it",
            "rule_codes": "R1|R2",
            "findings_json": _json.dumps([{"headline": "Stock covered it", "detail": "102 on hand"}]),
            "capture_kind": "HOURLY",
            "raised_on_basis": "EBAN.BADAT",
            "quantity": Decimal("1.000"),
            "line_value": Decimal("1234.56"),
            "raised_on": date(2026, 11, 20),
            "open_po_lines": 0,
            "price_checked": True,
            "stock_is_floor": False,
            "stock_condition_unknown": False,
            "po_dating_known": True,
            "session_id": None,
        }
        fields.update(over)
        encoded = {k: ri.encode_value(v) for k, v in fields.items()}
        return type("Row", (), {"payload": _json.dumps(encoded)})()

    def test_findings_are_parsed_not_left_as_json(self):
        verdict = register_import._record(self._row())
        assert verdict.findings == ({"headline": "Stock covered it", "detail": "102 on hand"},)
        assert verdict.findings[0]["headline"] == "Stock covered it"

    def test_rule_codes_are_split(self):
        assert register_import._record(self._row()).rule_codes == ("R1", "R2")

    def test_it_is_not_an_orm_instance(self):
        from app.initiatives.i8.assistant_verdict.store import StoredVerdict

        assert isinstance(register_import._record(self._row()), StoredVerdict)

    def test_figures_keep_their_precision(self):
        verdict = register_import._record(self._row())
        assert verdict.line_value == Decimal("1234.56")
        assert verdict.raised_on == date(2026, 11, 20)

    def test_no_findings_is_an_empty_tuple_not_a_crash(self):
        assert register_import._record(self._row(findings_json=None)).findings == ()
