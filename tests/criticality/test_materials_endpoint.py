"""GET /api/criticality/materials: the Materials page's rows and stock, MARC's criticality, I07's OAR flag."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.criticality import CriticalityNotLoadedError, CriticalityTier
from app.core.db import get_db
from app.initiatives.i7 import oar_flags
from app.integrations.criticality import marc
from app.integrations.criticality.marc import MarcEntry
from app.main import create_app
from app.shared import materials_list
from app.shared.materials_list import Classification, MaterialList, MaterialStock


def _row(material, plant, stock, unit="EA"):
    return MaterialStock(
        material=material, plant=plant, classification=Classification.NON_OAR, stock_on_hand=Decimal(stock), unit=unit
    )


ROWS = (
    _row("100", "1300", "573623", "KG"),
    _row("101", "1300", "0"),  # no MARD row reads 0 on the Materials page, so it does here
    _row("102", "1300", "11400"),
    _row("103", "1500", "5"),
    _row("104", "1500", "8"),
)
ENTRIES = {
    ("100", "1300"): MarcEntry(CriticalityTier.CRITICAL, "A", False),
    ("101", "1300"): MarcEntry(CriticalityTier.DORMANT, "D", False),
    ("102", "1300"): MarcEntry(CriticalityTier.NORMAL, None, True),  # blank in SAP
    ("103", "1500"): MarcEntry(CriticalityTier.CAPITAL, "K", False),
    ("104", "1500"): MarcEntry(None, "Z", False),  # unrecognised
}
OAR = {("100", "1300"): True, ("101", "1300"): True, ("102", "1300"): False, ("103", "1500"): False, ("104", "1500"): False}


@pytest.fixture
def client(monkeypatch):
    app = create_app()
    app.dependency_overrides[get_db] = lambda: iter([None])
    monkeypatch.setattr(materials_list, "current", lambda: MaterialList(rows=ROWS, loaded_at=datetime.now(UTC)))
    monkeypatch.setattr(materials_list, "descriptions", lambda rows: {r.material: f"Name {r.material}" for r in rows})
    monkeypatch.setattr(marc, "all_entries", lambda db: ENTRIES)
    monkeypatch.setattr(oar_flags, "oar_flags", lambda db: OAR)
    return TestClient(app)


def _get(client, **params):
    response = client.get("/api/criticality/materials", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_rows_stock_unit_and_description_are_the_materials_pages(client) -> None:
    body = _get(client)
    first = body["items"][0]
    assert first["material"] == "100" and first["stock"] == "573623" and first["unit"] == "KG"
    assert first["description"] == "Name 100" and first["criticality"] == "CRITICAL" and first["code"] == "A"
    assert body["total"] == 5
    assert body["items"][1]["stock"] == "0"  # zero, as on the Materials page


def test_blank_in_sap_is_normal_and_unrecognised_is_no_tier(client) -> None:
    items = {i["material"]: i for i in _get(client)["items"]}
    assert items["102"]["criticality"] == "NORMAL" and items["102"]["blank_in_sap"] is True
    assert items["104"]["criticality"] is None and items["104"]["code"] == "Z"


def test_filters_by_criticality_plant_and_search(client) -> None:
    assert [i["material"] for i in _get(client, criticality="DORMANT")["items"]] == ["101"]
    assert _get(client, plant="1500")["total"] == 2
    assert _get(client, criticality="dormant", plant="1500")["total"] == 0


def test_tier_counts_ignore_the_criticality_filter_but_respect_plant(client) -> None:
    by_tier = {t["criticality"]: t["count"] for t in _get(client, criticality="DORMANT", plant="1300")["by_tier"]}
    assert by_tier == {"CRITICAL": 1, "DORMANT": 1, "NORMAL": 1}


def test_oar_filter_uses_i07s_verdict_and_counts_follow_the_other_filters(client) -> None:
    body = _get(client, classification="OAR")
    assert [i["material"] for i in body["items"]] == ["100", "101"]
    assert all(i["classification"] == "OAR" for i in body["items"])
    assert body["classification_counts"] == {"total": 5, "oar": 2, "non_oar": 3}
    assert {t["criticality"]: t["count"] for t in body["by_tier"]} == {"CRITICAL": 1, "DORMANT": 1}
    assert _get(client, criticality="CAPITAL")["classification_counts"] == {"total": 1, "oar": 0, "non_oar": 1}
    assert _get(client, classification="NON_OAR", plant="1500")["total"] == 2


def test_an_unknown_classification_or_tier_is_refused(client) -> None:
    assert client.get("/api/criticality/materials", params={"classification": "MAYBE"}).status_code == 422
    assert client.get("/api/criticality/materials", params={"criticality": "BOGUS"}).status_code == 422


def test_paging(client) -> None:
    body = _get(client, page=2, page_size=2)
    assert [i["material"] for i in body["items"]] == ["102", "103"] and body["total"] == 5


def test_503_while_the_materials_list_is_still_loading(monkeypatch, client) -> None:
    def loading():
        raise materials_list.NotLoaded(failed=False)

    monkeypatch.setattr(materials_list, "current", loading)
    response = client.get("/api/criticality/materials")
    assert response.status_code == 503 and response.headers["retry-after"] == "30"


def test_503_when_marc_carries_no_criticality(monkeypatch, client) -> None:
    def not_loaded(db):
        raise CriticalityNotLoadedError(marc.NOT_LOADED)

    monkeypatch.setattr(marc, "all_entries", not_loaded)
    assert client.get("/api/criticality/materials").status_code == 503


# --- the reads behind it -----------------------------------------------------------------------------------------


def _marc_session(rows, *, abc=True):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as connection:
        extra = ", abc_indicator TEXT, abc_indicator_text TEXT" if abc else ""
        connection.execute(text(f"CREATE TABLE n_marc (material TEXT, plant TEXT, mrp_type TEXT{extra}, plant_material_status TEXT)"))
        for row in rows:
            if abc:
                connection.execute(text("INSERT INTO n_marc (material, plant, mrp_type, abc_indicator, abc_indicator_text) VALUES (:m, :p, :d, :c, :t)"), dict(zip("mpdct", row)))
            else:
                connection.execute(text("INSERT INTO n_marc (material, plant, mrp_type) VALUES (:m, :p, :d)"), dict(zip("mpd", row)))
    return sessionmaker(bind=engine)()


MARC_ROWS = [
    ("100", "1300", "ND", "K", "Capital"),
    ("101", "1300", " pd ", "", ""),
    ("102", "1300", "VB", "Z", ""),
    ("103", "9999", "ND", "A", ""),
    ("104", "1300", "", "C", "Normal"),
]


@pytest.fixture(autouse=False)
def fresh_caches():
    marc.clear_cache()
    oar_flags.clear_cache()
    yield
    marc.clear_cache()
    oar_flags.clear_cache()


def test_marc_all_entries_reads_the_blank_rule(fresh_caches) -> None:
    found = marc.all_entries(_marc_session(MARC_ROWS))
    assert found[("100", "1300")] == MarcEntry(CriticalityTier.CAPITAL, "K", False)
    assert found[("101", "1300")] == MarcEntry(CriticalityTier.NORMAL, None, True)
    assert found[("102", "1300")] == MarcEntry(None, "Z", False)
    assert ("103", "9999") not in found  # a plant outside the platform's scope


def test_an_undelivered_field_is_not_loaded_not_all_normal(fresh_caches) -> None:
    """The view turns an undelivered column into NULL: every row then looks blank, which must not read as Normal."""
    rows = [("100", "1300", "ND", None, None), ("101", "1300", "VB", None, None)]
    with pytest.raises(CriticalityNotLoadedError):
        marc.all_entries(_marc_session(rows))


def test_oar_flags_use_i07s_rule(fresh_caches) -> None:
    flags = oar_flags.oar_flags(_marc_session(MARC_ROWS))
    assert flags[("100", "1300")] is True  # ND
    assert flags[("101", "1300")] is True  # PD, trimmed
    assert flags[("102", "1300")] is False  # VB: Min-Max
    assert flags[("104", "1300")] is False  # blank MRP type is not OAR
    assert ("103", "9999") not in flags


def test_is_oar_follows_i07s_own_setting(monkeypatch) -> None:
    """Retuning I07's list moves this page; I13's setting does not."""
    from app.core.config import get_settings
    from app.initiatives.i7.policy.oar import current_oar_policy

    monkeypatch.setenv("I7_OAR_MRP_TYPES", "ND")
    monkeypatch.setenv("I13_OAR_MRP_TYPES", "ND,PD,VB")
    get_settings.cache_clear()
    try:
        policy = current_oar_policy()
        assert oar_flags.is_oar(policy, "ND") is True
        assert oar_flags.is_oar(policy, "PD") is False
        assert oar_flags.is_oar(policy, "VB") is False
    finally:
        get_settings.cache_clear()
