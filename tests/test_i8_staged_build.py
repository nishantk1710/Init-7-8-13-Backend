"""The staged I08 snapshot build answers exactly what the view-backed one does.

Seeds a small SAP tenant into raw_* tables (SAP field names, as the CSV route
loads them; ZMM065 in its workbook labels), builds the normalise and I08 views,
then builds the snapshot twice -- ``staged=False`` reading the views over the
whole extract, ``staged=True`` reading the narrowed copies ``staged.py`` makes
-- and compares every repair line, universe row, acquisition and statistic.

The tenant is shaped to cross every staging filter: a repair line on a non-80
material (its lead time only reachable through the staged PO materials), keys
zero-padded differently in EKPO and MSEG, a deleted, a blocked and a
delivery-completed line (the first two the register leaves out; the third it
lists as CLOSED since 23-Nov-2026), a
541 with its plant-side twin and one with item '0', lines and stock at an
out-of-scope plant, and ordinary lines the staging leaves out but the register
still counts as scanned. And repair orders' reservation lines (RESB 543) naming
repair PRs (EBAN) that cross every part of the open rule: one open, one with a
live PO pointing back, one deleted, one whose repair-order line is final-issued,
one on a non-80 part, one out of scope, and a 261 line that names no repair -- whose PR is
therefore a new-buy purchase, beside a direct PO line with no PR. And stock per
condition (MCHB): two conditions in two bins of one part, a damaged-only part, a row
out of scope and a non-80 row. EKBE is seeded because the views over it still exist
(I13 reads them); I08 has not read it since 19-Oct-2026.

Needs a database (skipped without DATABASE_URL); creates and drops its own raw
tables, so it runs on the empty CI database.
"""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.core.criticality import CriticalityResult, CriticalitySource, CriticalityTier
from app.initiatives.i8.register import CLOSED, OPEN

needs_db = pytest.mark.skipif(not get_settings().database_url, reason="DATABASE_URL not set")
pytestmark = [needs_db]

TODAY = date(2026, 10, 1)

A, B, C = "8000000001", "8000000002", "8000000003"  # 80-series
X = "1000000777"  # a non-80 material on a repair line
N = "5000000123"  # an ordinary material, never repairable

RAW: dict[str, list[str]] = {
    "raw_mara": ["MATNR", "MTART"],
    "raw_makt": ["MATNR", "SPRAS", "MAKTX"],
    "raw_marc": ["MATNR", "WERKS", "DISMM", "PLIFZ", "MINBE"],
    "raw_mard": ["MATNR", "WERKS", "LGORT", "LABST"],
    "raw_ekko": ["EBELN", "BSART", "LOEKZ", "AEDAT", "LIFNR"],
    "raw_ekpo": [
        "EBELN", "EBELP", "LOEKZ", "AEDAT", "TXZ01", "MATNR", "WERKS", "MENGE", "NETPR",
        "ELIKZ", "PSTYP", "MEINS", "BANFN", "BNFPO", "MTART", "AFNAM", "CREATIONDATE",
    ],
    "raw_eket": ["EBELN", "EBELP", "ETENR", "EINDT", "MENGE"],
    "raw_ekbe": ["EBELN", "EBELP", "GJAHR", "BELNR", "BUZEI", "BEWTP", "BWART", "BUDAT", "MENGE", "SHKZG",
                 "MATNR", "WERKS"],
    "raw_mseg": ["MBLNR", "MJAHR", "ZEILE", "BWART", "MATNR", "WERKS", "LGORT", "MENGE", "BUDAT_MKPF",
                 "SOBKZ", "LIFNR", "SHKZG", "EBELN", "EBELP"],
    "raw_lfa1": ["LIFNR", "NAME1", "LAND1"],
    "raw_resb": ["RSNUM", "RSPOS", "MATNR", "WERKS", "LGORT", "BWART", "BANFN", "BNFPO", "AUFNR", "XLOEK",
                 "KZEAR", "BDTER", "BDMNG", "MEINS"],
    "raw_eban": ["BANFN", "BNFPO", "LOEKZ", "TXZ01", "MATNR", "WERKS", "MENGE", "MEINS", "BADAT", "LFDAT",
                 "STATU", "BSART", "AFNAM", "RSNUM", "EBELN", "EBELP"],
    "raw_mchb": ["MATNR", "WERKS", "LGORT", "CHARG", "CLABS"],
    # What the monthly criticality reports add up to (not a raw workbook table).
    "criticality_current": ["material", "material_raw", "plant", "criticality", "description", "mattyp", "mrp_type"],
}

ROWS: dict[str, list[tuple]] = {
    "raw_mara": [(A, "ZREP"), (B, "ZREP"), (C, "ZREP"), (N, "ERSA"), (X, "ERSA")],
    "raw_makt": [(A, "E", "PUMP, CENTRIFUGAL"), (B, "E", "VALVE"), (N, "E", "GLOVES")],
    "raw_marc": [
        (A, "1300", "ND", "30", "1"), (B, "1500", "PD", "0", ""), (X, "1500", "PD", "45", ""),
        (N, "1300", "VB", "10", "5"), (A, "3000", "ND", "99", ""),
    ],
    "raw_mard": [
        (A, "1300", "0001", "3"), (A, "1300", "0002", "4"), (C, "1500", "0001", "2"),
        (N, "1300", "0001", "9"), (A, "3000", "0001", "50"),
    ],
    "raw_ekko": [
        ("4100000001", "ZREP", "", "05.06.2026", "0000100234"),
        ("4100000004", "ZREP", "", "10.06.2026", "100235"),
        ("4500000010", "NB", "", "01.09.2026", "0000100236"),
        ("4500000011", "NB", "", "02.09.2026", "0000100237"),
    ],
    "raw_ekpo": [
        # Repair lines.
        ("4100000001", "10", "", "06.06.2026", "PUMP REPAIR", "000000008000000001", "1300", "1", "1.200,50",
         "", "3", "EA", "0010000001", "10", "ZREP", "MILLERJ", "05.06.2026"),
        ("4100000001", "20", "", "06.06.2026", "VALVE REPAIR", B, "1300", "2", "300", "", "3", "EA", "", "",
         "ZREP", "MILLERJ", "05.06.2026"),
        # Closed in SAP ("Delivery completed") with nothing received: not open.
        ("4100000001", "30", "", "06.06.2026", "SEAL REPAIR", A, "1300", "1", "50", "X", "3", "EA", "", "",
         "ZREP", "MILLERJ", "05.06.2026"),
        ("4100000002", "10", "", "07.06.2026", "GEARBOX REPAIR", X, "1500", "1", "900", "", "3", "EA", "", "",
         "ERSA", "SMITHK", "07.06.2026"),
        ("4100000003", "10", "L", "08.06.2026", "DELETED REPAIR", A, "1300", "1", "100", "", "3", "EA", "", "",
         "ZREP", "MILLERJ", "08.06.2026"),
        ("4100000004", "10", "S", "10.06.2026", "BLOCKED REPAIR", B, "1500", "1", "100", "", "3", "EA", "", "",
         "ZREP", "SMITHK", "10.06.2026"),
        ("4100000005", "10", "", "11.06.2026", "OUT OF SCOPE", A, "3000", "1", "100", "", "3", "EA", "", "",
         "ZREP", "MILLERJ", "11.06.2026"),
        # The blocked service line PR 10000008 names (4-Nov-2026): no material,
        # not a repair line, and it does not name the PR back.
        ("4100000001", "40", "S", "16.09.2026", "BER - PUMP ASSESSMENT", "", "1300", "1", "500", "", "9", "AU",
         "", "", "", "MILLERJ", "16.09.2026"),
        # A new 80-series purchase, and lines the staging drops but the register still scans.
        ("4500000010", "10", "", "01.09.2026", "NEW VALVE", C, "1300", "1", "5.000", "", "0", "EA", "", "",
         "ZREP", "JONESP", "01.09.2026"),
        ("4500000011", "10", "", "02.09.2026", "GLOVES", N, "1300", "100", "2", "", "0", "PR", "", "",
         "ERSA", "JONESP", "02.09.2026"),
        ("4500000012", "10", "", "02.09.2026", "GLOVES", N, "3000", "100", "2", "", "0", "PR", "", "",
         "ERSA", "JONESP", "02.09.2026"),
        ("4500000013", "", "", "02.09.2026", "NO ITEM", N, "1300", "1", "2", "", "0", "PR", "", "",
         "ERSA", "JONESP", "02.09.2026"),
    ],
    "raw_eket": [
        ("4100000001", "10", "1", "15.07.2026", "1"),
        ("4100000001", "20", "1", "01.08.2026", "2"),
        ("0004100000004", "10", "1", "20.07.2026", "1"),
    ],
    "raw_ekbe": [
        ("4100000001", "10", "2026", "5000000001", "1", "E", "101", "20.07.2026", "1", "S", A, "1300"),
        ("004100000004", "10", "2026", "5000000002", "1", "E", "101", "25.07.2026", "1", "S", B, "1500"),
        ("004100000004", "10", "2026", "5000000003", "1", "E", "102", "26.07.2026", "1", "H", B, "1500"),
        ("4500000011", "10", "2026", "5000000004", "1", "E", "101", "05.09.2026", "100", "S", N, "1300"),
    ],
    "raw_mseg": [
        # Dispatch of 4100000001/10: the vendor-side row, its plant-side twin, and a second shipment.
        ("4900000001", "2026", "1", "541", A, "1300", "0001", "1", "01.07.2026", "O", "0000100234", "S",
         "0004100000001", "10"),
        ("4900000001", "2026", "2", "541", A, "1300", "0001", "1", "01.07.2026", "", "", "H",
         "0004100000001", "10"),
        ("4900000002", "2026", "1", "541", A, "1300", "0001", "1", "03.07.2026", "O", "0000100234", "S",
         "4100000001", "10"),
        # A 541 with item '0' (no PO line), a receipt, and movements on other POs and plants.
        ("4900000003", "2026", "1", "541", B, "1300", "0001", "2", "04.07.2026", "O", "100235", "S",
         "4100000001", "0"),
        # Receipts name their vendor (LIFNR, 11th column) since 11-Dec-2026:
        # a 101 or 102 without one does not count. Production posts TWO 101s on
        # a closed repair line, one with the vendor and one without, and
        # counting both doubled every completed repair.
        ("4900000004", "2026", "1", "101", A, "1300", "0001", "1", "20.07.2026", "", "0000100234", "S",
         "4100000001", "10"),
        # 4-Nov-2026: one of 4100000001/10's dispatches reversed (542, with its
        # twin), and its receipt reversed (102), so it is still out; and
        # 4100000001/20 received in full, so it leaves the register.
        ("4900000007", "2026", "1", "542", A, "1300", "0001", "1", "04.07.2026", "O", "0000100234", "H",
         "4100000001", "10"),
        ("4900000007", "2026", "2", "542", A, "1300", "0001", "1", "04.07.2026", "", "", "S", "4100000001", "10"),
        ("4900000008", "2026", "1", "102", A, "1300", "0001", "1", "21.07.2026", "", "0000100234", "H",
         "4100000001", "10"),
        ("4900000009", "2026", "1", "101", B, "1300", "0001", "2", "22.07.2026", "", "0000100234", "S",
         "4100000001", "20"),
        # The vendor-less twin SAP posts beside the real 101. Same line, same
        # day, no LIFNR: counting it would make 4100000001/20 look over-received
        # and is exactly the bug the vendor test fixes.
        ("4900000010", "2026", "1", "101", B, "1300", "0001", "2", "22.07.2026", "", "", "S",
         "4100000001", "20"),
        ("4900000005", "2026", "1", "541", A, "3000", "0001", "1", "05.07.2026", "O", "", "S", "4100000005", "10"),
        ("4900000006", "2026", "1", "261", N, "1300", "0001", "5", "06.07.2026", "", "", "H", "", ""),
    ],
    "raw_lfa1": [("0000100234", "ACME ROTATING", "ZA"), ("100235", "BETA VALVES", "ZA"),
                 ("0000100236", "GAMMA SUPPLY", "ZA"), ("0000999999", "NOBODY", "ZA")],
    "raw_resb": [
        # Repair-order lines (543), each naming its repair PR.
        ("0001900001", "0001", "000000008000000001", "1300", "0001", "543", "0010000001", "00010",
         "940000000001", "", "", "01.06.2026", "1", "EA"),  # PO 4100000001/10 points back
        ("0001900002", "0001", A, "1300", "0001", "543", "0010000002", "00010",
         "940000000002", "", "", "15.09.2026", "1", "EA"),  # open, no PO yet
        ("0001900003", "0001", A, "1300", "0001", "543", "0010000003", "00010",
         "940000000003", "", "", "15.09.2026", "1", "EA"),  # the PR is deleted
        ("0001900004", "0001", B, "1500", "0001", "543", "0010000004", "00010",
         "940000000004", "", "X", "15.09.2026", "1", "EA"),  # final-issued
        ("0001900005", "0001", N, "1300", "0001", "543", "0010000005", "00010",
         "940000000005", "", "", "15.09.2026", "1", "EA"),  # not an 80-series part
        ("0001900006", "0001", A, "3000", "0001", "543", "0010000006", "00010",
         "940000000006", "", "", "15.09.2026", "1", "EA"),  # out of scope
        ("0001900007", "0001", A, "1300", "0001", "261", "0010000007", "00010",
         "", "", "", "15.09.2026", "1", "EA"),  # a maintenance order: not a repair
        ("0001900008", "0001", A, "1300", "0001", "543", "0010000008", "00010",
         "940000000008", "", "", "15.09.2026", "1", "EA"),  # names a blocked service line
    ],
    "raw_eban": [
        ("0010000001", "00010", "", "PUMP REPAIR", A, "1300", "1", "EA", "01.06.2026", "05.06.2026",
         "B", "ZMNP", "10305", "0001900001", "", ""),
        ("0010000002", "00010", "", "PUMP REPAIR", "000000008000000001", "1300", "2", "EA", "15.09.2026",
         "20.09.2026", "N", "ZMNP", "10305", "0001900002", "", ""),
        ("0010000003", "00010", "X", "PUMP REPAIR", A, "1300", "1", "EA", "15.09.2026", "20.09.2026",
         "N", "ZMNP", "10305", "0001900003", "", ""),
        ("0010000004", "00010", "", "VALVE REPAIR", B, "1500", "1", "EA", "15.09.2026", "20.09.2026",
         "N", "ZMNP", "40301", "0001900004", "", ""),
        ("0010000005", "00010", "", "GLOVES", N, "1300", "1", "PR", "15.09.2026", "20.09.2026",
         "N", "ZMNP", "10305", "0001900005", "", ""),
        ("0010000006", "00010", "", "PUMP REPAIR", A, "3000", "1", "EA", "15.09.2026", "20.09.2026",
         "N", "ZMNP", "10305", "0001900006", "", ""),
        ("0010000007", "00010", "", "PUMP", A, "1300", "1", "EA", "15.09.2026", "20.09.2026",
         "N", "ZMNP", "10305", "0001900007", "", ""),
        # 4-Nov-2026: a repair PR naming its PO line itself -- a blocked service
        # line with no material that never names the PR back. Ordered, so not
        # open; a staged build must stage that line to see it.
        ("0010000008", "00010", "", "PUMP REPAIR", A, "1300", "1", "EA", "15.09.2026", "20.09.2026",
         "A", "ZMNP", "10305", "0001900008", "4100000001", "00040"),
    ],
    "raw_mchb": [
        # A at 1300: new and damaged in one bin, refurbished in another.
        ("000000008000000001", "1300", "0001", "NEW", "2"),
        (A, "1300", "0001", "DAMAGED", "1"),
        (A, "1300", "0002", "REFURBISHD", "4"),
        (C, "1500", "0001", "DAMAGED", "2"),  # damaged only
        (A, "3000", "0001", "NEW", "50"),  # out of scope
        (N, "1300", "0001", "", "9"),  # not an 80-series part
    ],
    "criticality_current": [
        (A, A, "1300", "CRITICAL", "PUMP", "ZREP", "ND"),
        (N, N, "1300", "NORMAL", "GLOVES", "ERSA", "VB"),
        (B, B, "1500", "IMPACT", "VALVE", "ZREP", "PD"),
    ],
}


class _Criticality(CriticalitySource):
    """The tiers, without the shared source's own database reads."""

    name = "fake"
    tiers = {(A, "1300"): CriticalityTier.CRITICAL, (B, "1500"): CriticalityTier.IMPACT}

    def get(self, sap_material_number, sap_plant_code=None):
        tier = self.tiers.get((sap_material_number, sap_plant_code))
        return CriticalityResult(sap_material_number, sap_plant_code, tier, "fake")

    def get_many(self, keys):
        return {key: self.get(*key) for key in keys}

    def check_connection(self):
        return None


@pytest.fixture(scope="module")
def tenant():
    from app.core.db import get_engine
    from app.initiatives.i8 import views
    from app.shared import sap_normalise

    engine = get_engine()
    with engine.begin() as conn:
        for table, columns in RAW.items():
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
            conn.execute(text(f"CREATE TABLE {table} ({', '.join(f'{c} NVARCHAR(200)' for c in columns)})"))
            marks = ", ".join(f":p{i}" for i in range(len(columns)))
            conn.execute(
                text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})"),
                [{f"p{i}": v for i, v in enumerate(row)} for row in ROWS[table]],
            )
    sap_normalise.ensure_views(engine)
    views.ensure_views(engine)
    yield
    with engine.begin() as conn:
        for table in RAW:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
    sap_normalise.ensure_views(engine)
    views.ensure_views(engine)


@pytest.fixture()
def built(tenant, monkeypatch):
    """(view-backed snapshot, staged snapshot) over the same tenant."""
    import app.initiatives.i8.universe as universe
    from app.core.db import get_sessionmaker
    from app.initiatives.i8.service import build_snapshot

    monkeypatch.setattr(universe, "get_criticality_source", _Criticality)
    db = get_sessionmaker()()
    try:
        direct = build_snapshot(db, today=TODAY, staged=False)
        staged = build_snapshot(db, today=TODAY, staged=True)
        # Built twice on one session: the staging cleans up after itself.
        again = build_snapshot(db, today=TODAY, staged=True)
    finally:
        db.rollback()
        db.close()
    return direct, staged, again


def _plain(items) -> list[dict]:
    return sorted((dataclasses.asdict(i) for i in items), key=repr)


def test_the_tenant_crosses_every_filter(built) -> None:
    """Guards the comparison below against passing on an empty build."""
    direct, _, _ = built
    keys = {line.key for line in direct.lines}
    # Not the deleted (3/10) or blocked (4/10) lines, nor (4-Nov-2026) the one
    # received in full (1/20).
    #
    # The delivery-completed line (1/30) IS here, since 23-Nov-2026: the
    # register lists closed lines and each carries line_status. What protects
    # every open-only figure is that the API filters to open by DEFAULT, not
    # that the line was never built. This assertion read the old way until
    # 3-Dec-2026, and said so only in CI -- it needs a database, so it skips on
    # a developer machine and the branch that changed the behaviour went green
    # locally.
    assert keys == {("4100000001", "10"), ("4100000001", "30"), ("4100000002", "10")}
    by_key = {line.key: line for line in direct.lines}
    assert by_key[("4100000001", "30")].line_status == CLOSED
    assert by_key[("4100000001", "10")].line_status == OPEN
    assert by_key[("4100000002", "10")].lead_time_days == 45  # non-80 repair, MARC via staged materials
    # Two sent, one reversed by a 542; vendor side only, twins excluded.
    assert by_key[("4100000001", "10")].dispatched_qty == 1
    assert by_key[("4100000001", "10")].repair_status == "At Vendor"
    assert by_key[("4100000001", "10")].received_qty == 0  # its 101 reversed by a 102
    assert direct.register_stats.excluded_received_lines == 1
    assert by_key[("4100000001", "10")].vendor_name == "ACME ROTATING"
    assert direct.register_stats.excluded_deleted_lines == 1
    # Not "excluded" any more so much as "closed and listed": the count is the
    # closed lines the register HOLDS. The name is kept because the Overview
    # and the UAT notes quote it.
    assert direct.register_stats.excluded_delivery_completed_lines == 1
    assert direct.register_stats.excluded_blocked_lines == 1
    assert direct.register_stats.candidates_scanned == 9  # every in-scope line with a PO and an item
    # New purchases (27-Oct-2026): the direct PO line with no PR, dated by its
    # header, and the one PR item no repair order names or reserved for (its
    # reservation holds only a 261). The repair PRs, the deleted one and the
    # non-80 and out-of-scope ones are not purchases.
    by_acquisition = {a.key: a for a in direct.acquisitions}
    assert set(by_acquisition) == {("PO", "4500000010", "10"), ("PR", "10000007", "10")}
    assert by_acquisition[("PO", "4500000010", "10")].raised_at == date(2026, 9, 1)
    assert by_acquisition[("PR", "10000007", "10")].raised_at == date(2026, 9, 15)
    assert by_acquisition[("PR", "10000007", "10")].requested_by == "10305"
    assert {(r.material_id, r.plant) for r in direct.universe} >= {(A, "1300"), (B, "1500"), (C, "1500")}
    # Open repair PRs: only 10000002/10; one excluded under each part of the rule.
    assert [r.key for r in direct.repair_requests] == [("10000002", "10")]
    assert direct.repair_requests[0].repair_order == "940000000002"
    assert direct.repair_requests[0].days_open == 16
    assert direct.register_stats.open_repair_requests == 1
    # 10000001 (its PO points back) and 10000008 (it names a blocked PO line).
    assert direct.register_stats.requisitions_excluded_live_po == 2
    assert direct.register_stats.requisitions_excluded_deleted == 1
    assert direct.register_stats.requisitions_excluded_reservation_closed == 1
    # Stock per condition (MCHB, the default): summed across bins, split by the
    # configured conditions; B has no MCHB rows, so its split is unknown. A split
    # is kept only where MCHB adds up to MARD (A: 3 + 4 = 2 + 1 + 4), since 3-Nov-2026.
    universe = {(r.material_id, r.plant): r for r in direct.universe}
    assert universe[(A, "1300")].stock_on_hand == 7
    assert universe[(A, "1300")].usable_stock == 6
    assert universe[(A, "1300")].damaged_stock == 1
    assert universe[(A, "1300")].stock_condition_source == "MCHB"
    assert universe[(C, "1500")].usable_stock == 0
    assert universe[(C, "1500")].damaged_stock == 2
    assert universe[(B, "1500")].usable_stock is None
    assert universe[(B, "1500")].stock_condition_source is None


def test_repair_requests_are_identical(built) -> None:
    direct, staged, again = built
    assert _plain(staged.repair_requests) == _plain(direct.repair_requests)
    assert _plain(again.repair_requests) == _plain(direct.repair_requests)


def test_repair_lines_are_identical(built) -> None:
    direct, staged, again = built
    assert _plain(staged.lines) == _plain(direct.lines)
    assert _plain(again.lines) == _plain(direct.lines)


def test_register_statistics_are_identical(built) -> None:
    direct, staged, _ = built
    assert dataclasses.asdict(staged.register_stats) == dataclasses.asdict(direct.register_stats)


def test_universe_is_identical(built) -> None:
    direct, staged, _ = built
    assert _plain(staged.universe) == _plain(direct.universe)
    assert dataclasses.asdict(staged.universe_stats) == dataclasses.asdict(direct.universe_stats)


def test_acquisitions_are_identical(built) -> None:
    direct, staged, _ = built
    assert _plain(staged.acquisitions) == _plain(direct.acquisitions)


# --- the stored snapshot (I8_SNAPSHOT_STORE=sql) --------------------------------


@pytest.fixture()
def no_runs(tenant):
    from app.core.db import get_engine

    def clear():
        with get_engine().begin() as conn:
            conn.execute(text("DELETE FROM i8_snapshot_run"))

    clear()
    yield
    clear()


def _without_clocks(snapshot) -> dict:
    plain = dataclasses.asdict(snapshot)
    plain.pop("built_at"), plain.pop("build_seconds")
    return {k: (sorted(map(repr, v)) if isinstance(v, (list, tuple)) else v) for k, v in plain.items()}


def test_a_build_process_stores_what_a_direct_build_returns(no_runs, monkeypatch) -> None:
    """The process's work in this process: lock, staged build, store; then the
    stored payload decoded against a direct build of the same data and day."""
    import app.initiatives.i8.universe as universe
    from app.core.db import get_sessionmaker
    from app.initiatives.i8.service import build_snapshot
    from app.initiatives.i8.snapshot_store import store
    from app.initiatives.i8.snapshot_store.__main__ import EXIT_BUILT, build

    monkeypatch.setattr(universe, "get_criticality_source", _Criticality)
    assert build("parity test") == EXIT_BUILT

    db = get_sessionmaker()()
    try:
        run = store.latest_ready(db)
        assert run is not None and run.payload_bytes and run.fingerprint
        stored = store.load(run)
        direct = build_snapshot(db, staged=False)
        assert _without_clocks(stored) == _without_clocks(direct)
        assert stored.source_fingerprint == run.fingerprint

        # Unchanged data: a second process finds it current and builds nothing.
        assert build("again") == EXIT_BUILT
        db.rollback()
        assert store.latest_ready(db).version == run.version
        # A forced one builds a new version and supersedes the old.
        assert build("manual refresh", force=True) == EXIT_BUILT
        db.rollback()
        newer = store.latest_ready(db)
        assert newer.version == run.version + 1
        old = db.get(type(run), run.version)
        db.refresh(old)
        assert old.status == store.SUPERSEDED and old.payload is None
    finally:
        db.rollback()
        db.close()


def test_a_failed_build_is_recorded_on_its_run(no_runs, monkeypatch) -> None:
    import app.initiatives.i8.service as service
    from app.core.db import get_sessionmaker
    from app.initiatives.i8.snapshot_store import store
    from app.initiatives.i8.snapshot_store.__main__ import EXIT_FAILED, build

    def broken(*args, **kwargs):
        raise RuntimeError("v_ekpo went away\n[SQL: select secret from v_ekpo]")

    monkeypatch.setattr(service, "build_snapshot", broken)
    assert build("will fail") == EXIT_FAILED

    db = get_sessionmaker()()
    try:
        last = store.latest(db)
        assert last.status == store.FAILED
        assert last.error == "RuntimeError: v_ekpo went away"
        assert store.latest_ready(db) is None
        assert store.recent_failures(db) == 1
    finally:
        db.close()
