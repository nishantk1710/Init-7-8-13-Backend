"""``SimilaritySizer`` answers exactly what the similarity code answers today.

The expected values are a saved fixture (``fixtures/oar_similarity_sizing.json``) captured from ``summarise_neighbours`` and
``history_gate_reason`` as they stood before the sizing interface existed. The sizer is checked against that file and,
as a second line, against the live functions.
"""

import json
from pathlib import Path

import pytest

from app.core.criticality import CriticalityTier
from app.initiatives.i7.oar.service import summarise_neighbours
from app.initiatives.i7.oar.sizing import MaterialContext, SimilaritySizer, SizingStatus, sizer_for
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.thresholds import OarSizingPolicy, SafetyStockPolicy
from app.initiatives.i7.policy.unresolved import ServiceLevelKey, ServiceLevelPolicy
from app.initiatives.i7.recommendations.builder import history_gate_reason
from app.initiatives.i7.recommendations.types import ConversionDecision, ConversionEligibility, ConversionTrigger
from tests.i7.test_oar_similarity import neighbour_with

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "oar_similarity_sizing.json").read_text())
CASES = FIXTURE["cases"]


def conversion(kind):
    if kind is None:
        return None
    return ConversionDecision(
        ConversionEligibility(kind),
        ConversionTrigger.PRODUCTION_IMPACT if kind == "ELIGIBLE" else ConversionTrigger.NONE,
        0, 4, kind == "ELIGIBLE", "",
    )


def policy_for(case) -> PolicyDocument:
    matrix = (
        tuple((ServiceLevelKey(criticality=tier, circuit=None), 0.9) for tier in CriticalityTier)
        if case["service_level_signed"] else ()
    )
    return PolicyDocument(
        safety_stock=SafetyStockPolicy(stock_item_enabled=False, oar_enabled=case["safety_stock_enabled"]),
        service_level=ServiceLevelPolicy(matrix=matrix),
        oar_require_sufficient_history=case["history_gate"],
        oar_sizing=OarSizingPolicy(method="similarity"),
    )


def donors_of(case):
    return [neighbour_with(d["sim"], d["ss"], d["rop"], d["max"], d["eligible"]) for d in case["donors"]]


def context_for(case) -> MaterialContext:
    return MaterialContext(
        material="1000000001", plant="1300", history_status=case["history_status"],
        conversion=conversion(case["conversion"]), neighbours=donors_of(case),
    )


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_sizer_gives_what_the_saved_fixture_says_today_gave(case):
    result = SimilaritySizer().size(context_for(case), policy_for(case))
    expected = case["expected"]
    assert result.status.value == expected["status"]
    assert (result.rop, result.max_stock, result.safety_stock) == (
        expected["rop"], expected["max_stock"], expected["safety_stock"],
    )
    assert result.blocking_reason == expected["blocking_reason"]
    assert result.confidence == expected["confidence"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_and_what_the_live_similarity_code_gives(case):
    policy = policy_for(case)
    result = SimilaritySizer().size(context_for(case), policy)
    blocked = history_gate_reason(case["history_status"], policy, conversion(case["conversion"]))
    if blocked is not None:
        assert (result.status, result.blocking_reason, result.rop) == (SizingStatus.NOT_EVALUABLE, blocked, None)
        return
    grade, estimate, _ = summarise_neighbours(donors_of(case), policy)
    assert (result.rop, result.max_stock, result.safety_stock) == (estimate.rop, estimate.max_stock, estimate.safety_stock)
    assert result.confidence == grade.value
    assert dict(estimate.trace).items() <= result.trace.items()


def test_the_result_names_the_method_and_keeps_similarity_s_own_safety_stock():
    case = next(c for c in CASES if c["name"] == "five donors, safety stock on")
    result = SimilaritySizer().size(context_for(case), policy_for(case))
    assert (result.method_requested, result.method_used, result.model_type, result.fallback_reason) == (
        "similarity", "similarity", None, None,
    )
    assert result.safety_stock == 4  # similarity is the one method that still recommends safety stock when it is on
    off = next(c for c in CASES if c["name"] == "five donors, safety stock off")
    assert SimilaritySizer().size(context_for(off), policy_for(off)).safety_stock is None


def test_a_history_gated_material_reads_no_donor():
    case = next(c for c in CASES if c["name"] == "cold start is gated")
    result = SimilaritySizer().size(context_for(case), policy_for(case))
    assert result.confidence is None and "neighbour_count" not in result.trace
    assert result.trace["history_gate"] == "INSUFFICIENT_HISTORY"


def test_the_registry_returns_it_for_the_similarity_method():
    assert isinstance(sizer_for("similarity"), SimilaritySizer)
    assert SimilaritySizer.method == "similarity"
