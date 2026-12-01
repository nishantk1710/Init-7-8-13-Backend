"""The OAR category / subcategory-axis gate, on both retrieval paths.

What is pinned here:

* with the gate OFF (the default) nothing changes -- not the neighbours, not the rejection counts, not the run key;
* with it ON, a candidate is rejected only by the rule in ``app.shared.material_classification.gate`` (a different
  reliable category, or a conflicting value on a hard axis) and only AFTER the existing eligibility checks;
* a LOW or missing classification never blocks;
* the exact path and the vectorised two-stage path make the SAME decision for every pair, report the same
  rejection counts, and select the same neighbours -- and a rejected donor cannot take a shortlist slot;
* a persisted classification is only used if it was built from the material's current description.

These tests pin rules. They say nothing about how often the classifier is right on the real inventory; that needs a
human-reviewed sample. Random populations use the stdlib ``random`` (the machine this was written on blocks numpy's
random module); the retrieval engine itself still runs on numpy.
"""

from __future__ import annotations

import random
from decimal import Decimal

import pytest

from app.initiatives.i7.oar import category_gate as oar_gate
from app.initiatives.i7.oar import engine, repository, service
from app.initiatives.i7.oar.retrieval import RetrievalConfig
from app.initiatives.i7.oar.text_similarity import PrecomputedEmbeddingProvider
from app.initiatives.i7.oar.types import (
    ALGORITHM_VERSION,
    CATEGORY_GATE_SUFFIX,
    CandidateAttributes,
    EligibilityRejection,
    OarStatus,
    algorithm_version_for,
)
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.dev_fixtures import load_mock_max_stock_policy, load_mock_service_level_policy
from app.initiatives.i7.policy.thresholds import SimilarityPolicy
from app.shared.material_classification import ClassificationRef, GateConfig, GateOutcome, decide
from app.shared.material_classification.gate import GateConfig as _GateConfig
from app.shared.material_classification.taxonomy import TAXONOMY
from tests.i7.gate_approval import approved_gate

NO_TEXT = PrecomputedEmbeddingProvider(None)
# These tests exercise the axis check, so the gate is built with every axis the taxonomy proposes as hard marked
# approved FOR THE DURATION OF THE BUILD (tests/i7/gate_approval.py). Nothing is approved in production:
# ``GateConfig.from_settings(True)`` is category-only (see test_oar_confidence_matching.py).
GATE = approved_gate(*TAXONOMY.hard_axes())
GATE_OFF = GateConfig.from_settings(False)
CATEGORY = EligibilityRejection.CATEGORY_MISMATCH.value
AXIS = EligibilityRejection.SUBCATEGORY_AXIS_MISMATCH.value


def policy(*, k: int = 5) -> PolicyDocument:
    return PolicyDocument(
        service_level=load_mock_service_level_policy(),
        max_stock=load_mock_max_stock_policy(),
        similarity=SimilarityPolicy(
            minimum_similarity=0.30,
            identity_validation=False,  # isolate the gate: a shared material group is enough evidence here
            maximum_neighbours=k,
            minimum_neighbours=2,
            text_embedding_weight=1.0,
            text_fuzzy_weight=0.0,
        ),
    )


def H(category, **axes):
    return ClassificationRef(category, None, "HIGH", tuple((a.replace("__", "."), v) for a, v in axes.items()))


def M(category):
    return ClassificationRef(category, None, "MEDIUM")


LOW = ClassificationRef(None, None, "LOW")


def part(number, *, classification=None, price="100", group="G1", criticality="NORMAL", mtart="ERSA", plant="1300"):
    return CandidateAttributes(
        sap_material_number=number, sap_plant_code=plant, criticality=criticality, is_active=True,
        history_months=24, material_group=group, equipment_type=None, base_unit_of_measure="EA", circuit=None,
        manufacturer=None, unit_price=Decimal(price), description=None, material_type=mtart,
        classification=classification,
    )


def exact(target, population, gate=None, k=5):
    return service.evaluate_target(target, population, NO_TEXT, Decimal(50), {}, policy(k=k), category_gate=gate)


def two_stage(targets, population, gate=None, *, exhaustive_below=0, pool=50, k=5):
    config = RetrievalConfig(structured_pool=pool, semantic_pool=pool, fused_pool=pool, exhaustive_below=exhaustive_below)
    return list(engine.evaluate_targets(
        targets, population, provider=NO_TEXT, embeddings=None, price_range=Decimal(50), inventory_values={},
        policy=policy(k=k), config=config, category_gate=gate,
    ))


def chosen(result):
    return sorted(n.material for n in result.neighbours)


def rejections(result):
    return dict(result.rejection_counts)


# ---------------------------------------------------------------------------------------- the exact path


def test_a_different_reliable_category_is_rejected_after_the_existing_checks():
    target = part("T", classification=H("bearing"))
    population = [part("B1", classification=H("bearing")), part("N1", classification=H("bolt")), part("N2", classification=M("nut"))]
    result = exact(target, population, GATE)
    assert chosen(result) == ["B1"]
    assert rejections(result)[CATEGORY] == 2 and result.eligible_candidates == 1


def test_a_low_or_missing_classification_never_blocks():
    population = [part("B1", classification=H("bearing")), part("L1", classification=LOW), part("U1")]
    for target in (part("T", classification=H("bolt")), part("T", classification=LOW), part("T")):
        result = exact(target, population, GATE)
        assert CATEGORY not in rejections(result) or target.classification and target.classification.category == "bolt"
    result = exact(part("T", classification=LOW), population, GATE)
    assert chosen(result) == ["B1", "L1", "U1"] and CATEGORY not in rejections(result)
    result = exact(part("T", classification=H("bolt")), population, GATE)
    assert chosen(result) == ["L1", "U1"] and rejections(result) == {CATEGORY: 1}  # the LOW and the unclassified pass


def test_a_hard_axis_conflict_is_rejected_and_an_unknown_value_is_not():
    target = part("T", classification=H("bearing", bearing__element="ball"))
    population = [
        part("BALL", classification=H("bearing", bearing__element="ball")),
        part("TAPER", classification=H("bearing", bearing__element="tapered_roller")),
        part("ROLLER", classification=H("bearing", bearing__element="roller")),
        part("UNKNOWN", classification=H("bearing")),
        part("MEDIUM", classification=M("bearing")),
    ]
    result = exact(target, population, GATE)
    assert chosen(result) == ["BALL", "MEDIUM", "UNKNOWN"]
    assert rejections(result) == {AXIS: 2}


def test_an_axis_that_is_not_configured_as_hard_never_rejects():
    only_valves = approved_gate("valve.type")
    target = part("T", classification=H("bearing", bearing__element="ball"))
    population = [part("TAPER", classification=H("bearing", bearing__element="tapered_roller"))]
    assert chosen(exact(target, population, only_valves)) == ["TAPER"]
    assert chosen(exact(target, population, GATE)) == []


def test_the_existing_eligibility_checks_are_untouched_and_take_precedence():
    target = part("T", classification=H("bearing"))
    population = [
        part("CRIT", classification=H("bolt"), criticality="CRITICAL"),  # rejected for criticality, not category
        part("MTART", classification=H("bolt"), mtart="HIBE"),  # rejected for material type, not category
        part("OK", classification=H("bearing")),
        part("BOLT", classification=H("bolt")),
    ]
    result = exact(target, population, GATE)
    assert rejections(result) == {
        EligibilityRejection.CRITICALITY_MISMATCH.value: 1,
        EligibilityRejection.MATERIAL_TYPE_MISMATCH.value: 1,
        CATEGORY: 1,
    }
    assert chosen(result) == ["OK"]


def test_a_target_left_with_no_eligible_candidate_says_the_gate_took_part():
    result = exact(part("T", classification=H("bearing")), [part("N", classification=H("bolt"))], GATE)
    assert result.status is OarStatus.NO_ELIGIBLE_NEIGHBORS and result.eligible_candidates == 0
    assert "category" in result.detail and rejections(result) == {CATEGORY: 1}


# ------------------------------------------------------------------------------------------- the flag OFF


def populations():
    return (
        part("T", classification=H("bearing", bearing__element="ball")),
        [part(f"P{i}", classification=c, price=str(100 + i)) for i, c in enumerate(
            [H("bearing", bearing__element="ball"), H("bolt"), M("valve"), LOW, None, H("bearing", bearing__element="tapered_roller")] * 3)],
    )


def snapshot(result):
    return (chosen(result), rejections(result), result.eligible_candidates, result.low_evidence_candidates,
            [(n.material, n.rank, n.score.combined) for n in result.neighbours])


def test_with_the_gate_off_the_exact_path_is_identical_even_if_classifications_are_attached():
    target, population = populations()
    bare = [p._replace(classification=None) for p in population]
    baseline = snapshot(exact(target._replace(classification=None), bare))
    assert snapshot(exact(target, population)) == baseline
    assert snapshot(exact(target, population, GATE_OFF)) == baseline
    assert snapshot(exact(target, population, GateConfig(enabled=False, hard_axes=frozenset({"bearing.element"})))) == baseline
    assert not [r for r in baseline[1] if r in (CATEGORY, AXIS)]


@pytest.mark.parametrize("exhaustive_below", [0, 10_000])
def test_with_the_gate_off_the_two_stage_path_is_identical_too(exhaustive_below):
    target, population = populations()
    bare = [p._replace(classification=None) for p in population]
    [baseline] = two_stage([target._replace(classification=None)], bare, exhaustive_below=exhaustive_below)
    [attached] = two_stage([target], population, exhaustive_below=exhaustive_below)
    [off] = two_stage([target], population, GATE_OFF, exhaustive_below=exhaustive_below)
    assert snapshot(attached) == snapshot(off) == snapshot(baseline)


def test_the_run_identity_changes_only_when_the_gate_is_on():
    pol = policy()
    assert algorithm_version_for(pol) == algorithm_version_for(pol, None) == algorithm_version_for(pol, GATE_OFF)
    on = algorithm_version_for(pol, GATE)
    assert on.startswith(algorithm_version_for(pol) + CATEGORY_GATE_SUFFIX + ":") and on != algorithm_version_for(pol)
    assert algorithm_version_for(pol).startswith(ALGORITHM_VERSION)


def test_the_gate_is_off_in_the_default_settings():
    from app.core.config import Settings

    assert Settings.model_fields["oar_category_gate_enabled"].default is False
    assert Settings.model_fields["oar_category_gate_hard_axes"].default == ""


def test_gate_off_makes_no_pair_decision_at_all():
    a, b = part("A", classification=H("bearing")), part("B", classification=H("bolt"))
    assert oar_gate.pair_outcome(a, b, GATE_OFF) is GateOutcome.PASS
    assert oar_gate.pair_outcome(a, b, GATE) is GateOutcome.CATEGORY_MISMATCH
    assert oar_gate.filter_eligible(a, [b], None) == ([b], {})


# ------------------------------------------------------------------------- exact versus two-stage parity


def random_classification(rng):
    kind = rng.random()
    if kind < 0.15:
        return None
    if kind < 0.30:
        return LOW
    category = rng.choice(["bearing", "bolt", "valve", "nut"])
    if kind < 0.50:
        return M(category)
    axes = {}
    if category == "bearing" and rng.random() < 0.8:
        axes["bearing__element"] = rng.choice(["ball", "roller", "tapered_roller", "spherical_roller", "needle"])
    if category == "valve" and rng.random() < 0.8:
        axes["valve__type"] = rng.choice(["ball", "gate", "check"])
    if category == "nut" and rng.random() < 0.8:
        axes["nut__shape"] = rng.choice(["hexagon", "square"])
    return H(category, **axes)


def random_population(seed, donors=70, targets=14):
    rng = random.Random(seed)
    donor_parts = [
        part(f"D{i:03d}", classification=random_classification(rng), price=str(80 + i), group=rng.choice(["G1", "G1", "G2"]),
             mtart=rng.choice(["ERSA", "ERSA", "ERSA", "HIBE"]))
        for i in range(donors)
    ]
    target_parts = [
        part(f"T{i:02d}", classification=random_classification(rng), price=str(90 + i * 3), group=rng.choice(["G1", "G2"]))
        for i in range(targets)
    ]
    return target_parts, donor_parts


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
@pytest.mark.parametrize("exhaustive_below", [0, 10_000])
def test_the_two_paths_make_the_same_decision_for_every_pair(seed, exhaustive_below):
    targets, donors = random_population(seed)
    staged = two_stage(targets, donors, GATE, exhaustive_below=exhaustive_below)
    for target, vector in zip(targets, staged):
        reference = exact(target, donors, GATE)
        assert rejections(vector) == rejections(reference), target.sap_material_number
        assert vector.eligible_candidates == reference.eligible_candidates
        assert chosen(vector) == chosen(reference)
        assert [(n.material, n.score.combined) for n in vector.neighbours] == [(n.material, n.score.combined) for n in reference.neighbours]
        assert vector.low_evidence_candidates == reference.low_evidence_candidates


def test_the_gate_actually_rejects_something_in_those_populations():
    targets, donors = random_population(1)
    totals = [rejections(exact(t, donors, GATE)) for t in targets]
    assert sum(r.get(CATEGORY, 0) for r in totals) > 0 and sum(r.get(AXIS, 0) for r in totals) > 0


def test_every_pair_decision_in_the_vectorised_path_equals_the_pure_rule():
    """The rejection count the engine reports for a target is exactly the number of eligible donors the pure rule
    rejects -- so the numpy encoding and ``decide`` cannot disagree about any pair."""
    for seed in (11, 12, 13):
        targets, donors = random_population(seed, donors=50, targets=20)
        for target, result in zip(targets, two_stage(targets, donors, GATE, exhaustive_below=0)):
            eligible = [d for d in donors if d.criticality == target.criticality and d.material_type == target.material_type]
            outcomes = [decide(target.classification, d.classification, GATE.hard_axes) for d in eligible]
            counted = rejections(result)
            assert counted.get(CATEGORY, 0) == outcomes.count(GateOutcome.CATEGORY_MISMATCH)
            assert counted.get(AXIS, 0) == outcomes.count(GateOutcome.SUBCATEGORY_AXIS_MISMATCH)


def test_a_rejected_donor_cannot_take_a_shortlist_slot():
    """Twenty best-scoring donors of the wrong category, and a shortlist of only five. Without the gate they fill
    it. With the gate they are removed BEFORE the channels run, so the right donors are still found."""
    target = part("T", classification=H("bearing"), price="100")
    decoys = [part(f"X{i:02d}", classification=H("bolt"), price="100") for i in range(20)]  # identical price: best score
    right = [part(f"R{i}", classification=H("bearing"), price=str(110 + 4 * i)) for i in range(8)]
    population = decoys + right
    tiny = dict(pool=5, exhaustive_below=0, k=5)

    [off] = two_stage([target], population, None, **tiny)
    assert set(chosen(off)) <= {d.sap_material_number for d in decoys}  # the decoys filled the shortlist and the result

    [on] = two_stage([target], population, GATE, **tiny)
    reference = exact(target, population, GATE)
    assert chosen(on) == chosen(reference) and set(chosen(on)) <= {r.sap_material_number for r in right}
    assert len(chosen(on)) == 5 and rejections(on) == {CATEGORY: 20}


def test_the_gate_leaves_scores_and_ranking_to_the_existing_logic():
    target = part("T", classification=H("bearing"), price="100")
    population = [part(f"R{i}", classification=H("bearing"), price=str(100 + i * 5)) for i in range(6)]
    with_gate = exact(target, population, GATE)
    without = exact(target, population, None)
    assert [(n.material, n.score.combined) for n in with_gate.neighbours] == [(n.material, n.score.combined) for n in without.neighbours]
    assert with_gate.estimate == without.estimate


# ------------------------------------------------------------------------ persisted classifications


@pytest.fixture()
def session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.models.material_classification import MaterialClassification

    engine_ = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    MaterialClassification.__table__.create(engine_)
    with sessionmaker(bind=engine_, expire_on_commit=False)() as s:
        yield s


def test_attached_classifications_are_current_only(session):
    from app.shared.material_classification import store

    fresh = CandidateAttributes("1", "1300", "NORMAL", True, 24, "G1", None, "EA", None, None, Decimal(1), "BALL BEARING 6205", "ERSA")
    stale = CandidateAttributes("2", "1300", "NORMAL", True, 24, "G1", None, "EA", None, None, Decimal(1), "BALL BEARING 6205", "ERSA")
    absent = CandidateAttributes("3", "1300", "NORMAL", True, 24, "G1", None, "EA", None, None, Decimal(1), "HEX BOLT M12", "ERSA")
    store.sync(session, [store.MaterialInput("1", fresh.description, "ERSA"), store.MaterialInput("2", fresh.description, "ERSA")])
    session.commit()

    # material 2's description changed after it was classified: its stored row must be ignored
    stale = stale._replace(description="ROLLER BEARING 6305")
    attached = repository.attach_classifications(session, [fresh, stale, absent])
    assert attached[0].classification.category == "bearing" and attached[0].classification.confidence == "HIGH"
    assert attached[1].classification is None and attached[2].classification is None


def test_a_stale_classification_cannot_gate_anything(session):
    from app.shared.material_classification import store

    target = CandidateAttributes("T", "1300", "NORMAL", True, 24, "G1", None, "EA", None, None, Decimal(100), "HEX BOLT M12", "ERSA")
    donor = CandidateAttributes("D", "1300", "NORMAL", True, 24, "G1", None, "EA", None, None, Decimal(100), "BALL BEARING 6205", "ERSA")
    store.sync(session, [store.MaterialInput("T", target.description, "ERSA"), store.MaterialInput("D", donor.description, "ERSA")])
    session.commit()

    t, d = repository.attach_classifications(session, [target, donor])
    assert chosen(exact(t, [d], GATE)) == []  # classified: bolt vs bearing, rejected
    changed = donor._replace(description="BOLT HEX M12X50")  # the description changed since classification
    t, d = repository.attach_classifications(session, [target, changed])
    assert d.classification is None and chosen(exact(t, [d], GATE)) == ["D"]  # unclassified: never blocked
