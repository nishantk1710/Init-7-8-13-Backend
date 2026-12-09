"""MRP type (MARC-DISMM) and base unit (MARA-MEINS) for the I13 lists and
exports (3 Dec 2026). ``load_all`` runs its real queries against in-memory
SQLite; ``attach_material_facts`` fills only rows that have the fields."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.shared import material_facts as facts


def _engine():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as c:
        c.execute(text("CREATE TABLE n_marc (material TEXT, plant TEXT, mrp_type TEXT)"))
        c.execute(
            text("INSERT INTO n_marc VALUES (:m, :p, :t)"),
            [
                {"m": "000000008000005632", "p": "1300", "t": "ND"},
                {"m": "8000005632", "p": "1500", "t": "PD"},
                {"m": "8000000001", "p": "1300", "t": ""},
                {"m": "8000000002", "p": "9999", "t": "ND"},  # out-of-scope plant
            ],
        )
        c.execute(text("CREATE TABLE n_mara (material TEXT, base_unit_of_measure TEXT)"))
        c.execute(
            text("INSERT INTO n_mara VALUES (:m, :u)"),
            [{"m": "8000005632", "u": "EA"}, {"m": "8000005632", "u": "KG"}, {"m": "8000000001", "u": ""}],
        )
    return engine


@pytest.fixture(autouse=True)
def _clean():
    facts.clear_cache()
    yield
    facts.clear_cache()


def test_load_all_reads_mrp_types_at_in_scope_plants_and_the_first_unit():
    mrp_types, units, complete = facts.load_all(Session(_engine()))
    assert complete
    assert mrp_types == {("8000005632", "1300"): "ND", ("8000005632", "1500"): "PD"}
    assert units == {"8000005632": "EA"}


def test_a_missing_view_is_skipped_not_raised():
    engine = create_engine("sqlite://")
    mrp_types, units, complete = facts.load_all(Session(engine))
    assert (mrp_types, units, complete) == ({}, {}, False)


def test_attach_fills_mrp_type_and_only_an_empty_unit():
    facts.set_for_tests({("8000005632", "1300"): "ND"}, {"8000005632": "EA"})
    stock = SimpleNamespace(material="000000008000005632", plant="1300", mrp_type=None, unit=None)
    own_unit = SimpleNamespace(material="8000005632", plant="1300", mrp_type=None, unit="PC")
    no_fields = SimpleNamespace(material="8000005632", plant="1300")
    unknown = SimpleNamespace(material="8000009999", plant="1300", mrp_type="stale", unit=None)

    facts.attach_material_facts([stock, own_unit, no_fields, unknown])

    assert (stock.mrp_type, stock.unit) == ("ND", "EA")
    assert (own_unit.mrp_type, own_unit.unit) == ("ND", "PC")
    assert not hasattr(no_fields, "mrp_type") and not hasattr(no_fields, "unit")
    assert (unknown.mrp_type, unknown.unit) == (None, None)


def test_the_route_decorator_fills_the_facts_on_response_models():
    from app.api.i13.deps import with_material_names
    from app.schemas.i13_act import ActExceptionResponse

    facts.set_for_tests({("8000005632", "1500"): "PD"}, {})

    @with_material_names()
    def route():
        return [SimpleNamespace(material="8000005632", plant="1500", material_description=None, mrp_type=None)]

    assert route()[0].mrp_type == "PD"
    assert "mrp_type" in ActExceptionResponse.model_fields


def test_every_i13_quantity_response_carries_the_base_unit():
    """A quantity on any I13 screen is drawn with its unit (9 Dec 2026): each
    response the screens show quantities from has a ``unit`` the route
    decorator fills from MARA-MEINS."""
    from app.api.assistant.schemas import PlanModel
    from app.schemas.i13 import (
        GrniEntryResponse,
        PlanVsIssuedRowResponse,
        ReservationLedgerEntryResponse,
        UtilisationLedgerEntryResponse,
        WatchMetricResponse,
    )

    for model in (
        ReservationLedgerEntryResponse,
        UtilisationLedgerEntryResponse,
        GrniEntryResponse,
        WatchMetricResponse,
        PlanVsIssuedRowResponse,
        PlanModel,
    ):
        assert model.model_fields["unit"].default is None, model.__name__


def test_the_route_decorator_fills_the_unit_on_a_ledger_row():
    from app.api.i13.deps import with_material_names

    facts.set_for_tests({}, {"8000005632": "EA"})

    @with_material_names()
    def route():
        return [SimpleNamespace(material="8000005632", plant="1300", material_description=None, mrp_type=None, unit=None)]

    assert route()[0].unit == "EA"
