"""Issue-line staging and MARA's creation date (Phase 1 of the OAR sizing methods).

The row-building is pure; the step itself runs against an in-memory SQLite database holding just the tables it reads
and writes, so no SAP extract and no Postgres is needed.
"""

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.initiatives.i7.adapters import ExtractIngestionPolicy, extract
from app.models.i7_staging import (
    StagedConsumption,
    StagedIssueLine,
    StagedMaterial,
    StagedMaterialPlant,
    StagingRun,
)

ISSUE = frozenset({"201", "261"})
REVERSAL = frozenset({"202", "262"})
CUTOFF = date(2025, 1, 1)
OAR = {("M1", "1300")}


def mseg(material="M1", plant="1300", posted="2026-03-04", qty="3", movement="201", reservation=None):
    return SimpleNamespace(
        material=material, plant=plant, posting_date=posted, quantity=qty, movement_type=movement, reservation=reservation
    )


def rows(lines, oar=OAR, cutoff=CUTOFF, run_id=7):
    return extract.single_issue_rows(lines, oar, cutoff, ISSUE, REVERSAL, run_id)


# --- the row builder ----------------------------------------------------------------------------------------------


def test_one_row_per_net_issue_with_its_date_and_size():
    built = rows([mseg(posted="2026-03-04", qty="3"), mseg(posted="2026-01-09", qty="5", movement="261")])
    assert [(r["posting_date"], r["net_quantity"]) for r in built] == [
        (date(2026, 1, 9), Decimal("5")), (date(2026, 3, 4), Decimal("3")),
    ]
    assert {r["staging_run_id"] for r in built} == {7} and {r["sap_plant_code"] for r in built} == {"1300"}


def test_a_reversal_removes_the_issue_it_cancels():
    built = rows([mseg(qty="3", reservation="R1"), mseg(qty="3", movement="202", posted="2026-03-10", reservation="R1")])
    assert built == []


def test_only_oar_material_plants_are_staged():
    built = rows([mseg(), mseg(material="M2"), mseg(plant="1500")])
    assert {(r["sap_material_number"], r["sap_plant_code"]) for r in built} == {("M1", "1300")}


def test_lines_before_the_cutoff_are_left_out_but_still_net_later_ones_correctly():
    built = rows([mseg(posted="2024-12-31"), mseg(posted="2025-01-01")])
    assert [r["posting_date"] for r in built] == [date(2025, 1, 1)]


@pytest.mark.parametrize(
    "bad",
    [dict(material=""), dict(plant=None), dict(posted="not-a-date"), dict(posted=None), dict(qty="x"), dict(movement=None)],
)
def test_malformed_lines_are_skipped_not_staged(bad):
    assert rows([mseg(**bad)]) == []


def test_an_unlisted_movement_type_is_not_an_issue():
    assert rows([mseg(movement="101")]) == []


def test_months_before():
    assert extract._months_before(date(2026, 7, 1), 0) == date(2026, 7, 1)
    assert extract._months_before(date(2026, 7, 1), 29) == date(2024, 2, 1)
    assert extract._months_before(date(2026, 1, 1), 1) == date(2025, 12, 1)


# --- the step -----------------------------------------------------------------------------------------------------


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (StagedConsumption, StagedMaterialPlant, StagedIssueLine):
        model.__table__.create(engine)
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE n_mseg (material TEXT, plant TEXT, posting_date TEXT, quantity TEXT, "
            "debit_credit_ind TEXT, movement_type TEXT, reservation TEXT)"
        ))
    with Session(engine) as session:
        yield session


def add_material_plant(session, material, plant, mrp_type, active=True):
    session.add(StagedMaterialPlant(
        sap_material_number=material, sap_plant_code=plant, mrp_type=mrp_type, is_active=active, source_table="n_marc",
        staging_run_id=7,
    ))


def add_line(session, material, plant, posted, qty, movement="201", reservation=None):
    session.execute(
        text("INSERT INTO n_mseg VALUES (:m, :p, :d, :q, 'S', :t, :r)"),
        {"m": material, "p": plant, "d": posted, "q": qty, "t": movement, "r": reservation},
    )


def seed(session):
    session.add(StagedConsumption(
        sap_material_number="M1", sap_plant_code="1300", period=date(2026, 7, 1), quantity=Decimal(1),
        source_table="n_mseg", staging_run_id=7,
    ))
    add_material_plant(session, "M1", "1300", "ND")  # OAR
    add_material_plant(session, "M2", "1300", "VB")  # Min-Max
    add_material_plant(session, "M3", "1300", None)  # blank is not OAR
    add_material_plant(session, "M4", "1300", "PD", active=False)  # OAR by MRP type, but inactive: not staged
    session.flush()


def run_step(session, run_id=7):
    return extract._stage_issue_lines(session, run_id, ExtractIngestionPolicy(), extract._Rejections(run_id))


def staged(session):
    return session.execute(
        select(StagedIssueLine.sap_material_number, StagedIssueLine.posting_date, StagedIssueLine.net_quantity)
        .order_by(StagedIssueLine.sap_material_number, StagedIssueLine.posting_date)
    ).all()


def test_the_step_stages_single_issues_of_oar_material_plants_only(session):
    seed(session)
    add_line(session, "M1", "1300", "2026-03-04", "3")
    add_line(session, "M1", "1300", "2026-05-02", "8", "261", "R9")
    add_line(session, "M2", "1300", "2026-03-04", "5")  # Min-Max: not staged
    add_line(session, "M3", "1300", "2026-03-04", "5")  # blank MRP type: not staged
    add_line(session, "M1", "1300", "2026-04-04", "2", "101")  # not an issue movement
    add_line(session, "M4", "1300", "2026-03-04", "5")  # inactive material-plant: not staged
    assert run_step(session) == 2
    assert [(m, d, q) for m, d, q in staged(session)] == [
        ("M1", date(2026, 3, 4), Decimal("3.000")), ("M1", date(2026, 5, 2), Decimal("8.000")),
    ]


def test_the_step_nets_reversals_and_keeps_only_the_latest_months(session):
    seed(session)
    add_line(session, "M1", "1300", "2026-03-04", "3", "201", "R1")
    add_line(session, "M1", "1300", "2026-03-20", "3", "202", "R1")  # cancels it
    add_line(session, "M1", "1300", "2023-01-10", "9")  # older than 30 months before July 2026
    add_line(session, "M1", "1300", "2024-02-10", "4")  # exactly inside (cutoff 2024-02-01)
    assert run_step(session) == 1
    assert staged(session) == [("M1", date(2024, 2, 10), Decimal("4.000"))]


def test_the_step_rebuilds_the_table_each_run(session):
    seed(session)
    add_line(session, "M1", "1300", "2026-03-04", "3")
    assert run_step(session) == 1
    assert run_step(session, run_id=7) == 1  # a second run does not double the rows
    assert len(staged(session)) == 1
    session.execute(text("DELETE FROM n_mseg"))
    assert run_step(session) == 0 and staged(session) == []


def test_the_step_writes_nothing_without_staged_consumption_or_oar_material_plants(session):
    add_line(session, "M1", "1300", "2026-03-04", "3")
    assert run_step(session) == 0  # nothing staged to anchor the window on
    session.add(StagedConsumption(sap_material_number="M2", sap_plant_code="1300", period=date(2026, 7, 1),
                                  quantity=Decimal(1), source_table="n_mseg", staging_run_id=7))
    add_material_plant(session, "M2", "1300", "VB")
    session.flush()
    assert run_step(session) == 0  # no OAR material-plant


def test_the_step_is_anchored_on_this_runs_consumption(session):
    seed(session)
    add_line(session, "M1", "1300", "2026-03-04", "3")
    assert run_step(session, run_id=99) == 0  # run 99 staged no consumption


# --- registration -------------------------------------------------------------------------------------------------


def test_the_step_is_registered_with_a_saved_count_column_and_a_result_field():
    labels = {label: (attribute, column) for label, attribute, column, _ in extract._STEPS}
    assert labels["issue lines"] == ("issue_lines", "issue_lines_staged")
    assert extract._STEPS[-1][0] == "issue lines"  # after consumption and the material-plants it reads
    assert hasattr(extract.StagingResult(), "issue_lines")
    assert hasattr(StagingRun, "issue_lines_staged")


# --- MARA creation date -------------------------------------------------------------------------------------------


def test_the_material_read_carries_created_on_only_in_the_variant_that_asks_for_it():
    assert "created_on" not in extract._MATERIAL_SQL
    assert "a.created_on" in extract._MATERIAL_SQL_WITH_CREATED_ON
    assert extract._MATERIAL_SQL_WITH_CREATED_ON.count("FROM n_mara a") == 1


def test_ersda_is_used_only_when_raw_mara_carries_it(monkeypatch):
    from app.shared import sap_normalise

    with_ersda = [r.source for r in sap_normalise.resolve("mara", ["matnr", "ersda"]) if r.label == "created_on"]
    assert with_ersda and with_ersda[0] is not None
    monkeypatch.setattr(extract, "_columns", lambda session, table: ["matnr", "ersda", "mtart"])
    assert extract._mara_created_on_available(None) is True
    monkeypatch.setattr(extract, "_columns", lambda session, table: ["matnr", "mtart"])
    assert extract._mara_created_on_available(None) is False
    monkeypatch.setattr(extract, "_columns", lambda session, table: None)
    assert extract._mara_created_on_available(None) is False


def test_the_staged_material_has_a_creation_date_column():
    assert "created_on" in StagedMaterial.__table__.columns


# --- the migration ------------------------------------------------------------------------------------------------


def migration_module():
    import importlib.util

    path = next(Path(__file__).resolve().parents[2].glob("alembic/versions/c9e4b27a6d51_*.py"))
    spec = importlib.util.spec_from_file_location("migration_c9e4b27a6d51", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migration_adds_exactly_the_model_columns():
    from app.models.i7_features import MaterialFeature

    module = migration_module()
    model = {c.name: c for c in MaterialFeature.__table__.columns if c.name.startswith("oar_")} 
    added = {name for name, _ in module.FEATURE_COLUMNS}
    assert added == {n for n in model if n not in {"oar_scope", "oar_reason", "oar_rollup_status"}}
    for name, column_type in module.FEATURE_COLUMNS:
        assert model[name].nullable, name  # existing rows keep NULL until the next build
        assert type(model[name].type) is type(column_type), name


def test_the_migration_follows_its_parent_and_the_tree_has_one_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    script = ScriptDirectory.from_config(config)
    assert script.get_revision("c9e4b27a6d51").down_revision == "a7d2f1b64c09"
    (head,) = script.get_heads()  # one head; later migrations may sit on top of this one
    assert "c9e4b27a6d51" in [revision.revision for revision in script.iterate_revisions(head, "base")]


def test_the_issue_line_table_has_the_indexes_the_queries_need():
    names = {index.name: [c.name for c in index.columns] for index in StagedIssueLine.__table__.indexes}
    assert names["ix_i7_staged_issue_line_series"] == ["sap_material_number", "sap_plant_code", "posting_date"]
    assert any(columns == ["staging_run_id"] for columns in names.values())
