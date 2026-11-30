"""Persisting, rebuilding and reading classifications.

The decision of what to write (``plan_sync``) is pure and tested directly. The database part runs against a
throwaway in-memory SQLite engine holding only these tables -- the app's own engine is Azure-SQL-only and
unreachable from a laptop (CLAUDE.md), so this is verified execution of the rebuild logic on SQLite, not on MSSQL.
The tables use only portable types, which is what makes that a fair stand-in; the migration itself is not run here.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.initiatives.i7 import material_classification_stage as stage
from app.models.i7_staging import StagedMaterial
from app.models.material_classification import MaterialClassification, MaterialClassificationRun
from app.shared.material_classification import CLASSIFIER_VERSION, Classifier, classify_material
from app.shared.material_classification import store
from app.shared.material_classification.store import MaterialInput, StoredKey


@pytest.fixture()
def session_factory():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for table in (MaterialClassification.__table__, MaterialClassificationRun.__table__, StagedMaterial.__table__):
        table.create(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


M = MaterialInput
A = M("0000000001", "BALL BEARING 6205", "ERSA")
B = M("0000000002", "BEARING FLANGE FILTER UCLF208", "ERSA")
C = M("0000000003", "SCRAP FILTER PLATES", "UNBW")


def rows(session):
    return {r.sap_material_number: r for r in session.scalars(select(MaterialClassification))}


# -------------------------------------------------------------------------------------- the pure plan


def test_the_hash_ignores_case_and_surrounding_space_but_not_content_or_mtart():
    h = store.description_hash("Ball Bearing 6205 ", "ERSA")
    assert h == store.description_hash("BALL BEARING 6205", "ersa")
    assert h != store.description_hash("BALL BEARING 6206", "ERSA")
    assert h != store.description_hash("BALL BEARING 6205", "HIBE")
    assert len(h) == 64


def test_plan_classifies_new_materials_and_leaves_matching_ones_alone():
    existing = {A.sap_material_number: StoredKey(store.description_hash(A.description, A.material_type), CLASSIFIER_VERSION)}
    plan = store.plan_sync(existing, [A, B])
    assert [m.sap_material_number for m in plan.to_classify] == [B.sap_material_number]
    assert plan.unchanged == 1 and plan.removed == [] and plan.reasons == {"new": 1}


def test_plan_reclassifies_a_changed_description_or_mtart():
    existing = {A.sap_material_number: StoredKey(store.description_hash(A.description, A.material_type), CLASSIFIER_VERSION)}
    changed = M(A.sap_material_number, "ROLLER BEARING 6305", "ERSA")
    other_type = M(A.sap_material_number, A.description, "ZREP")
    for material in (changed, other_type):
        plan = store.plan_sync(existing, [material])
        assert plan.to_classify == [material] and plan.reasons == {"description_changed": 1}


def test_plan_reclassifies_rows_written_by_another_classifier_version():
    existing = {A.sap_material_number: StoredKey(store.description_hash(A.description, A.material_type), "rules0/old")}
    plan = store.plan_sync(existing, [A])
    assert plan.to_classify == [A] and plan.reasons == {"classifier_changed": 1}


def test_plan_removes_rows_for_materials_that_no_longer_exist_and_ignores_duplicates():
    existing = {"GONE": StoredKey("x", CLASSIFIER_VERSION)}
    plan = store.plan_sync(existing, [A, A])
    assert plan.removed == ["GONE"] and len(plan.to_classify) == 1


def test_axes_round_trip_through_their_stored_form():
    axes = (("light.form", "flood"), ("light.technology", "led"))
    assert store.parse_axes(store.serialise_axes(axes)) == axes
    assert store.serialise_axes(()) is None and store.parse_axes(None) == () and store.parse_axes("junk") == ()


# ------------------------------------------------------------------------------------------------ rows


def test_a_high_row_stores_its_category_axes_and_evidence():
    row = store.classify_inputs([A], now=datetime(2026, 11, 30, tzinfo=timezone.utc))[0][0]
    assert (row["category"], row["subcategory"], row["confidence"]) == ("bearing", "Ball Bearing", "HIGH")
    assert row["axes"] == "bearing.element=ball" and row["classifier_version"] == CLASSIFIER_VERSION
    assert row["evidence"] and row["review_status"] == "UNREVIEWED" and row["item_class"] == "SPARE_COMPONENT"


def test_a_low_row_never_stores_a_category():
    (low,), _ = store.classify_inputs([B])
    assert low["category"] is None and low["axes"] is None and low["confidence"] == "LOW"
    assert low["ambiguous"] and low["competing_categories"] == "bearing, flange, filter"


def test_a_classifier_that_raises_stores_a_low_error_row_not_a_guess():
    class Boom(Classifier):
        def classify(self, description, **kwargs):
            raise RuntimeError("rule exploded")

    rows_, errors = store.classify_inputs([A, B], Boom())
    assert errors == 2
    for row in rows_:
        assert row["confidence"] == "LOW" and row["reason"] == store.ERROR_REASON and row["category"] is None
        assert "rule exploded" in row["evidence"]


# ------------------------------------------------------------------------------------ the rebuild (SQLite)


def test_first_sync_writes_every_material_and_a_second_changes_nothing(session_factory):
    with session_factory() as session:
        first = store.sync(session, [A, B, C])
        session.commit()
        assert (first.materials_seen, first.classified, first.unchanged, first.removed) == (3, 3, 0, 0)
        assert (first.high, first.medium, first.low) == (1, 0, 2)
        stored = rows(session)
        assert stored[A.sap_material_number].category == "bearing" and stored[B.sap_material_number].category is None
        stamps = {k: v.classified_at for k, v in stored.items()}

        second = store.sync(session, [A, B, C])
        session.commit()
        assert (second.classified, second.unchanged, second.removed) == (0, 3, 0)  # repeatable
        assert {k: v.classified_at for k, v in rows(session).items()} == stamps


def test_a_changed_description_is_reclassified_and_nothing_else_is_touched(session_factory):
    with session_factory() as session:
        store.sync(session, [A, B])
        session.commit()
        before = {k: v.classified_at for k, v in rows(session).items()}
        again = store.sync(session, [M(A.sap_material_number, "HEX BOLT M12", "ERSA"), B])
        session.commit()
        assert again.classified == 1 and again.unchanged == 1 and again.reasons == {"description_changed": 1}
        stored = rows(session)
        assert stored[A.sap_material_number].category == "bolt"
        assert stored[B.sap_material_number].classified_at == before[B.sap_material_number]


def test_new_materials_are_classified_and_vanished_ones_removed(session_factory):
    with session_factory() as session:
        store.sync(session, [A, B])
        session.commit()
        result = store.sync(session, [B, C])
        session.commit()
        assert (result.classified, result.removed, result.unchanged) == (1, 1, 1)
        assert set(rows(session)) == {B.sap_material_number, C.sap_material_number}


def test_old_classifier_rows_are_found_by_version_and_rebuilt(session_factory):
    with session_factory() as session:
        store.sync(session, [A])
        row = session.get(MaterialClassification, A.sap_material_number)
        row.classifier_version = "rules0/old"
        session.commit()
        assert store.load_refs(session) == {}  # a consumer sees nothing from an old classifier
        result = store.sync(session, [A])
        session.commit()
        assert result.classified == 1 and result.reasons == {"classifier_changed": 1}
        assert A.sap_material_number in store.load_refs(session)


def test_a_consumer_ignores_a_classification_built_from_another_description(session_factory):
    with session_factory() as session:
        store.sync(session, [A])
        session.commit()
        refs = store.load_refs(session)
        assert store.current_ref(refs, A.sap_material_number, A.description, "ERSA").category == "bearing"
        assert store.current_ref(refs, A.sap_material_number, "SOMETHING ELSE ENTIRELY", "ERSA") is None
        assert store.current_ref(refs, "NO-SUCH-MATERIAL", "BALL BEARING 6205", "ERSA") is None


# ------------------------------------------------------------------------------------- the pipeline stage


def seed_staged(session_factory, items):
    with session_factory() as session:
        for i, (number, description, mtart) in enumerate(items, start=1):
            session.add(StagedMaterial(id=i, sap_material_number=number, description=description, material_type=mtart,
                                        source_table="MARA", staging_run_id=1))
        session.commit()


def test_the_stage_classifies_staged_materials_and_records_a_run(session_factory):
    seed_staged(session_factory, [(m.sap_material_number, m.description, m.material_type) for m in (A, B, C)])
    result = stage.run_material_classification(session_factory=session_factory)
    assert result.status == "succeeded" and result.run_status == "succeeded" and result.error is None
    assert (result.materials, result.classified, result.high, result.low) == (3, 3, 1, 2)
    with session_factory() as session:
        run = session.get(MaterialClassificationRun, result.run_id)
        assert run.status == "succeeded" and run.classified == 3 and run.classifier_version == CLASSIFIER_VERSION
        assert run.finished_at is not None


def test_a_second_stage_run_rewrites_nothing(session_factory):
    seed_staged(session_factory, [(A.sap_material_number, A.description, "ERSA")])
    stage.run_material_classification(session_factory=session_factory)
    again = stage.run_material_classification(session_factory=session_factory)
    assert (again.classified, again.unchanged) == (0, 1)


def test_the_stage_never_fails_the_pipeline_and_records_why(session_factory):
    class Boom(Classifier):
        def classify(self, description, **kwargs):
            raise RuntimeError("rule exploded")

    seed_staged(session_factory, [(A.sap_material_number, A.description, "ERSA")])
    result = stage.run_material_classification(session_factory=session_factory, classifier=Boom())
    # a classifier that raises is absorbed per material: LOW error rows, counted, no category
    assert result.status == "succeeded" and result.errors == 1
    with session_factory() as session:
        row = session.get(MaterialClassification, A.sap_material_number)
        assert row.category is None and row.reason == store.ERROR_REASON


def test_a_database_failure_in_the_stage_is_recorded_not_raised(session_factory):
    seed_staged(session_factory, [(A.sap_material_number, A.description, "ERSA")])
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:  # the second session is the one that loads and syncs
            raise ConnectionError("database went away")
        return session_factory()

    result = stage.run_material_classification(session_factory=flaky)
    assert result.status == "succeeded"  # the PIPELINE is never failed by this stage
    assert result.run_status == "failed" and "database went away" in result.error
    with session_factory() as session:
        run = session.get(MaterialClassificationRun, result.run_id)
        assert run.status == "failed" and "database went away" in run.error
        assert session.scalar(select(MaterialClassification.sap_material_number)) is None  # no half-written guess


def test_classify_material_is_what_the_store_uses():
    assert store.classify_inputs([A])[0][0]["category"] == classify_material(A.description, material_type="ERSA").category
