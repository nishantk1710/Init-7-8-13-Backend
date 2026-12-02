"""The compatibility policy (``app.shared.material_classification.compatibility``) and its use by OAR.

Expected outcomes are written down from what the parts ARE (real production descriptions, 2026-12-02) and from the
decisions recorded in docs/i07_material_classification.md -- never computed from the policy itself.

Pinned here:
* three outcomes; INSUFFICIENT_EVIDENCE never rejects;
* shared words, equal dimensions and identical wording are not evidence of compatibility -- only identity is;
* the hex-head vs socket-drive rule exists, is PROPOSED, is inactive by default, cannot be switched on by
  configuration, and does what it says when previewed (or once approved);
* the exact and the vectorised retrieval paths make the same decision for every pair, the rule included, and a
  donor the rule rejects cannot take a shortlist slot.
"""

from __future__ import annotations

import dataclasses
import random

import pytest

from app.shared.material_classification import classify_material, compatibility
from app.shared.material_classification.compatibility import Compatibility, assess
from app.shared.material_classification.gate import GateConfig, GateOutcome, decide
from app.shared.material_classification.taxonomy import APPROVED, PROPOSED
from tests.i7.test_oar_category_gate import AXIS, CATEGORY, H, LOW, M, chosen, exact, part, rejections, two_stage

RULE = "screw.hex_head_vs_socket_drive"
COMPATIBLE, INCOMPATIBLE, INSUFFICIENT = (
    Compatibility.COMPATIBLE, Compatibility.INCOMPATIBLE, Compatibility.INSUFFICIENT_EVIDENCE,
)
WITH_RULE = frozenset({RULE})


def ref(description, mtart="ERSA"):
    return classify_material(description, material_type=mtart).ref()


# The 24 production screws that name a socket drive AND the word HEX (extracted 2026-12-02). Every one is a socket
# screw: the HEX is the hexagon socket.
SOCKET_SCREWS = [
    "SCREW,SOCKET HEAD,HEX PN:AF00500566", "SCREW,SOCKET HEAD,HEX PN:AF00500783", "SCREW,SOCKET HEAD,HEXAGON PN:AF00500308",
    "SCREW,SOCKET HEAD,HEX AF00500329", "SCREW,SOCKET HEAD,HEX AF00500181", "SCREW,SOCKET HEAD,HEX PN:AF00500781",
    "SCREW,SOCKET HEAD,HEX PN:AF00500564", "SCREW,SOCKET HEAD,HEX PN:AF00500447", "SCREW,SOCKET HEAD,HEXAGON PN:AF00500952",
    "SCREW, SOCKET HEAD HEX M24X120(12.9)", "CAP SCREW HEX ALLEN M20X2,5X240 GR12.9 D", "CAP SCREW HEX ALLEN HEAD8X1.25X40MM S/S",
    "CAP SCREW HEX ALLEN M20X2.5X80MM GR12.9", "CAP SCREW HEX ALLEN 20X2.5X120MM GR12.9", "CAP SCREW HEX ALLEN 24X3X200MM GR12.9",
    "CAP SCREW M16X2X90MM GR12.9 HEX ALLEN", "SCREW,SOCKET HEAD,HEXAGON PN:AF00500776", "SCREW,SOCKET HEAD,HEX PN:AF00500331",
    "SCREW, SOCKET HEAD,HEXAGON PN:AF00500141", "SCREW,SOCKET HEAD,HEXAGON PN:AF00500633", "SCREW,SOCKET HEAD,HEXAGON PN:AF00500787",
    "SCREW SOCKET HEAD HEXAGON PN:AF00500939", "SCREW SOCKET HEAD HEXAGON PN:AF00500831", "SCREW,SOCKET HEAD,HEXAGON PN:AF00500952",
]
HEX_HEAD_SCREWS = [
    "SCREW HEX HEAD FULL THREAD PN:AF00101124",  # non-prod 5000063917: the target of the reported false match
    "SET SCREW HT M12 X 50MM HEX. HEAD GR. 8.",
    "HEX SCREW M8*16 - A4 - DIN933 1555",
    "SCREW,HEXAGON HEAD(F/THREAD)PN:06530384",
]


# ------------------------------------------------------------------------------------------ three outcomes


def test_the_reported_false_match_is_incompatible_on_identity():
    d = assess(ref("SCREW HEX HEAD FULL THREAD PN:AF00101124"), ref("SCREW FULL THR ROD M20X1000MM GR.4.8"))
    assert (d.outcome, d.reason) == (INCOMPATIBLE, "CATEGORY_MISMATCH")
    assert d.conflicts == ("category: screw != threaded_rod",)
    assert d.target_identity.startswith("screw/HIGH") and d.candidate_identity == "threaded_rod/HIGH"
    assert d.policy_version == compatibility.POLICY_VERSION


@pytest.mark.parametrize(
    "target, candidate",
    [
        ("SCREW HEX HEAD M20 FULL THREAD", "SCREW FULL THR ROD M20X1000MM GR.4.8"),  # same diameter: still a rod  # variant
        ("SCREW HEX HEAD FULL THREAD PN:AF00101124", "SCREW FULL THREADED HT ROD M39 X 1000MM"),  # shared SCREW + THREAD
        ("BOLT HIGH TENSILE M20X160MM HEX HEAD 8.8", "SCREW HEX HEAD FULL THREAD PN:AF00101124"),  # screw vs bolt (decision 3)
        ("STUD BOLT PN5541761300", "BOLT HIGH TENSILE M20X160MM HEX HEAD 8.8"),  # STUD BOLT is a stud
    ],
)
def test_shared_words_and_equal_dimensions_do_not_make_two_components_compatible(target, candidate):
    assert assess(ref(target), ref(candidate)).outcome is INCOMPATIBLE


def test_unknown_identity_is_insufficient_evidence_even_for_identical_wording():
    # identical descriptions share every word; the classifier could not tell what the part is, so neither can we
    low = ref("SPRING TOGGLE BOLT M5 X 50MM SCREW")
    d = assess(low, low)
    assert (d.outcome, d.reason, d.target_identity) == (INSUFFICIENT, "NOT_CLASSIFIED_OR_LOW", "LOW")
    assert assess(ref("HEX SCREW M8*16 - A4 - DIN933 1555"), None).outcome is INSUFFICIENT


def test_insufficient_evidence_never_rejects():
    for left, right in ((LOW, H("screw")), (H("screw"), LOW), (None, M("bolt")), (LOW, None)):
        assert decide(left, right, frozenset(), rules=WITH_RULE) is GateOutcome.PASS


def test_medium_is_compared_on_category_only():
    medium = ref("CAPSCREW PN:5531022800")  # CAP sets neither head nor drive: MEDIUM
    assert medium.confidence == "MEDIUM"
    for socket in SOCKET_SCREWS[:3]:
        d = assess(medium, ref(socket), rules=WITH_RULE)
        assert (d.outcome, d.reason) == (COMPATIBLE, "SAME_CATEGORY_MEDIUM")


def test_attributes_are_never_read():
    # same identity; diameter, length, grade, material and standard all differ or are missing
    d = assess(ref("HEX SCREW M8*16 - A4 - DIN933 1555"), ref("SET SCREW M30 X 120MM HEX GALVANIZED GR."), rules=WITH_RULE)
    assert (d.outcome, d.reason) == (COMPATIBLE, "SAME_CATEGORY_HIGH")


# ----------------------------------------------------------------------------- the hex head vs socket rule


def test_the_rule_exists_and_is_proposed():
    rule = compatibility.RULES_BY_ID[RULE]
    assert (rule.status, rule.category) == (PROPOSED, "screw")
    assert {r.status for r in compatibility.RULES} == {PROPOSED}  # nothing new is approved
    assert compatibility.approved_rules() == frozenset()


@pytest.mark.parametrize("socket", SOCKET_SCREWS)
@pytest.mark.parametrize("hex_head", HEX_HEAD_SCREWS)
def test_hex_head_vs_socket_screw_is_compatible_while_the_rule_is_inactive(hex_head, socket):
    assert assess(ref(hex_head), ref(socket)).outcome is COMPATIBLE


@pytest.mark.parametrize("socket", SOCKET_SCREWS)
@pytest.mark.parametrize("hex_head", HEX_HEAD_SCREWS)
def test_with_the_rule_applied_hex_head_vs_socket_screw_is_incompatible_both_ways(hex_head, socket):
    for left, right in ((hex_head, socket), (socket, hex_head)):
        d = assess(ref(left), ref(right), rules=WITH_RULE)
        assert (d.outcome, d.reason, d.conflicts) == (INCOMPATIBLE, "CROSS_AXIS_CONFLICT", (RULE,)), (left, right)


def test_the_rule_does_not_touch_pairs_it_is_not_about():
    socket_a, socket_b = ref(SOCKET_SCREWS[0]), ref("CAP SCREW HEX ALLEN M20X2.5X80MM GR12.9")
    hex_a, hex_b = ref(HEX_HEAD_SCREWS[1]), ref(HEX_HEAD_SCREWS[2])
    countersunk_socket = ref("CAP SCREW CSK HT M16 X 40MM SOCKET HEAD")
    assert assess(socket_a, socket_b, rules=WITH_RULE).outcome is COMPATIBLE
    assert assess(hex_a, hex_b, rules=WITH_RULE).outcome is COMPATIBLE
    assert assess(socket_a, countersunk_socket, rules=WITH_RULE).outcome is COMPATIBLE  # both socket-driven
    # a screw stating no head and no drive is MISSING evidence, never a conflict
    no_head = ref("SCREW CAP HIGH TENSILE STEEL 6X35MM")
    assert assess(hex_a, no_head, rules=WITH_RULE).outcome is COMPATIBLE


def test_hex_beside_a_socket_is_read_as_the_drive_so_the_rule_sees_a_socket_screw():
    allen = ref("CAP SCREW HEX ALLEN M20X2.5X80MM GR12.9")
    assert dict(allen.axes) == {"screw.drive": "socket"}
    assert assess(ref("HEX SCREW M8*16 - A4 - DIN933 1555"), allen, rules=WITH_RULE).outcome is INCOMPATIBLE


@pytest.mark.parametrize(
    "description, category",
    [
        ("SOCKET HEAD CAP SCREW M8", "screw"),  # SOCKET HEAD on a screw: the drive
        ("SOCKET WRENCH 19MM", "tool"),  # SOCKET WRENCH: a tool  # variant
        ("SETSCREW SOCKET PN:AF01000314", None),  # bare SOCKET beside a screw: ambiguous, not forced into either
    ],
)
def test_socket_is_read_from_its_context(description, category):
    r = classify_material(description, material_type="ERSA")
    assert r.category == category, description


def test_full_thread_is_coverage_and_threaded_rod_is_identity():
    screw = classify_material("SCREW HEX HEAD FULL THREAD PN:AF00101124", material_type="ERSA")
    rod = classify_material("SCREW FULL THR ROD M20X1000MM GR.4.8", material_type="ERSA")
    assert (screw.category, rod.category) == ("screw", "threaded_rod")
    assert [a.value for a in screw.attributes if a.name == "thread_coverage"] == ["full"]


# ------------------------------------------------------------------------------------------------- approval


def test_configuration_cannot_switch_on_a_proposed_rule():
    with pytest.raises(ValueError, match="not approved"):
        GateConfig(enabled=True, rules=WITH_RULE)
    with pytest.raises(ValueError, match="not approved"):
        GateConfig.from_settings(True, "", RULE)
    with pytest.raises(ValueError, match="unknown compatibility rule"):
        GateConfig.from_settings(True, "", "no.such.rule")


def test_the_default_gate_has_no_rule_and_a_disabled_gate_ignores_rules():
    assert GateConfig.from_settings(True).rules == frozenset()
    assert GateConfig.from_settings(False, "", "anything at all").rules == frozenset()


def test_a_preview_applies_proposed_rules_but_can_never_drive_a_real_run():
    preview = GateConfig.preview(axes=(), rules=None)
    assert preview.is_preview and preview.rules == compatibility.proposed_rules()
    with pytest.raises(ValueError, match="PREVIEW"):
        preview.ensure_approved()


def test_once_approved_the_rule_can_be_selected(monkeypatch):
    approved = dataclasses.replace(compatibility.RULES_BY_ID[RULE], status=APPROVED)
    monkeypatch.setitem(compatibility.RULES_BY_ID, RULE, approved)
    gate = GateConfig.from_settings(True, "", RULE).ensure_approved()
    assert gate.rules == WITH_RULE and not gate.is_preview


def test_rules_change_the_run_key():
    none, preview = GateConfig.from_settings(True), GateConfig.preview(axes=(), rules=None)
    assert none.identity_hash() != preview.identity_hash()


def test_the_policy_version_is_in_the_run_key(monkeypatch):
    gate = GateConfig.from_settings(True)
    before = gate.identity_hash()
    monkeypatch.setattr(compatibility, "POLICY_VERSION", "compat-test")
    assert gate.identity_hash() != before


# ------------------------------------------------------------------------- the two retrieval paths (OAR)

PREVIEW = GateConfig.preview(axes=(), rules=None)  # category check + the proposed rule; shadow-only


def screw(head=None, drive=None, confidence="HIGH"):
    axes = tuple((a, v) for a, v in (("screw.head", head), ("screw.drive", drive)) if v)
    return H("screw", **{a.replace(".", "__"): v for a, v in axes}) if confidence == "HIGH" else M("screw")


def test_on_the_exact_path_the_rule_rejects_only_when_applied():
    target = part("T", classification=screw(head="hexagon"))
    population = [part("HEX", classification=screw(head="hexagon")), part("SOCKET", classification=screw(drive="socket")),
                  part("CSK_SOCKET", classification=screw(head="countersunk", drive="socket")),
                  part("NO_HEAD", classification=screw()), part("MED", classification=screw(confidence="MEDIUM"))]
    assert chosen(exact(target, population, GateConfig.from_settings(True))) == ["CSK_SOCKET", "HEX", "MED", "NO_HEAD", "SOCKET"]
    result = exact(target, population, PREVIEW)
    assert chosen(result) == ["HEX", "MED", "NO_HEAD"]
    assert rejections(result) == {AXIS: 2}


def random_screw(rng):
    return rng.choice([
        screw(head="hexagon"), screw(drive="socket"), screw(head="countersunk", drive="socket"), screw(head="countersunk"),
        screw(), screw(confidence="MEDIUM"), H("bolt", bolt__type="hexagon"), H("threaded_rod"), LOW, None,
    ])


def random_screw_population(seed, donors=60, targets=12):
    rng = random.Random(seed)
    donor_parts = [part(f"D{i:03d}", classification=random_screw(rng), price=str(80 + i), group=rng.choice(["G1", "G1", "G2"]))
                   for i in range(donors)]
    target_parts = [part(f"T{i:02d}", classification=random_screw(rng), price=str(90 + i * 3)) for i in range(targets)]
    return target_parts, donor_parts


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("exhaustive_below", [0, 10_000])
def test_exact_and_vectorised_paths_agree_with_the_rule_applied(seed, exhaustive_below):
    targets, donors = random_screw_population(seed)
    staged = two_stage(targets, donors, PREVIEW, exhaustive_below=exhaustive_below)
    for target, vector in zip(targets, staged):
        reference = exact(target, donors, PREVIEW)
        assert rejections(vector) == rejections(reference), target.sap_material_number
        assert vector.eligible_candidates == reference.eligible_candidates
        assert chosen(vector) == chosen(reference)


def test_every_vectorised_rejection_count_equals_the_policy():
    for seed in (21, 22, 23):
        targets, donors = random_screw_population(seed, donors=50, targets=20)
        for target, result in zip(targets, two_stage(targets, donors, PREVIEW, exhaustive_below=0)):
            eligible = [d for d in donors if d.criticality == target.criticality and d.material_type == target.material_type]
            outcomes = [decide(target.classification, d.classification, PREVIEW.hard_axes, rules=PREVIEW.rules) for d in eligible]
            counted = rejections(result)
            assert counted.get(CATEGORY, 0) == outcomes.count(GateOutcome.CATEGORY_MISMATCH)
            assert counted.get(AXIS, 0) == outcomes.count(GateOutcome.SUBCATEGORY_AXIS_MISMATCH)


def test_the_populations_do_exercise_the_rule():
    targets, donors = random_screw_population(1)
    assert sum(rejections(exact(t, donors, PREVIEW)).get(AXIS, 0) for t in targets) > 0


def test_a_donor_the_rule_rejects_cannot_take_a_shortlist_slot():
    target = part("T", classification=screw(head="hexagon"), price="100")
    decoys = [part(f"X{i:02d}", classification=screw(drive="socket"), price="100") for i in range(20)]
    right = [part(f"R{i}", classification=screw(head="hexagon"), price=str(110 + 4 * i)) for i in range(8)]
    tiny = dict(pool=5, exhaustive_below=0, k=5)
    [off] = two_stage([target], decoys + right, GateConfig.from_settings(True), **tiny)
    assert set(chosen(off)) <= {d.sap_material_number for d in decoys}
    [on] = two_stage([target], decoys + right, PREVIEW, **tiny)
    assert chosen(on) and set(chosen(on)) <= {d.sap_material_number for d in right}


def test_with_no_rule_selected_the_gate_behaves_exactly_as_before():
    targets, donors = random_screw_population(7)
    category_only = GateConfig.from_settings(True)
    for target in targets:
        result = exact(target, donors, category_only)
        assert AXIS not in rejections(result)  # no axis approved and no rule selected: category only
