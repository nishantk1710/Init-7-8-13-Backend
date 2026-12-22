"""The sizing API: the detail block, the admin sizing view, the Recommendations export, and the new "eligible, no history" filter.

(The criticality-review endpoints, the pending-changes list and its export are gone: a part with no usable history is simply not
sized under the own-usage methods, and the filter finds it.)
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.i7.deps import get_session
from app.core.security import Roles
from app.initiatives.i7.reporting import recommendations_export
from app.main import create_app
from app.models.i7_approval_chain import I7ApprovalChainStep
from app.models.i7_features import DecliningDemandEvaluation, MaterialFeature
from app.models.i7_recommendation import ApprovalLedgerEntry, Recommendation
from app.models.i7_reverse import ReverseConversionRequest, ReverseRecommendation, ReverseRun
from app.models.i7_staging import StagedConsumption, StagedMaterial, StagedMaterialPlant
from tests.auth_helpers import auth_headers

BASE = "/api/v1/i7"
TABLES = (I7ApprovalChainStep, Recommendation, ApprovalLedgerEntry, StagedMaterial, StagedMaterialPlant, MaterialFeature,
          DecliningDemandEvaluation, StagedConsumption, ReverseRun, ReverseRecommendation, ReverseConversionRequest)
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
        calculation_trace="sizing_method_used=oar_statistic;usage_window_months=24;usage_issue_events=0",
    )
    values.update(overrides)
    with factory() as session:
        session.add(Recommendation(**values))
        session.commit()


# --- the detail block --------------------------------------------------------------------------------------------------


def test_the_detail_carries_the_sizing_block_for_an_own_usage_row(client, factory):
    seed(
        factory, status="READY_FOR_REVIEW", recommended_rop=Decimal(15), recommended_max_stock=Decimal(43), recommended_safety_stock=Decimal(0),
        sizing_model_type="ses", sizing_history_tier="RICH", sizing_demand_pattern="SMOOTH", sizing_lead_time_source="PLIFZ",
        sizing_review_flags="MAX_ABOVE_12M_USAGE;MODEL_DIVERGES_FROM_STATISTIC", sizing_fallback_reason="LIGHTGBM_NOT_AVAILABLE",
        lead_time_days=Decimal("30.44"),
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
    assert (sizing["history_tier"], sizing["demand_pattern"], sizing["lead_time_source"]) == ("RICH", "SMOOTH", "PLIFZ")
    assert not {"action", "values_source", "insurance_min_rop", "criticality_review", "donor_reference", "review_roles"} & set(sizing)
    assert sizing["reason"].startswith("Forecast about 9.2 units a month (SES, from 12 months of usage). The reorder point covers 95%")
    assert "A simpler method answered (LIGHTGBM_NOT_AVAILABLE)" in sizing["reason"]
    labels = {kv["label"]: kv["value"] for kv in sizing["key_values"]}
    assert labels["Forecast per month"] == "9.226542" and labels["Variability cover (inside the ROP)"] == "5.441" and labels["Statistical ROP (for comparison)"] == "13"
    shadow = {s["method"]: s for s in sizing["shadow"]}
    assert (shadow["oar_statistic"]["rop"], shadow["oar_statistic"]["max_stock"]) == (13, 36) and shadow["similarity"]["rop"] == 12


def test_the_statistic_reason_reads_as_the_spec_example(client, factory):
    seed(factory, status="READY_FOR_REVIEW", recommended_rop=Decimal(1), recommended_max_stock=Decimal(2),
         sizing_demand_pattern="INTERMITTENT", lead_time_days=Decimal(31), sizing_history_tier="SPARSE",
         calculation_trace="usage_window_months=24;usage_issue_events=7;service_level=0.98")
    reason = client.get(f"{BASE}/recommendations/REC-OAR-1").json()["sizing"]["reason"]
    assert reason == "Based on this material's own usage: 7 issues over 24 months (intermittent), 31-day lead time, 98% service level."


def test_an_old_similarity_row_reads_as_similarity_with_its_donors_and_a_stock_item_has_no_block(client, factory):
    seed(factory, recommendation_id="REC-OLD", material="A", sizing_method_requested=None, sizing_method_used=None,
         sizing_history_tier=None, calculation_trace=None, oar_run_id=3)
    seed(factory, recommendation_id="REC-STD", material="B", is_oar=False, sizing_method_requested=None, sizing_method_used=None,
         conversion_eligibility=None)
    old = client.get(f"{BASE}/recommendations/REC-OLD").json()
    assert old["sizing"]["method_used"] == "similarity" and old["sizing"]["show_donors"] is True
    assert old["sizing"]["reason"] is None and old["sizing"]["key_values"] == [] and old["sizing_method_used"] is None
    assert client.get(f"{BASE}/recommendations/REC-STD").json()["sizing"] is None


def test_the_list_items_carry_the_method_and_the_flags_and_no_review_fields(client, factory):
    seed(factory, sizing_review_flags="MAX_ABOVE_12M_USAGE;MODEL_DIVERGES_FROM_STATISTIC")
    item = client.get(f"{BASE}/recommendations").json()["items"][0]
    assert (item["sizing_method_used"], item["sizing_review_flags"]) == ("oar_statistic", ["MAX_ABOVE_12M_USAGE", "MODEL_DIVERGES_FROM_STATISTIC"])
    assert not {"sizing_action", "criticality_review_choice", "values_source"} & set(item)


# --- the admin view ----------------------------------------------------------------------------------------------------


def test_only_an_admin_sees_the_active_method(auth_enabled, client):
    assert client.get(f"{BASE}/sizing-method", headers=auth_headers(roles=[Roles.INVENTORY_CONTROLLER_APPROVER])).status_code == 403
    assert client.get(f"{BASE}/sizing-method", headers=auth_headers(roles=[Roles.VIEWER])).status_code == 403
    admin = client.get(f"{BASE}/sizing-method", headers=auth_headers(roles=[Roles.ADMIN]))
    assert admin.status_code == 200
    assert admin.json() == {"method": "similarity", "model_type": "auto", "shadow": True, "lightgbm_enabled": False, "order_cycle_months": 3}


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


# --- the Recommendations export ----------------------------------------------------------------------------------------


def test_the_oar_export_has_the_sizing_columns_after_the_existing_ones(client, factory):
    seed(factory, status="READY_FOR_REVIEW", recommended_rop=Decimal(5), recommended_max_stock=Decimal(9), 
         sizing_model_type="sba", sizing_method_used="oar_model", sizing_method_requested="oar_model", sizing_history_tier="SPARSE",
         sizing_demand_pattern="INTERMITTENT", sizing_lead_time_source="PLIFZ", sizing_review_flags="MAX_ABOVE_12M_USAGE;MODEL_DIVERGES_FROM_STATISTIC",
         sizing_fallback_reason="LIGHTGBM_NOT_AVAILABLE")
    seed(factory, recommendation_id="REC-STD", material="9", is_oar=False, sizing_method_requested=None, sizing_method_used=None,
         conversion_eligibility=None, recommended_rop=Decimal(1))
    response = client.get(f"{BASE}/recommendations/export?type=oar")
    sheet = load_workbook(BytesIO(response.content)).active
    header = [c.value for c in sheet[1]]
    assert header == list(recommendations_export.OAR_COLUMNS)
    assert header[-8:] == list(recommendations_export.SIZING_COLUMNS)
    assert header[:-8] == list(recommendations_export.CONVERSION_COLUMNS)  # the existing columns keep their place and order
    row = dict(zip(header, [c.value for c in next(sheet.iter_rows(min_row=2))]))
    assert row["Sizing Method"] == "Own usage (model)" and row["Sizing Model"] == "SBA" and row["Sizing Fallback"] == "LIGHTGBM_NOT_AVAILABLE"
    assert row["Review Flags"] == "MAX_ABOVE_12M_USAGE, MODEL_DIVERGES_FROM_STATISTIC" and row["History Tier"] == "SPARSE"
    assert "Criticality Review" not in header and "Values Source" not in header


def test_the_stock_item_export_is_unchanged(client, factory):
    seed(factory, recommendation_id="REC-STD", material="9", is_oar=False, sizing_method_requested=None, sizing_method_used=None,
         conversion_eligibility=None, recommended_rop=Decimal(1))
    sheet = load_workbook(BytesIO(client.get(f"{BASE}/recommendations/export?type=stock_item").content)).active
    assert [c.value for c in sheet[1]] == list(recommendations_export.STOCK_ITEM_COLUMNS)


# --- the "eligible, no consumption history" filter ----------------------------------------------------------------------------


def seed_three(factory):
    seed(factory, recommendation_id="REC-A", material="A", history_status="NO_HISTORY", conversion_eligibility="ELIGIBLE")        # eligible, no history
    seed(factory, recommendation_id="REC-B", material="B", history_status="COLD_START", sizing_history_tier="TOO_NEW",
         conversion_eligibility="ELIGIBLE")                                                                                            # eligible, some history
    seed(factory, recommendation_id="REC-C", material="C", history_status="SUFFICIENT", sizing_history_tier="RICH", status="READY_FOR_REVIEW",
         recommended_rop=Decimal(5), recommended_max_stock=Decimal(9), conversion_eligibility="ELIGIBLE")                           # eligible, sized


def test_the_filter_lists_only_eligible_materials_with_no_consumption_history(client, factory):
    seed_three(factory)
    seed(factory, recommendation_id="REC-D", material="D", history_status="SUFFICIENT", sizing_history_tier="RICH", status="READY_FOR_REVIEW",
         recommended_rop=Decimal(2), recommended_max_stock=Decimal(4), conversion_eligibility="NOT_ELIGIBLE", criticality="NORMAL")

    def materials(query):
        response = client.get(f"{BASE}/recommendations?{query}")
        assert response.status_code == 200, response.text
        return {item["material"] for item in response.json()["items"]}

    assert materials("conversion_eligibility=ELIGIBLE_NO_HISTORY") == {"A"}
    assert materials("conversion_eligibility=ELIGIBLE") == {"A", "B", "C"}                     # the plain filter is unchanged
    assert materials("conversion_eligibility=NOT_ELIGIBLE") == {"D"}
    assert client.get(f"{BASE}/recommendations?conversion_eligibility=MAYBE").status_code == 422


def test_the_excel_export_honours_the_filter(client, factory):
    seed_three(factory)
    response = client.get(f"{BASE}/recommendations/export?type=oar&conversion_eligibility=ELIGIBLE_NO_HISTORY")
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content)).active
    header = [c.value for c in sheet[1]]
    rows = [dict(zip(header, [c.value for c in row])) for row in sheet.iter_rows(min_row=2)]
    assert [r[recommendations_export.MATERIAL] for r in rows] == ["A"]


def test_a_part_with_no_history_shows_as_not_evaluable_with_its_reason(client, factory):
    seed(factory, blocking_reason="INSUFFICIENT_HISTORY")
    item = client.get(f"{BASE}/recommendations").json()["items"][0]
    assert (item["status"], item["blocking_reason"]) == ("NOT_EVALUABLE", "INSUFFICIENT_HISTORY")


# --- the review endpoints are gone ---------------------------------------------------------------------------------------------


def test_the_criticality_review_endpoints_no_longer_exist(client, factory):
    seed(factory)
    assert client.post(f"{BASE}/recommendations/REC-OAR-1/criticality-review", json={"choice": "NORMAL", "comment": "x"}).status_code in (404, 405)
    assert client.get(f"{BASE}/recommendations/criticality-downgrades").status_code == 404            # read as a recommendation id now
    assert client.get(f"{BASE}/recommendations/criticality-downgrades/export").status_code == 404
