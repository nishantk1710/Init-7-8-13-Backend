"""More -> Materials: every active material + plant with its stock on hand.

The real reads (MARC, MARA, MARD current stock) run against in-memory SQLite
tables shaped like ``n_marc`` / ``n_mara`` / ``n_mard``; the material-name list
is pinned, since it loads in the background. The list's background read runs
inline here unless a test says otherwise.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.integrations.criticality import marc
from app.main import app
from app.models.i7_staging import StagedMaterialPlant
from app.shared import materials_list

MARC = [
    # material, plant, DISMM, MARC-LVORM, MINBE, MABST, MAABC, TMABC
    ("1000000001", "1300", "ND", "", "0", "0", "A", "Critical"),  # OAR, stock in two storage locations
    ("1000000001", "1500", "PD", "", None, None, None, None),  # OAR, no MARD row; blank ABC is Normal
    ("1000000002", "1300", "VB", "", "4.000", "12.500", "B", "Impact"),  # Non-OAR (reorder point)
    ("1000000003", "1300", "", None, "", None, "Z", None),  # Non-OAR (blank DISMM), unknown ABC code
    ("1000000004", "1300", "ND", "X", None, None, "A", "Critical"),  # deleted at this plant
    ("1000000005", "1300", "PD", "", None, None, None, None),  # deleted at client level (MARA)
    ("1000000005", "1500", "VB", "", None, None, None, None),  # ... so at every plant
    ("1000000006", "9999", "ND", "", None, None, None, None),  # out-of-scope plant
]
MARA = [
    # material, MARA-LVORM, MEINS
    ("1000000001", "", "EA"),
    ("1000000002", None, "KG"),
    ("1000000003", "", ""),
    ("1000000004", "", "EA"),
    ("1000000005", "X", "EA"),
    ("1000000006", "", "EA"),
]
MARD = [
    # material, plant, storage location, LABST
    ("1000000001", "1300", "1001", "10.000"),
    ("1000000001", "1300", "1002", "5.500"),
    ("1000000002", "1300", "1001", "3"),
    ("1000000003", "1300", "1001", "0"),
    ("1000000004", "1300", "1001", "99"),
]
TODAY = date.today()
MOVEMENTS = [
    # material, plant, movement type, posting date (days ago)
    ("1000000001", "1300", "261", 30),  # issued last month: fast
    ("1000000002", "1300", "201", 500),  # last issue 500 days ago: slow (365 < d <= 730)
    ("1000000003", "1300", "101", 10),  # only a receipt, never issued: non-moving
    # 1000000001 / 1500 has no history at all: non-moving
]
PRICES = [
    # material (as I07 stages it: 18 digits), plant, unit price, currency, active
    ("000000001000000001", "1300", "12.5000", "ZAR", True),
    ("000000001000000002", "1300", "3.0000", "NAD", True),  # pegged to the rand: counted
    ("000000001000000003", "1300", "99.0000", "USD", True),  # not a currency I07 states in ZAR: left out
    ("000000001000000001", "1500", "7.0000", "ZAR", False),  # an inactive staging row: left out
]
NAMES = {
    "1000000001": "BEARING, BALL 6205",
    "1000000002": "GREASE, LITHIUM EP2",
    "1000000003": "BOLT, HEX M12",
}


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as c:
        c.execute(
            text(
                "CREATE TABLE n_marc (material TEXT, plant TEXT, mrp_type TEXT, mrp_controller TEXT, "
                "df_at_plant_level TEXT, reorder_point TEXT, maximum_stock_level TEXT, abc_indicator TEXT, "
                "abc_indicator_text TEXT)"
            )
        )
        c.execute(
            text(
                "CREATE TABLE n_mseg (material TEXT, plant TEXT, movement_type TEXT, quantity TEXT, "
                "purchase_order TEXT, item TEXT, material_document TEXT, material_doc_year TEXT)"
            )
        )
        c.execute(text("CREATE TABLE n_mkpf (material_document TEXT, material_doc_year TEXT, posting_date TEXT)"))
        for i, (material, plant, movement_type, days_ago) in enumerate(MOVEMENTS):
            doc = f"490000{i:04d}"
            c.execute(
                text("INSERT INTO n_mseg VALUES (:m, :p, :t, '1', NULL, NULL, :d, '2026')"),
                dict(m=material, p=plant, t=movement_type, d=doc),
            )
            c.execute(
                text("INSERT INTO n_mkpf VALUES (:d, '2026', :b)"),
                dict(d=doc, b=(TODAY - timedelta(days=days_ago)).isoformat()),
            )
        StagedMaterialPlant.__table__.create(c)
        for material, plant, price, currency, active in PRICES:
            c.execute(
                StagedMaterialPlant.__table__.insert().values(
                    sap_material_number=material,
                    sap_plant_code=plant,
                    source_table="MBEW",
                    staging_run_id=1,
                    unit_price=Decimal(price),
                    currency=currency,
                    is_active=active,
                )
            )
        c.execute(text("CREATE TABLE n_mara (material TEXT, df_at_client_level TEXT, base_unit_of_measure TEXT)"))
        c.execute(text("CREATE TABLE n_mard (material TEXT, plant TEXT, storage_location TEXT, unrestricted TEXT)"))
        c.execute(
            text("INSERT INTO n_marc VALUES (:m, :p, :t, 'X01', :d, :r, :x, :a, :b)"),
            [dict(zip("mptdrxab", r)) for r in MARC],
        )
        c.execute(text("INSERT INTO n_mara VALUES (:m, :d, :u)"), [dict(zip("mdu", r)) for r in MARA])
        c.execute(text("INSERT INTO n_mard VALUES (:m, :p, :l, :q)"), [dict(zip("mplq", r)) for r in MARD])
    return engine


@pytest.fixture
def started(monkeypatch, engine):
    """Reads started by requests; run inline unless a test swaps ``_start``."""
    threads: list = []

    def start(thread):
        threads.append(thread)
        thread.run()

    monkeypatch.setattr(materials_list, "_session", lambda: Session(engine))
    monkeypatch.setattr(materials_list, "_start", start)
    monkeypatch.setattr(
        materials_list, "material_names", lambda materials: {m: NAMES[m] for m in materials if m in NAMES}
    )
    materials_list.clear_cache()
    marc.clear_cache()
    yield threads
    materials_list.clear_cache()
    marc.clear_cache()


@pytest.fixture
def client(started):
    return TestClient(app)


def keys(body) -> list[tuple[str, str]]:
    return [(row["material"], row["plant"]) for row in body]


def test_active_in_scope_pairs_only(client):
    response = client.get("/api/materials", params={"limit": 100})
    assert response.status_code == 200
    assert keys(response.json()) == [
        ("1000000001", "1300"),
        ("1000000001", "1500"),
        ("1000000002", "1300"),
        ("1000000003", "1300"),
    ]
    assert response.headers["X-Total-Count"] == "4"


def test_stock_is_summed_over_storage_locations_and_missing_mard_is_zero(client):
    rows = {(r["material"], r["plant"]): r for r in client.get("/api/materials").json()}
    assert rows[("1000000001", "1300")]["stock_on_hand"] == "15.500"
    assert rows[("1000000001", "1500")]["stock_on_hand"] == "0"
    assert rows[("1000000003", "1300")]["stock_on_hand"] == "0"


def test_row_carries_description_plant_name_classification_and_unit(client):
    row = client.get("/api/materials").json()[0]
    assert row == {
        "material": "1000000001",
        "material_description": "BEARING, BALL 6205",
        "plant": "1300",
        "plant_name": "Black Mountain Mining",
        "classification": "OAR",
        "stock_on_hand": "15.500",
        "unit": "EA",
        "mrp_type": "ND",
        "reorder_point": "0",
        "maximum_stock": "0",
        "criticality": "CRITICAL",
        "movement": "FAST",
        "unit_price": "12.5000",
    }


def test_movement_band_follows_i13_days_since_last_issue(client):
    rows = {(r["material"], r["plant"]): r["movement"] for r in client.get("/api/materials").json()}
    assert rows == {
        ("1000000001", "1300"): "FAST",
        ("1000000001", "1500"): "NON_MOVING",
        ("1000000002", "1300"): "SLOW",
        ("1000000003", "1300"): "NON_MOVING",
    }


def test_movement_filter_and_counts(client):
    assert keys(client.get("/api/materials", params={"movement": "slow"}).json()) == [("1000000002", "1300")]
    body = client.get("/api/materials/counts").json()
    assert (body["fast"], body["slow"], body["non_moving"]) == (1, 1, 2)
    # The one All / OAR / Non-OAR / NM / SM / FM dropdown does not zero its own options.
    oar = client.get("/api/materials/counts", params={"classification": "OAR"}).json()
    assert (oar["total"], oar["oar"], oar["non_oar"]) == (4, 2, 2)
    assert (oar["fast"], oar["slow"], oar["non_moving"]) == (1, 1, 2)
    assert oar["mrp_types"] == {"ND": 1, "PD": 1}  # ... while the other dropdowns follow it
    fast = client.get("/api/materials/counts", params={"movement": "FAST"}).json()
    assert (fast["fast"], fast["slow"], fast["non_moving"]) == (1, 1, 2)
    assert fast["mrp_types"] == {"ND": 1}


def test_list_still_loads_when_movement_history_is_unreadable(client, engine):
    with engine.begin() as c:
        c.execute(text("DROP TABLE n_mkpf"))
    rows = client.get("/api/materials").json()
    assert len(rows) == 4
    assert {r["movement"] for r in rows} == {None}


def test_criticality_comes_from_marc_blank_is_normal_and_unknown_is_none(client):
    rows = {(r["material"], r["plant"]): r["criticality"] for r in client.get("/api/materials").json()}
    assert rows == {
        ("1000000001", "1300"): "CRITICAL",
        ("1000000001", "1500"): "NORMAL",
        ("1000000002", "1300"): "IMPACT",
        ("1000000003", "1300"): None,
    }


def test_criticality_filter_and_counts(client):
    assert keys(client.get("/api/materials", params={"criticality": "impact"}).json()) == [("1000000002", "1300")]
    body = client.get("/api/materials/counts").json()
    assert body["criticalities"] == {"CRITICAL": 1, "NORMAL": 1, "IMPACT": 1}
    oar = client.get("/api/materials/counts", params={"classification": "OAR", "criticality": "CRITICAL"}).json()
    assert oar["criticalities"] == {"CRITICAL": 1, "NORMAL": 1}
    assert (oar["total"], oar["oar"], oar["non_oar"]) == (1, 1, 0)
    assert oar["mrp_types"] == {"ND": 1}


def test_list_still_loads_when_marc_has_no_criticality(client, engine):
    with engine.begin() as c:
        c.execute(text("UPDATE n_marc SET abc_indicator = NULL, abc_indicator_text = NULL"))
    rows = client.get("/api/materials").json()
    assert len(rows) == 4
    assert {r["criticality"] for r in rows} == {None}


def test_mrp_type_rop_and_max_come_from_marc_and_blank_is_none(client):
    rows = {(r["material"], r["plant"]): r for r in client.get("/api/materials").json()}
    vb = rows[("1000000002", "1300")]
    assert (vb["mrp_type"], vb["reorder_point"], vb["maximum_stock"]) == ("VB", "4.000", "12.500")
    blank = rows[("1000000003", "1300")]
    assert (blank["mrp_type"], blank["reorder_point"], blank["maximum_stock"]) == (None, None, None)


def test_mrp_type_filter(client):
    assert keys(client.get("/api/materials", params={"mrp_type": "pd"}).json()) == [("1000000001", "1500")]
    assert keys(client.get("/api/materials", params={"mrp_type": "VB"}).json()) == [("1000000002", "1300")]


def test_blank_unit_and_unknown_name_are_none(client):
    rows = {(r["material"], r["plant"]): r for r in client.get("/api/materials").json()}
    assert rows[("1000000003", "1300")]["unit"] is None
    assert rows[("1000000001", "1500")]["material_description"] == "BEARING, BALL 6205"


def test_classification_filter(client):
    oar = client.get("/api/materials", params={"classification": "OAR"}).json()
    non_oar = client.get("/api/materials", params={"classification": "NON_OAR"}).json()
    assert keys(oar) == [("1000000001", "1300"), ("1000000001", "1500")]
    assert keys(non_oar) == [("1000000002", "1300"), ("1000000003", "1300")]


def test_plant_filter(client):
    assert keys(client.get("/api/materials", params={"plant": "1500"}).json()) == [("1000000001", "1500")]


def test_search_by_number_prefix_and_by_words(client):
    by_number = client.get("/api/materials", params={"search": "0001000000002"}).json()
    assert keys(by_number) == [("1000000002", "1300")]
    by_words = client.get("/api/materials", params={"search": "ball bearing"}).json()
    assert keys(by_words) == [("1000000001", "1300"), ("1000000001", "1500")]


def test_paging(client):
    response = client.get("/api/materials", params={"limit": 2, "offset": 2})
    assert keys(response.json()) == [("1000000002", "1300"), ("1000000003", "1300")]
    assert response.headers["X-Total-Count"] == "4"


def test_counts_ignore_classification_but_follow_the_other_filters(client):
    body = client.get("/api/materials/counts").json()
    assert (body["total"], body["oar"], body["non_oar"]) == (4, 2, 2)
    assert body["loaded_at"]
    in_1300 = client.get("/api/materials/counts", params={"plant": "1300"}).json()
    assert (in_1300["total"], in_1300["oar"], in_1300["non_oar"]) == (3, 1, 2)


def test_mrp_type_counts_follow_classification_and_classification_counts_follow_mrp_type(client):
    body = client.get("/api/materials/counts").json()
    assert body["mrp_types"] == {"ND": 1, "PD": 1, "VB": 1}
    oar = client.get("/api/materials/counts", params={"classification": "OAR"}).json()
    assert oar["mrp_types"] == {"ND": 1, "PD": 1}
    assert (oar["total"], oar["oar"], oar["non_oar"]) == (4, 2, 2)
    vb = client.get("/api/materials/counts", params={"mrp_type": "VB"}).json()
    assert (vb["total"], vb["oar"], vb["non_oar"]) == (1, 0, 1)
    assert vb["mrp_types"] == {"ND": 1, "PD": 1, "VB": 1}


def test_excel_holds_the_whole_filtered_list(client):
    response = client.get("/api/materials/export.xlsx", params={"classification": "NON_OAR"})
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith('attachment; filename="materials-stock-')
    sheet = load_workbook(BytesIO(response.content)).active
    values = [list(r) for r in sheet.iter_rows(values_only=True)]
    assert values[0] == [
        "Material Number",
        "Material Description",
        "Plant",
        "Plant name",
        "MRP type",
        "Criticality",
        "Current ROP",
        "Max stock",
        "Unit price (ZAR)",
        "Classification",
        "Stock on hand",
    ]
    assert values[1:] == [
        ["1000000002", "GREASE, LITHIUM EP2", "1300", "Black Mountain Mining", "VB", "Impact", 4, 12.5, 3, "Non-OAR → Slow moving", 3],
        ["1000000003", "BOLT, HEX M12", "1300", "Black Mountain Mining", None, None, None, None, None, "Non-OAR → Non-moving", 0],
    ]
    # The unit lives in the stock cell's number format, so the value stays a number; no unit, no suffix.
    assert [sheet.cell(row=i, column=11).number_format for i in (2, 3)] == ['#,##0" KG"', "General"]
    assert sheet.max_column == 11


def test_excel_stock_with_decimals_keeps_them_and_the_unit(client):
    sheet = load_workbook(BytesIO(client.get("/api/materials/export.xlsx", params={"classification": "OAR"}).content)).active
    stock = sheet.cell(row=2, column=11)  # 1000000001 / 1300: 10 + 5.5 EA
    assert (stock.value, stock.number_format) == (15.5, '#,##0.0##" EA"')


def test_list_is_read_once_and_then_served_from_memory(client, started):
    client.get("/api/materials")
    client.get("/api/materials/counts")
    client.get("/api/materials/export.xlsx")
    assert len(started) == 1


def test_503_while_the_first_read_runs(client, monkeypatch):
    monkeypatch.setattr(materials_list, "_start", lambda thread: None)
    for path in ("/api/materials", "/api/materials/counts", "/api/materials/export.xlsx"):
        response = client.get(path)
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "30"
        assert "still loading" in response.json()["detail"]


def test_the_list_is_served_before_criticality_and_movement_are_read(client, monkeypatch):
    seen = {}

    def extras(base):
        seen["served"] = materials_list._cached is not None and len(materials_list._cached.rows) == 4
        seen["movement_ready"] = materials_list._cached.movement_ready

    monkeypatch.setattr(materials_list, "_read_extras", extras)
    rows = client.get("/api/materials").json()
    assert len(rows) == 4
    assert seen == {"served": True, "movement_ready": False}
    # Until they land the columns are empty, and the counts say movement is not ready.
    assert {r["criticality"] for r in rows} == {None} and {r["movement"] for r in rows} == {None}
    counts = client.get("/api/materials/counts").json()
    assert counts["movement_ready"] is False and (counts["fast"], counts["slow"], counts["non_moving"]) == (0, 0, 0)


def test_a_failing_movement_read_leaves_the_list_and_criticality_in_place(client, monkeypatch):
    def broken(db):
        raise RuntimeError("n_mseg join never returned")

    monkeypatch.setattr(materials_list, "_movement_bands", broken)
    rows = client.get("/api/materials").json()
    assert len(rows) == 4
    assert {r["movement"] for r in rows} == {None}
    assert {r["criticality"] for r in rows} == {"CRITICAL", "NORMAL", "IMPACT", None}


def test_a_failing_criticality_read_leaves_the_list_and_movement_in_place(client, monkeypatch):
    monkeypatch.setattr(materials_list, "_criticalities", lambda db: None)
    rows = client.get("/api/materials").json()
    assert {r["criticality"] for r in rows} == {None}
    assert {r["movement"] for r in rows} == {"FAST", "SLOW", "NON_MOVING"}
    assert client.get("/api/materials/counts").json()["movement_ready"] is True


def test_a_read_stuck_for_too_long_is_replaced(client, monkeypatch):
    started = []
    monkeypatch.setattr(materials_list, "_start", started.append)
    client.get("/api/materials")  # first read starts (and, not being run, never ends)
    assert len(started) == 1
    client.get("/api/materials")
    assert len(started) == 1  # still running: no second one
    monkeypatch.setattr(materials_list, "_reading_since", materials_list._reading_since - materials_list.STALE_READ_SECONDS - 1)
    client.get("/api/materials")
    assert len(started) == 2
    # The abandoned read ending late must not clear the newer read's marker.
    started[0].run()
    assert materials_list._reading is started[1]


def test_unit_price_is_i7s_staged_zar_price_and_empty_where_there_is_none(client):
    rows = {(r["material"], r["plant"]): r["unit_price"] for r in client.get("/api/materials").json()}
    assert rows == {
        ("1000000001", "1300"): "12.5000",
        ("1000000001", "1500"): None,  # only an inactive staging row
        ("1000000002", "1300"): "3.0000",  # NAD counts as rand
        ("1000000003", "1300"): None,  # USD is left out, not converted
    }


def test_sort_by_a_numeric_column_puts_rows_without_a_value_last(client):
    def order(**params):
        return keys(client.get("/api/materials", params=params).json())

    assert order(sort="unit_price", order="desc") == [
        ("1000000001", "1300"), ("1000000002", "1300"), ("1000000001", "1500"), ("1000000003", "1300")
    ]
    assert order(sort="unit_price", order="asc") == [
        ("1000000002", "1300"), ("1000000001", "1300"), ("1000000001", "1500"), ("1000000003", "1300")
    ]
    # Stock on hand: 15.5, 3, then the two zeros in material order.
    assert order(sort="stock_on_hand") == [
        ("1000000001", "1300"), ("1000000002", "1300"), ("1000000001", "1500"), ("1000000003", "1300")
    ]
    # ROP: 4 and 0 are values, the blanks come last.
    assert order(sort="reorder_point", order="desc")[:2] == [("1000000002", "1300"), ("1000000001", "1300")]


def test_sort_follows_the_filters_and_pages_after_sorting(client):
    page = client.get("/api/materials", params={"sort": "unit_price", "order": "desc", "limit": 1, "offset": 1})
    assert keys(page.json()) == [("1000000002", "1300")] and page.headers["X-Total-Count"] == "4"
    in_1300 = client.get("/api/materials", params={"plant": "1300", "sort": "unit_price", "order": "asc"}).json()
    assert keys(in_1300) == [("1000000002", "1300"), ("1000000001", "1300"), ("1000000003", "1300")]


def test_an_unknown_sort_is_ignored_and_a_bad_order_is_refused(client):
    plain = keys(client.get("/api/materials").json())
    assert keys(client.get("/api/materials", params={"sort": "plant_name"}).json()) == plain
    assert client.get("/api/materials", params={"sort": "unit_price", "order": "sideways"}).status_code == 422


def test_the_excel_follows_the_sort(client):
    response = client.get("/api/materials/export.xlsx", params={"sort": "unit_price", "order": "desc"})
    sheet = load_workbook(BytesIO(response.content)).active
    assert [r[0] for r in sheet.iter_rows(min_row=2, max_col=1, values_only=True)][:2] == ["1000000001", "1000000002"]


def test_a_failing_price_read_leaves_the_list_in_place(client, monkeypatch):
    monkeypatch.setattr(materials_list, "_prices", lambda db: None)
    rows = client.get("/api/materials").json()
    assert len(rows) == 4 and {r["unit_price"] for r in rows} == {None}


def test_503_says_so_when_the_read_failed_and_retries_later(client, monkeypatch):
    def broken(db):
        raise RuntimeError("SAP view unreadable")

    monkeypatch.setattr(materials_list, "build", broken)
    first = client.get("/api/materials")
    assert first.status_code == 503
    assert "could not be read" in first.json()["detail"]

    monkeypatch.setattr(materials_list, "_start", lambda thread: pytest.fail("retried before RETRY_SECONDS"))
    assert client.get("/api/materials").status_code == 503


def test_previous_list_is_served_while_a_refresh_reads(client, monkeypatch):
    assert client.get("/api/materials/counts").json()["total"] == 4
    waiting: list = []
    monkeypatch.setattr(materials_list, "_start", waiting.append)
    materials_list._next_read_at = 0.0  # the 10 minutes are up (clear_cache resets it)

    response = client.get("/api/materials/counts")
    assert response.status_code == 200
    assert response.json()["total"] == 4
    assert len(waiting) == 1  # a refresh started ...
    client.get("/api/materials/counts")
    assert len(waiting) == 1  # ... and only one


def test_deleted_materials_stay_when_the_exclusion_is_off(client, monkeypatch):
    monkeypatch.setattr(materials_list, "exclude_deleted", lambda: False)
    assert keys(client.get("/api/materials", params={"limit": 100}).json()) == [
        ("1000000001", "1300"),
        ("1000000001", "1500"),
        ("1000000002", "1300"),
        ("1000000003", "1300"),
        ("1000000004", "1300"),
        ("1000000005", "1300"),
        ("1000000005", "1500"),
    ]


def test_one_flagged_mara_row_deletes_the_material_and_the_unit_is_the_first_given(client, engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO n_mara VALUES ('1000000002', ' x ', 'PC')"))
        c.execute(text("INSERT INTO n_mara VALUES ('1000000003', '', 'M')"))
    rows = {(r["material"], r["plant"]): r for r in client.get("/api/materials", params={"limit": 100}).json()}
    assert ("1000000002", "1300") not in rows
    assert rows[("1000000003", "1300")]["unit"] == "M"
