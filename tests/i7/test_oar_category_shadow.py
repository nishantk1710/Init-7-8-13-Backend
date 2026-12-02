"""Shadow mode for the OAR category gate: it reports the effect and changes nothing.

Pinned here: the baseline it computes is exactly today's recommendation; its counts reconcile with what the engine
itself reports for the gated run; every pair it lists as rejected really is an eligible pair the pure rule rejects;
and it describes effects (and says so) without claiming accuracy.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.initiatives.i7.oar import category_shadow, engine
from app.initiatives.i7.oar.retrieval import RetrievalConfig
from app.initiatives.i7.oar.text_similarity import PrecomputedEmbeddingProvider
from app.initiatives.i7.oar.types import CandidateAttributes
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.dev_fixtures import load_mock_max_stock_policy, load_mock_service_level_policy
from app.initiatives.i7.policy.thresholds import SimilarityPolicy
from app.shared.material_classification import ClassificationRef, GateConfig, GateOutcome, decide
from app.shared.material_classification.taxonomy import TAXONOMY
from tests.i7.gate_approval import approved_gate

NO_TEXT = PrecomputedEmbeddingProvider(None)
# the axis check is exercised here, so the gate is built with every proposed-hard axis temporarily approved
# (tests/i7/gate_approval.py); in production none is approved
GATE = approved_gate(*TAXONOMY.hard_axes())
CONFIG = RetrievalConfig(structured_pool=50, semantic_pool=50, fused_pool=100, exhaustive_below=0)


def policy():
    return PolicyDocument(
        service_level=load_mock_service_level_policy(), max_stock=load_mock_max_stock_policy(),
        similarity=SimilarityPolicy(minimum_similarity=0.30, identity_validation=False, maximum_neighbours=5,
                                    minimum_neighbours=2, text_embedding_weight=1.0, text_fuzzy_weight=0.0),
    )


def H(category, **axes):
    return ClassificationRef(category, None, "HIGH", tuple((a.replace("__", "."), v) for a, v in axes.items()))


LOW = ClassificationRef(None, None, "LOW")


def part(number, classification=None, *, price="100", description=None, criticality="NORMAL"):
    return CandidateAttributes(number, "1300", criticality, True, 24, "G1", None, "EA", None, None, Decimal(price),
                               description or f"DESC {number}", "ERSA", classification)


def report(targets, donors, **kwargs):
    return category_shadow.build_report(
        targets, donors, policy=policy(), provider=NO_TEXT, embeddings=None, price_range=Decimal(50),
        inventory_values={}, config=CONFIG, gate=GATE, **kwargs,
    )


def scenario():
    targets = [
        part("T1", H("bearing", bearing__element="ball")),  # 4 right, 2 wrong category, 1 wrong axis
        part("T2", H("bolt")),  # only ONE donor of its category: would fall below the estimate minimum
        part("T3", H("valve")),  # no donor of its category at all: loses every eligible candidate
        part("T4", LOW),  # LOW: never gated
        part("T5"),  # unclassified: never gated
    ]
    donors = (
        [part(f"B{i}", H("bearing", bearing__element="ball"), price=str(101 + i)) for i in range(4)]
        + [part("BT", H("bearing", bearing__element="tapered_roller"), price="103")]
        + [part(f"X{i}", H("nut"), price=str(100 + i)) for i in range(2)]
        + [part("BOLT1", H("bolt"), price="104")]
        + [part(f"Y{i}", H("pump"), price=str(105 + i)) for i in range(3)]
    )
    return targets, donors


# --------------------------------------------------------------------------------------- it changes nothing


def test_the_baseline_is_exactly_todays_recommendation():
    targets, donors = scenario()
    today = list(engine.evaluate_targets(targets, donors, provider=NO_TEXT, embeddings=None, price_range=Decimal(50),
                                         inventory_values={}, policy=policy(), config=CONFIG))
    r = report(targets, donors)
    assert [(x.sap_material_number, sorted(n.material for n in x.neighbours), x.eligible_candidates, x.rejection_counts)
            for x in r.baseline] == [(x.sap_material_number, sorted(n.material for n in x.neighbours),
                                      x.eligible_candidates, x.rejection_counts) for x in today]
    for result in r.baseline:
        assert not [k for k, _ in result.rejection_counts if k in ("CATEGORY_MISMATCH", "SUBCATEGORY_AXIS_MISMATCH")]


def test_building_the_report_does_not_modify_its_inputs_and_is_repeatable():
    targets, donors = scenario()
    snapshot = (list(targets), list(donors))
    first, second = report(targets, donors), report(targets, donors)
    assert (targets, donors) == snapshot
    assert (first.eligible_pairs, first.retained_pairs, first.rejected_by_category, first.rejected_by_axis) == \
           (second.eligible_pairs, second.retained_pairs, second.rejected_by_category, second.rejected_by_axis)


# ------------------------------------------------------------------------------------ the counts reconcile


def test_pair_counts_reconcile_with_the_engines_own_gated_run():
    targets, donors = scenario()
    r = report(targets, donors)
    assert r.retained_pairs + r.rejected_by_category + r.rejected_by_axis == r.eligible_pairs
    gated = list(engine.evaluate_targets(targets, donors, provider=NO_TEXT, embeddings=None, price_range=Decimal(50),
                                         inventory_values={}, policy=policy(), config=CONFIG, category_gate=GATE))
    assert r.retained_pairs == sum(x.eligible_candidates for x in gated)
    assert r.rejected_by_category == sum(dict(x.rejection_counts).get("CATEGORY_MISMATCH", 0) for x in gated)
    assert r.rejected_by_axis == sum(dict(x.rejection_counts).get("SUBCATEGORY_AXIS_MISMATCH", 0) for x in gated)


def test_the_scenario_numbers_are_the_ones_expected_by_hand():
    r = report(*scenario())
    # 11 donors, all eligible for every target (same criticality, MTART and group), so 5 x 11 = 55 pairs.
    #   T1 bearing/ball : 6 other categories (2 nut, 1 bolt, 3 pump) + 1 axis (tapered roller vs ball) -> keeps 4
    #   T2 bolt         : 10 other categories                                                           -> keeps 1
    #   T3 valve        : all 11 other categories                                                       -> keeps 0
    #   T4 LOW, T5 none : never gated                                                                   -> keep 11 each
    assert r.eligible_pairs == 55
    assert r.rejected_by_category == 6 + 10 + 11 == 27
    assert r.rejected_by_axis == 1
    assert r.retained_pairs == 4 + 1 + 0 + 11 + 11 == 27
    assert r.targets_total == 5 and r.targets_with_a_rejection == 3
    assert r.targets_losing_all_eligible == 1  # T3
    assert r.targets_losing_the_estimate_minimum == 2  # T2 (5 neighbours -> 1) and T3 (5 -> 0): minimum is 2
    assert r.targets_with_different_neighbours == 3  # T1, T2, T3; T4 and T5 are untouched
    assert any(change.endswith("NOT_EVALUABLE_NO_NEIGHBORS") for change in r.estimate_status_changes)  # T3


def test_a_low_or_unclassified_target_is_never_affected():
    targets, donors = scenario()
    r = report(targets, donors)
    for before, after in zip(r.baseline, r.proposed):
        if before.sap_material_number in ("T4", "T5"):
            assert before.eligible_candidates == after.eligible_candidates
            assert sorted(n.material for n in before.neighbours) == sorted(n.material for n in after.neighbours)


# --------------------------------------------------------------------------- the pairs listed for review


def test_every_listed_pair_is_an_eligible_pair_the_pure_rule_rejects():
    targets, donors = scenario()
    targets = targets + [part("TC", H("bearing"), criticality="CRITICAL")]  # no CRITICAL donors: nothing eligible
    r = report(targets, donors, sample_targets=100)
    by_number = {p.sap_material_number: p for p in targets + donors}
    assert r.blocked_sample
    for pair in r.blocked_sample:
        t, d = by_number[pair.target.split("/")[0]], by_number[pair.donor.split("/")[0]]
        assert t.criticality == d.criticality  # the existing eligibility rules still applied first
        assert decide(t.classification, d.classification, GATE.hard_axes).value == pair.outcome
        assert pair.outcome in ("CATEGORY_MISMATCH", "SUBCATEGORY_AXIS_MISMATCH")
        if pair.outcome == GateOutcome.SUBCATEGORY_AXIS_MISMATCH.value:
            assert pair.axes == ("bearing.element",)
    assert not [p for p in r.blocked_sample if p.target.startswith(("T4", "T5", "TC"))]
    # every target is in the sample here, so the sample IS every rejection the engine counted
    assert len(r.blocked_sample) == r.rejected_by_category + r.rejected_by_axis == 28


def test_the_sample_carries_both_descriptions_and_classifications_for_the_reviewer():
    r = report(*scenario(), sample_targets=100)
    pair = next(p for p in r.blocked_sample if p.outcome == "SUBCATEGORY_AXIS_MISMATCH")
    assert pair.target_description.startswith("DESC T") and pair.donor_description == "DESC BT"
    assert pair.target_classification == "bearing/- HIGH" and pair.donor_classification == "bearing/- HIGH"
    rows = category_shadow.blocked_pairs_csv_rows(r)
    assert len(rows) == len(r.blocked_sample) and all(row["relevant"] == "" for row in rows)


# ------------------------------------------------------------------------------------------ the text


def test_the_text_reports_effects_and_says_nothing_was_written():
    text = category_shadow.render(report(*scenario(), sample_targets=100), limit=5)
    for expected in ("SHADOW REPORT", "nothing was written", "Classification coverage", "Candidate pairs",
                     "losing EVERY eligible candidate", "falling below the neighbours an estimate needs",
                     "Rejected pairs to review", "correct matches wrongly removed",
                     "EFFECTS of the gate on the data, not a measurement of whether it is right"):
        assert expected in text


def test_classification_coverage_counts_each_confidence_and_the_never_gated():
    summary = category_shadow.summarise_classifications(
        [H("bearing"), H("bearing", bearing__element="ball"), ClassificationRef("bolt", None, "MEDIUM"), LOW, None]
    )
    assert summary.materials == 5 and summary.unclassified == 2
    assert summary.by_confidence == {"HIGH": 2, "MEDIUM": 1, "LOW": 1, "NONE": 1}
    assert summary.by_category == {"bearing": 2, "bolt": 1}
