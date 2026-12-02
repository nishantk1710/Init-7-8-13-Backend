"""Confidence-based matching in the OAR category gate: how far a pair is checked depends on the classification
confidence of BOTH materials.

=========  =========  ==============  =============================
target     candidate  category check  hard-axis check
=========  =========  ==============  =============================
LOW        any        no              no
any        LOW        no              no
MEDIUM     MEDIUM     yes             no
MEDIUM     HIGH       yes             no
HIGH       MEDIUM     yes             no
HIGH       HIGH       yes             yes, APPROVED axes only
=========  =========  ==============  =============================

``expected`` below is written from that table and from nothing else: it does not call the gate. Every case is then
run through the pure rule, the exact retrieval path and the vectorised two-stage path, and all three must agree
with it. Nothing is approved by default, so ``GateConfig.from_settings(True)`` is category-only.

Classification confidence is NOT ``OarConfidence`` (the grade of an OAR estimate). These tests pin rules; they say
nothing about how often the classifier is right.
"""

from __future__ import annotations

import itertools
import random
from decimal import Decimal

import pytest

from app.initiatives.i7.oar import category_gate as oar_gate
from app.initiatives.i7.oar import category_shadow, engine, service
from app.initiatives.i7.oar.retrieval import RetrievalConfig
from app.initiatives.i7.oar.text_similarity import PrecomputedEmbeddingProvider
from app.initiatives.i7.oar.types import CandidateAttributes, EligibilityRejection
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.dev_fixtures import load_mock_max_stock_policy, load_mock_service_level_policy
from app.initiatives.i7.policy.thresholds import SimilarityPolicy
from app.shared.material_classification import (
    ClassificationRef,
    GateConfig,
    GateOutcome,
    PassReason,
    checks_for,
    classify_material,
    decide,
    explain,
)
from app.shared.material_classification.gate import AXIS_CHECK_CONFIDENCES, CATEGORY_CHECK_CONFIDENCES, encode
from app.shared.material_classification.taxonomy import TAXONOMY
from tests.i7.gate_approval import approved_gate

NO_TEXT = PrecomputedEmbeddingProvider(None)
CATEGORY = EligibilityRejection.CATEGORY_MISMATCH.value
AXIS = EligibilityRejection.SUBCATEGORY_AXIS_MISMATCH.value

CONFIDENCES = ("LOW", "MEDIUM", "HIGH")
BEARING_ELEMENT = frozenset({"bearing.element"})
APPROVED = approved_gate("bearing.element")  # bearing.element approved (temporarily, while built), nothing else
CATEGORY_ONLY = GateConfig.from_settings(True)  # the default: nothing approved
OFF = GateConfig.from_settings(False)


# ------------------------------------------------------------------------------------------------ the table

# (category check, hard-axis check) per (target confidence, candidate confidence): the table above, verbatim.
TABLE = {
    ("LOW", "LOW"): (False, False),
    ("LOW", "MEDIUM"): (False, False),
    ("LOW", "HIGH"): (False, False),
    ("MEDIUM", "LOW"): (False, False),
    ("MEDIUM", "MEDIUM"): (True, False),
    ("MEDIUM", "HIGH"): (True, False),
    ("HIGH", "LOW"): (False, False),
    ("HIGH", "MEDIUM"): (True, False),
    ("HIGH", "HIGH"): (True, True),
}


def expected(target_conf: str, candidate_conf: str, relation: str, *, axis_approved: bool = True) -> GateOutcome:
    """The outcome the table gives. ``relation``: ``different_category``, ``axis_conflict`` (same category, a
    conflicting value on an axis) or ``compatible`` (same category, nothing conflicts)."""
    category_check, axis_check = TABLE[(target_conf, candidate_conf)]
    if category_check and relation == "different_category":
        return GateOutcome.CATEGORY_MISMATCH
    if axis_check and axis_approved and relation == "axis_conflict":
        return GateOutcome.SUBCATEGORY_AXIS_MISMATCH
    return GateOutcome.PASS


def ref(confidence: str, category: str, element: str | None = None) -> ClassificationRef:
    """A classification as the classifier hands it to OAR: LOW has no category; only HIGH carries axes."""
    if confidence == "LOW":
        return ClassificationRef(None, None, "LOW")
    axes = (("bearing.element", element),) if (element and confidence == "HIGH") else ()
    return ClassificationRef(category, None, confidence, axes)


def pair_for(target_conf: str, candidate_conf: str, relation: str) -> tuple[ClassificationRef, ClassificationRef]:
    if relation == "different_category":
        return ref(target_conf, "bearing"), ref(candidate_conf, "bolt")
    if relation == "axis_conflict":
        return ref(target_conf, "bearing", "ball"), ref(candidate_conf, "bearing", "tapered_roller")
    return ref(target_conf, "bearing", "ball"), ref(candidate_conf, "bearing", "ball")


RELATIONS = ("different_category", "axis_conflict", "compatible")
CASES = list(itertools.product(CONFIDENCES, CONFIDENCES, RELATIONS))


# ----------------------------------------------------------------------------------------------- helpers


def policy(*, identity: bool = False) -> PolicyDocument:
    return PolicyDocument(
        service_level=load_mock_service_level_policy(),
        max_stock=load_mock_max_stock_policy(),
        similarity=SimilarityPolicy(
            minimum_similarity=0.30, identity_validation=identity, maximum_neighbours=5, minimum_neighbours=2,
            text_embedding_weight=1.0, text_fuzzy_weight=0.0,
        ),
    )


def part(number, classification=None, *, price="100", group="G1", criticality="NORMAL", mtart="ERSA", description=None):
    return CandidateAttributes(
        sap_material_number=number, sap_plant_code="1300", criticality=criticality, is_active=True, history_months=24,
        material_group=group, equipment_type=None, base_unit_of_measure="EA", circuit=None, manufacturer=None,
        unit_price=Decimal(price), description=description, material_type=mtart, classification=classification,
    )


def exact(target, population, gate=None, *, identity=False):
    return service.evaluate_target(target, population, NO_TEXT, Decimal(50), {}, policy(identity=identity), category_gate=gate)


def two_stage(targets, population, gate=None, *, exhaustive_below=0, identity=False):
    config = RetrievalConfig(structured_pool=50, semantic_pool=50, fused_pool=50, exhaustive_below=exhaustive_below)
    return list(engine.evaluate_targets(
        targets, population, provider=NO_TEXT, embeddings=None, price_range=Decimal(50), inventory_values={},
        policy=policy(identity=identity), config=config, category_gate=gate,
    ))


def chosen(result):
    return sorted(n.material for n in result.neighbours)


def rejections(result):
    return dict(result.rejection_counts)


def counts_for(outcome: GateOutcome) -> dict:
    return {} if outcome is GateOutcome.PASS else {outcome.value: 1}


# ------------------------------------------------------------------- the decision table, as code and as data


def test_the_two_confidence_sets_are_the_table():
    assert CATEGORY_CHECK_CONFIDENCES == {"HIGH", "MEDIUM"}
    assert AXIS_CHECK_CONFIDENCES == {"HIGH"}


@pytest.mark.parametrize("target_conf,candidate_conf", list(TABLE))
def test_checks_for_is_the_pair_level_decision_table(target_conf, candidate_conf):
    target, candidate = ref(target_conf, "bearing", "ball"), ref(candidate_conf, "bearing", "tapered_roller")
    checks = checks_for(target, candidate)
    assert (checks.category, checks.axes) == TABLE[(target_conf, candidate_conf)]
    assert checks_for(None, candidate).category is False and checks_for(target, None).category is False  # missing = LOW


@pytest.mark.parametrize("target_conf,candidate_conf,relation", CASES)
def test_the_pure_rule_follows_the_table(target_conf, candidate_conf, relation):
    target, candidate = pair_for(target_conf, candidate_conf, relation)
    outcome = decide(target, candidate, BEARING_ELEMENT)
    assert outcome is expected(target_conf, candidate_conf, relation)
    assert explain(target, candidate, BEARING_ELEMENT)[0] is outcome


# ----------------------------------------------------------------------------- the nine required behaviours


def test_low_target_with_a_high_candidate_is_not_rejected_by_category():
    for relation in RELATIONS:
        target, candidate = pair_for("LOW", "HIGH", relation)
        assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.PASS
        assert chosen(exact(part("T", target), [part("C", candidate)], APPROVED)) == ["C"]


def test_high_target_with_a_low_candidate_is_not_rejected_by_category():
    for relation in RELATIONS:
        target, candidate = pair_for("HIGH", "LOW", relation)
        assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.PASS
        assert chosen(exact(part("T", target), [part("C", candidate)], APPROVED)) == ["C"]


def test_low_with_low_is_not_rejected():
    target, candidate = pair_for("LOW", "LOW", "different_category")
    assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.PASS
    assert decide(None, None, BEARING_ELEMENT) is GateOutcome.PASS  # no classification at all behaves the same


def test_medium_target_with_a_high_candidate_of_a_different_category_is_rejected():
    target, candidate = pair_for("MEDIUM", "HIGH", "different_category")
    assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.CATEGORY_MISMATCH
    assert rejections(exact(part("T", target), [part("C", candidate)], APPROVED)) == {CATEGORY: 1}


def test_high_target_with_a_medium_candidate_of_a_different_category_is_rejected():
    target, candidate = pair_for("HIGH", "MEDIUM", "different_category")
    assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.CATEGORY_MISMATCH
    assert rejections(exact(part("T", target), [part("C", candidate)], APPROVED)) == {CATEGORY: 1}


def test_medium_with_medium_of_different_categories_is_rejected():
    target, candidate = pair_for("MEDIUM", "MEDIUM", "different_category")
    assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.CATEGORY_MISMATCH
    assert rejections(exact(part("T", target), [part("C", candidate)], APPROVED)) == {CATEGORY: 1}


def test_medium_with_high_of_the_same_category_and_a_different_subcategory_is_kept():
    ball = ClassificationRef("bearing", "Ball Bearing", "MEDIUM")
    tapered = ClassificationRef("bearing", "Tapered Roller Bearing", "HIGH", (("bearing.element", "tapered_roller"),))
    for target, candidate in ((ball, tapered), (tapered, ball)):
        assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.PASS
        result = exact(part("T", target), [part("C", candidate)], APPROVED)
        assert chosen(result) == ["C"] and rejections(result) == {}
    # even a MEDIUM that somehow carries axis values is never compared on them
    odd = ClassificationRef("bearing", None, "MEDIUM", (("bearing.element", "ball"),))
    assert decide(odd, tapered, BEARING_ELEMENT) is GateOutcome.PASS and decide(tapered, odd, BEARING_ELEMENT) is GateOutcome.PASS
    assert explain(ball, tapered, BEARING_ELEMENT) == (GateOutcome.PASS, PassReason.SAME_CATEGORY_MEDIUM)


def test_high_with_high_of_different_categories_is_rejected():
    target, candidate = pair_for("HIGH", "HIGH", "different_category")
    assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.CATEGORY_MISMATCH
    assert rejections(exact(part("T", target), [part("C", candidate)], APPROVED)) == {CATEGORY: 1}


def test_high_with_high_of_the_same_category_and_a_conflicting_approved_axis_is_rejected():
    target, candidate = pair_for("HIGH", "HIGH", "axis_conflict")
    assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH
    assert rejections(exact(part("T", target), [part("C", candidate)], APPROVED)) == {AXIS: 1}


def test_a_missing_axis_on_either_side_is_not_a_conflict():
    ball, unspecified = ref("HIGH", "bearing", "ball"), ref("HIGH", "bearing")
    tapered = ref("HIGH", "bearing", "tapered_roller")
    for target, candidate in ((unspecified, tapered), (tapered, unspecified), (unspecified, unspecified), (ball, unspecified)):
        assert decide(target, candidate, BEARING_ELEMENT) is GateOutcome.PASS
        assert chosen(exact(part("T", target), [part("C", candidate)], APPROVED)) == ["C"]


def test_a_conflict_on_a_proposed_but_unapproved_axis_is_kept():
    target, candidate = pair_for("HIGH", "HIGH", "axis_conflict")
    # bearing.element conflicts, but only valve.type is approved
    other = approved_gate("valve.type")
    assert decide(target, candidate, other.hard_axes) is GateOutcome.PASS
    assert chosen(exact(part("T", target), [part("C", candidate)], other)) == ["C"]
    # and by default NOTHING is approved: a different category is still rejected, a proposed axis conflict is not
    assert CATEGORY_ONLY.hard_axes == frozenset()
    assert chosen(exact(part("T", target), [part("C", candidate)], CATEGORY_ONLY)) == ["C"]
    different_target, different_candidate = pair_for("HIGH", "HIGH", "different_category")
    assert rejections(exact(part("T", different_target), [part("C", different_candidate)], CATEGORY_ONLY)) == {CATEGORY: 1}


def test_a_soft_axis_cannot_be_approved_by_configuration():
    with pytest.raises(ValueError, match="not exclusive hard axes"):
        GateConfig.from_settings(True, "valve.actuation")


def test_synonym_normalised_axis_values_behave_consistently():
    """HEX / HEXAGON / HEXAGONAL read as one nut shape, so they never conflict; a different shape does."""
    config = approved_gate("nut.shape")
    refs = {d: classify_material(d, material_type="ERSA").ref() for d in (
        "NUT HEX M12", "NUT HEXAGON M12", "HEXAGONAL NUT M16", "NUT M36 HEXAGON HEAD GR. 8.8", "NUT WING M8", "NUT SQUARE M10")}
    assert all(r.category == "nut" and r.confidence == "HIGH" for r in refs.values()), refs
    hexes = ["NUT HEX M12", "NUT HEXAGON M12", "HEXAGONAL NUT M16", "NUT M36 HEXAGON HEAD GR. 8.8"]
    for a, b in itertools.permutations(hexes, 2):
        assert decide(refs[a], refs[b], config.hard_axes) is GateOutcome.PASS, (a, b)
    for other in ("NUT WING M8", "NUT SQUARE M10"):
        assert decide(refs["NUT HEX M12"], refs[other], config.hard_axes) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH
    adapters = [classify_material(d, material_type="ERSA").ref() for d in ("ADAPTOR SLEEVE REF. H3132", "ADAPTER SLEEVE REF. H3132")]
    assert adapters[0].category == adapters[1].category == "adapter_sleeve"  # a spelling variant is the same category


# -------------------------------------------------------------------- exact and vectorised: identical results


@pytest.mark.parametrize("exhaustive_below", [0, 10_000])
@pytest.mark.parametrize("target_conf,candidate_conf,relation", CASES)
def test_both_retrieval_paths_follow_the_table(target_conf, candidate_conf, relation, exhaustive_below):
    target_ref, candidate_ref = pair_for(target_conf, candidate_conf, relation)
    target, candidate = part("T", target_ref), part("C", candidate_ref)
    want = expected(target_conf, candidate_conf, relation)

    reference = exact(target, [candidate], APPROVED)
    [vector] = two_stage([target], [candidate], APPROVED, exhaustive_below=exhaustive_below)
    for result in (reference, vector):
        assert rejections(result) == counts_for(want), (result.sap_material_number, rejections(result))
        assert chosen(result) == ([] if want is not GateOutcome.PASS else ["C"])
        assert result.eligible_candidates == (0 if want is not GateOutcome.PASS else 1)

    # the same pair with the category-only default: the axis check disappears, the category check does not
    want_default = expected(target_conf, candidate_conf, relation, axis_approved=False)
    [vector_default] = two_stage([target], [candidate], CATEGORY_ONLY, exhaustive_below=exhaustive_below)
    assert rejections(exact(target, [candidate], CATEGORY_ONLY)) == rejections(vector_default) == counts_for(want_default)


@pytest.mark.parametrize("exhaustive_below", [0, 10_000])
@pytest.mark.parametrize("gate", [APPROVED, CATEGORY_ONLY, approved_gate(*TAXONOMY.hard_axes())])
def test_a_mixed_confidence_population_is_filtered_identically(gate, exhaustive_below):
    """One target of each confidence against donors of every confidence and relation: same rejection counts, same
    neighbours, same scores in both paths."""
    donors, k = [], 0
    for conf in CONFIDENCES:
        for relation in RELATIONS:
            k += 1
            donors.append(part(f"D{k:02d}", pair_for("HIGH", conf, relation)[1], price=str(90 + k)))
    targets = [part(f"T{conf}", pair_for(conf, "HIGH", "compatible")[0], price="100") for conf in CONFIDENCES]
    staged = two_stage(targets, donors, gate, exhaustive_below=exhaustive_below)
    for target, vector in zip(targets, staged):
        reference = exact(target, donors, gate)
        assert rejections(vector) == rejections(reference), target.sap_material_number
        assert vector.eligible_candidates == reference.eligible_candidates
        assert chosen(vector) == chosen(reference)
        assert [(n.material, n.score.combined) for n in vector.neighbours] == [(n.material, n.score.combined) for n in reference.neighbours]


def _random_ref(rng):
    kind = rng.random()
    if kind < 0.12:
        return None
    if kind < 0.45:
        return ClassificationRef(None, None, "LOW")
    category = rng.choice(["bearing", "bolt", "valve"])
    if kind < 0.70:
        return ClassificationRef(category, None, "MEDIUM")
    axes = ()
    if category == "bearing" and rng.random() < 0.85:
        axes = (("bearing.element", rng.choice(["ball", "roller", "tapered_roller", "needle"])),)
    if category == "valve" and rng.random() < 0.85:
        axes = (("valve.type", rng.choice(["ball", "gate", "check"])),)
    return ClassificationRef(category, None, "HIGH", axes)


@pytest.mark.parametrize("seed", [21, 22, 23])
@pytest.mark.parametrize("exhaustive_below", [0, 10_000])
@pytest.mark.parametrize("gate", [CATEGORY_ONLY, APPROVED, approved_gate("bearing.element", "valve.type")])
def test_random_populations_agree_pair_by_pair(gate, exhaustive_below, seed):
    rng = random.Random(seed)
    donors = [part(f"D{i:03d}", _random_ref(rng), price=str(80 + i), group=rng.choice(["G1", "G1", "G2"])) for i in range(60)]
    targets = [part(f"T{i:02d}", _random_ref(rng), price=str(90 + 3 * i), group=rng.choice(["G1", "G2"])) for i in range(12)]
    for target, vector in zip(targets, two_stage(targets, donors, gate, exhaustive_below=exhaustive_below)):
        reference = exact(target, donors, gate)
        assert rejections(vector) == rejections(reference)
        assert chosen(vector) == chosen(reference) and vector.eligible_candidates == reference.eligible_candidates
        # and both equal the pure rule applied to every eligible donor
        outcomes = [decide(target.classification, d.classification, gate.hard_axes) for d in donors]
        assert rejections(reference).get(CATEGORY, 0) == outcomes.count(GateOutcome.CATEGORY_MISMATCH)
        assert rejections(reference).get(AXIS, 0) == outcomes.count(GateOutcome.SUBCATEGORY_AXIS_MISMATCH)


def test_the_vectorised_encoding_reads_the_same_confidence_sets_as_the_rule():
    """Encoded, a LOW side has no category and no axis; a MEDIUM side has a category and no axis; only HIGH has both."""
    axes = frozenset({"bearing.element"})
    low, medium, high = (ref(c, "bearing", "ball") for c in CONFIDENCES)
    assert encode(low, axes)["category"] is None and encode(low, axes)["family:bearing.element"] is None
    assert encode(medium, axes)["category"] == "bearing" and encode(medium, axes)["family:bearing.element"] is None
    assert encode(high, axes)["category"] == "bearing" and encode(high, axes)["family:bearing.element"] == "ball"
    odd_medium = ClassificationRef("bearing", None, "MEDIUM", (("bearing.element", "ball"),))
    assert encode(odd_medium, axes)["family:bearing.element"] is None


# ----------------------------------------- LOW is a pass-through for the gate, never for the rest of OAR


def test_low_pass_through_does_not_bypass_the_existing_eligibility_checks():
    low = ClassificationRef(None, None, "LOW")
    target = part("T", low)
    population = [
        part("OK", low),
        part("CRIT", low, criticality="CRITICAL"),  # rejected for criticality, whatever its classification
        part("MTART", low, mtart="HIBE"),  # rejected for material type
        part("SELF-LIKE", None),  # unclassified, eligible
    ]
    reference = exact(target, population, APPROVED)
    [vector] = two_stage([target], population, APPROVED)
    for result in (reference, vector):
        assert chosen(result) == ["OK", "SELF-LIKE"]
        assert rejections(result) == {
            EligibilityRejection.CRITICALITY_MISMATCH.value: 1,
            EligibilityRejection.MATERIAL_TYPE_MISMATCH.value: 1,
        }
        assert CATEGORY not in rejections(result) and AXIS not in rejections(result)


def test_low_pass_through_does_not_bypass_the_identity_check():
    """Both are LOW, so the gate passes them. The identity stage still refuses a different component type."""
    low = ClassificationRef(None, None, "LOW")
    target = part("T", low, description="BEARING BALL 6203")
    population = [part("VALVE", low, description="VALVE BALL 50MM"), part("BEARING", low, description="BEARING BALL 6204")]
    reference = exact(target, population, APPROVED, identity=True)
    [vector] = two_stage([target], population, APPROVED, identity=True)
    for result in (reference, vector):
        assert "VALVE" not in chosen(result)  # refused by identity (component type conflict), not by the gate
        assert CATEGORY not in rejections(result) and AXIS not in rejections(result)
    assert reference.stage_counts.identity_conflicts == 1
    # the gate itself passed both
    assert [oar_gate.pair_outcome(target, c, APPROVED) for c in population] == [GateOutcome.PASS, GateOutcome.PASS]


# ------------------------------------------------------------------------------------------- the flag OFF


@pytest.mark.parametrize("target_conf,candidate_conf,relation", CASES)
def test_with_the_flag_off_nothing_is_rejected_on_either_path(target_conf, candidate_conf, relation):
    target_ref, candidate_ref = pair_for(target_conf, candidate_conf, relation)
    target, candidate = part("T", target_ref), part("C", candidate_ref)
    bare_target, bare_candidate = part("T"), part("C")
    for gate in (OFF, None):
        assert rejections(exact(target, [candidate], gate)) == {}
        [vector] = two_stage([target], [candidate], gate)
        assert rejections(vector) == {}
        assert chosen(vector) == chosen(exact(bare_target, [bare_candidate])) == ["C"]
        assert oar_gate.pair_outcome(target, candidate, gate or OFF) is GateOutcome.PASS


def test_the_gate_and_its_axis_list_are_off_in_the_default_settings():
    from app.core.config import Settings

    assert Settings.model_fields["oar_category_gate_enabled"].default is False
    assert Settings.model_fields["oar_category_gate_hard_axes"].default == ""  # nothing approved


# ----------------------------------------------------------------------------------- explain / pass reasons


@pytest.mark.parametrize("target_conf,candidate_conf,relation", CASES)
def test_every_pass_has_a_reason_and_no_rejection_does(target_conf, candidate_conf, relation):
    target, candidate = pair_for(target_conf, candidate_conf, relation)
    outcome, why = explain(target, candidate, BEARING_ELEMENT)
    if outcome is GateOutcome.PASS:
        assert why is not None
        if "LOW" in (target_conf, candidate_conf):
            assert why is PassReason.NOT_CLASSIFIED_OR_LOW
        elif "MEDIUM" in (target_conf, candidate_conf):
            assert why is PassReason.SAME_CATEGORY_MEDIUM
        else:
            assert why is PassReason.SAME_CATEGORY_HIGH
    else:
        assert why is None


# --------------------------------------------------------------------------------------------- shadow mode


CONFIG = RetrievalConfig(structured_pool=50, semantic_pool=50, fused_pool=100, exhaustive_below=0)


def shadow(targets, donors, gate, **kwargs):
    return category_shadow.build_report(
        targets, donors, policy=policy(), provider=NO_TEXT, embeddings=None, price_range=Decimal(50), inventory_values={},
        config=CONFIG, gate=gate, sample_targets=100, **kwargs,
    )


def test_the_shadow_report_separates_rejections_from_each_kind_of_pass():
    targets = [
        part("TH", ref("HIGH", "bearing", "ball")),
        part("TM", ref("MEDIUM", "bearing")),
        part("TL", ref("LOW", "bearing")),
    ]
    donors = [
        part("HB", ref("HIGH", "bearing", "ball")),  # same category, both HIGH, compatible
        part("HT", ref("HIGH", "bearing", "tapered_roller")),  # same category, both HIGH, axis conflict
        part("MB", ref("MEDIUM", "bearing")),  # same category, a MEDIUM side
        part("HX", ref("HIGH", "bolt")),  # different category
        part("LO", ref("LOW", "bolt")),  # LOW
        part("NO"),  # unclassified
    ]
    r = shadow(targets, donors, APPROVED)
    # TH (HIGH bearing/ball): HB same-high; HT axis; MB same-medium; HX category; LO, NO low
    # TM (MEDIUM bearing)   : HB, HT same-medium; MB same-medium; HX category; LO, NO low
    # TL (LOW)              : all six pass because the target is LOW
    assert r.sample_pairs == 18
    assert r.sample_rejected_category == 2 and r.sample_rejected_axis == 1
    assert r.sample_passed_high == 1
    assert r.sample_passed_medium == 1 + 3  # TH-MB, and TM with HB, HT, MB
    assert r.sample_passed_low == 2 + 2 + 6
    assert (r.sample_rejected_category + r.sample_rejected_axis + r.sample_passed_high + r.sample_passed_medium
            + r.sample_passed_low) == r.sample_pairs
    # the engine's own gated run reports the same rejections for every target
    gated = list(engine.evaluate_targets(targets, donors, provider=NO_TEXT, embeddings=None, price_range=Decimal(50),
                                         inventory_values={}, policy=policy(), config=CONFIG, category_gate=APPROVED))
    assert r.rejected_by_category == sum(dict(x.rejection_counts).get(CATEGORY, 0) for x in gated) == 2
    assert r.rejected_by_axis == sum(dict(x.rejection_counts).get(AXIS, 0) for x in gated) == 1


def test_the_shadow_report_is_category_only_when_no_axis_is_approved():
    targets = [part("T", ref("HIGH", "bearing", "ball"))]
    donors = [part("HT", ref("HIGH", "bearing", "tapered_roller")), part("HX", ref("HIGH", "bolt"))]
    r = shadow(targets, donors, CATEGORY_ONLY)
    assert r.gate_hard_axes == () and r.rejected_by_axis == 0 and r.rejected_by_category == 1
    assert r.sample_passed_high == 1  # the axis conflict is not applied, so the pair passes as same-category HIGH
    text = category_shadow.render(r, limit=3)
    assert "approved hard axes applied: none" in text and "category-only" in text
    assert "PREVIEW OF UNAPPROVED AXES" not in text


def test_a_preview_of_unapproved_axes_is_labelled_as_one():
    targets = [part("T", ref("HIGH", "bearing", "ball"))]
    donors = [part("HT", ref("HIGH", "bearing", "tapered_roller"))]
    preview = GateConfig.preview()  # the ONLY way to apply unapproved axes; flagged, and refused by a real run
    r = shadow(targets, donors, preview)
    assert r.rejected_by_axis == 1 and r.unapproved_axes_preview is True
    text = category_shadow.render(r, limit=3)
    assert "PREVIEW OF UNAPPROVED AXES" in text and "NOT approved" in text
    for expected_line in ("passed: a side is LOW or unclassified", "passed: same category, a side is MEDIUM",
                          "rejected: different category", "rejected: hard-axis or cross-axis rule"):
        assert expected_line in text


def test_running_the_shadow_report_changes_no_recommendation():
    targets = [part("T", ref("HIGH", "bearing")), part("L", ref("LOW", "bearing"))]
    donors = [part("B", ref("HIGH", "bearing")), part("X", ref("HIGH", "bolt"))]
    before = [chosen(r) for r in two_stage(targets, donors, None)]
    shadow(targets, donors, APPROVED)
    assert [chosen(r) for r in two_stage(targets, donors, None)] == before
    assert targets[0].classification == ref("HIGH", "bearing") and len(donors) == 2  # inputs untouched
