"""Hard-axis approval and the OAR run key.

* An axis may reject only if the TAXONOMY approves it (``Axis.status == 'approved'`` and ``enforcement == 'hard'``).
  ``OAR_CATEGORY_GATE_HARD_AXES`` only selects among approved axes; naming a proposed one is an error. NOTHING IS
  APPROVED today, and one test pins that, so approving an axis is a deliberate, reviewed edit that must update it.
* A ``GateConfig`` validates when it is built, so constructing one directly cannot skip the check, and an OAR run checks
  again before it does anything. The only way to apply unapproved axes is ``GateConfig.preview()`` (shadow only).
* When the gate is on, the run key carries ``+cat-gate:<12 hex>`` over the classifier/taxonomy version, the taxonomy data
  fingerprint and the enabled axes. With the gate off the key is exactly what it was.

``tests/i7/gate_approval.py`` approves axes TEMPORARILY inside a test; it is the test-side equivalent of editing the
taxonomy and nothing in production can do it.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.initiatives.i7.oar import category_shadow, engine, service
from app.initiatives.i7.oar.retrieval import RetrievalConfig
from app.initiatives.i7.oar.text_similarity import PrecomputedEmbeddingProvider
from app.initiatives.i7.oar.types import (
    ALGORITHM_VERSION,
    CATEGORY_GATE_SUFFIX,
    NO_SAFETY_STOCK_SUFFIX,
    CandidateAttributes,
    EligibilityRejection,
    algorithm_version_for,
)
from app.initiatives.i7.policy import PolicyDocument
from app.initiatives.i7.policy.dev_fixtures import load_mock_max_stock_policy, load_mock_service_level_policy
from app.initiatives.i7.policy.thresholds import SimilarityPolicy
from app.models.i7_oar import OarRun
from app.shared.material_classification import ClassificationRef, GateConfig, version
from app.shared.material_classification import taxonomy as taxonomy_module
from app.shared.material_classification.taxonomy import APPROVED, PROPOSED, TAXONOMY
from tests.i7.gate_approval import approved_gate, axes_approved

NO_TEXT = PrecomputedEmbeddingProvider(None)
AXIS = EligibilityRejection.SUBCATEGORY_AXIS_MISMATCH.value
CATEGORY = EligibilityRejection.CATEGORY_MISMATCH.value


# ------------------------------------------------------------------------------------ nothing is approved


def test_no_axis_is_approved_by_this_change():
    """Pinned on purpose: approving an axis is a business decision made in the taxonomy. When one is approved, this
    test and the taxonomy version/fingerprint change together, in the same reviewed commit."""
    assert {a.status for a in TAXONOMY.axes.values()} == {PROPOSED}
    assert TAXONOMY.approved_hard_axes() == frozenset()
    assert len(TAXONOMY.hard_axes()) == 15  # proposed as hard, none of them approved (v0.4 added screw.drive)


def test_the_taxonomy_refuses_an_unknown_status():
    bad = dataclasses.replace(next(iter(taxonomy_module.AXES)), status="maybe")
    with pytest.raises(ValueError, match="status must be"):
        taxonomy_module._validate(taxonomy_module.CATEGORIES, (bad,) + tuple(taxonomy_module.AXES[1:]))


# --------------------------------------------------------------------------- 1-5: what configuration may enable


def test_an_approved_axis_can_be_enabled():
    with axes_approved("bearing.element", "valve.type"):
        assert TAXONOMY.approved_hard_axes() == {"bearing.element", "valve.type"}
        config = GateConfig.from_settings(True, "bearing.element, valve.type")
        assert config.enabled and config.hard_axes == {"bearing.element", "valve.type"} and not config.is_preview
        assert config.ensure_approved() is config
        assert GateConfig.from_settings(True, "valve.type").hard_axes == {"valve.type"}  # a subset is fine
    assert TAXONOMY.approved_hard_axes() == frozenset()  # and nothing leaked out of the block


def test_a_proposed_axis_cannot_be_enabled_through_configuration():
    for axis_id in sorted(TAXONOMY.hard_axes()):
        with pytest.raises(ValueError, match="not approved") as caught:
            GateConfig.from_settings(True, axis_id)
        assert axis_id in str(caught.value) and "taxonomy" in str(caught.value) and "Axis.status" in str(caught.value)
    # approving ONE does not approve the rest
    with axes_approved("bearing.element"):
        GateConfig.from_settings(True, "bearing.element")
        with pytest.raises(ValueError, match="valve.type"):
            GateConfig.from_settings(True, "bearing.element,valve.type")


def test_a_soft_axis_cannot_be_enabled_even_if_it_were_marked_approved():
    assert TAXONOMY.axes["valve.actuation"].enforcement == "soft"
    with pytest.raises(ValueError, match="not exclusive hard axes"):
        GateConfig.from_settings(True, "valve.actuation")
    with axes_approved("valve.actuation"):  # approval alone does not make a soft axis hard
        with pytest.raises(ValueError, match="not exclusive hard axes"):
            GateConfig.from_settings(True, "valve.actuation")
        assert "valve.actuation" not in TAXONOMY.approved_hard_axes()


def test_an_unknown_axis_raises_a_clear_error_naming_it():
    with pytest.raises(ValueError, match=r"unknown subcategory axis id\(s\): \['no.such.axis'\]"):
        GateConfig.from_settings(True, "no.such.axis")
    with pytest.raises(ValueError) as caught:  # every problem is reported, not just the first
        GateConfig.from_settings(True, "no.such.axis,valve.actuation,bearing.element")
    text = str(caught.value)
    assert "unknown" in text and "no.such.axis" in text and "not exclusive" in text and "valve.actuation" in text
    assert "not approved" in text and "bearing.element" in text


def test_blank_configuration_enables_no_hard_axis_checks():
    for blank in ("", "   ", ",", " , ,"):
        config = GateConfig.from_settings(True, blank)
        assert config.enabled and config.hard_axes == frozenset() and config.ensure_approved() is config
    assert GateConfig.from_settings(True).hard_axes == frozenset()  # the default argument is blank too
    # and it really is category-only on both retrieval paths: a conflicting hard axis is not applied
    target = part("T", ref("HIGH", "bearing", "ball"))
    candidate = part("C", ref("HIGH", "bearing", "tapered_roller"))
    blank = GateConfig.from_settings(True, "")
    assert chosen(exact(target, [candidate], blank)) == ["C"]
    assert chosen(two_stage([target], [candidate], blank)[0]) == ["C"]


def test_a_disabled_gate_does_not_read_its_axis_list():
    """Flag OFF must keep working whatever is left in the environment: nothing is read, nothing is validated."""
    off = GateConfig.from_settings(False, "no.such.axis,valve.actuation,bearing.element")
    assert not off.enabled and off.hard_axes == frozenset()
    assert off.ensure_approved() is off


# ------------------------------------------- 6: the shadow preview is separate, flagged and can never drive a run


def test_a_preview_applies_proposed_axes_but_is_flagged_and_refused_for_real_runs():
    preview = GateConfig.preview()
    assert preview.enabled and preview.is_preview and preview.hard_axes == TAXONOMY.hard_axes()
    assert TAXONOMY.approved_hard_axes() == frozenset()  # sizing a proposal approves nothing
    with pytest.raises(ValueError, match="PREVIEW"):
        preview.ensure_approved()
    assert not GateConfig.from_settings(True, "").is_preview  # configuration can never produce a preview
    # it is still validated for what it can be: unknown or soft axes are refused even as a preview
    with pytest.raises(ValueError, match="not exclusive"):
        GateConfig.preview(["valve.actuation"])
    with pytest.raises(ValueError, match="unknown"):
        GateConfig.preview(["no.such.axis"])
    assert GateConfig.preview(["bearing.element"]).hard_axes == {"bearing.element"}


def test_a_preview_shows_the_effect_of_proposed_axes_that_a_real_gate_does_not_apply():
    target = part("T", ref("HIGH", "bearing", "ball"))
    donors = [part("TAPER", ref("HIGH", "bearing", "tapered_roller")), part("BALL", ref("HIGH", "bearing", "ball"))]
    real = GateConfig.from_settings(True, "")  # category-only: nothing approved
    assert chosen(exact(target, donors, real)) == ["BALL", "TAPER"] and rejections(exact(target, donors, real)) == {}
    preview = GateConfig.preview()
    assert chosen(exact(target, donors, preview)) == ["BALL"] and rejections(exact(target, donors, preview)) == {AXIS: 1}
    assert chosen(two_stage([target], donors, preview)[0]) == ["BALL"]  # the vectorised path agrees

    report = category_shadow.build_report(
        [target], donors, policy=policy(), provider=NO_TEXT, embeddings=None, price_range=Decimal(50),
        inventory_values={}, config=CONFIG, gate=preview, sample_targets=10,
    )
    assert report.unapproved_axes_preview is True and report.rejected_by_axis == 1
    assert "PREVIEW OF UNAPPROVED AXES" in category_shadow.render(report, limit=2)
    normal = category_shadow.build_report(
        [target], donors, policy=policy(), provider=NO_TEXT, embeddings=None, price_range=Decimal(50),
        inventory_values={}, config=CONFIG, gate=real, sample_targets=10,
    )
    assert normal.unapproved_axes_preview is False and normal.rejected_by_axis == 0


def test_the_shadow_script_refuses_a_proposed_axis_and_points_at_the_preview(capsys):
    from scripts import oar_category_shadow

    assert oar_category_shadow.main(["--hard-axes", "bearing.element"]) == 2
    err = capsys.readouterr().err
    assert "not approved" in err and "--hard-axes proposed" in err


def test_an_oar_run_refuses_unapproved_axes_before_touching_the_database(monkeypatch):
    def no_database(*args, **kwargs):
        raise AssertionError("the run must refuse before it opens a database session")

    monkeypatch.setattr(service, "get_sessionmaker", no_database)
    fake = SimpleNamespace(oar_category_gate_enabled=True, oar_category_gate_hard_axes="bearing.element")
    monkeypatch.setattr("app.core.config.get_settings", lambda: fake)
    with pytest.raises(ValueError, match="not approved"):
        service.run_oar_similarity(policy())


def test_an_oar_run_refuses_a_preview_configuration(monkeypatch):
    monkeypatch.setattr("app.core.config.get_settings",
                        lambda: SimpleNamespace(oar_category_gate_enabled=True, oar_category_gate_hard_axes=""))
    monkeypatch.setattr(GateConfig, "from_settings", classmethod(lambda cls, enabled, axes="": GateConfig.preview()))
    monkeypatch.setattr(service, "get_sessionmaker", lambda: pytest.fail("must refuse before any session"))
    with pytest.raises(ValueError, match="PREVIEW"):
        service.run_oar_similarity(policy())


# --------------------------------------------------------- 7: a directly built config cannot skip the approval


def test_direct_construction_cannot_bypass_approval():
    with pytest.raises(ValueError, match="not approved"):
        GateConfig(enabled=True, hard_axes=frozenset({"bearing.element"}))
    with pytest.raises(ValueError, match="not approved"):
        GateConfig(True, {"valve.type", "nut.shape"})  # any iterable, positional
    with pytest.raises(ValueError, match="unknown"):
        GateConfig(enabled=True, hard_axes=frozenset({"no.such.axis"}))
    with pytest.raises(ValueError, match="not exclusive"):
        GateConfig(enabled=True, hard_axes=frozenset({"valve.actuation"}))
    # copying a valid config with other axes validates the copy
    with pytest.raises(ValueError, match="not approved"):
        dataclasses.replace(GateConfig.from_settings(True, ""), hard_axes=frozenset({"bearing.element"}))
    # enabling a disabled config that holds unapproved axes validates it too
    sleeper = GateConfig(enabled=False, hard_axes=frozenset({"bearing.element"}))  # applies nothing, so allowed
    with pytest.raises(ValueError, match="not approved"):
        dataclasses.replace(sleeper, enabled=True)


def test_an_oar_run_checks_again_at_the_point_of_use():
    """Whatever route built it, ``ensure_approved`` is the last word: a config that was approved when built but no
    longer is, or whose fields were forced, is refused before it can drive a run."""
    config = approved_gate("bearing.element")  # valid when built...
    assert config.enabled and config.hard_axes == {"bearing.element"}
    with pytest.raises(ValueError, match="not approved"):  # ...but the taxonomy no longer approves it
        config.ensure_approved()
    forced = GateConfig.from_settings(True, "")
    object.__setattr__(forced, "hard_axes", frozenset({"bearing.element"}))  # bypassing the constructor
    with pytest.raises(ValueError, match="not approved"):
        forced.ensure_approved()
    with axes_approved("bearing.element"):
        assert config.ensure_approved() is config  # approved in the taxonomy: accepted


# --------------------------------------------------------------------------------------------- the run key


def stub_policy(*, safety_stock: bool = True):
    return SimpleNamespace(safety_stock=SimpleNamespace(oar_enabled=safety_stock))


def test_with_the_flag_off_the_run_keys_are_exactly_what_they_were():
    for with_ss, expected in ((True, ALGORITHM_VERSION), (False, ALGORITHM_VERSION + NO_SAFETY_STOCK_SUFFIX)):
        policy_ = stub_policy(safety_stock=with_ss)
        assert algorithm_version_for(policy_) == expected
        assert algorithm_version_for(policy_, None) == expected
        assert algorithm_version_for(policy_, GateConfig.from_settings(False)) == expected
        assert algorithm_version_for(policy_, GateConfig.from_settings(False, "bearing.element,junk")) == expected
        assert algorithm_version_for(policy_, GateConfig(enabled=False, hard_axes=frozenset({"bearing.element"}))) == expected
        assert CATEGORY_GATE_SUFFIX not in expected


def test_with_the_gate_on_the_key_has_the_gate_marker_and_a_stable_hash():
    policy_ = stub_policy()
    category_only = GateConfig.from_settings(True, "")
    key = algorithm_version_for(policy_, category_only)
    assert key.startswith(ALGORITHM_VERSION + CATEGORY_GATE_SUFFIX + ":")
    digest = key.rsplit(":", 1)[1]
    assert len(digest) == 12 and all(c in "0123456789abcdef" for c in digest)
    assert algorithm_version_for(policy_, GateConfig.from_settings(True, "")) == key  # stable across builds
    assert algorithm_version_for(policy_, GateConfig.from_settings(True, " ")) == key


def test_different_enabled_axis_lists_give_different_run_keys():
    policy_ = stub_policy()
    with axes_approved("bearing.element", "valve.type", "nut.shape"):
        keys = {
            "none": algorithm_version_for(policy_, GateConfig.from_settings(True, "")),
            "bearing": algorithm_version_for(policy_, GateConfig.from_settings(True, "bearing.element")),
            "valve": algorithm_version_for(policy_, GateConfig.from_settings(True, "valve.type")),
            "bearing+valve": algorithm_version_for(policy_, GateConfig.from_settings(True, "bearing.element,valve.type")),
            "all three": algorithm_version_for(policy_, GateConfig.from_settings(True, "bearing.element,valve.type,nut.shape")),
        }
        assert len(set(keys.values())) == len(keys), keys
        # the same axes in any order or spacing are the same key
        reordered = algorithm_version_for(policy_, GateConfig.from_settings(True, " valve.type , bearing.element "))
        assert reordered == keys["bearing+valve"]
        assert algorithm_version_for(policy_, approved_gate("valve.type", "bearing.element")) == keys["bearing+valve"]


def test_different_classifier_or_taxonomy_versions_give_different_run_keys(monkeypatch):
    config = GateConfig.from_settings(True, "")
    base = config.identity_hash()
    assert config.identity_hash(classifier_version=version.CLASSIFIER_VERSION) == base
    assert config.identity_hash(classifier_version="rules1/v0.4-draft") != base  # a new taxonomy version
    assert config.identity_hash(classifier_version="rules2/v0.3-draft") != base  # new rules
    assert config.identity_hash(fingerprint="0123456789abcdef") != base  # edited taxonomy / lexicon data

    # and through the run key itself, reading the version at call time
    policy_ = stub_policy()
    before = algorithm_version_for(policy_, config)
    monkeypatch.setattr(version, "CLASSIFIER_VERSION", "rules1/v0.4-draft")
    after = algorithm_version_for(policy_, config)
    assert after != before and after.rsplit(":", 1)[0] == before.rsplit(":", 1)[0]  # only the hash moved


def test_approving_an_axis_in_the_taxonomy_changes_the_fingerprint_and_so_the_run_key(monkeypatch):
    """The data fingerprint covers ``Axis.status``, so an approval cannot slip in without changing the key (and the
    pinned fingerprint test, which forces a TAXONOMY_VERSION bump)."""
    config = GateConfig.from_settings(True, "")
    before_fp, before_key = version.fingerprint(), algorithm_version_for(stub_policy(), config)
    approved_axes = tuple(
        dataclasses.replace(a, status=APPROVED) if a.id == "bearing.element" else a for a in taxonomy_module.AXES
    )
    monkeypatch.setattr(taxonomy_module, "AXES", approved_axes)
    assert version.fingerprint() != before_fp
    assert algorithm_version_for(stub_policy(), config) != before_key


def test_the_run_key_fits_the_database_column():
    limit = OarRun.__table__.c.algorithm_version.type.length
    assert limit == 64
    everything = GateConfig.preview()  # the most axes any config can carry (only the shape matters here)
    for with_ss in (True, False):
        for gate in (GateConfig.from_settings(True, ""), everything):
            key = algorithm_version_for(stub_policy(safety_stock=with_ss), gate)
            assert len(key) <= limit
    assert len(algorithm_version_for(stub_policy(safety_stock=False), everything)) == 17 + 6 + 9 + 1 + 12 == 45


def test_a_stored_run_made_with_other_axes_is_not_reused():
    """The reuse query matches ``OarRun.algorithm_version`` exactly (service.run_oar_similarity), so keys that differ
    can never match each other."""
    policy_ = stub_policy()
    with axes_approved("bearing.element", "valve.type"):
        stored = algorithm_version_for(policy_, GateConfig.from_settings(True, "bearing.element"))
        wanted_same = algorithm_version_for(policy_, GateConfig.from_settings(True, "bearing.element"))
        wanted_other = algorithm_version_for(policy_, GateConfig.from_settings(True, "bearing.element,valve.type"))
    assert stored == wanted_same and stored != wanted_other
    assert stored != algorithm_version_for(policy_)  # and never reused as an ungated run


# ----------------------------------------------------------------------------------------------- helpers

CONFIG = RetrievalConfig(structured_pool=50, semantic_pool=50, fused_pool=100, exhaustive_below=0)


def policy() -> PolicyDocument:
    return PolicyDocument(
        service_level=load_mock_service_level_policy(),
        max_stock=load_mock_max_stock_policy(),
        similarity=SimilarityPolicy(
            minimum_similarity=0.30, identity_validation=False, maximum_neighbours=5, minimum_neighbours=2,
            text_embedding_weight=1.0, text_fuzzy_weight=0.0,
        ),
    )


def ref(confidence: str, category: str, element: str | None = None) -> ClassificationRef:
    axes = (("bearing.element", element),) if (element and confidence == "HIGH") else ()
    return ClassificationRef(category, None, confidence, axes)


def part(number, classification=None, *, price="100"):
    return CandidateAttributes(
        sap_material_number=number, sap_plant_code="1300", criticality="NORMAL", is_active=True, history_months=24,
        material_group="G1", equipment_type=None, base_unit_of_measure="EA", circuit=None, manufacturer=None,
        unit_price=Decimal(price), description=None, material_type="ERSA", classification=classification,
    )


def exact(target, population, gate=None):
    return service.evaluate_target(target, population, NO_TEXT, Decimal(50), {}, policy(), category_gate=gate)


def two_stage(targets, population, gate=None):
    return list(engine.evaluate_targets(
        targets, population, provider=NO_TEXT, embeddings=None, price_range=Decimal(50), inventory_values={},
        policy=policy(), config=CONFIG, category_gate=gate,
    ))


def chosen(result):
    return sorted(n.material for n in result.neighbours)


def rejections(result):
    return dict(result.rejection_counts)
