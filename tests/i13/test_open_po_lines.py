"""The request preview's open PO lines (user review, Dec 2026)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.initiatives.i13 import expected_delivery, open_po_lines as module


def entry(po, item, status, received="0", material="5000014954", plant="1300"):
    return SimpleNamespace(
        material=material, plant=plant, po_number=po, po_item=item,
        procurement_status=SimpleNamespace(value=status), received_quantity=Decimal(received),
    )


class FakeSqlSnapshot:
    def __init__(self, entries, ordered):
        self.entries, self.ordered = entries, ordered

    def legacy_ledger(self, *, material, plant, oar_only):
        assert oar_only is False
        rows = [e for e in self.entries if e.material == material and e.plant == plant]
        return rows, len(rows)

    def ordered_quantities_for(self, keys):
        return {k: self.ordered[k] for k in keys if k in self.ordered}


def test_lists_open_lines_with_what_is_still_to_come_and_when(monkeypatch) -> None:
    monkeypatch.setattr(
        expected_delivery, "expected_dates", lambda keys: {("4500000002", "00010"): date(2027, 1, 15)}
    )
    snapshot = FakeSqlSnapshot(
        [
            entry("4500000001", "00010", "OPEN"),
            entry("4500000002", "00010", "PARTIALLY_RECEIVED", received="4"),
            entry("4500000003", "00010", "CLOSED"),  # SAP closed it: nothing more comes
            entry("4500000004", "00010", "RECEIVED", received="10"),
            entry(None, None, "OPEN"),  # a PR with no PO yet
            entry("4500000005", "00010", "OPEN", material="5000099999"),
        ],
        {
            ("4500000001", "00010"): Decimal("3"),
            ("4500000002", "00010"): Decimal("10"),
            ("4500000003", "00010"): Decimal("8"),
            ("4500000004", "00010"): Decimal("10"),
        },
    )
    lines = module.open_po_lines(snapshot, "5000014954", "1300")
    assert [(l.po_number, l.open_quantity, l.expected_date) for l in lines] == [
        ("4500000002", Decimal("6"), date(2027, 1, 15)),  # dated first
        ("4500000001", Decimal("3"), None),
    ]


def test_in_memory_snapshot_holds_the_ledger_as_a_tuple(monkeypatch) -> None:
    monkeypatch.setattr(expected_delivery, "expected_dates", lambda keys: {})
    snapshot = SimpleNamespace(
        legacy_ledger=(entry("4500000001", "00010", "OPEN"),),
        ordered_quantities_for=lambda keys: {("4500000001", "00010"): Decimal("2")},
    )
    assert [l.open_quantity for l in module.open_po_lines(snapshot, "5000014954", "1300")] == [Decimal("2")]


def test_a_failure_is_an_empty_list_not_an_error() -> None:
    class Broken:
        def legacy_ledger(self, **kw):
            raise RuntimeError("boom")

    assert module.open_po_lines(Broken(), "5000014954", "1300") == []
