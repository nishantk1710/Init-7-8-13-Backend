"""Regression set: fastener identity, from REAL production descriptions (plants 1300 / 1500, extracted 2026-12-02).

Every expected outcome below is written down independently, from what the part physically is and from the decisions
taken on 2026-12-02 (docs/i07_material_classification.md, "Fastener identity"); none is derived from the classifier's
own output. A description marked ``# variant`` is a minimal edit of a real one, made to isolate a single rule.

What these pin:
* ``F/`` before a thread word is FULL thread; anywhere else ``F/`` still means FOR.
* ``SCREW ... THREADED ... ROD`` and ``THREADED ROD`` are a threaded rod; ``ROD`` alone never decides anything, and
  ``FULL THREAD`` on a screw does not make it a rod.
* An unqualified ``SET SCREW`` is a hex-head (fully threaded) screw; socket / grub / Allen override that.
* Head shape and drive are separate; ``CAP`` sets neither.
* Attributes are evidence only: missing ones are MISSING, damaged ones AMBIGUOUS, and none of them changes a gate
  decision.
* Decision 7 (pending review): a bolt / stud supplied with its nuts or washers keeps its identity as TENTATIVE only.
"""

from __future__ import annotations

import pytest

from app.shared.material_classification import Confidence, GateOutcome, classify_material, decide
from app.shared.material_classification.attributes import AttributeStatus

HIGH, MEDIUM, LOW = Confidence.HIGH, Confidence.MEDIUM, Confidence.LOW


def c(description, mtart="ERSA"):
    return classify_material(description, material_type=mtart)


def attr(result, name):
    found = [a for a in result.attributes if a.name == name]
    assert len(found) == 1, f"{name} not reported for {result.normalised_description}"
    return found[0]


# ------------------------------------------------------------------------------------------- threaded rod


@pytest.mark.parametrize(
    "description",
    [
        "SCREW F/THREADED HT ROD M10 X 1000MM 8.8",  # 1500: classified MEDIUM screw before (F/ read as FOR)
        "SCREW F/THREADED HT ROD M30 X 1000MM 8.8",
        "SCREW FULL THREADED ROD M30 X 1000MM GR.",  # LOW before: ROD unrecognised
        "SCREW FULL THREADED HT ROD M39 X 1000MM",
        "SCREW FULL THREADED E.GALV ROD M10 X 100",
        "SCREW FULL THR ROD M20X1000MM GR.4.8",  # non-prod 5000074532: the donor in the reported false match
    ],
)
def test_screw_threaded_rod_wording_is_a_threaded_rod(description):
    r = c(description)
    assert (r.category, r.confidence) == ("threaded_rod", HIGH), description
    assert attr(r, "thread_coverage").value == "full"


def test_the_reported_false_match_is_now_two_different_components():
    target = c("SCREW HEX HEAD FULL THREAD PN:AF00101124")  # non-prod 5000063917
    donor = c("SCREW FULL THR ROD M20X1000MM GR.4.8")  # non-prod 5000074532
    assert (target.category, donor.category) == ("screw", "threaded_rod")
    assert decide(target.ref(), donor.ref(), frozenset()) is GateOutcome.CATEGORY_MISMATCH


def test_full_thread_on_a_screw_does_not_make_it_a_rod():
    for description in ("SCREW HEX HEAD FULL THREAD PN:AF00101124", "SCREW,HEXAGON HEAD(F/THREAD)PN:06530384"):
        r = c(description)
        assert (r.category, r.confidence) == ("screw", HIGH), description
        assert attr(r, "thread_coverage").value == "full"


@pytest.mark.parametrize(
    "description",
    [
        "ROD GRINDING STAINLESS STEEL 20MMX325MM",  # grinding media
        "WELDING ROD AFROLUX 2.5MM (4KG PACK)",  # welding consumable
        "CRUSHER JAW 5060 - TENSION ROD AG5060F03",  # mechanism part
        "BAR LIFTER 1020 MM 80/SET ROD MILL",  # machine context
        "ROD SEAL PN:55171826",
        "PISTON ROD GUIDE RING PN:55064717",
        "ROD ANCHOR Y16 HT DIA 16XLG 2400MM",
        "ROD VINYL ESTER 3X16MM",
    ],
)
def test_rod_alone_is_never_a_threaded_rod(description):
    r = c(description)
    assert r.category != "threaded_rod" and r.tentative_category != "threaded_rod", description


# --------------------------------------------------------------------------------------------------- F/


def test_f_slash_before_a_thread_word_is_full_thread():
    assert attr(c("SCREW,HEX HEAD(F/THREAD)PN:AF00100318"), "thread_coverage").value == "full"


def test_p_slash_before_a_thread_word_is_part_thread():
    r = c("SCREW,HEX HEAD P/THREAD PN:AF00101650")
    assert (r.category, r.confidence) == ("screw", HIGH)
    assert attr(r, "thread_coverage").value == "part"


def test_f_slash_elsewhere_still_means_for():
    r = c("STUD F/PLATE PUMP WARMAN 3/2")
    assert (r.category, r.confidence) == ("stud", HIGH)  # the plate and the pump are where it is fitted
    assert "FULL" not in r.normalised_description


# ---------------------------------------------------------------------------------------------- set screw


@pytest.mark.parametrize(
    "description",
    [
        "SET SCREW HT M12 X 50MM HEX. HEAD GR. 8.",
        "SET SCREW M16 X 70MM HEX GALVANIZED GR.",
        "SET SCREW M8 X 30MM HEX. HEAD S/S 316L",
        "SET SCREW HT BLACK 16X50",  # no HEX: the inventory convention applies
        "SETSCREW HT 20 X 100",
    ],
)
def test_an_unqualified_set_screw_is_a_hex_head_screw(description):
    r = c(description)
    assert (r.category, r.confidence) == ("screw", HIGH), description
    assert dict(r.axes)["screw.head"] == "hexagon"
    assert "screw.drive" not in dict(r.axes)
    assert attr(r, "thread_coverage").value == "full"


def test_set_screw_hexagon_is_marked_as_implied_when_the_description_does_not_say_it():
    r = c("SET SCREW HT BLACK 16X50")
    assert any("implied by inventory convention" in line for line in r.evidence)
    assert attr(r, "thread_coverage").source == "implied"


@pytest.mark.parametrize(
    "description, axes",
    [
        ("SETSCREW GRUB SCREW METRIC -M12 X 30", {"screw.head": "headless"}),
        ("SETSCREW HEX SOCKET PN:AF01000314 SOLO", {"screw.drive": "socket"}),
        ("HEX SOCKET SET SCREW RB PN:AF01300179", {"screw.drive": "socket"}),
        ("SETSCREW 20X50 CSK ALLEN CAP 10.9", {"screw.head": "countersunk", "screw.drive": "socket"}),
    ],
)
def test_socket_grub_or_allen_overrides_the_set_screw_convention(description, axes):
    r = c(description)
    assert (r.category, r.confidence) == ("screw", HIGH), description
    assert dict(r.axes) == axes


# -------------------------------------------------------------------------------------------- head / drive


def test_countersunk_socket_head_is_two_facts_not_a_conflict():
    # MEDIUM / AXIS_CONFLICT before the split: socket and countersunk were rival values of one axis
    r = c("CAP SCREW CSK HT M16 X 40MM SOCKET HEAD")
    assert (r.category, r.confidence) == ("screw", HIGH)
    assert dict(r.axes) == {"screw.head": "countersunk", "screw.drive": "socket"}


def test_hexagon_socket_is_a_drive_not_a_hex_head():
    r = c("HP3 SCREW CAP HEX SOCKET HEAD N01538079")
    assert dict(r.axes) == {"screw.drive": "socket"}


@pytest.mark.parametrize(
    "description",
    [
        "SCREW,SOCKET HEAD,HEX PN:AF00500566",
        "SCREW,SOCKET HEAD,HEXAGON PN:AF00500308",
        "SCREW, SOCKET HEAD HEX M24X120(12.9)",
        "CAP SCREW HEX ALLEN M20X2.5X80MM GR12.9",
        "CAP SCREW M16X2X90MM GR12.9 HEX ALLEN",
    ],
)
def test_hex_next_to_a_socket_drive_is_the_socket_not_a_hex_head(description):
    # All 24 production screws naming both are socket screws; reading them as hex-head would match them to hex bolts'
    # cousins, the hex-head screws.
    r = c(description)
    assert (r.category, r.confidence, dict(r.axes)) == ("screw", HIGH, {"screw.drive": "socket"}), description
    assert any("describing screw.drive=socket" in line for line in r.evidence)


def test_a_hex_head_screw_without_a_socket_keeps_its_hex_head():
    assert dict(c("HEX SCREW M8*16 - A4 - DIN933 1555").axes) == {"screw.head": "hexagon"}


@pytest.mark.parametrize("description", ["CAPSCREW PN:5531022800", "CAPSCREW DIN912, GR12.9 M30X60", "CAPSCREW  M30X65"])
def test_cap_alone_sets_neither_head_nor_drive(description):
    r = c(description)
    assert (r.category, r.confidence, r.axes) == ("screw", MEDIUM, ()), description


def test_cap_is_still_unrecognised_next_to_another_head():
    assert c("BEARING CAP PN:12345").category is None


# --------------------------------------------------------------------------------------- bolts and studs


@pytest.mark.parametrize(
    "description, bolt_type",
    [
        ("U-BOLT GALVANISED 10X25", "u_bolt"),
        ("HUCK BOLT 19B70", "huck"),
        ("EYE BOLT 12MM GALV", "eye"),
        ("BOLT RAWL ANCHOR M8 X 65MM", "anchor"),
        ("BOLT ANCHOR M8 X 60MM", "anchor"),
        ("BOLT HIGH TENSILE M20X160MM HEX HEAD 8.8", "hexagon"),
    ],
)
def test_bolt_subtypes(description, bolt_type):
    r = c(description)
    assert (r.category, r.confidence, dict(r.axes)) == ("bolt", HIGH, {"bolt.type": bolt_type}), description


def test_a_huck_bolt_collar_is_not_a_bolt():
    r = c("HUCK BOLT COLLAR FLANGED 19MM")
    assert r.category is None and r.confidence is LOW


def test_stud_bolt_is_a_stud():
    assert (c("STUD BOLT PN5541761300").category, c("STUD BOLT PN5541761300").confidence) == ("stud", HIGH)
    assert c("STUD BOLT M 22X90 MM").category == "stud"  # variant: without the pump frame text


def test_spring_toggle_bolt_that_also_says_screw_stays_unclassified():
    r = c("SPRING TOGGLE BOLT M5 X 50MM SCREW")
    assert r.confidence is LOW and r.category is None


def test_a_screw_terminal_breaker_is_a_breaker():
    r = c("BREAKER CIRCUIT 1P 3KA 240VAC 20A SCREW")
    assert r.category == "circuit_breaker"


@pytest.mark.parametrize(
    "description, tentative",
    [
        ("U-BOLT M12 X 50MM HD GALVANIZED C/W NUTS", "bolt"),
        ("16mm Plated Stud c/w L/H & R/H Hex Nuts", "stud"),
    ],
)
def test_bolt_or_stud_supplied_with_mating_parts_is_identified_but_not_usable_yet(description, tentative):
    # Decision 7 pending review: the identity is kept for people, the category is withheld from every rule.
    r = c(description)
    assert (r.confidence, r.reason, r.category, r.tentative_category) == (LOW, "SUPPLIED_WITH_MATING_PARTS", None, tentative)
    assert r.ref().category is None


def test_bolt_and_nut_joined_in_the_name_is_still_a_multi_component():
    r = c("BOLT & NUT GALV. M16 X 110MM")
    assert (r.confidence, r.reason) == (LOW, "MULTI_COMPONENT")


# ------------------------------------------------------------------------------------------------ attributes


def test_attributes_are_read_with_their_evidence():
    r = c("HEX SCREW M8*16 - A4 - DIN933 1555")
    assert {a.name: a.value for a in r.attributes if a.status is AttributeStatus.KNOWN} == {
        "diameter": "M8", "length": "16mm", "material": "stainless_steel", "standard": "DIN933",
    }


def test_threaded_rod_attributes():
    r = c("SCREW F/THREADED HT ROD M10 X 1000MM 8.8")
    known = {a.name: a.value for a in r.attributes if a.status is AttributeStatus.KNOWN}
    assert known == {"diameter": "M10", "length": "1000mm", "grade": "8.8", "thread_coverage": "full"}


def test_a_value_cut_off_at_the_sap_limit_is_ambiguous_not_guessed():
    r = c("SCREW FULL THREADED E.GALV ROD M10 X 100")  # 40 characters: really M10 X 1000MM
    assert attr(r, "length").status is AttributeStatus.AMBIGUOUS
    assert attr(c("SET SCREW HT M12 X 50MM HEX. HEAD GR. 8."), "grade").status is AttributeStatus.AMBIGUOUS


def test_missing_attributes_are_missing():
    r = c("STUD BOLT PN5541761300")
    assert all(a.status is AttributeStatus.MISSING for a in r.attributes)


def test_a_part_number_is_never_read_as_a_size():
    r = c("SCREW,HEX HEAD(F/THREAD)PN:AF00100318")
    assert attr(r, "diameter").status is AttributeStatus.MISSING


def test_a_dimension_is_not_a_grade():
    assert c("GRINDING MEDIA:RODS 4.8X85MM").attributes == ()  # not a fastener: no fastener attributes at all
    assert attr(c("BOLT HT M16 X 100 GR 8.8"), "grade").value == "8.8"  # variant


def test_attributes_never_change_a_gate_decision():
    # same identity, different diameter, grade and material; and one with no attributes at all
    m8 = c("HEX SCREW M8*16 - A4 - DIN933 1555").ref()
    m30 = c("SET SCREW M30 X 120MM HEX GALVANIZED GR.").ref()
    bare = c("SCREW,HEXAGON HEAD(F/THREAD)PN:06530384").ref()
    every_screw_axis = frozenset({"screw.head", "screw.drive"})
    assert decide(m8, m30, every_screw_axis) is GateOutcome.PASS
    assert decide(m8, bare, every_screw_axis) is GateOutcome.PASS


def test_non_fasteners_get_no_fastener_attributes():
    assert c("FILTER OIL 1R0739 PN:P554004").attributes == ()
