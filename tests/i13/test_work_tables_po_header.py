"""The PO work tables (9 Dec 2026).

Every I13 build after #372 hung on the PO work table: EKKO's creator and
date, folded into the EKPO-with-EKKO-doc-type statement, turned a 4-second
statement into one that never finished on non-prod. The PO table is back to
the doc type alone; the creator and date have their own table from EKKO.
"""

from __future__ import annotations

from app.initiatives.i13.snapshot_store.work_tables import (
    _WORK_NAME,
    WorkTables,
    _statements,
)


def _statement(table: str) -> str:
    return next(statement for name, statement, _ in _statements(WorkTables(7)) if name == table)


def test_the_po_table_reads_only_the_doc_type_from_ekko() -> None:
    po = _statement(WorkTables(7).po)
    assert "doc_type" in po
    assert "created_by" not in po and "created_on" not in po


def test_the_po_header_table_reads_ekko_alone() -> None:
    w = WorkTables(7)
    head = _statement(w.pohead)
    assert "FROM n_ekko" in head and "GROUP BY purchasing_document" in head
    assert "po_created_by" in head and "po_created_on" in head
    assert "JOIN" not in head and "n_ekpo" not in head and f"FROM {w.po} " not in head


def test_the_po_header_table_is_a_work_table_like_the_others() -> None:
    w = WorkTables(7)
    assert w.pohead in w.all
    # The clean-up of old versions finds it by this pattern.
    assert _WORK_NAME.fullmatch(w.pohead)
    names = [name for name, _, _ in _statements(w)]
    assert sorted(names) == sorted(w.all)
