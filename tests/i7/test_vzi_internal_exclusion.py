"""I7 leaves VZI's internal materials out (VZI_INTERNAL_EXCLUDED_MATERIALS).

Three places: the feature build (the gate every later stage reads from, which also removes a row stored before the
exclusion), the stockout-risk usage table, and the recommendation reads (a row written before the exclusion is hidden).
Run on in-memory SQLite; the real database is not needed.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import MetaData, create_engine, delete, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.i7.recommendations import _latest_only, _listed_in_app
from app.core.config import get_settings
from app.initiatives.i7.stockout_risk import history
from app.models.i7_features import MaterialFeature
from app.models.i7_recommendation import Recommendation
from app.models.i7_stockout_risk import StockoutRiskInput
from app.shared.material_scope.vzi_internal import vzi_internal_condition


@pytest.fixture(autouse=True)
def listed(monkeypatch):
    monkeypatch.setattr(get_settings(), "vzi_internal_excluded_materials", "1300:2000000000,1500:9000000450")


def _session(*models):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in models:
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    return Session(engine)


def _required(material: str, plant: str) -> dict:
    """A feature row with every NOT NULL column without a default filled from its type."""
    values: dict = {}
    for column in MaterialFeature.__table__.columns:
        if column.nullable or column.primary_key or column.default is not None or column.server_default is not None:
            continue
        kind = column.type.python_type
        values[column.name] = {int: 0, float: 0.0, str: "X", bool: False, datetime: datetime.now(timezone.utc)}.get(
            kind, Decimal("0")
        )
    values.update(sap_material_number=material, sap_plant_code=plant)
    return values


def test_the_feature_build_purge_removes_only_the_listed_material_plants() -> None:
    """The delete the build runs: stored feature rows for a listed pair go, in either padding; nothing else does."""
    with _session(MaterialFeature) as db:
        keys = [
            ("2000000000", "1300"),            # listed
            ("000000002000000000", "1300"),    # listed, padded
            ("2000000000", "1500"),            # same material, another plant: kept
            ("9000000450", "1500"),            # listed
            ("SPARE-1", "1300"),               # kept
        ]
        for material, plant in keys:
            db.execute(MaterialFeature.__table__.insert().values(**_required(material, plant)))
        db.flush()
        db.execute(delete(MaterialFeature).where(
            vzi_internal_condition(MaterialFeature.sap_material_number, MaterialFeature.sap_plant_code)
        ))
        left = sorted(db.execute(select(MaterialFeature.sap_material_number, MaterialFeature.sap_plant_code)).all())
        assert [tuple(r) for r in left] == [("2000000000", "1500"), ("SPARE-1", "1300")]


def test_the_stockout_input_has_no_row_for_a_listed_material(monkeypatch) -> None:
    class Facts:
        last_issue_date = date(2026, 12, 1)
        consumption = 5

    class Result:
        facts = {("2000000000", "1300"): Facts(), ("000000009000000450", "1500"): Facts(), ("SPARE-1", "1300"): Facts()}
        skipped = None

    monkeypatch.setattr(history, "aggregate_issue_history", lambda *a, **k: Result())
    monkeypatch.setattr(history, "_stream", lambda *a, **k: iter(()))
    monkeypatch.setattr(history, "_consumption_statement", lambda *a, **k: None)
    monkeypatch.setattr(history, "load_active", lambda session: type("F", (), {"window_days": 90})())
    monkeypatch.setattr(history, "resolve_anchor", lambda configured: date(2026, 12, 24))
    with _session(StockoutRiskInput) as db:
        _, written = history.build_stockout_risk_input(db, as_of=date(2026, 12, 24))
        rows = db.execute(select(StockoutRiskInput.sap_material_number)).scalars().all()
    assert written == 1 and rows == ["SPARE-1"]


def test_a_recommendation_written_before_the_exclusion_is_not_listed() -> None:
    """``_listed_in_app`` and ``_latest_only`` both leave a listed material-plant out of the SQL they build."""
    listed_sql = str(select(Recommendation.id).where(_listed_in_app()).compile(compile_kwargs={"literal_binds": True}))
    latest_sql = str(_latest_only(select(Recommendation.id)).compile(compile_kwargs={"literal_binds": True}))
    for sql in (listed_sql, latest_sql):
        assert "2000000000" in sql and "000000002000000000" in sql and "9000000450" in sql

    monkeypatch_empty = get_settings()
    monkeypatch_empty.vzi_internal_excluded_materials = ""
    try:
        sql = str(select(Recommendation.id).where(_listed_in_app()).compile(compile_kwargs={"literal_binds": True}))
        assert "2000000000" not in sql
    finally:
        monkeypatch_empty.vzi_internal_excluded_materials = "1300:2000000000,1500:9000000450"
