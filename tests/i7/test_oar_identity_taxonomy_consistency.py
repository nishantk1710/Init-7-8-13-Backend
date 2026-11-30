"""The old identity vocabulary and the new taxonomy must never give contradictory component decisions.

``oar.identity`` has its own 22-type component vocabulary (a pair-level check, applied after scoring). The new
taxonomy classifies each material up front. They are two views of the same words and must not disagree in the one
direction that matters: if identity says two descriptions name INCOMPATIBLE types, the taxonomy must not put them
in the SAME category -- otherwise one mechanism would let through what the other refuses.

The reverse is allowed and expected: the taxonomy is STRICTER (it keeps bolt, screw and stud apart; seal, gasket and
O-ring apart), where identity lumps them. Both only ever REJECT, and a candidate must pass both, so the stricter
rule simply wins. The set of identity types the taxonomy splits is pinned below: a new divergence must be added
here on purpose.

Until the business approves the taxonomy, ``identity.py`` is not changed or replaced.
"""

from __future__ import annotations

from itertools import combinations

from app.initiatives.i7.oar import identity
from app.initiatives.i7.policy.thresholds import SimilarityPolicy
from app.shared.material_classification import classify_material

VOCABULARY = identity.Vocabulary()


def categories_of(spec) -> set[str]:
    found = set()
    for pattern in spec.patterns:
        result = classify_material(f"{pattern} PN:123456", material_type="ERSA")
        if result.category is not None:
            found.add(result.category)
    return found


def test_identity_types_that_conflict_never_share_a_taxonomy_category():
    by_type = {spec.name: categories_of(spec) for spec in identity.DEFAULT_COMPONENT_TYPES}
    checked = 0
    for a, b in combinations(identity.DEFAULT_COMPONENT_TYPES, 2):
        left, right = VOCABULARY.profile(a.patterns[0]), VOCABULARY.profile(b.patterns[0])
        if identity.compatible(left, right) or identity.compatible(right, left):
            continue  # identity does not call these a conflict (e.g. sensor / proximity sensor)
        checked += 1
        assert not (by_type[a.name] & by_type[b.name]), (
            f"identity treats {a.name} and {b.name} as conflicting types but the taxonomy puts both in "
            f"{by_type[a.name] & by_type[b.name]}"
        )
    assert checked > 150  # a real sweep: most of the 231 pairs of identity types are conflicts


def test_every_identity_type_is_known_to_the_taxonomy():
    for spec in identity.DEFAULT_COMPONENT_TYPES:
        assert categories_of(spec), f"no pattern of identity type {spec.name!r} classifies to any taxonomy category"


def test_the_taxonomy_is_stricter_than_identity_in_exactly_these_places():
    """Identity types whose patterns the taxonomy sends to MORE than one category."""
    split = {spec.name: categories_of(spec) for spec in identity.DEFAULT_COMPONENT_TYPES}
    split = {name: cats for name, cats in split.items() if len(cats) > 1}
    assert split == {
        "bolt": {"bolt", "screw", "stud"},  # identity: BOLT, SCREW, STUD are one type
        "seal": {"seal", "gasket", "oring"},  # identity: SEAL, GASKET, O-RING are one type
    }, split


def test_a_proximity_switch_and_a_proximity_sensor_are_one_category_as_identity_says():
    assert classify_material("PROXIMITY SWITCH 24V PN:1234567").category == "sensor"
    assert classify_material("INDUCTIVE SENSOR 60MM PN:H1781161").category == "sensor"
    assert classify_material("PROXIMITY SENSOR M18 PN:1234567").category == "sensor"


def test_where_identity_is_stricter_the_gate_does_not_undo_it():
    """A pair identity rejects stays rejected: the gate runs on the candidates identity has not yet seen, and
    nothing in it can turn a rejection into an acceptance."""
    from app.initiatives.i7.oar.types import IdentityStatus

    config = identity.config_for(SimilarityPolicy())
    verdict = identity.assess_descriptions(
        "BEARING BALL 6203", "VALVE BALL 50MM", same_material_group=True, text_similarity=None, config=config
    )
    assert verdict.status is IdentityStatus.REJECTED_COMPONENT_CONFLICT
