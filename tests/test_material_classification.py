"""The rule-based material classifier: normalisation, taxonomy, confidence, ambiguity and the pure gate.

The descriptions are real ones from plants 1300 and 1500 (or close variants). These tests pin RULES -- what the
classifier does and refuses to do -- not accuracy. Nothing here measures how often the classifier is right on the
real inventory; that needs a human-reviewed sample, and none exists yet.
"""

from __future__ import annotations

import pytest

from app.shared.material_classification import (
    CLASSIFIER_VERSION,
    TAXONOMY,
    ClassificationRef,
    Classifier,
    ClassifierOptions,
    Confidence,
    GateConfig,
    GateOutcome,
    ItemClass,
    classify_material,
    decide,
)
from app.shared.material_classification import normalise, taxonomy, version
from app.shared.material_classification.gate import axis_conflict, encode, is_reliable

HIGH, MEDIUM, LOW = Confidence.HIGH, Confidence.MEDIUM, Confidence.LOW


def c(description, mtart="ERSA"):
    return classify_material(description, material_type=mtart)


def words(description):
    return [t.text for t in normalise.normalise(description).tokens if t.kind == normalise.WORD]


# --------------------------------------------------------------------------------------- normalisation


def test_descriptions_are_upper_cased_and_whitespace_collapsed():
    assert normalise.normalise("  ball   bearing,6205 ").text == "BALL BEARING 6205"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ADAPTOR SLEEVE", ["ADAPTER", "SLEEVE"]),
        ("PUMP ASSY", ["PUMP", "ASSEMBLY"]),
        ("HEX BOLT", ["HEXAGON", "BOLT"]),
        ("BOLT HEXAGONAL HEAD", ["BOLT", "HEXAGON", "HEAD"]),
        ("BUSH TAPER LOCK", ["BUSHING", "TAPER", "LOCK"]),
        ("CONTACTR 3 POLE", ["CONTACTOR", "POLE"]),
        ("PRESSUE SWITH", ["PRESSURE", "SWITCH"]),
    ],
)
def test_synonyms_and_known_misspellings_are_canonicalised(raw, expected):
    assert words(raw) == expected


@pytest.mark.parametrize("raw", ["O-RING 600X14", "O RING 600X14", "O'RING 600X14", "O' RING 600X14", "ORING 600X14"])
def test_every_spelling_of_o_ring_is_one_word(raw):
    assert words(raw) == ["ORING"]


def test_an_unconfirmed_abbreviation_is_not_expanded():
    assert "BEARING" not in words("BRG 6205")


def test_plurals_meet_their_singulars_but_proper_names_keep_their_s():
    assert words("BEARINGS") == ["BEARING"]
    assert words("ATLAS COPCO") == ["ATLAS", "COPCO"]
    assert words("SAFETY GLASS") == ["SAFETY", "GLASS"]


def test_a_part_number_is_never_read_as_a_word():
    tokens = normalise.normalise("EPOXY ADHESIVE CURVE SET KIT000562").tokens
    kit = next(t for t in tokens if t.text == "KIT000562")
    assert kit.kind == normalise.CODE
    result = c("EPOXY ADHESIVE CURVE SET KIT000562")
    assert result.category is None and "kit" not in result.competing_categories


def test_sizes_and_ratings_are_codes_not_component_names():
    kinds = {t.text: t.kind for t in normalise.normalise("BEARING 6205-2RS M16X50 25MM 3-WAY").tokens}
    assert kinds["6205-2RS"] == normalise.CODE and kinds["M16X50"] == normalise.CODE and kinds["25MM"] == normalise.CODE


def test_the_part_number_marker_ends_the_name_phrase():
    n = normalise.normalise("SEAL KIT PN:55165318")
    assert n.part_number_marker
    assert [t.region for t in n.tokens if t.text == "55165318"] == [normalise.TAIL]


def test_for_with_and_join_markers_set_the_region():
    for_ = normalise.normalise("BALL FOR CHECK VALVE 150MM")
    assert {t.text: t.region for t in for_.tokens if t.kind == normalise.WORD} == {
        "BALL": normalise.NAME, "CHECK": normalise.APPLICATION, "VALVE": normalise.APPLICATION}
    with_ = normalise.normalise("KNIFE GATE VALVE WITH ACTUATOR")
    assert [t.text for t in with_.tokens if t.region == normalise.ACCESSORY and t.kind == normalise.WORD] == ["ACTUATOR"]
    assert [t.text for t in normalise.normalise("BOLT & NUT").tokens if t.kind == normalise.MARK] == ["AND"]


def test_a_description_of_exactly_forty_characters_is_flagged_truncated():
    assert normalise.normalise("FILTER FLUID TRUCK TORO 40/50D ELEMENT X").truncated
    assert not normalise.normalise("OIL FILTER").truncated


def test_a_word_straight_after_a_dimension_is_marked():
    shaft = next(t for t in normalise.normalise("IDLER 127 X 25MM SHAFT").tokens if t.text == "SHAFT")
    assert shaft.after_dimension


# ---------------------------------------------------------------- the five examples that started this work


@pytest.mark.parametrize(
    "description, category, subcategory",
    [
        ("BALL BEARING 6205", "bearing", "Ball Bearing"),
        ("ROLLER BEARING 6305", "bearing", "Roller Bearing"),
        ("HEX BOLT M12", "bolt", "Hex Bolt"),
        ("OIL FILTER", "filter", "Oil Filter"),
        ("BALL VALVE", "valve", "Ball Valve"),
    ],
)
def test_the_reference_examples_classify_high(description, category, subcategory):
    r = c(description)
    assert (r.category, r.subcategory, r.confidence) == (category, subcategory, HIGH)
    assert r.reason == "SINGLE_HEAD_RESOLVED" and r.evidence and r.classifier_version == CLASSIFIER_VERSION


def test_the_most_specific_bearing_value_wins_over_the_generic_one():
    r = c("BEARING ROLLER SPHERICAL BL22217-CDKE4")
    assert (r.category, r.subcategory, r.confidence) == ("bearing", "Spherical Roller Bearing", HIGH)
    assert dict(r.axes)["bearing.element"] == "spherical_roller"


# ------------------------------------------------------------------------------- word order and synonyms


@pytest.mark.parametrize("description", ["HEX NUT M12", "NUT M12 HEXAGON HEAD GR. 8.8", "HEXAGONAL NUT M12"])
def test_hex_and_hexagon_are_the_same_nut_shape(description):
    r = c(description)
    assert (r.category, r.confidence) == ("nut", HIGH) and dict(r.axes) == {"nut.shape": "hexagon"}


@pytest.mark.parametrize("description", ["OIL FILTER PN:152021Z9013", "FILTER, OIL, DS311,SANDVIK,PN:81649209", "FILTER OIL TRUCK TORO 40/50D"])
def test_word_order_does_not_change_the_classification(description):
    r = c(description)
    assert (r.category, r.subcategory) == ("filter", "Oil Filter")


@pytest.mark.parametrize("description", ["SOLENOID VALVE PN:W6503070230", "VALVE SOLENOID 25BAR THREADED-15MM", "VALVE ON/OFF SOLENOID 24VDC"])
def test_solenoid_is_a_qualifier_valve_is_the_component(description):
    r = c(description)
    assert (r.category, r.subcategory) == ("valve", "Solenoid Valve")


@pytest.mark.parametrize("description", ["GREASE NIPPLE 1/8IN", "NIPPLE GREASE 6.3 MM"])
def test_a_grease_nipple_is_a_nipple_not_a_lubricant(description):
    r = c(description)
    assert (r.category, r.subcategory) == ("nipple", "Grease Nipple")


def test_multiword_component_names_are_recognised_before_their_words():
    assert c("PIPE ELBOW 90 DEG").category == "elbow"  # not pipe, not ambiguous
    assert c("COVER PLATE PN:55219970").category == "cover"  # not cover + plate
    assert c("SLEEVE SHAFT HS/CV MS").category == "sleeve" and c("SHAFT SLEEVE PN:MM350-175-18068").category == "sleeve"
    assert c("ADAPTOR SLEEVE REF. H317 (75MM)").category == "adapter_sleeve"
    assert c("CABLE ASSEMBLY PN:BG00667831").category == "harness"
    assert c("GEAR MOTOR N048562790").subcategory == "Geared Motor"


def test_a_weak_term_is_a_qualifier_when_another_component_is_present():
    assert c("BEARING ROLLER CYLINDRICAL 90/20MM").category == "bearing"
    assert c("ROLLER PN:56020001").category == "roller"


def test_bolt_screw_stud_nut_washer_pin_are_separate_categories():
    got = {c(d).category for d in ("BOLT M12X50", "SCREW M12X50", "STUD M12X50", "NUT M12", "WASHER M12", "PIN 12MM")}
    assert got == {"bolt", "screw", "stud", "nut", "washer", "pin"}


def test_seal_oring_gasket_packing_and_seal_kit_are_separate_categories():
    got = {c(d).category for d in ("SEAL 50X70X10", "O-RING 600X14", "GASKET 50 MM", "PACKING 9.5MM", "SEAL KIT PN:55165318")}
    assert got == {"seal", "oring", "gasket", "packing", "seal_kit"}


def test_pump_and_impeller_are_different_categories():
    assert c("IMPELLER PN:12345678").category == "impeller" and c("PUMP KSB ETANORM 80-65").category == "pump"


# ----------------------------------------------------------------------- machines and makers, equipment


def test_a_machine_phrase_is_context_when_another_component_is_named():
    assert c("FUSE 2A-10X38MM BATTERY CHARGER").category == "fuse"
    assert c("FILTER PRESS ANDRITZ SPRAY NOZZLE 5884").category == "nozzle"
    assert c("CHARGER BATTERY 12V HAWKINS").category == "charger"
    assert c("BATTERY CHARGER 24V").category == "charger"


def test_makers_and_models_are_not_components_or_unrecognised():
    r = c("SEAL,ATLAS,PN:0661102600")
    assert (r.category, r.confidence) == ("seal", MEDIUM)  # nothing unrecognised: ATLAS is a maker
    assert not r.unresolved_words


def test_the_equipment_rule_finds_the_part_behind_a_machine_and_maker():
    r = c("PUMP KSB LCC-R O-RING ZAN26450")
    assert (r.category, r.confidence, r.reason) == ("oring", HIGH, "EQUIPMENT_CONTEXT_HEAD")
    r = c("PUMP CURVE WASHER M20 XWM20")
    assert (r.category, r.confidence) == ("washer", HIGH)


def test_equipment_alone_is_the_equipment():
    r = c("PUMP KSB ETANORM 080-065-250")
    assert r.category == "pump"


def test_an_unrecognised_word_after_an_equipment_noun_may_be_a_part_of_it():
    r = c("PUMP CURVE S200 DISCHARGE PIECE")
    assert (r.category, r.confidence, r.reason) == (None, LOW, "EQUIPMENT_WITH_UNRECOGNISED_WORDS")
    assert r.tentative_category == "pump"


def test_there_is_no_general_dominance_rule():
    for description in ("HOUSING BEARING SN 511", "COVER BEARING MG10", "O-RING IMPELLER PUMP WARMAN 3/2", "BEARING FLANGE FILTER UCLF208"):
        r = c(description)
        if r.reason == "AMBIGUOUS_COMPONENTS":
            assert r.category is None and r.confidence is LOW and r.ambiguous and len(r.competing_categories) >= 2
    assert c("BEARING FLANGE FILTER UCLF208").competing_categories == ("bearing", "flange", "filter")


# --------------------------------------------------------------------------------- confidence and LOW


def test_high_needs_the_subcategory_resolved_where_the_category_has_one():
    assert c("BEARING PN:K6535").confidence is MEDIUM  # category clear, subcategory unknown
    assert c("BALL BEARING PN:K6535").confidence is HIGH
    assert c("SHIM PN:50057618").confidence is HIGH  # a category with no subcategories is a leaf


def test_medium_keeps_the_category_but_no_axis_values():
    r = c("VALVE PN:BG01473140")
    assert (r.category, r.subcategory, r.axes, r.confidence, r.reason) == ("valve", None, (), MEDIUM, "SUBCATEGORY_UNRESOLVED")


def test_conflicting_axis_values_stay_unresolved():
    r = c("GATE CHECK VALVE 50MM")
    assert (r.category, r.confidence, r.reason) == ("valve", MEDIUM, "AXIS_CONFLICT") and r.axes == ()


def test_an_unrecognised_word_before_the_component_makes_it_low():
    for description in ("DIAPHRAGM COMPRESSOR I/R C55", "COLLAR SPLITTER T200IT HUCK BOLT", "BELZONA 1814 ABR RES LINING 30KG"):
        r = c(description)
        assert (r.category, r.confidence, r.reason) == (None, LOW, "UNRECOGNISED_WORDS_BEFORE_HEAD"), description
        assert r.tentative_category and r.unresolved_words


def test_an_unrecognised_word_after_the_component_also_makes_it_low():
    r = c("BEARING CAP PN:12345")
    assert (r.category, r.confidence, r.reason) == (None, LOW, "UNRECOGNISED_WORDS_AFTER_HEAD")


def test_a_qualifier_is_known_only_for_its_own_category():
    # CAP qualifies a screw head, but in BEARING CAP it is a noun nobody has classified
    assert c("SOCKET HEAD CAP SCREW M8").category == "screw"
    assert c("BEARING CAP PN:12345").category is None


def test_a_low_result_never_carries_a_category():
    for description in ("BEARING FLANGE FILTER", "BOLT NUT WASHER M12", "BALL VALVE AND ACTUATOR", "HOSE GUIDE PN:55207007",
                        "RING PN:56040178", "CARTRIDGE PN:55187505", "PRESSURE PIPE 250-PPS-50 CONTIN. NOZZLE"):
        r = c(description)
        assert r.confidence is LOW and r.category is None and r.subcategory is None and r.axes == (), description
        assert r.ref().category is None


def test_no_component_term_is_low():
    assert (c("STAPLER HEAVY DUTY").confidence, c("STAPLER HEAVY DUTY").reason) == (LOW, "NO_COMPONENT_TERM")


# ------------------------------------------------------------------------- multi-component and ambiguity


@pytest.mark.parametrize("description", ["BOLT NUT WASHER M12X30MM S/S A2-304", "BOLT & NUT GALV. M16 X 110MM", "SET,BOLT M20X70,CLEVELOCK NUT& 8.8 WASH."])
def test_a_set_of_fasteners_is_multi_component_not_a_bolt(description):
    r = c(description)
    assert r.confidence is LOW and r.multi_component and r.category is None


def test_a_valve_and_its_actuator_is_not_assumed_to_be_one_component():
    r = c("BALL VALVE AND ACTUATOR DN40")
    assert (r.confidence, r.multi_component, r.category) == (LOW, True, None)
    assert c("KNIFE GATE VALVE 550MM WITH ACTUATOR").multi_component


def test_the_part_before_for_is_the_head_and_after_for_is_where_it_is_fitted():
    assert c("BALL FOR CHECK VALVE 150MM").reason == "HEAD_AFTER_MARKER"
    r = c("PUMP SEAL FOR KSB LCC-R")
    assert r.category is None  # PUMP and SEAL compete before FOR


def test_a_noun_after_a_dimension_is_a_specification_when_another_component_exists():
    r = c("IDLER RETURN 688MM X 127 DIA X 25MM SHAFT")
    assert r.category == "idler" and r.confidence is HIGH
    assert any("specification" in line for line in r.evidence)
    # ...but a component after a dimension is still found when nothing else is
    assert c("25MM SHAFT").category == "shaft"


# ----------------------------------------------------------------------------------- subcategory axes


def test_light_form_and_technology_are_separate_axes():
    r = c("FLOOD LIGHT LED M2 DC200FL60 MATLEC")
    assert (r.category, r.subcategory) == ("light", "Floodlight")
    assert dict(r.axes) == {"light.form": "flood", "light.technology": "led"}
    assert TAXONOMY.axes["light.form"].id != TAXONOMY.axes["light.technology"].id


def test_drill_bit_types_and_drill_as_a_machine():
    assert c("DRILL BIT MASONRY 6 MM").subcategory == "Masonry Drill Bit"
    assert c("DRILL BIT MASONRY 6 MM 100 MM HAND STRGT").confidence is LOW  # HAND, STRGT are unrecognised words
    assert c("DRILL:TWIST DRILL SS-8.00MM H/S TWIST").subcategory == "Twist Drill Bit"
    assert c("BRACKET REAR DRILL 282 ROCKET BOOMER").category == "bracket"  # DRILL is the machine


# ------------------------------------------------------------------------------------ item class / MTART


@pytest.mark.parametrize(
    "mtart, expected",
    [("ERSA", ItemClass.SPARE_COMPONENT), ("ZREP", ItemClass.REPAIRABLE), ("HIBE", ItemClass.OPERATING_SUPPLY),
     ("ROH", ItemClass.RAW_MATERIAL), ("ZUSE", ItemClass.USED_ITEM), ("UNBW", ItemClass.SCRAP_WASTE),
     ("FERT", ItemClass.FINISHED_PRODUCT), ("KMAT", ItemClass.CONFIGURABLE), ("HALB", ItemClass.SEMI_FINISHED),
     ("ZMPX", ItemClass.UNKNOWN_CUSTOM), (None, ItemClass.UNKNOWN), ("ZXYZ", ItemClass.UNKNOWN_CUSTOM)],
)
def test_mtart_maps_to_an_item_class(mtart, expected):
    assert c("BALL BEARING 6205", mtart).item_class is expected


def test_mtart_is_an_attribute_not_the_category():
    assert {c("BALL BEARING 6205", m).category for m in ("ERSA", "ZREP", "HIBE", "ROH", None, "ZMPX")} == {"bearing"}
    assert c("BALL BEARING 6205", "ZREP").material_type == "ZREP"


@pytest.mark.parametrize("description, mtart", [("SCRAP FILTER PLATES", "UNBW"), ("USED PUMP GUARD", "ZUSE"),
                                                 ("CONCENTRATE ZINC GAMSBERG", "FERT"), ("CRUSHED ORE GAMSBERG", "HALB")])
def test_items_that_are_not_parts_are_not_classified(description, mtart):
    r = c(description, mtart)
    assert (r.category, r.confidence, r.reason) == (None, LOW, "ITEM_CLASS_NOT_A_PART")


def test_wording_reveals_scrap_and_used_items_filed_under_a_part_mtart():
    assert c("SCRAP/OLD AIR FILTER PER KG", "ERSA").item_class is ItemClass.SCRAP_WASTE
    assert c("USED STATOR OK 16", "ERSA").item_class is ItemClass.USED_ITEM
    assert c("DELETED MATERIAL - DO NOT USE", "ERSA").item_class is ItemClass.PLACEHOLDER


def test_roh_is_not_blanket_excluded_and_zrep_is_not_assumed_a_whole_unit():
    roh = c("REAGENT,CHEMICAL:ZINC SULPHATE (750KG)", "ROH")
    assert roh.item_class is ItemClass.RAW_MATERIAL and roh.reason != "ITEM_CLASS_NOT_A_PART"
    zrep = c("STATOR OK8/TC10BMM730IDX655", "ZREP")
    assert (zrep.item_class, zrep.category) == (ItemClass.REPAIRABLE, "stator")


def test_which_item_classes_are_skipped_is_configurable():
    keep_everything = Classifier(options=ClassifierOptions(skip_item_classes=frozenset()))
    r = keep_everything.classify("BALL VALVE", material_type="UNBW")
    assert r.item_class is ItemClass.SCRAP_WASTE and r.category == "valve"


# ---------------------------------------------------------------------------------- engine properties


def test_classification_is_deterministic():
    assert c("PUMP KSB LCC-R O-RING ZAN26450") == c("PUMP KSB LCC-R O-RING ZAN26450")


def test_blank_and_missing_descriptions_are_low_and_safe():
    for description in (None, "", "   ", "PN:12345"):
        r = classify_material(description)
        assert r.confidence is LOW and r.category is None


def test_the_ref_exposes_only_what_a_rule_may_use():
    assert c("BALL BEARING 6205").ref() == ClassificationRef("bearing", "Ball Bearing", "HIGH", (("bearing.element", "ball"),))
    medium = c("BEARING PN:K6535").ref()
    assert medium.category == "bearing" and medium.axes == ()
    low = c("BEARING FLANGE FILTER").ref()
    assert low.category is None and low.confidence == "LOW"


# ---------------------------------------------------------------------------------------------- the gate

H = lambda category, *axes: ClassificationRef(category, None, "HIGH", tuple(axes))
M = lambda category: ClassificationRef(category, None, "MEDIUM")
LOW_REF = ClassificationRef(None, None, "LOW")
HARD = TAXONOMY.hard_axes()


def test_different_reliable_categories_are_rejected():
    assert decide(H("bearing"), H("bolt"), HARD) is GateOutcome.CATEGORY_MISMATCH
    assert decide(M("bearing"), H("bolt"), HARD) is GateOutcome.CATEGORY_MISMATCH
    assert decide(M("bearing"), M("bolt"), HARD) is GateOutcome.CATEGORY_MISMATCH


def test_the_same_category_passes():
    assert decide(H("bearing"), H("bearing"), HARD) is GateOutcome.PASS
    assert decide(M("bearing"), H("bearing"), HARD) is GateOutcome.PASS


def test_a_low_or_missing_classification_never_blocks():
    assert decide(LOW_REF, H("bolt"), HARD) is GateOutcome.PASS
    assert decide(H("bearing"), LOW_REF, HARD) is GateOutcome.PASS
    assert decide(None, H("bolt"), HARD) is GateOutcome.PASS
    assert decide(LOW_REF, LOW_REF, HARD) is GateOutcome.PASS
    # a LOW ref that somehow carried a category still never blocks
    assert decide(ClassificationRef("bearing", None, "LOW"), H("bolt"), HARD) is GateOutcome.PASS


def test_a_hard_axis_with_two_different_values_is_rejected():
    ball, roller = H("bearing", ("bearing.element", "ball")), H("bearing", ("bearing.element", "tapered_roller"))
    assert decide(ball, roller, HARD) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH
    assert decide(H("valve", ("valve.type", "ball")), H("valve", ("valve.type", "gate")), HARD) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH
    assert decide(H("nut", ("nut.shape", "hexagon")), H("nut", ("nut.shape", "square")), HARD) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH


def test_a_generic_value_never_conflicts_with_one_of_its_kinds_but_does_with_another_family():
    generic = H("bearing", ("bearing.element", "roller"))
    assert decide(generic, H("bearing", ("bearing.element", "tapered_roller")), HARD) is GateOutcome.PASS
    assert decide(H("bearing", ("bearing.element", "tapered_roller")), H("bearing", ("bearing.element", "spherical_roller")), HARD) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH
    assert decide(generic, H("bearing", ("bearing.element", "ball")), HARD) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH


def test_an_axis_value_missing_on_either_side_never_blocks():
    assert decide(H("bearing", ("bearing.element", "ball")), H("bearing"), HARD) is GateOutcome.PASS
    assert decide(H("bearing"), H("bearing", ("bearing.element", "ball")), HARD) is GateOutcome.PASS


def test_a_soft_or_unapproved_axis_never_blocks():
    assert TAXONOMY.axes["bolt.type"].enforcement == "soft"
    a, b = H("bolt", ("bolt.type", "hexagon")), H("bolt", ("bolt.type", "anchor"))
    assert decide(a, b, HARD) is GateOutcome.PASS
    ball, roller = H("bearing", ("bearing.element", "ball")), H("bearing", ("bearing.element", "tapered_roller"))
    assert decide(ball, roller, frozenset()) is GateOutcome.PASS  # the axis exists but is not configured as hard


def test_a_medium_classification_is_never_rejected_on_a_subcategory_axis():
    assert decide(ClassificationRef("bearing", None, "MEDIUM", (("bearing.element", "ball"),)),
                  H("bearing", ("bearing.element", "tapered_roller")), HARD) is GateOutcome.PASS


def test_led_and_floodlight_are_never_rivals():
    led_only = H("light", ("light.technology", "led"))
    flood = H("light", ("light.form", "flood"), ("light.technology", "led"))
    assert decide(led_only, flood, HARD) is GateOutcome.PASS
    panel = H("light", ("light.form", "panel"), ("light.technology", "led"))
    assert decide(panel, flood, HARD) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH  # form: panel vs flood
    assert decide(H("light", ("light.technology", "led")), H("light", ("light.technology", "fluorescent")), HARD) is GateOutcome.PASS  # soft axis


def test_the_gate_on_real_descriptions():
    pairs = {
        ("HEX NUT M12", "NUT M12 HEXAGON HEAD GR. 8.8"): GateOutcome.PASS,  # synonyms
        ("BALL VALVE", "SOLENOID VALVE"): GateOutcome.PASS,  # different axes
        ("VALVE GATE 200 MM", "VALVE CHECK 100MM"): GateOutcome.SUBCATEGORY_AXIS_MISMATCH,
        ("PUMP KSB HEX-HEAD SCREW M8 X 25", "PUMP KSB LCC-R O-RING ZAN26450"): GateOutcome.CATEGORY_MISMATCH,
        ("ELBOW:45/STEEL/100MM", "PIPE:STEEL/16BAR/100MM/6.7M"): GateOutcome.CATEGORY_MISMATCH,
        ("DRILL BIT MASONRY 6 MM", "DRILL BIT TWIST 5 MM HS STL"): GateOutcome.SUBCATEGORY_AXIS_MISMATCH,
        ("CIRCUIT BREAKER,70AMP 24V", "BREAKER CIRCUIT 1P 20A 3KA 240VAC SCREW"): GateOutcome.PASS,
        ("ADAPTOR SLEEVE REF. H317 (75MM)", "ADAPTER SLEEVE BEARING DIA:75 MM H317"): GateOutcome.PASS,  # the second is LOW
    }
    for (a, b), expected in pairs.items():
        assert decide(c(a).ref(), c(b).ref(), HARD) is expected, (a, b, c(a).ref(), c(b).ref())
    # BALL BEARING vs ROLLER BEARING: the generic ROLLER is a different family from BALL
    assert decide(c("BALL BEARING 6205").ref(), c("ROLLER BEARING 6305").ref(), HARD) is GateOutcome.SUBCATEGORY_AXIS_MISMATCH


def test_gate_config_reads_the_settings_strings():
    off = GateConfig.from_settings(False)
    assert not off.enabled and off.hard_axes == frozenset()  # nothing is approved by default
    blank = GateConfig.from_settings(True, "")
    assert blank.enabled and blank.hard_axes == frozenset()  # on with no approved axis: category-only, NOT every proposal
    assert GateConfig.from_settings(True, " , ").hard_axes == frozenset()
    from tests.i7.gate_approval import axes_approved

    with axes_approved("bearing.element", "valve.type"):  # approval lives in the taxonomy; config only selects
        chosen = GateConfig.from_settings(True, "bearing.element, valve.type")
    assert chosen.enabled and chosen.hard_axes == {"bearing.element", "valve.type"}
    with pytest.raises(ValueError):
        GateConfig.from_settings(True, "no.such.axis")
    # only an exclusive HARD axis can be approved; a soft axis is refused rather than silently applied
    assert TAXONOMY.axes["valve.actuation"].enforcement == "soft"
    with pytest.raises(ValueError, match="not exclusive hard axes"):
        GateConfig.from_settings(True, "bearing.element,valve.actuation")


def test_encode_carries_exactly_what_decide_reads():
    e = encode(c("BEARING ROLLER SPHERICAL 22215").ref(), HARD)
    assert e["category"] == "bearing" and e["family:bearing.element"] == "roller" and e["specific:bearing.element"] == "spherical_roller"
    generic = encode(c("ROLLER BEARING 6305").ref(), HARD)
    assert generic["family:bearing.element"] == "roller" and generic["specific:bearing.element"] is None
    low = encode(c("BEARING FLANGE FILTER").ref(), HARD)
    assert low["category"] is None and all(v is None for v in low.values())
    assert not is_reliable(None) and is_reliable(M("bearing"))


# --------------------------------------------------------------------------------------- the taxonomy


def test_the_taxonomy_is_internally_consistent():
    assert len(TAXONOMY.categories) > 90 and TAXONOMY.families
    assert "bearing.element" in TAXONOMY.hard_axes() and "bolt.type" not in TAXONOMY.hard_axes()
    for category in TAXONOMY.categories.values():
        for sub in category.subcategories:
            assert sub.axis in category.axes and sub.axis in TAXONOMY.axes


def test_axis_conflict_is_symmetric_and_reflexive_free():
    axis = TAXONOMY.axes["bearing.element"]
    values = [v for v, _ in axis.values]
    for a in values:
        assert not axis_conflict(axis, a, a)
        for b in values:
            assert axis_conflict(axis, a, b) == axis_conflict(axis, b, a)


def test_a_term_may_not_name_two_categories():
    bad = taxonomy.Taxonomy(
        version="x",
        categories={
            "a": taxonomy.Category("a", "A", "F", ("WIDGET",)),
            "b": taxonomy.Category("b", "B", "F", ("WIDGET",)),
        },
        axes={},
    )
    with pytest.raises(ValueError, match="names two categories"):
        Classifier(bad)


def test_a_subcategory_must_use_an_axis_its_category_declares():
    with pytest.raises(ValueError):
        taxonomy._validate(
            (taxonomy.Category("x", "X", "F", ("X",), subcategories=(taxonomy.Subcategory("S", "no.axis", "v", ("S",)),)),), ()
        )


# The fingerprint pins the taxonomy AND lexicon AND rules version. If this fails you changed one of them: bump
# taxonomy.TAXONOMY_VERSION (or version.RULES_VERSION for a rule change) and update the value below, so that every
# stored classification from the old version is recognised as stale and rebuilt.
EXPECTED_FINGERPRINT = "0d364dba5de2bd54"


def test_the_classifier_version_is_pinned_to_the_data():
    assert version.fingerprint() == EXPECTED_FINGERPRINT, (
        f"taxonomy/lexicon/rules changed: bump TAXONOMY_VERSION and set EXPECTED_FINGERPRINT = {version.fingerprint()!r}"
    )
    assert CLASSIFIER_VERSION == f"rules{version.RULES_VERSION}/{taxonomy.TAXONOMY_VERSION}"
