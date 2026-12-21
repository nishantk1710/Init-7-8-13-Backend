"""Phase 6 API: the criticality-review endpoint, the detail block, the admin sizing view, the pending downgrades and the export."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import MetaData, create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i7.deps import get_session
from app.core.security import Roles
from app.initiatives.i7.reporting import criticality_downgrades, recommendations_export
from app.main import create_app
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation, MaterialFeature
from app.models.i7_recommendation import ApprovalLedgerEntry, CriticalityReviewDecision, Recommendation
from app.models.i7_reverse import ReverseConversionRequest, ReverseRecommendation, ReverseRun
from app.models.i7_staging import StagedConsumption, StagedMaterial, StagedMaterialPlant
from tests.auth_helpers import auth_headers

BASE = "/api/v1/i7"
TABLES = (I7ApprovalChainStep, Recommendation, ApprovalLedgerEntry, StagedMaterial, StagedMaterialPlant, MaterialFeature,
          DecliningDemandEvaluation, CriticalityReviewDecision, StagedConsumption, ReverseRun, ReverseRecommendation,
          ReverseConversionRequest)
NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata = MetaData()
    for model in TABLES:
        model.__table__.to_metadata(metadata).indexes.clear()
    metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture
def client(factory):
    app = create_app()

    def _session():
        with factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    yield TestClient(app)
    app.dependency_overrides.clear()


def seed(factory, recommendation_id="REC-OAR-1", material="5000080431", **overrides):
    values = dict(
        recommendation_id=recommendation_id, sap_material_number=material, sap_plant_code="1500", feature_run_id=1,
        forecast_run_id=None, inventory_run_id=None, oar_run_id=None, policy_id="p", policy_version=1, formula_version="f",
        status="NOT_EVALUABLE", impact_status="X", is_oar=True, criticality="CRITICAL", history_status="NO_HISTORY",
        conversion_eligibility="ELIGIBLE", conversion_trigger="PRODUCTION_IMPACT", current_rop=Decimal(3), current_max_stock=Decimal(8),
        generated_at=NOW, updated_at=NOW, chain_index=0, adjustment_count=0, current_version=1,
        sizing_method_requested="oar_statistic", sizing_method_used="oar_statistic", sizing_history_tier="NONE",
        sizing_action="CRITICALITY_REVIEW", insurance_min_rop=0, insurance_min_max=1,
        calculation_trace="sizing_method_used=oar_statistic;usage_window_months=24;usage_issue_events=0",
    )
    values.update(overrides)
    with factory() as session:
        session.add(Recommendation(**values))
        session.commit()


def review(client, body, recommendation_id="REC-OAR-1", **kw):
    return client.post(f"{BASE}/recommendations/{recommendation_id}/criticality-review", json=body, headers=kw.pop("headers", {"X-Actor-Id": "alice"}))


GOOD = {"actor_role": "Inventory Controller", "choice": "NORMAL", "comment": "A spare liner; nothing stops without it."}


# --- the endpoint ------------------------------------------------------------------------------------------------------


def test_normal_closes_the_row_as_a_downgrade_recommendation(client, factory):
    seed(factory)
    response = review(client, GOOD)
    assert response.status_code == 200, response.text
    assert response.json() | {"decided_at": None} == {"recommendation_id": "REC-OAR-1", "status": "DOWNGRADE_RECOMMENDED", "choice": "NORMAL",
                                                      "decided_by": "alice", "decided_at": None}
    with factory() as session:
        decision = session.scalars(select(CriticalityReviewDecision)).one()
        assert (decision.choice, decision.decided_by, decision.comment, decision.criticality, decision.history_tier) == (
            "NORMAL", "alice", "A spare liner; nothing stops without it.", "CRITICAL", "NONE")


def test_the_insurance_minimum_makes_the_row_submittable_and_says_it_was_not_sized(client, factory):
    seed(factory)
    assert review(client, {**GOOD, "choice": "INSURANCE_MINIMUM", "comment": "It stops the mill."}).status_code == 200
    detail = client.get(f"{BASE}/recommendations/REC-OAR-1").json()
    assert detail["status"] == "READY_FOR_REVIEW" and detail["values_source"] == "INSURANCE_MINIMUM"
    assert (Decimal(str(detail["recommended"]["rop"])), Decimal(str(detail["recommended"]["max_stock"]))) == (0, 1)
    assert detail["sizing"]["criticality_review"]["choice"] == "INSURANCE_MINIMUM"
    assert detail["sizing"]["criticality_review"]["comment"] == "It stops the mill."
    assert "not sized" in detail["sizing"]["reason"]
    assert client.post(f"{BASE}/recommendations/REC-OAR-1/submit", json={}, headers={"X-Actor-Id": "alice"}).status_code == 200


@pytest.mark.parametrize("body", [
    {**GOOD, "comment": ""}, {**GOOD, "comment": "   "}, {k: v for k, v in GOOD.items() if k != "comment"},
    {**GOOD, "choice": "KEEP"}, {**GOOD, "choice": None}, {k: v for k, v in GOOD.items() if k != "choice"},
    {**GOOD, "actor_role": "Nobody"},
])
def test_a_missing_comment_or_choice_is_refused_before_anything_changes(client, factory, body):
    seed(factory)
    assert review(client, body).status_code == 422
    with factory() as session:
        assert session.scalars(select(Recommendation)).one().status == "NOT_EVALUABLE"
        assert session.scalars(select(CriticalityReviewDecision)).all() == []


def test_a_row_that_is_not_waiting_for_a_review_is_a_conflict(client, factory):
    seed(factory, sizing_action=None)
    response = review(client, GOOD)
    assert response.status_code == 409 and response.json()["error"]["code"] == "INVALID_CRITICALITY_REVIEW"
    assert review(client, GOOD, recommendation_id="REC-NOPE").status_code == 404


def test_a_choice_cannot_be_made_twice(client, factory):
    seed(factory)
    assert review(client, GOOD).status_code == 200
    assert review(client, GOOD).status_code == 409


def test_only_the_roles_the_policy_allows_may_answer(client, factory):
    seed(factory)
    for role in ("Warehouse Supervisor", "Plant Head", "Commercial Head", "End User"):
        response = review(client, {**GOOD, "actor_role": role})
        assert response.status_code == 403 and response.json()["error"]["code"] == "ROLE_NOT_ALLOWED", role
        assert response.json()["error"]["details"]["allowed_roles"] == ["Inventory Controller", "Engineering Head"]
    with factory() as session:
        assert session.scalars(select(Recommendation)).one().status == "NOT_EVALUABLE"
    assert review(client, {**GOOD, "actor_role": "Engineering Head"}).status_code == 200  # the second default role


def test_the_allowed_roles_are_a_setting(client, factory, monkeypatch):
    from app.core.config import get_settings

    seed(factory)
    monkeypatch.setenv("I7_OAR_CRITICALITY_REVIEW_ROLES", "Plant Head")
    get_settings.cache_clear()
    try:
        assert review(client, GOOD).status_code == 403  # Inventory Controller no longer allowed
        assert review(client, {**GOOD, "actor_role": "Plant Head"}).status_code == 200
        detail = client.get(f"{BASE}/recommendations/REC-OAR-1").json()
        assert detail["sizing"]["review_roles"] == ["Plant Head"]
    finally:
        get_settings.cache_clear()


def test_the_detail_lists_the_roles_that_may_decide(client, factory):
    seed(factory)
    assert client.get(f"{BASE}/recommendations/REC-OAR-1").json()["sizing"]["review_roles"] == ["Inventory Controller", "Engineering Head"]


def test_an_unknown_role_name_in_the_setting_is_refused():
    from app.initiatives.i7.policy.thresholds import OarSizingPolicy
    import pytest as _pytest

    with _pytest.raises(Exception, match="criticality_review_roles"):
        OarSizingPolicy(criticality_review_roles=("Inventory Controller", "Wizard"))
    with _pytest.raises(Exception):
        OarSizingPolicy(criticality_review_roles=())


def test_a_caller_must_hold_the_role_they_claim(auth_enabled, client, factory):
    seed(factory)
    held = review(client, GOOD, headers=auth_headers(roles=[Roles.ENGINEERING_HEAD]))
    assert held.status_code == 403 and held.json()["error"]["code"] == "ROLE_NOT_HELD"
    nobody = review(client, GOOD, headers=auth_headers(roles=[Roles.VIEWER]))
    assert nobody.status_code == 403
    allowed = review(client, GOOD, headers=auth_headers(roles=[Roles.INVENTORY_CONTROLLER_APPROVER]))
    assert allowed.status_code == 200, allowed.text


# --- the detail block --------------------------------------------------------------------------------------------------


def test_the_detail_carries_the_sizing_block_for_an_own_usage_row(client, factory):
    seed(
        factory, status="READY_FOR_REVIEW", recommended_rop=Decimal(15), recommended_max_stock=Decimal(43), recommended_safety_stock=Decimal(0),
        values_source="SIZED", sizing_model_type="ses", sizing_history_tier="RICH", sizing_demand_pattern="SMOOTH", sizing_lead_time_source="PLIFZ",
        sizing_action=None, sizing_review_flags="MAX_ABOVE_12M_USAGE;MODEL_DIVERGES_FROM_STATISTIC", sizing_fallback_reason="LIGHTGBM_NOT_AVAILABLE",
        lead_time_days=Decimal("30.44"), insurance_min_rop=None, insurance_min_max=None,
        calculation_trace=("sizing_method_used=oar_model;usage_window_months=12;usage_issue_events=12;usage_demand_months=12;service_level=0.95;"
                           "forecast_monthly=9.226542;alpha=0.3;sigma_e=1.811347;variability_cover=5.441;path=MODEL_FORECAST;statistic_rop=13;"
                           "shadow_oar_statistic_status=SIZED;shadow_oar_statistic_rop=13;shadow_oar_statistic_max=36;"
                           "shadow_similarity_status=SUCCESS;shadow_similarity_rop=12;shadow_similarity_max=30;shadow_similarity_oar_run=7"),
        sizing_method_used="oar_model", sizing_method_requested="oar_model",
    )
    sizing = client.get(f"{BASE}/recommendations/REC-OAR-1").json()["sizing"]
    assert (sizing["method_requested"], sizing["method_used"], sizing["model_type"]) == ("oar_model", "oar_model", "ses")
    assert sizing["fallback_chain"] == ["LIGHTGBM_NOT_AVAILABLE"] and sizing["show_donors"] is False
    assert sizing["review_flags"] == ["MAX_ABOVE_12M_USAGE", "MODEL_DIVERGES_FROM_STATISTIC"]
    assert (sizing["history_tier"], sizing["demand_pattern"], sizing["lead_time_source"], sizing["values_source"]) == ("RICH", "SMOOTH", "PLIFZ", "SIZED")
    assert sizing["reason"].startswith("Forecast about 9.2 units a month (SES, from 12 months of usage). The reorder point covers 95%")
    assert "A simpler method answered (LIGHTGBM_NOT_AVAILABLE)" in sizing["reason"]
    labels = {kv["label"]: kv["value"] for kv in sizing["key_values"]}
    assert labels["Forecast per month"] == "9.226542" and labels["Variability cover (inside the ROP)"] == "5.441" and labels["Statistical ROP (for comparison)"] == "13"
    shadow = {s["method"]: s for s in sizing["shadow"]}
    assert (shadow["oar_statistic"]["rop"], shadow["oar_statistic"]["max_stock"]) == (13, 36) and shadow["similarity"]["rop"] == 12
    assert sizing["donor_reference"] is None


def test_the_statistic_reason_reads_as_the_spec_example(client, factory):
    seed(factory, status="READY_FOR_REVIEW", recommended_rop=Decimal(1), recommended_max_stock=Decimal(2), values_source="SIZED",
         sizing_demand_pattern="INTERMITTENT", sizing_action=None, lead_time_days=Decimal(31), sizing_history_tier="SPARSE",
         calculation_trace="usage_window_months=24;usage_issue_events=7;service_level=0.98")
    reason = client.get(f"{BASE}/recommendations/REC-OAR-1").json()["sizing"]["reason"]
    assert reason == "Based on this material's own usage: 7 issues over 24 months (intermittent), 31-day lead time, 98% service level."


def test_an_old_similarity_row_reads_as_similarity_with_its_donors_and_a_stock_item_has_no_block(client, factory):
    seed(factory, recommendation_id="REC-OLD", material="A", sizing_method_requested=None, sizing_method_used=None, sizing_action=None,
         sizing_history_tier=None, insurance_min_rop=None, insurance_min_max=None, calculation_trace=None, oar_run_id=3)
    seed(factory, recommendation_id="REC-STD", material="B", is_oar=False, sizing_method_requested=None, sizing_method_used=None,
         sizing_action=None, insurance_min_rop=None, insurance_min_max=None, conversion_eligibility=None)
    old = client.get(f"{BASE}/recommendations/REC-OLD").json()
    assert old["sizing"]["method_used"] == "similarity" and old["sizing"]["show_donors"] is True
    assert old["sizing"]["reason"] is None and old["sizing"]["key_values"] == [] and old["sizing_method_used"] is None
    assert client.get(f"{BASE}/recommendations/REC-STD").json()["sizing"] is None


def test_the_donor_reference_is_shown_only_as_a_labelled_reference(client, factory):
    seed(factory, calculation_trace="donor_reference=From similar materials, not this material's usage;donor_reference_rop=12;donor_reference_max=30")
    ref = client.get(f"{BASE}/recommendations/REC-OAR-1").json()["sizing"]["donor_reference"]
    assert ref == {"rop": 12.0, "max_stock": 30.0, "label": "From similar materials, not this material's usage"}


def test_the_list_items_carry_the_flags_and_the_action(client, factory):
    seed(factory, sizing_review_flags="CRITICALITY_REVIEW")
    item = client.get(f"{BASE}/recommendations").json()["items"][0]
    assert (item["sizing_method_used"], item["sizing_action"], item["sizing_review_flags"], item["criticality_review_choice"], item["values_source"]) == (
        "oar_statistic", "CRITICALITY_REVIEW", ["CRITICALITY_REVIEW"], None, None)


# --- the admin view ----------------------------------------------------------------------------------------------------


def test_only_an_admin_sees_the_active_method(auth_enabled, client):
    assert client.get(f"{BASE}/sizing-method", headers=auth_headers(roles=[Roles.INVENTORY_CONTROLLER_APPROVER])).status_code == 403
    assert client.get(f"{BASE}/sizing-method", headers=auth_headers(roles=[Roles.VIEWER])).status_code == 403
    admin = client.get(f"{BASE}/sizing-method", headers=auth_headers(roles=[Roles.ADMIN]))
    assert admin.status_code == 200
    assert admin.json() == {"method": "similarity", "model_type": "auto", "shadow": True, "lightgbm_enabled": False,
                            "donor_fallback_enabled": False, "order_cycle_months": 3, "insurance_min_rop": 0, "insurance_min_max": 1}


def test_the_active_method_follows_the_settings(auth_enabled, client, monkeypatch):
    monkeypatch.setenv("I7_OAR_SIZING_METHOD", "oar_model")
    monkeypatch.setenv("I7_OAR_SIZING_SHADOW", "false")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        body = client.get(f"{BASE}/sizing-method", headers=auth_headers(roles=[Roles.ADMIN])).json()
        assert (body["method"], body["shadow"]) == ("oar_model", False)
    finally:
        get_settings.cache_clear()


# --- the pending criticality changes -----------------------------------------------------------------------------------


def decide_normal(client, factory, recommendation_id, material, comment="Not a stopper."):
    seed(factory, recommendation_id=recommendation_id, material=material, calculation_trace="usage_window_months=24;usage_issue_events=0")
    assert review(client, {**GOOD, "comment": comment}, recommendation_id=recommendation_id).status_code == 200


def test_the_pending_changes_list_and_export_show_only_active_normal_decisions(client, factory):
    decide_normal(client, factory, "REC-A", "5000000001", "Spare liner.")
    decide_normal(client, factory, "REC-B", "5000000002")
    seed(factory, recommendation_id="REC-C", material="5000000003")
    assert review(client, {**GOOD, "choice": "INSURANCE_MINIMUM", "comment": "stopper"}, recommendation_id="REC-C").status_code == 200  # not a downgrade
    with factory() as session:  # B's criticality has since changed in ZMM065: the next run superseded its decision
        decision = session.scalars(select(CriticalityReviewDecision).where(CriticalityReviewDecision.recommendation_id == "REC-B")).one()
        decision.superseded_at, decision.superseded_reason = NOW, "CRITICALITY_CHANGED"
        session.commit()

    listing = client.get(f"{BASE}/recommendations/criticality-downgrades").json()
    assert listing["total"] == 1 and listing["page"] == 1
    item = listing["items"][0]
    assert (item["material"], item["plant"], item["recommended_criticality"], item["current_criticality"], item["decided_by"]) == (
        "5000000001", "1500", "NORMAL", "CRITICAL", "alice")
    assert (item["comment"], item["history_tier"], item["window_months"], item["issue_events"]) == ("Spare liner.", "NONE", 24, 0)

    response = client.get(f"{BASE}/recommendations/criticality-downgrades/export")
    assert response.status_code == 200 and "criticality-changes" in response.headers["content-disposition"]
    sheet = load_workbook(BytesIO(response.content))["Criticality changes"]
    assert [c.value for c in sheet[1]] == list(criticality_downgrades.COLUMNS)
    rows = [[c.value for c in r] for r in sheet.iter_rows(min_row=2)]
    assert len(rows) == 1 and rows[0][0] == "5000000001" and rows[0][3:5] == ["CRITICAL", "Normal"] and rows[0][7] == "Spare liner."


def test_the_list_and_the_export_say_what_they_are_as_of(client, factory):
    """Not live SAP: the date is the last pipeline run, on the list, on every row of the sheet, and on an About sheet."""
    decide_normal(client, factory, "REC-A", "5000000001")
    listing = client.get(f"{BASE}/recommendations/criticality-downgrades").json()
    assert listing["as_of"].startswith("2026-12-22")  # the newest recommendation was generated then (no pipeline-run row here)
    workbook = load_workbook(BytesIO(client.get(f"{BASE}/recommendations/criticality-downgrades/export").content))
    sheet = workbook["Criticality changes"]
    header = [c.value for c in sheet[1]]
    assert header[-1] == "As of (last pipeline run)" and sheet.cell(row=2, column=len(header)).value == "2026-12-22 00:00 UTC"
    about = workbook["About this list"]
    assert about["B1"].value == "2026-12-22 00:00 UTC" and "not live SAP" in about["B2"].value


def test_an_empty_list_still_says_when_it_was_made(client):
    assert client.get(f"{BASE}/recommendations/criticality-downgrades").json()["as_of"] is None  # nothing built yet
    workbook = load_workbook(BytesIO(client.get(f"{BASE}/recommendations/criticality-downgrades/export").content))
    assert workbook["About this list"]["B1"].value == "not known"


def test_the_list_filters_by_plant_and_pages(client, factory):
    decide_normal(client, factory, "REC-A", "5000000001")
    assert client.get(f"{BASE}/recommendations/criticality-downgrades?plant=1300").json()["total"] == 0
    assert client.get(f"{BASE}/recommendations/criticality-downgrades?plant=1500&page_size=1").json()["total"] == 1
    assert client.get(f"{BASE}/recommendations/criticality-downgrades?page=0").status_code == 422


def test_an_empty_export_is_just_the_header(client):
    sheet = load_workbook(BytesIO(client.get(f"{BASE}/recommendations/criticality-downgrades/export").content))["Criticality changes"]
    assert [c.value for c in sheet[1]] == list(criticality_downgrades.COLUMNS) and sheet.max_row == 1


def test_criticality_downgrades_is_not_read_as_a_recommendation_id(client):
    assert client.get(f"{BASE}/recommendations/criticality-downgrades").status_code == 200


# --- the Recommendations export ----------------------------------------------------------------------------------------


def test_the_oar_export_has_the_sizing_columns_after_the_existing_ones(client, factory):
    seed(factory, status="READY_FOR_REVIEW", recommended_rop=Decimal(5), recommended_max_stock=Decimal(9), values_source="SIZED",
         sizing_model_type="sba", sizing_method_used="oar_model", sizing_method_requested="oar_model", sizing_history_tier="SPARSE",
         sizing_demand_pattern="INTERMITTENT", sizing_lead_time_source="PLIFZ", sizing_review_flags="MAX_ABOVE_12M_USAGE;CRITICALITY_REVIEW",
         sizing_fallback_reason="LIGHTGBM_NOT_AVAILABLE", sizing_action="CRITICALITY_REVIEW")
    seed(factory, recommendation_id="REC-STD", material="9", is_oar=False, sizing_method_requested=None, sizing_method_used=None,
         sizing_action=None, insurance_min_rop=None, insurance_min_max=None, conversion_eligibility=None, recommended_rop=Decimal(1))
    response = client.get(f"{BASE}/recommendations/export?type=oar")
    sheet = load_workbook(BytesIO(response.content)).active
    header = [c.value for c in sheet[1]]
    assert header == list(recommendations_export.OAR_COLUMNS)
    assert header[-10:] == list(recommendations_export.SIZING_COLUMNS)
    assert header[:-10] == list(recommendations_export.CONVERSION_COLUMNS)  # the existing columns keep their place and order
    row = dict(zip(header, [c.value for c in next(sheet.iter_rows(min_row=2))]))
    assert row["Sizing Method"] == "Own usage (model)" and row["Sizing Model"] == "SBA" and row["Sizing Fallback"] == "LIGHTGBM_NOT_AVAILABLE"
    assert row["Review Flags"] == "MAX_ABOVE_12M_USAGE, CRITICALITY_REVIEW" and row["Values Source"] == "Sized" and row["History Tier"] == "SPARSE"


def test_the_stock_item_export_is_unchanged(client, factory):
    seed(factory, recommendation_id="REC-STD", material="9", is_oar=False, sizing_method_requested=None, sizing_method_used=None,
         sizing_action=None, insurance_min_rop=None, insurance_min_max=None, conversion_eligibility=None, recommended_rop=Decimal(1))
    sheet = load_workbook(BytesIO(client.get(f"{BASE}/recommendations/export?type=stock_item").content)).active
    assert [c.value for c in sheet[1]] == list(recommendations_export.STOCK_ITEM_COLUMNS)


# --- what the app's review dialog reads -------------------------------------------------------------------------------


def test_the_workflow_state_of_a_review_row_and_a_closed_row_gives_the_oar_route(client, factory):
    """The dialog picks the role it acts as from the route, so it must be there for a NOT_EVALUABLE row and a Closed one."""
    seed(factory)
    pending = client.get(f"{BASE}/recommendations/REC-OAR-1/workflow-state")
    assert pending.status_code == 200 and pending.json()["status"] == "NOT_EVALUABLE"
    assert pending.json()["route"][0] == "Inventory Controller" and pending.json()["pending_role"] is None
    assert review(client, GOOD).status_code == 200
    closed = client.get(f"{BASE}/recommendations/REC-OAR-1/workflow-state")
    assert closed.status_code == 200 and closed.json()["status"] == "DOWNGRADE_RECOMMENDED" and closed.json()["pending_role"] is None


def test_a_closed_row_can_be_listed_by_its_group_and_is_not_submittable(client, factory):
    seed(factory)
    assert review(client, GOOD).status_code == 200
    items = client.get(f"{BASE}/recommendations?status_group=Closed").json()["items"]
    assert [i["status"] for i in items] == ["DOWNGRADE_RECOMMENDED"] and items[0]["criticality_review_choice"] == "NORMAL"
    assert client.get(f"{BASE}/recommendations?status_group=Rejected").json()["items"] == []
    assert client.post(f"{BASE}/recommendations/REC-OAR-1/submit", json={}, headers={"X-Actor-Id": "alice"}).status_code == 409
    assert client.get(f"{BASE}/recommendations/export?status_group=Closed").status_code == 200


def test_the_detail_of_a_closed_row_carries_the_decision(client, factory):
    seed(factory)
    assert review(client, GOOD).status_code == 200
    detail = client.get(f"{BASE}/recommendations/REC-OAR-1").json()
    assert detail["status"] == "DOWNGRADE_RECOMMENDED" and detail["criticality_review_choice"] == "NORMAL"
    decision = detail["sizing"]["criticality_review"]
    assert (decision["choice"], decision["decided_by"], decision["comment"]) == ("NORMAL", "alice", GOOD["comment"])
    assert decision["decided_at"] is not None and detail["sizing"]["action"] == "CRITICALITY_REVIEW"
