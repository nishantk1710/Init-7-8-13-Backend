"""The adoption rules, as pure functions: one reading of SAP's current values against the approved ones."""

from decimal import Decimal as D

import pytest

from app.initiatives.i7.adoption_tracking.evaluate import (
    ADOPTED,
    NOT_ADOPTED,
    PARTIALLY_ADOPTED,
    UNKNOWN,
    SapValues,
    better,
    evaluate_parameters,
    direction,
    evaluate_stock_to_oar,
)

MIN_MAX = frozenset({"VB", "VM"})
OAR = frozenset({"ND", "PD"})


def stock(current, *, approved=(10, 15), baseline=(5, 8)):
    return evaluate_parameters(
        approved=SapValues(D(approved[0]), D(approved[1])),
        baseline=SapValues(D(baseline[0]), D(baseline[1]), "VB"),
        current=None if current is None else SapValues(D(current[0]), D(current[1]), "VB"),
    )


# --- direction ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("baseline", "approved", "expected"), [(5, 10, "up"), (10, 5, "down"), (10, 10, None), (None, 10, None)]
)
def test_direction_is_from_the_baseline_to_the_approved_value(baseline, approved, expected):
    assert direction(None if baseline is None else D(baseline), D(approved)) == expected


# --- stock item -----------------------------------------------------------------------------------------------------


def test_exact_rop_and_max_is_adopted():
    assert stock((10, 15)).status == ADOPTED


def test_increase_5_to_10_set_to_6_is_partial():
    """The rule's own example: an increase from 5 to 10 that SAP takes only to 6."""
    result = evaluate_parameters(
        approved=SapValues(D(10), None), baseline=SapValues(D(5), None), current=SapValues(D(6), None),
    )
    assert result.status == PARTIALLY_ADOPTED
    assert result.fields[0].toward and result.fields[0].direction == "up"


def test_increase_5_to_10_set_to_10_is_adopted():
    result = evaluate_parameters(
        approved=SapValues(D(10), None), baseline=SapValues(D(5), None), current=SapValues(D(10), None),
    )
    assert result.status == ADOPTED


def test_decrease_10_to_5_set_to_8_is_partial():
    result = evaluate_parameters(
        approved=SapValues(D(5), None), baseline=SapValues(D(10), None), current=SapValues(D(8), None),
    )
    assert result.status == PARTIALLY_ADOPTED
    assert result.fields[0].toward and result.fields[0].direction == "down"


def test_decrease_10_to_5_set_to_5_is_adopted():
    result = evaluate_parameters(
        approved=SapValues(D(5), None), baseline=SapValues(D(10), None), current=SapValues(D(5), None),
    )
    assert result.status == ADOPTED


@pytest.mark.parametrize("rop", [6, 7, 9])
def test_any_step_up_towards_an_increase_is_partial_however_small(rop):
    """No tolerance band: 6 is as partial as 9."""
    assert stock((rop, 8)).status == PARTIALLY_ADOPTED


def test_max_stock_follows_the_same_rule():
    """Max 20 -> 12 recommended; SAP takes it to 16 (a decrease, not all the way)."""
    result = stock((5, 16), approved=(5, 12), baseline=(5, 20))
    assert result.status == PARTIALLY_ADOPTED
    max_check = next(f for f in result.fields if f.key == "maximum_stock")
    assert max_check.toward and max_check.direction == "down"


def test_a_move_the_wrong_way_is_not_adopted():
    """An increase was recommended; SAP went down."""
    assert stock((3, 6)).status == NOT_ADOPTED


def test_a_decrease_moved_up_instead_is_not_adopted():
    assert stock((12, 25), approved=(5, 12), baseline=(10, 20)).status == NOT_ADOPTED


def test_going_past_the_approved_value_in_the_right_direction_is_partial_not_full():
    """Increase 5 -> 10, SAP set 12: in the recommended direction, but not the approved value."""
    result = stock((12, 8))
    assert result.status == PARTIALLY_ADOPTED
    assert not result.fields[0].exact and result.fields[0].toward


def test_one_field_toward_and_the_other_the_wrong_way_is_partial():
    assert stock((7, 6)).status == PARTIALLY_ADOPTED


def test_rop_exact_but_max_moved_the_wrong_way_is_partial():
    result = stock((10, 2))
    assert result.status == PARTIALLY_ADOPTED
    assert result.matched == ("reorder_point",) and result.mismatched == ("maximum_stock",)


def test_nothing_changed_is_not_adopted():
    assert stock((5, 8)).status == NOT_ADOPTED


def test_a_field_with_no_move_recommended_that_changes_is_not_partial():
    """ROP 10 was kept (no move asked); SAP moved it to 12 and left max alone: not adopted."""
    assert stock((12, 8), approved=(10, 15), baseline=(10, 8)).status == NOT_ADOPTED


def test_a_field_with_no_baseline_counts_only_when_exact():
    no_baseline = SapValues(None, None)
    assert evaluate_parameters(
        approved=SapValues(D(10), None), baseline=no_baseline, current=SapValues(D(6), None)
    ).status == NOT_ADOPTED
    assert evaluate_parameters(
        approved=SapValues(D(10), None), baseline=no_baseline, current=SapValues(D(10), None)
    ).status == ADOPTED


def test_detail_never_mentions_a_percentage():
    for current in [(6, 8), (12, 8), (10, 99), (3, 6)]:
        assert "%" not in stock(current).detail


def test_a_field_already_matching_before_counts_towards_full_adoption():
    """ROP already 10 at generation; the planner sets max to 15: fully adopted, not 'only one field changed'."""
    assert stock((10, 15), baseline=(10, 8)).status == ADOPTED


def test_a_field_already_matching_with_nothing_else_changed_is_not_adopted():
    assert stock((10, 8), baseline=(10, 8)).status == NOT_ADOPTED


def test_already_satisfied_before_any_sap_update():
    result = stock((10, 15), baseline=(10, 15))
    assert result.status == ADOPTED and result.already_satisfied
    assert "No SAP change was needed" in result.detail


def test_already_satisfied_does_not_need_a_marc_row():
    assert stock(None, baseline=(10, 15)).already_satisfied


def test_no_marc_row_is_unknown_never_not_adopted():
    result = stock(None)
    assert result.status == UNKNOWN and "no MARC row" in result.detail


def test_only_approved_fields_are_checked():
    result = evaluate_parameters(
        approved=SapValues(D(10), None), baseline=SapValues(D(5), D(8)), current=SapValues(D(10), D(99)),
    )
    assert result.status == ADOPTED and [f.key for f in result.fields] == ["reorder_point"]


def test_nothing_approved_is_unknown():
    assert evaluate_parameters(approved=SapValues(), baseline=SapValues(), current=SapValues()).status == UNKNOWN


def test_safety_stock_is_not_a_field():
    assert all(f.key != "safety_stock" for f in stock((10, 15)).fields)


def test_detail_says_before_now_and_verdict():
    detail = stock((10, 2)).detail
    assert "Reorder point: 5 → 10 in SAP, as approved." in detail
    assert "Max stock: 8 → 2 in SAP, but 15 was approved." in detail


def test_detail_names_the_direction_of_a_partial_move():
    detail = stock((6, 8)).detail
    assert "Reorder point: 5 → 6 in SAP: an increase, as recommended, but 10 was approved." in detail


# --- OAR to stock item --------------------------------------------------------------------------------------------


def oar_to_stock(current_mrp, rop, max_stock):
    return evaluate_parameters(
        approved=SapValues(D(10), D(15)),
        baseline=SapValues(D(0), D(0), "PD"),
        current=SapValues(D(rop), D(max_stock), current_mrp),
        min_max_types=MIN_MAX,
    )


@pytest.mark.parametrize("mrp", ["VB", "VM"])
def test_oar_to_stock_with_a_min_max_type_and_exact_values_is_adopted(mrp):
    assert oar_to_stock(mrp, 10, 15).status == ADOPTED


def test_oar_to_stock_with_vb_and_values_moved_up_is_partial():
    assert oar_to_stock("VB", 4, 6).status == PARTIALLY_ADOPTED


def test_oar_to_stock_without_the_mrp_type_change_is_not_adopted_even_with_exact_values():
    result = oar_to_stock("PD", 10, 15)
    assert result.status == NOT_ADOPTED
    assert "MRP type: PD in SAP, unchanged, but VB / VM was approved." in result.detail


def test_oar_to_stock_only_configured_min_max_types_count():
    """V1 is not Min-Max in the configuration: not every non-OAR type qualifies."""
    assert oar_to_stock("V1", 10, 15).status == NOT_ADOPTED


def test_oar_to_stock_with_vb_but_values_unchanged_is_not_adopted():
    assert oar_to_stock("VB", 0, 0).status == NOT_ADOPTED


# --- stock item to OAR --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mrp", ["ND", "PD"])
def test_stock_to_oar_is_adopted_on_the_mrp_type_alone_even_with_nonzero_rop_and_max(mrp):
    result = evaluate_stock_to_oar(oar_types=OAR, baseline_mrp_type="VB", current=SapValues(D(7), D(20), mrp))
    assert result.status == ADOPTED and not result.already_satisfied


def test_stock_to_oar_still_min_max_is_not_adopted():
    assert evaluate_stock_to_oar(oar_types=OAR, baseline_mrp_type="VB", current=SapValues(D(0), D(0), "VB")).status == NOT_ADOPTED


def test_stock_to_oar_already_on_oar_is_already_satisfied():
    result = evaluate_stock_to_oar(oar_types=OAR, baseline_mrp_type="ND", current=None)
    assert result.status == ADOPTED and result.already_satisfied


def test_stock_to_oar_no_marc_row_is_unknown():
    assert evaluate_stock_to_oar(oar_types=OAR, baseline_mrp_type="VB", current=None).status == UNKNOWN


# --- best status ---------------------------------------------------------------------------------------------------


def test_the_best_status_is_kept():
    assert better(ADOPTED, NOT_ADOPTED) == ADOPTED
    assert better(PARTIALLY_ADOPTED, ADOPTED) == ADOPTED
    assert better(None, UNKNOWN) == UNKNOWN
    assert better(UNKNOWN, PARTIALLY_ADOPTED) == PARTIALLY_ADOPTED
