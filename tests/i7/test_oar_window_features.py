"""An OAR material's own-usage inputs: effective window, history tier, pattern, issue sizes, lead time (Phase 1)."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.initiatives.i7.contracts import ConsumptionObservation, ConsumptionSeries, MaterialIdentity, MaterialPlantKey, PlantIdentity
from app.initiatives.i7.features import oar_window as ow
from app.initiatives.i7.features.consumption_window import ConsumptionWindow, WindowStatus
from app.initiatives.i7.policy import ClassificationPolicy, HistoryGatePolicy, LeadTimePolicy, PolicyDocument

GATE = HistoryGatePolicy()  # 5 non-zero months, 6 months
CLASSIFICATION = ClassificationPolicy()
LEAD = LeadTimePolicy()
WINDOW = (date(2024, 8, 1), date(2026, 7, 1))  # 24 months
EXTRACT_START = date(2024, 1, 1)
KEY = MaterialPlantKey(material=MaterialIdentity(sap_material_number="M1"), plant=PlantIdentity(sap_plant_code="1300"))


def m(year: int, month: int) -> date:
    return date(year, month, 1)


def series(values: list[int], start: date) -> ConsumptionSeries:
    observations, period = [], start
    for value in values:
        observations.append(ConsumptionObservation(period=period, quantity=Decimal(value), unit_of_measure="EA"))
        period = date(period.year + (period.month == 12), period.month % 12 + 1, 1)
    return ConsumptionSeries(key=KEY, observations=tuple(observations))


# --- effective window ---------------------------------------------------------------------------------------------


def test_creation_date_before_the_window_leaves_it_whole_and_is_the_source():
    w = ow.effective_window(WINDOW, EXTRACT_START, date(2019, 3, 14), date(2024, 9, 1))
    assert (w.start, w.months, w.age_source) == (m(2024, 8), 24, ow.AgeSource.ERSDA)


def test_a_young_material_counts_only_the_months_since_creation():
    w = ow.effective_window(WINDOW, EXTRACT_START, date(2026, 2, 20), None)
    assert (w.start, w.months, w.age_source) == (m(2026, 2), 6, ow.AgeSource.ERSDA)


def test_first_movement_is_used_when_it_is_after_the_extract_start():
    w = ow.effective_window(WINDOW, EXTRACT_START, None, date(2025, 11, 17))
    assert (w.start, w.months, w.age_source) == (m(2025, 11), 9, ow.AgeSource.FIRST_MOVEMENT)


def test_first_movement_at_the_extract_start_is_assumed_window_old():
    w = ow.effective_window(WINDOW, EXTRACT_START, None, date(2024, 1, 9))
    assert (w.start, w.months, w.age_source) == (WINDOW[0], 24, ow.AgeSource.ASSUMED)


def test_no_creation_date_and_no_movement_is_assumed_window_old():
    w = ow.effective_window(WINDOW, EXTRACT_START, None, None)
    assert (w.months, w.age_source) == (24, ow.AgeSource.ASSUMED)


def test_a_start_after_the_window_ends_is_a_window_of_zero_months():
    w = ow.effective_window(WINDOW, EXTRACT_START, date(2026, 9, 2), None)
    assert (w.months, w.age_source) == (0, ow.AgeSource.ERSDA)


def test_months_between_is_inclusive_and_never_negative():
    assert ow.months_between(m(2026, 7), m(2026, 7)) == 1
    assert ow.months_between(m(2025, 8), m(2026, 7)) == 12
    assert ow.months_between(m(2026, 8), m(2026, 7)) == 0


# --- creation dates shared by a batch of materials (mass migration) ----------------------------------------------------


def test_a_date_shared_by_enough_different_materials_is_suspect():
    migration = date(2025, 6, 1)
    pairs = [(f"M{i}", migration) for i in range(5)] + [("M9", date(2025, 7, 2)), ("M10", None)]
    assert ow.suspect_ersda_dates(pairs, 5) == frozenset({migration})
    assert ow.suspect_ersda_dates(pairs, 6) == frozenset()  # one short of the threshold


def test_one_material_at_several_plants_counts_once():
    day = date(2025, 6, 1)
    assert ow.suspect_ersda_dates([("M1", day), ("M1", day), ("M1", day)], 2) == frozenset()


def test_a_suspect_creation_date_is_ignored_and_the_next_source_is_used():
    day = date(2026, 2, 20)
    # no movement evidence either: assumed window-old, not shortened to the migration date
    w = ow.effective_window(WINDOW, EXTRACT_START, day, None, frozenset({day}))
    assert (w.months, w.age_source) == (24, ow.AgeSource.ASSUMED)
    # a first movement after the extract start is still evidence
    w = ow.effective_window(WINDOW, EXTRACT_START, day, date(2025, 11, 17), frozenset({day}))
    assert (w.start, w.age_source) == (m(2025, 11), ow.AgeSource.FIRST_MOVEMENT)
    # a date that is not suspect is used as before
    w = ow.effective_window(WINDOW, EXTRACT_START, day, None, frozenset({date(2020, 1, 1)}))
    assert (w.start, w.age_source) == (m(2026, 2), ow.AgeSource.ERSDA)


def test_the_builder_passes_the_suspect_dates_through():
    day = date(2026, 1, 15)
    row = feature_row("ND", material_created_on=day)
    kept = build(row, LINER_ROWS, LINER_EVENTS)
    ignored = build(row, LINER_ROWS, LINER_EVENTS, suspect_ersda_dates=frozenset({day}))
    assert kept["oar_age_source"] == "ERSDA" and kept["oar_window_months"] == 7
    assert ignored["oar_age_source"] == "FIRST_MOVEMENT" and ignored["oar_window_months"] == 11


# --- history tier -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,months,issues,expected",
    [
        ("SUFFICIENT", 24, 40, "RICH"),
        ("SUFFICIENT", 6, 9, "RICH"),  # exactly the gate's minimum months
        ("SUFFICIENT", 5, 9, "TOO_NEW"),  # one month short
        ("COLD_START", 24, 2, "SPARSE"),
        ("COLD_START", 6, 1, "SPARSE"),
        ("COLD_START", 5, 5, "TOO_NEW"),
        ("COLD_START", 24, 0, "NONE"),  # rows exist, but they net to no issue
        ("COLD_START", 3, 0, "NONE"),
        ("NO_HISTORY", 24, 0, "NONE"),
        ("MISSING_DATA", 24, 12, "MISSING_DATA"),
        (None, 24, 12, "MISSING_DATA"),
        ("SOMETHING_NEW", 24, 12, "MISSING_DATA"),
    ],
)
def test_history_tier(status, months, issues, expected):
    assert ow.history_tier(status, months, issues, GATE).value == expected


def test_the_tier_follows_the_gate_policy_not_a_literal():
    assert ow.history_tier("COLD_START", 8, 2, HistoryGatePolicy(minimum_history_months=9)).value == "TOO_NEW"


# --- issue sizes --------------------------------------------------------------------------------------------------


def test_issue_sizes_from_single_issues():
    s = ow.issue_sizes([2, 4, 4, 10], Decimal(20), 4)
    assert s.source is ow.IssueSizeSource.ISSUE_LINES
    assert (s.mean, s.p75, s.maximum) == (Decimal("5.000000"), Decimal("5.500000"), Decimal("10.000000"))


def test_one_large_issue():
    s = ow.issue_sizes([240], Decimal(240), 1)
    assert (s.mean, s.p75, s.maximum) == (Decimal("240.000000"),) * 3


def test_without_single_issues_the_mean_is_the_monthly_average_and_there_is_no_p75():
    s = ow.issue_sizes(None, Decimal(14), 4)
    assert s.source is ow.IssueSizeSource.MONTHLY_AVERAGE
    assert s.mean == Decimal("3.500000") and s.p75 is None and s.maximum is None


def test_no_issue_no_size():
    assert ow.issue_sizes(None, Decimal(0), 0) == ow.IssueSizes(None, None, None, None)
    assert ow.issue_sizes([], Decimal(0), 0).source is None


# --- lead time ----------------------------------------------------------------------------------------------------


def test_plifz_first_with_the_existing_spread():
    lt = ow.oar_lead_time(31, Decimal(50), 60, LEAD)
    assert (lt.days, lt.source, lt.sigma_days) == (Decimal(31), ow.LeadTimeSource.PLIFZ, Decimal(31) * Decimal("0.3"))


@pytest.mark.parametrize("plifz", [None, 0, -5])
def test_a_missing_or_zero_plifz_falls_back_to_the_po_median(plifz):
    lt = ow.oar_lead_time(plifz, Decimal(45), 60, LEAD)
    assert (lt.days, lt.source) == (Decimal(45), ow.LeadTimeSource.PO_MEDIAN)
    assert lt.sigma_days == Decimal(45) * Decimal("0.3")


def test_then_the_policy_default_then_nothing():
    assert ow.oar_lead_time(None, None, 60, LEAD).source is ow.LeadTimeSource.POLICY_DEFAULT
    none = ow.oar_lead_time(0, None, None, LEAD)
    assert (none.days, none.source, none.sigma_days) == (None, ow.LeadTimeSource.NONE, None)


def test_the_po_median_uses_valid_orders_only():
    assert ow.median_po_lead_time([10, 20, 30], LEAD) == Decimal("20.000000")
    assert ow.median_po_lead_time([10, 20], LEAD) == Decimal("15.000000")
    assert ow.median_po_lead_time([0, 5000, None], LEAD) is None  # outside the policy's valid range
    assert ow.median_po_lead_time([], LEAD) is None and ow.median_po_lead_time(None, LEAD) is None


# --- the monthly series on the context ---------------------------------------------------------------------------------


def test_the_monthly_series_is_the_effective_window_with_zeros_and_a_floor_at_zero():
    window = ow.EffectiveWindow(m(2025, 11), m(2026, 3), 5, ow.AgeSource.ERSDA)
    rows = [(m(2025, 12), Decimal(4), "EA"), (m(2026, 1), Decimal(-6), "EA"), (m(2026, 3), Decimal(2), "EA"), (m(2024, 1), Decimal(99), "EA")]
    assert ow.monthly_series(rows, window) == (Decimal(0), Decimal(4), Decimal(0), Decimal(0), Decimal(2))  # Nov..Mar; the old row is outside
    assert ow.monthly_series(None, window) == (Decimal(0),) * 5


def test_a_zero_month_window_is_an_empty_series():
    assert ow.monthly_series([(m(2026, 3), Decimal(2), "EA")], ow.EffectiveWindow(m(2026, 9), m(2026, 7), 0, ow.AgeSource.ERSDA)) == ()


def test_the_series_and_the_oar_columns_describe_the_same_months():
    from app.initiatives.i7.features.builder import _densify

    rows = [(m(2025, 9), Decimal(3), "EA"), (m(2026, 1), Decimal(5), "EA"), (m(2026, 3), Decimal(-2), "EA")]
    window = ow.EffectiveWindow(m(2025, 9), m(2026, 7), 11, ow.AgeSource.FIRST_MOVEMENT)
    series = ow.monthly_series(rows, window)
    dense = _densify(rows, KEY, (window.start, window.end))
    assert series == tuple(o.quantity for o in dense.observations)
    c = ow.oar_columns(window=window, series=dense, net_issue_events=2, single_issue_sizes=None, history_status="COLD_START",
                       lead_time=ow.oar_lead_time(31, None, None, LEAD), gate=GATE, classification=CLASSIFICATION)
    assert sum(series) == c["oar_total_qty"] and sum(1 for v in series if v) == c["oar_demand_months"]
    assert len(series) == c["oar_window_months"]


def test_a_context_carries_the_series_and_the_model_sizer_reads_it():
    from app.initiatives.i7.oar.sizing import MaterialContext

    series = (Decimal(1), Decimal(0))
    context = MaterialContext.from_feature(SimpleNamespace(sap_material_number="M", sap_plant_code="P"), monthly_qty=series)
    assert context.monthly_qty == series


# --- the columns --------------------------------------------------------------------------------------------------


def columns(values, *, window=None, events=None, status="COLD_START", sizes=None, lead=None, start=m(2026, 2)):
    effective = window or ow.EffectiveWindow(start, WINDOW[1], len(values), ow.AgeSource.ERSDA)
    return ow.oar_columns(
        window=effective,
        series=series(values, effective.start),
        net_issue_events=sum(1 for v in values if v) if events is None else events,
        single_issue_sizes=sizes,
        history_status=status,
        lead_time=lead or ow.oar_lead_time(31, None, None, LEAD),
        gate=GATE,
        classification=CLASSIFICATION,
    )


def test_a_cold_start_material_still_gets_a_pattern_and_statistics():
    # 12 months, demand in two of them: ADI 6, equal sizes so CV-squared 0 -> INTERMITTENT
    c = columns([0, 1, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0], start=m(2025, 8))
    assert c["oar_demand_pattern"] == "INTERMITTENT"
    assert (c["oar_window_months"], c["oar_demand_months"], c["oar_issue_events"]) == (12, 2, 2)
    assert c["oar_adi"] == Decimal(6) and c["oar_cv_squared"] == 0
    assert c["oar_history_tier"] == "SPARSE"
    assert (c["oar_mean_monthly_qty"], c["oar_total_qty"]) == (Decimal(2) / 12, Decimal(2))
    assert c["oar_mean_nonzero_qty"] == 1 and c["oar_std_nonzero_qty"] == 0


def test_an_all_zero_series():
    c = columns([0] * 12, events=0, start=m(2025, 8))
    assert c["oar_history_tier"] == "NONE"
    assert c["oar_demand_months"] == 0 and c["oar_adi"] is None
    assert c["oar_demand_pattern"] == "UNCLASSIFIED"
    assert c["oar_issue_size_source"] is None and c["oar_mean_issue_size"] is None


def test_one_demand_month_has_no_cv_squared_and_is_unclassified():
    c = columns([0, 0, 0, 240, 0, 0, 0, 0], start=m(2025, 12), sizes=[240.0])
    assert c["oar_cv_squared"] is None and c["oar_demand_pattern"] == "UNCLASSIFIED"
    assert c["oar_max_issue_size"] == 240 and c["oar_issue_size_source"] == "ISSUE_LINES"


def test_reversals_larger_than_issues_floor_each_month_at_zero():
    # the staged monthly net of a month whose reversal outweighs its issue is negative; the series floors it at 0
    from app.initiatives.i7.features.builder import _densify

    rows = [(m(2026, 3), Decimal(-4), "EA"), (m(2026, 4), Decimal(6), "EA")]
    dense = _densify(rows, KEY, (m(2026, 2), m(2026, 5)))
    c = ow.oar_columns(
        window=ow.EffectiveWindow(m(2026, 2), m(2026, 5), 4, ow.AgeSource.ERSDA),
        series=dense, net_issue_events=0, single_issue_sizes=None, history_status="COLD_START",
        lead_time=ow.oar_lead_time(31, None, None, LEAD), gate=GATE, classification=CLASSIFICATION,
    )
    assert c["oar_total_qty"] == 6 and c["oar_demand_months"] == 1


def test_a_material_younger_than_the_window_is_not_padded_with_zeros():
    young = columns([3, 0, 4, 0, 5, 0], start=m(2026, 2))
    assert young["oar_window_months"] == 6 and young["oar_history_tier"] == "SPARSE"
    assert young["oar_adi"] == Decimal(2)  # 6 months / 3 demand months, not 24 / 3


def test_a_rich_material():
    values = [5, 6, 7, 0, 5, 8, 6, 7, 9, 6, 5, 7] * 2  # ADI 24 / 22: frequent
    c = columns(values, status="SUFFICIENT", window=ow.EffectiveWindow(WINDOW[0], WINDOW[1], 24, ow.AgeSource.ASSUMED), start=WINDOW[0])
    assert c["oar_history_tier"] == "RICH" and c["oar_age_source"] == "ASSUMED"
    assert c["oar_demand_pattern"] in {"SMOOTH", "ERRATIC"}


def test_an_unusable_window_leaves_statistics_null_and_the_tier_missing():
    lead = ow.oar_lead_time(31, None, None, LEAD)
    c = ow.oar_columns(window=None, series=None, net_issue_events=0, single_issue_sizes=None,
                       history_status="SUFFICIENT", lead_time=lead, gate=GATE, classification=CLASSIFICATION)
    assert c["oar_history_tier"] == "MISSING_DATA"
    assert c["oar_window_months"] is None and c["oar_total_qty"] is None and c["oar_demand_pattern"] is None
    assert c["oar_lead_time_days"] == 31  # the lead time does not depend on the window
    none = ow.oar_columns(window=None, series=None, net_issue_events=0, single_issue_sizes=None,
                          history_status="NO_HISTORY", lead_time=lead, gate=GATE, classification=CLASSIFICATION)
    assert none["oar_history_tier"] == "NONE"


def test_the_columns_are_exactly_the_feature_model_columns():
    from app.models.i7_features import MaterialFeature

    model = {c.name for c in MaterialFeature.__table__.columns if c.name.startswith("oar_") and c.name not in {
        "oar_scope", "oar_reason", "oar_rollup_status"}}
    assert model == set(ow.OAR_COLUMNS) == set(ow.empty_columns())


# --- through the feature builder ----------------------------------------------------------------------------------


def usable_window() -> ConsumptionWindow:
    return ConsumptionWindow(
        status=WindowStatus.USABLE, start=WINDOW[0], end=WINDOW[1], window_months=24,
        first_staged_month=EXTRACT_START, latest_staged_month=WINDOW[1],
    )


def feature_row(mrp="ND", **overrides):
    base = dict(
        sap_material_number="M1", sap_plant_code="1300", mrp_type=mrp, mrp_controller=None, material_status=None,
        criticality="CRITICAL", unit_price=Decimal(3344), currency="ZAR", current_safety_stock=None,
        current_reorder_point=None, current_maximum_stock=None, planned_delivery_time_days=31,
        material_created_on=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def build(row, consumption, events, **kwargs):
    from app.initiatives.i7.features.builder import FeatureBuildResult, _build_one
    from app.initiatives.i7.features.builder import apply_history_window

    policy = apply_history_window(PolicyDocument(), 24)
    key = (row.sap_material_number, row.sap_plant_code)
    return _build_one(
        row, {key: consumption} if consumption else {}, {key: events} if events else {}, {}, {}, (EXTRACT_START, WINDOW[1]),
        policy, 1, FeatureBuildResult(), consumption_window=usable_window(), **kwargs,
    )


LINER_ROWS = [(m(2025, 9), Decimal(1), "EA"), (m(2026, 3), Decimal(1), "EA")]
LINER_EVENTS = [(m(2025, 9), 1, 0), (m(2026, 3), 1, 0)]


def test_builder_fills_the_oar_columns_for_an_oar_row_and_keeps_the_stock_item_columns():
    feature = build(feature_row("ND"), LINER_ROWS, LINER_EVENTS)
    assert feature["history_status"] == "COLD_START" and feature["demand_class"] == "UNCLASSIFIED"
    assert feature["oar_history_tier"] == "SPARSE"
    assert feature["oar_age_source"] == "FIRST_MOVEMENT"  # first movement 2025-09, after the extract start
    assert feature["oar_window_start"] == m(2025, 9) and feature["oar_window_months"] == 11
    assert feature["oar_issue_events"] == 2 and feature["oar_issue_size_source"] == "MONTHLY_AVERAGE"
    assert feature["oar_demand_pattern"] == "INTERMITTENT"
    assert (feature["oar_lead_time_days"], feature["oar_lead_time_source"]) == (31, "PLIFZ")


def test_builder_uses_the_staged_creation_date_and_single_issues():
    feature = build(
        feature_row("ND", material_created_on=date(2026, 1, 15)), LINER_ROWS, LINER_EVENTS,
        issue_lines={("M1", "1300"): [(date(2026, 3, 4), 1.0), (date(2025, 9, 2), 1.0)]},
        po_lead_times={("M1", "1300"): [20, 30, 40]},
    )
    assert feature["oar_age_source"] == "ERSDA" and feature["oar_window_months"] == 7  # Jan..Jul 2026
    assert feature["oar_issue_events"] == 1  # Sep 2025 is before the material existed
    assert feature["oar_issue_size_source"] == "ISSUE_LINES"
    assert feature["oar_lead_time_source"] == "PLIFZ"  # PLIFZ present, so the PO median is not used


def test_builder_falls_back_to_the_po_median_when_plifz_is_zero():
    feature = build(feature_row("ND", planned_delivery_time_days=0), LINER_ROWS, LINER_EVENTS,
                    po_lead_times={("M1", "1300"): [20, 30, 40]})
    assert (feature["oar_lead_time_days"], feature["oar_lead_time_source"]) == (30, "PO_MEDIAN")
    none = build(feature_row("ND", planned_delivery_time_days=None), LINER_ROWS, LINER_EVENTS)
    assert (none["oar_lead_time_days"], none["oar_lead_time_source"]) == (None, "NONE")


def test_builder_leaves_every_oar_column_null_for_a_stock_item():
    feature = build(feature_row("VB"), LINER_ROWS, LINER_EVENTS)
    assert feature["oar_scope"] == "OUT_OF_SCOPE"
    assert {name: feature[name] for name in ow.OAR_COLUMNS} == ow.empty_columns()


def test_builder_stock_item_columns_do_not_depend_on_the_oar_inputs():
    plain = build(feature_row("VB"), LINER_ROWS, LINER_EVENTS)
    with_inputs = build(feature_row("VB"), LINER_ROWS, LINER_EVENTS,
                        issue_lines={("M1", "1300"): [(date(2026, 3, 4), 1.0)]}, po_lead_times={("M1", "1300"): [9]})
    assert plain == with_inputs


def test_builder_gives_a_row_without_a_usable_window_a_missing_data_tier():
    from app.initiatives.i7.features.builder import FeatureBuildResult, _build_one, apply_history_window

    broken = ConsumptionWindow(status=WindowStatus.MISSING_DATA, start=WINDOW[0], end=WINDOW[1], window_months=24,
                               first_staged_month=EXTRACT_START, latest_staged_month=WINDOW[1])
    row = feature_row("ND")
    feature = _build_one(
        row, {("M1", "1300"): LINER_ROWS}, {("M1", "1300"): LINER_EVENTS}, {}, {}, (EXTRACT_START, WINDOW[1]),
        apply_history_window(PolicyDocument(), 24), 1, FeatureBuildResult(), consumption_window=broken,
    )
    assert feature["oar_history_tier"] == "MISSING_DATA" and feature["oar_total_qty"] is None
    assert feature["oar_lead_time_source"] == "PLIFZ"
