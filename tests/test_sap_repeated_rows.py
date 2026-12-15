"""Rows SAP itself returns twice (known_conditions.SAP_REPEATED_ROWS).

PRD, 15 Dec 2026: BatchStockSet answers two rows for each of two zero-stock
batches, read alone, so not paging. Duplicate keys are how a read proves it
lost no rows; left as they were, a goods movement on either material would
make the hourly batch-stock read refuse itself, every hour. These tests pin
the narrow exception: the measured copies of the measured keys, nothing more.
"""

from __future__ import annotations

from app.integrations.sap import known_conditions as known
from app.integrations.sap.contract import entity_set
from app.integrations.sap.paging import Page, drop_repeated_rows, extract

MCHB = entity_set("BatchStockSet")
FIRST = {"Matnr": "000000003000000052", "Werks": "1500", "Lgort": "SBZC", "Charg": "21804/ADJ", "Clabs": "0.000", "Ersda": "20200301"}
SECOND_A = {"Matnr": "000000003000000101", "Werks": "1300", "Lgort": "ZNWP", "Charg": "ZNCG20225", "Clabs": "0.000", "Ersda": "20250224"}
SECOND_B = dict(SECOND_A, Ersda="20250213")
OTHER = {"Matnr": "000000008000001234", "Werks": "1300", "Lgort": "0001", "Charg": "NEW", "Clabs": "2.000", "Ersda": "20251101"}


def _pages(*pages):
    queue = [Page(rows=list(p)) for p in pages]

    def read_page(*, skip: int, top: int, order_by: list[str]) -> Page:
        return queue.pop(0) if queue else Page(rows=[])

    return read_page


def test_the_measured_keys_are_batch_stock_keys_in_key_order() -> None:
    assert MCHB.keys == ("Matnr", "Werks", "Lgort", "Charg")
    assert set(known.SAP_REPEATED_ROWS) == {"BatchStockSet"}
    for key, copies in known.SAP_REPEATED_ROWS["BatchStockSet"].items():
        assert len(key) == len(MCHB.keys)
        assert key == known.repeated_key(key), "written the way repeated_key normalises"
        assert copies == 2


def test_a_key_is_matched_padded_or_not() -> None:
    assert known.repeated_key(["000000003000000052", " 1500 ", "SBZC", "21804/ADJ"]) == ("3000000052", "1500", "SBZC", "21804/ADJ")
    assert known.repeated_key(["0000", None, "A1"]) == ("0", "", "A1")


def test_sap_s_own_second_copy_is_not_a_paging_loss() -> None:
    """Both pairs as SAP answers them, plus an ordinary row: one copy each,
    no duplicates, and the $count of 5 lowered to the 3 rows kept."""
    result = extract(MCHB, _pages([FIRST, FIRST, OTHER, SECOND_A, SECOND_B]), page_size=10, count=5)

    assert result.stable and result.duplicate_keys == 0
    assert result.expected == 3 and result.complete
    assert [r["Matnr"][-4:] for r in result.rows] == ["0052", "1234", "0101"]
    # The first copy is the one kept.
    assert result.rows[2]["Ersda"] == "20250224"


def test_the_pair_split_across_pages_is_still_one_row() -> None:
    result = extract(MCHB, _pages([OTHER, FIRST], [FIRST]), page_size=2, count=3)

    assert result.stable and result.complete and len(result.rows) == 2


def test_a_copy_beyond_what_sap_returns_is_still_a_paging_loss() -> None:
    """Three copies of a key SAP returns twice: one is SAP's, one is paging."""
    result = extract(MCHB, _pages([FIRST, FIRST, FIRST]), page_size=10, count=2)

    assert result.duplicate_keys == 1
    assert result.stable is False


def test_any_other_repeated_key_is_still_a_paging_loss() -> None:
    result = extract(MCHB, _pages([OTHER, OTHER]), page_size=10, count=2)

    assert result.duplicate_keys == 1 and result.stable is False
    assert result.expected == 2


def test_the_same_values_on_another_set_are_untouched() -> None:
    rows = [dict(FIRST), dict(FIRST)]
    kept, dropped = drop_repeated_rows("StorageLocationStockSet", rows, MCHB.keys)

    assert dropped == 0 and kept == rows


def test_one_copy_when_sap_answers_one_drops_nothing() -> None:
    """SAP fixed: nothing to drop, and the count is left as it was."""
    result = extract(MCHB, _pages([FIRST, OTHER]), page_size=10, count=2)

    assert result.expected == 2 and result.complete and result.stable


def test_no_count_stays_no_count() -> None:
    result = extract(MCHB, _pages([FIRST, FIRST]), page_size=10, count=None)

    assert result.expected is None and result.stable and len(result.rows) == 1
