"""Criticality read from MARC's MAABC / TMABC (``n_marc``): the seven tiers, blank = Normal, per plant."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.criticality import CriticalityNotLoadedError, CriticalityTier, FallbackCriticalitySource
from app.integrations.criticality.marc import NOT_LOADED, MarcCriticalitySource

ROWS = [
    # material, plant, MAABC, TMABC
    ("100", "1300", "A", "Critical"),
    ("101", "1300", "D", "Dormant"),
    ("102", "1300", "K", "Capital"),
    ("103", "1300", "O", "Obsolete"),
    ("104", "1300", "", ""),  # blank in SAP -> Normal
    ("105", "1300", "Z", ""),  # unrecognised code -> no tier
    ("106", "1300", "C", "Normal"),
    ("106", "1500", "B", "Impact"),  # same material, different plant
]


def _factory(columns: bool = True, rows=ROWS):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as connection:
        if columns:
            connection.execute(
                text("CREATE TABLE n_marc (material TEXT, plant TEXT, abc_indicator TEXT, abc_indicator_text TEXT)")
            )
            for row in rows:
                connection.execute(text("INSERT INTO n_marc VALUES (:m, :p, :c, :t)"), dict(zip("mpct", row)))
        else:
            connection.execute(text("CREATE TABLE n_marc (material TEXT, plant TEXT)"))
    return sessionmaker(bind=engine)


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr("app.integrations.criticality.marc.get_sessionmaker", lambda: _factory())
    return MarcCriticalitySource()


@pytest.mark.parametrize(
    "material,plant,tier",
    [
        ("100", "1300", CriticalityTier.CRITICAL),
        ("101", "1300", CriticalityTier.DORMANT),
        ("102", "1300", CriticalityTier.CAPITAL),
        ("103", "1300", CriticalityTier.OBSOLETE),
        ("104", "1300", CriticalityTier.NORMAL),
        ("106", "1300", CriticalityTier.NORMAL),
        ("106", "1500", CriticalityTier.IMPACT),
    ],
)
def test_reads_the_tier_marc_states(source, material, plant, tier) -> None:
    assert source.get(material, plant).tier is tier


def test_an_unrecognised_code_is_not_coerced(source) -> None:
    result = source.get("105", "1300")
    assert result.tier is None and "unrecognised" in (result.reason or "")


def test_a_material_marc_does_not_have_is_not_normal(source) -> None:
    result = source.get("999", "1300")
    assert result.tier is None and "not present" in (result.reason or "")


def test_a_leading_zero_material_finds_the_same_row(source) -> None:
    assert source.get("0000000101", "1300").tier is CriticalityTier.DORMANT


def test_without_a_plant_a_conflict_is_withheld_not_guessed(source) -> None:
    assert source.get("106", None).tier is None
    assert source.get("101", None).tier is CriticalityTier.DORMANT


def test_get_many_agrees_with_get(source) -> None:
    keys = [(row[0], row[1]) for row in ROWS] + [("999", "1300"), ("106", None)]
    many = source.get_many(keys)
    for key in keys:
        assert many[key].tier is source.get(*key).tier


def test_no_abc_columns_reads_as_not_loaded(monkeypatch) -> None:
    monkeypatch.setattr("app.integrations.criticality.marc.get_sessionmaker", lambda: _factory(columns=False))
    source = MarcCriticalitySource()
    assert source.get("100", "1300").reason == NOT_LOADED
    with pytest.raises(CriticalityNotLoadedError):
        source.check_connection()


def test_an_undelivered_field_is_not_loaded_not_all_normal(monkeypatch) -> None:
    """The n_marc view turns an undelivered column into NULL, so every row looks blank. That must read as
    "not loaded" (no tier), never as every material being Normal."""
    undelivered = [("100", "1300", None, None), ("101", "1500", None, None)]
    monkeypatch.setattr("app.integrations.criticality.marc.get_sessionmaker", lambda: _factory(rows=undelivered))
    source = MarcCriticalitySource()
    assert source.get("100", "1300").tier is None and source.get("100", "1300").reason == NOT_LOADED
    with pytest.raises(CriticalityNotLoadedError):
        source.check_connection()


def test_the_factory_builds_marc_alone_with_no_zmm065_fallback(monkeypatch) -> None:
    from app.core.config import Settings
    from app.core.criticality import build_criticality_source

    built = build_criticality_source(Settings(criticality_source="marc", database_url="mssql+pyodbc://x"))
    assert isinstance(built, MarcCriticalitySource)
    assert not isinstance(built, FallbackCriticalitySource)
