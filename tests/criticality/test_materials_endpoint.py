"""GET /api/criticality/materials: the Materials page's rows and stock, plus MARC's criticality."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.core.criticality import CriticalityTier
from app.core.db import get_db
from app.initiatives.i7 import criticality_list
from app.initiatives.i7.criticality_list import Entry
from app.main import create_app
from app.shared import materials_list
from app.shared.materials_list import Classification, MaterialList, MaterialStock


def _row(material, plant, stock, unit="EA", cls=Classification.NON_OAR):
    return MaterialStock(material=material, plant=plant, classification=cls, stock_on_hand=Decimal(stock), unit=unit)


ROWS = (
    _row("100", "1300", "573623", "KG"),
    _row("101", "1300", "0"),  # no MARD row reads 0 on the Materials page, so it does here
    _row("102", "1300", "11400"),
    _row("103", "1500", "5"),
    _row("104", "1500", "8"),
)
ENTRIES = {
    ("100", "1300"): Entry(CriticalityTier.CRITICAL, "A", False, oar=True),
    ("101", "1300"): Entry(CriticalityTier.DORMANT, "D", False, oar=True),
    ("102", "1300"): Entry(CriticalityTier.NORMAL, None, True, oar=False),  # blank in SAP
    ("103", "1500"): Entry(CriticalityTier.CAPITAL, "K", False, oar=False),
    ("104", "1500"): Entry(None, "Z", False, oar=False),  # unrecognised
}


@pytest.fixture
def client(monkeypatch):
    app = create_app()
    app.dependency_overrides[get_db] = lambda: iter([None])
    monkeypatch.setattr(materials_list, "current", lambda: MaterialList(rows=ROWS, loaded_at=datetime.now(UTC)))
    monkeypatch.setattr(materials_list, "descriptions", lambda rows: {r.material: f"Name {r.material}" for r in rows})
    monkeypatch.setattr(criticality_list, "entries", lambda db: ENTRIES)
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
    assert [i["stock"] for i in body["items"]][1] == "0"  # zero, as on the Materials page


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
    # The tier cards follow the OAR choice ...
    assert {t["criticality"]: t["count"] for t in body["by_tier"]} == {"CRITICAL": 1, "DORMANT": 1}
    # ... and the OAR counts follow the tier choice.
    assert _get(client, criticality="CAPITAL")["classification_counts"] == {"total": 1, "oar": 0, "non_oar": 1}
    assert _get(client, classification="NON_OAR", plant="1500")["total"] == 2


def test_an_unknown_classification_is_refused(client) -> None:
    assert client.get("/api/criticality/materials", params={"classification": "MAYBE"}).status_code == 422


def test_an_unknown_tier_is_refused(client) -> None:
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


# --- the MARC read behind the tiers ----------------------------------------------------------------------------


def _marc_session(columns=True):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as connection:
        if columns:
            connection.execute(
                text("CREATE TABLE n_marc (material TEXT, plant TEXT, abc_indicator TEXT, abc_indicator_text TEXT, mrp_type TEXT)")
            )
            for row in [
                ("100", "1300", "K", "Capital", "ND"),
                ("101", "1300", "", "", " pd "),
                ("102", "1300", "Z", "", "VB"),
                ("103", "9999", "A", "", "ND"),
                ("104", "1300", "C", "Normal", ""),
            ]:
                connection.execute(text("INSERT INTO n_marc VALUES (:m, :p, :c, :t, :d)"), dict(zip("mpctd", row)))
        else:
            connection.execute(text("CREATE TABLE n_marc (material TEXT, plant TEXT)"))
    return sessionmaker(bind=engine)()


def test_criticality_list_reads_marc_with_the_blank_rule() -> None:
    criticality_list.clear_cache()
    found = criticality_list.entries(_marc_session())
    criticality_list.clear_cache()
    assert found[("100", "1300")] == Entry(CriticalityTier.CAPITAL, "K", False, oar=True)  # ND
    assert found[("101", "1300")] == Entry(CriticalityTier.NORMAL, None, True, oar=True)  # PD, trimmed
    assert found[("102", "1300")] == Entry(None, "Z", False, oar=False)  # VB: Min-Max
    assert found[("104", "1300")].oar is False  # blank MRP type is not OAR, by I07's rule
    assert ("103", "9999") not in found  # a plant outside the platform's scope


def test_is_oar_follows_i07s_own_setting(monkeypatch) -> None:
    """Retuning I07's list moves this page; I13's setting does not."""
    from app.core.config import get_settings
    from app.initiatives.i7.policy.oar import current_oar_policy

    monkeypatch.setenv("I7_OAR_MRP_TYPES", "ND")
    monkeypatch.setenv("I13_OAR_MRP_TYPES", "ND,PD,VB")
    get_settings.cache_clear()
    try:
        policy = current_oar_policy()
        assert criticality_list.is_oar(policy, "ND") is True
        assert criticality_list.is_oar(policy, "PD") is False
        assert criticality_list.is_oar(policy, "VB") is False
    finally:
        get_settings.cache_clear()


def test_criticality_list_without_the_abc_columns_is_not_loaded() -> None:
    criticality_list.clear_cache()
    with pytest.raises(criticality_list.CriticalityNotLoaded):
        criticality_list.entries(_marc_session(columns=False))
    criticality_list.clear_cache()
