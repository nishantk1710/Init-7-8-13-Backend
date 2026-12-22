"""With the default method (``similarity``) the OAR recommendation rows are what they were before the sizing methods existed.

``fixtures/oar_similarity_rows.json`` was captured from ``builder.build_oar_recommendation`` / ``deferred_recommendation`` and
``service._to_row`` BEFORE Phase 5 (48 rows: 16 saved input rows under three policies). Every column the row had then must be
the same now, except what the 2026-12-22 eligibility change moves on purpose (usage AND criticality; the formula version gains
``a`` after the base version; ``fixtures`` were regenerated then, 9 verdicts and the two rows that depended on them changed) -- and the only additions are the new
``sizing_*`` columns, which say ``similarity`` for an OAR row.
"""

import json
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.criticality import CriticalityTier
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy, SafetyStockPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy
from app.initiatives.i7.recommendations import builder, rationale, service

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "oar_similarity_rows.json").read_text())
CASES = FIXTURE["cases"]
NUMERIC = {
    "best_similarity", "oar_safety_stock", "oar_rop", "oar_max_stock", "current_safety_stock", "current_reorder_point",
    "current_maximum_stock", "unit_price", "lead_time_days", "total_demand", "mean_demand_all_periods", "std_dev_demand_all_periods",
}
NEW_COLUMNS = {
    "sizing_method_requested", "sizing_method_used", "sizing_model_type", "sizing_model_version", "sizing_fallback_reason",
    "sizing_history_tier", "sizing_demand_pattern", "sizing_lead_time_source", "sizing_review_flags",
}


def policies():
    matrix = tuple((ServiceLevelKey(criticality=t, circuit=None), 0.9) for t in CriticalityTier)
    return {
        "default policy (gate on, SS on, no service level)": PolicyDocument(),
        "deployed-like (SS off, service level signed)": PolicyDocument(
            safety_stock=SafetyStockPolicy(stock_item_enabled=False, oar_enabled=False),
            service_level=ServiceLevelPolicy(matrix=matrix),
        ),
        "gate off": PolicyDocument(oar_require_sufficient_history=False),
    }


def clean(value):
    if isinstance(value, Decimal):
        return {"__d": str(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    return value


def rebuild(case, policy):
    row = SimpleNamespace(**{k: (Decimal(v) if k in NUMERIC and v is not None else v) for k, v in case["input"].items()})
    built = builder.deferred_recommendation(row, policy) if case["kind"] == "deferred" else builder.build_oar_recommendation(row, policy)
    result = rationale.RationaleResult(text="fixed rationale", source="DETERMINISTIC_FALLBACK")
    return {k: clean(v) for k, v in service._to_row(built, result, policy).items()}


@pytest.mark.parametrize("case", CASES, ids=[f"{c['policy'][:12]} | {c['case']}" for c in CASES])
def test_a_similarity_row_is_what_it_was_before_the_sizing_methods(case):
    policy = policies()[case["policy"]]
    assert policy.oar_sizing.method == "similarity"
    now = rebuild(case, policy)
    before = case["row"]
    changed = {k: (before[k], now[k]) for k in before if before[k] != now[k]}
    assert changed == {}, changed
    assert set(now) - set(before) == NEW_COLUMNS


@pytest.mark.parametrize("case", CASES[:16], ids=[c["case"] for c in CASES[:16]])
def test_the_only_additions_say_similarity_and_nothing_else(case):
    now = rebuild(case, policies()[case["policy"]])
    assert (now["sizing_method_requested"], now["sizing_method_used"]) == ("similarity", "similarity")
    others = NEW_COLUMNS - {"sizing_method_requested", "sizing_method_used"}
    assert {k: now[k] for k in others} == {k: None for k in others}


def test_the_identity_of_a_similarity_row_has_not_moved():
    for case in CASES:
        assert rebuild(case, policies()[case["policy"]])["formula_version"] == case["row"]["formula_version"]


def test_the_default_method_is_similarity_so_merging_changes_nothing():
    assert OarSizingPolicy().method == "similarity"
    assert {c["row"]["formula_version"] for c in CASES} <= {
        "i07-recommendation-8a+oar-hist-gate", "i07-recommendation-8a+oar-no-ss+oar-hist-gate",
        "i07-recommendation-8a",
    }


def test_the_fixture_covers_what_it_claims_to():
    assert len(CASES) == 48
    statuses = {c["row"]["status"] for c in CASES}
    assert {"READY_FOR_REVIEW", "NOT_EVALUABLE"} <= statuses
    assert {c["kind"] for c in CASES} == {"oar", "deferred"}
