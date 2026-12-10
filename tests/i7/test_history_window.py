"""``history_status`` is judged over the latest 24 complete months, for every material-plant.

Pinned here:

* the rule: SUFFICIENT needs 5 months with demand AND 6 months of history *inside the window*; a material with
  consumption rows but too little recent demand is COLD_START, and only a material with no consumption rows at all is
  NO_HISTORY;
* a window that cannot be used (a month inside it missing or incomplete) is MISSING_DATA -- never NO_HISTORY, never a
  fallback to the whole extract -- and ``I7_DEMAND_VALIDATED_MONTHS`` is what clears it;
* target and donor read the same verdict, on one anchor, and each plant of a material is judged on its own;
* the all-time metrics keep their meaning, the conversion count is untouched, and the similarity thresholds are what
  they were;
* the configured window (``I7_HISTORY_WINDOW_MONTHS``) is validated, applied only deliberately, and recorded on the run.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.initiatives.i7.features.builder import FeatureBuildResult, _build_one, _record_window, apply_history_window
from app.initiatives.i7.features.consumption_window import WindowStatus, resolve_window
from app.initiatives.i7.policy import ConsumptionWindowPolicy, PolicyDocument
from app.models.i7_features import FeatureBuildRun
from tests.i7.test_consumption_window import (
    DEMAND_POLICY,
    LEGACY_WINDOW,
    POLICY,
    _attribute_row,
    _extract_volumes,
    build,
    month,
    steady,
)

OAR = ("ND", "OAR")
STOCK = ("VB", "ABC")


@pytest.fixture
def window():
    resolved = resolve_window(_extract_volumes(), POLICY)
    assert resolved.is_usable and resolved.start == date(2024, 6, 1) and resolved.end == date(2026, 5, 1)
    return resolved


def months_in(window, indexes):
    return [month(i, window.start) for i in indexes]


def build_rows(row, rows, window, *, legacy=LEGACY_WINDOW, policy=DEMAND_POLICY):
    """``rows``: ``[(month, quantity)]`` -- exact quantities, so a negative net month can be built."""
    key = (row.sap_material_number, row.sap_plant_code)
    staged = [(m, Decimal(q), "EA") for m, q in rows]
    events = [(m, 1, 0) for m, _ in rows]
    result = FeatureBuildResult()
    out = _build_one(
        row, {key: staged}, {key: events}, {}, {}, legacy, policy, 1, result, consumption_window=window
    )
    return out, result


# --- 1-5. The rule ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scope", [OAR, STOCK], ids=["oar", "stock-item"])
def test_five_months_with_demand_in_the_window_is_sufficient(window, scope):
    out, _ = build(_attribute_row("9000000001", *scope), months_in(window, [0, 3, 6, 9, 12]), window)
    assert out["history_status"] == "SUFFICIENT"
    assert out["data_sufficiency"] == "FULL"


@pytest.mark.parametrize("scope", [OAR, STOCK], ids=["oar", "stock-item"])
def test_four_months_with_demand_is_cold_start(window, scope):
    out, _ = build(_attribute_row("9000000002", *scope), months_in(window, [0, 3, 6, 9]), window)
    assert out["history_status"] == "COLD_START"


@pytest.mark.parametrize("scope", [OAR, STOCK], ids=["oar", "stock-item"])
def test_old_consumption_and_nothing_recent_is_cold_start_not_no_history(window, scope):
    old = [month(i, date(2021, 1, 1)) for i in range(0, 12)]  # a year of demand, all before the window
    out, _ = build(_attribute_row("9000000003", *scope), old, window)
    assert out["history_status"] == "COLD_START"
    assert out["history_status"] != "NO_HISTORY"


@pytest.mark.parametrize("scope", [OAR, STOCK], ids=["oar", "stock-item"])
def test_no_consumption_rows_at_all_is_no_history(window, scope):
    row = _attribute_row("9000000004", *scope)
    result = FeatureBuildResult()
    out = _build_one(row, {}, {}, {}, {}, LEGACY_WINDOW, DEMAND_POLICY, 1, result, consumption_window=window)
    assert out["history_status"] == "NO_HISTORY"
    assert out["total_periods"] == 0


def test_155_months_of_history_but_two_recent_months_is_cold_start():
    """The real case (material 5000078079): a long record, 12 months with demand, only 2 in the last 24."""
    first, last = date(2013, 10, 1), date(2026, 8, 1)
    volumes = steady(first, date(2026, 5, 1), 2400)
    volumes.update({date(2026, 6, 1): 339, date(2026, 7, 1): 13, date(2026, 8, 1): 1})
    window = resolve_window(volumes, POLICY)
    assert window.end == date(2026, 5, 1) and window.start == date(2024, 6, 1)

    old = [date(2021, 2, 1), date(2021, 4, 1), date(2021, 7, 1), date(2021, 12, 1), date(2022, 5, 1),
           date(2022, 10, 1), date(2023, 3, 1), date(2023, 8, 1), date(2023, 9, 1), date(2024, 4, 1)]
    recent = [date(2024, 12, 1), date(2026, 5, 1)]
    row = _attribute_row("5000078079", *OAR)

    out, _ = build_rows(row, [(m, 10) for m in old + recent], window, legacy=(first, last))

    assert out["total_periods"] == 155 and out["non_zero_periods"] == 12, "the all-time metrics keep their meaning"
    assert out["history_status"] == "COLD_START", "but the verdict is over the 24-month window: 2 months with demand"


# --- 6-7. Target and donor -----------------------------------------------------------------------------------------


def test_a_cold_start_target_gets_no_recommendation_values(window):
    from app.initiatives.i7.recommendations import builder

    out, _ = build(_attribute_row("9000000006", *OAR), months_in(window, [0, 5]), window)
    row = SimpleNamespace(
        sap_material_number="9000000006", sap_plant_code="1300", history_status=out["history_status"], criticality="NORMAL",
        consumption_count_12m=0, oar_scope="IN_SCOPE", demand_class="UNCLASSIFIED", feature_run_id=1, oar_run_id=7,
        status="SUCCESS", confidence="HIGH", candidates_considered=9, eligible_candidates=9, neighbour_count=5,
        best_similarity=Decimal("0.9"), estimate_status="SUCCESS", oar_safety_stock=Decimal(1), oar_rop=Decimal(5),
        oar_max_stock=Decimal(9), current_safety_stock=None, current_reorder_point=None, current_maximum_stock=None,
        unit_price=None, non_zero_periods=2,
    )
    built = builder.build_oar_recommendation(row, PolicyDocument())
    assert out["history_status"] == "COLD_START"
    assert built.recommended_rop is None and built.recommended_max_stock is None


def test_a_cold_start_donor_is_not_a_donor():
    """The donor query keeps its SUFFICIENT condition; the status it reads is now the 24-month one."""
    from app.initiatives.i7.oar import repository

    assert "f.history_status = 'SUFFICIENT'" in repository._CANDIDATE_SQL
    assert "f.history_status = 'SUFFICIENT'" in repository._DONOR_VALUES_SQL
    assert "f.current_reorder_point > 0" in repository._CANDIDATE_SQL and "f.current_maximum_stock > 0" in repository._CANDIDATE_SQL


def test_target_and_donor_get_the_same_verdict_for_the_same_demand(window):
    months = months_in(window, [0, 4, 8, 12, 16])
    target, _ = build(_attribute_row("9000000007", *OAR), months, window)
    donor, _ = build(_attribute_row("9000000008", *STOCK), months, window)
    assert target["history_status"] == donor["history_status"] == "SUFFICIENT"
    thin = months_in(window, [0, 4])
    assert build(_attribute_row("9000000009", *OAR), thin, window)[0]["history_status"] == "COLD_START"
    assert build(_attribute_row("9000000010", *STOCK), thin, window)[0]["history_status"] == "COLD_START"


def test_every_row_of_a_build_reads_the_one_window(window):
    """One window object is passed to every row of a build, so one anchor -- the run's -- decides all of them."""
    a, _ = build(_attribute_row("9000000011", *OAR), months_in(window, range(0, 24, 4)), window)
    b, _ = build(_attribute_row("9000000012", *STOCK), months_in(window, range(0, 24, 4)), window)
    assert a["history_status"] == b["history_status"]
    assert window.range == (date(2024, 6, 1), date(2026, 5, 1))


# --- 8-11. Plants, incomplete months, reversals --------------------------------------------------------------------


def test_plants_of_one_material_are_judged_independently(window):
    base = _attribute_row("9000000013", *OAR)
    plant_a, plant_b = SimpleNamespace(**vars(base)), SimpleNamespace(**{**vars(base), "sap_plant_code": "1500"})
    consumption = {
        ("9000000013", "1300"): [(m, Decimal(5), "EA") for m in months_in(window, range(0, 24, 3))],
        ("9000000013", "1500"): [(m, Decimal(5), "EA") for m in months_in(window, [0, 1])],
    }
    events = {k: [(m, 1, 0) for m, _, _ in v] for k, v in consumption.items()}
    results = []
    for row in (plant_a, plant_b):
        results.append(
            _build_one(row, consumption, events, {}, {}, LEGACY_WINDOW, DEMAND_POLICY, 1, FeatureBuildResult(),
                       consumption_window=window)
        )
    assert results[0]["history_status"] == "SUFFICIENT" and results[1]["history_status"] == "COLD_START"


def test_an_incomplete_month_after_the_window_is_not_counted(window):
    in_window = months_in(window, [0, 5, 10, 15])  # four months with demand inside the window
    after_end = [date(2026, 7, 1)]  # a partial month the window does not read
    out, _ = build(_attribute_row("9000000014", *OAR), in_window + after_end, window)
    assert out["history_status"] == "COLD_START", "the fifth month is outside the window"


def test_a_negative_net_month_is_not_a_month_with_demand(window):
    months = months_in(window, [0, 4, 8, 12, 16, 20])
    four_and_a_reversal = [(m, 10) for m in months[:4]] + [(months[4], -7), (months[5], -3)]
    five_and_a_reversal = [(m, 10) for m in months[:5]] + [(months[5], -3)]
    row = _attribute_row("9000000015", *OAR)
    assert build_rows(row, four_and_a_reversal, window)[0]["history_status"] == "COLD_START"
    assert build_rows(row, five_and_a_reversal, window)[0]["history_status"] == "SUFFICIENT"


# --- 12-14. What stays as it was -----------------------------------------------------------------------------------


def test_an_oar_rows_all_time_metrics_are_not_moved_by_the_window(window):
    row = _attribute_row("9000000016", *OAR)
    months = [date(2024, 1, 1), date(2024, 2, 1), date(2024, 3, 1)] + months_in(window, [0, 7, 14])
    with_window, _ = build(row, months, window)
    without, _ = build(row, months, None)
    for column in (
        "total_periods", "non_zero_periods", "total_demand", "history_months", "first_period", "last_period",
        "mean_demand_all_periods", "std_dev_demand_all_periods", "consumption_count_12m",
    ):
        assert with_window[column] == without[column], column


def test_conversion_eligibility_does_not_read_history():
    import inspect

    from app.initiatives.i7.recommendations.conversion import evaluate

    assert "history" not in inspect.signature(evaluate).parameters


def test_similarity_thresholds_are_unchanged():
    similarity = PolicyDocument().similarity
    assert (similarity.minimum_similarity, similarity.minimum_neighbours, similarity.maximum_neighbours) == (0.60, 2, 5)


# --- MISSING_DATA: fail closed -------------------------------------------------------------------------------------


@pytest.fixture
def broken():
    window = resolve_window({**_extract_volumes(), date(2025, 3, 1): 4}, POLICY)
    assert window.status is WindowStatus.MISSING_DATA
    return window


@pytest.mark.parametrize("scope", [OAR, STOCK], ids=["oar", "stock-item"])
def test_an_unusable_window_is_missing_data_never_the_all_time_verdict(broken, scope):
    # A long, plentiful record: over the whole extract this is SUFFICIENT. It must not pass.
    months = [month(i, date(2024, 1, 1)) for i in range(0, 28, 2)]
    out, result = build(_attribute_row("9000000017", *scope), months, broken)
    assert out["history_status"] == "MISSING_DATA"
    assert out["data_sufficiency"] == "INSUFFICIENT"
    assert result.history_status_counts == {"MISSING_DATA": 1}


@pytest.mark.parametrize("scope", [OAR, STOCK], ids=["oar", "stock-item"])
def test_an_unusable_window_with_no_consumption_at_all_is_still_no_history(broken, scope):
    row = _attribute_row("9000000018", *scope)
    out = _build_one(row, {}, {}, {}, {}, LEGACY_WINDOW, DEMAND_POLICY, 1, FeatureBuildResult(), consumption_window=broken)
    assert out["history_status"] == "NO_HISTORY"


def test_a_missing_month_is_never_read_as_zero_consumption(broken):
    gap = [a for a in broken.assessments if a.month == date(2025, 3, 1)][0]
    assert gap.status.value == "MISSING_DATA"
    assert date(2025, 3, 1) in broken.missing_months


def test_validating_the_month_clears_missing_data():
    """``I7_DEMAND_VALIDATED_MONTHS``: an operator who checked SAP and found the month genuinely quiet lists it."""
    volumes = {**_extract_volumes(), date(2025, 3, 1): 4}
    assert resolve_window(volumes, POLICY).status is WindowStatus.MISSING_DATA
    cleared = resolve_window(volumes, POLICY, frozenset({date(2025, 3, 1)}))
    assert cleared.status is WindowStatus.USABLE and cleared.end == date(2026, 5, 1)

    out, _ = build(_attribute_row("9000000019", *OAR), months_in(cleared, range(0, 24, 4)), cleared)
    assert out["history_status"] == "SUFFICIENT"


def test_the_validated_months_setting_is_parsed_and_a_malformed_entry_is_refused():
    assert Settings(i7_demand_validated_months="2025-03, 2025-04").i7_demand_validated_month_set == frozenset(
        {date(2025, 3, 1), date(2025, 4, 1)}
    )
    with pytest.raises(ValueError):
        Settings(i7_demand_validated_months="March 2025").i7_demand_validated_month_set


# --- The anchor moves --------------------------------------------------------------------------------------------


def test_the_status_is_recomputed_when_the_anchor_advances():
    """A later complete month moves the window one month on; a month that falls out of it stops counting."""
    may = resolve_window(_extract_volumes(), POLICY)
    june_volumes = steady(date(2024, 1, 1), date(2026, 6, 1))
    june_volumes.update({date(2026, 7, 1): 8, date(2026, 8, 1): 1})
    june = resolve_window(june_volumes, POLICY)
    assert may.end == date(2026, 5, 1) and june.end == date(2026, 6, 1)

    months = [date(2024, 6, 1), date(2024, 8, 1), date(2024, 10, 1), date(2025, 1, 1), date(2025, 6, 1)]
    row = _attribute_row("9000000020", *OAR)
    assert build(row, months, may)[0]["history_status"] == "SUFFICIENT"  # June 2024 is the window's first month
    assert build(row, months, june)[0]["history_status"] == "COLD_START"  # ... and has dropped out one month later


# --- The configured window -----------------------------------------------------------------------------------------


def test_the_approved_default_is_24_months():
    assert Settings().i7_history_window_months == 24
    assert ConsumptionWindowPolicy().window_months == 24 and ConsumptionWindowPolicy().history_over_window is True


@pytest.mark.parametrize("bad", [1, 3, 5, -1])
def test_a_history_window_shorter_than_the_gate_is_refused(bad):
    with pytest.raises(ValidationError):
        Settings(i7_history_window_months=bad)


def test_zero_and_longer_windows_are_accepted_deliberately():
    assert Settings(i7_history_window_months=0).i7_history_window_months == 0
    assert Settings(i7_history_window_months=36).i7_history_window_months == 36


def test_applying_the_window_changes_only_the_window():
    base = PolicyDocument()
    assert apply_history_window(base, 24) is base
    longer = apply_history_window(base, 36)
    assert longer.consumption_window.window_months == 36 and longer.consumption_window.history_over_window is True
    assert longer.similarity == base.similarity and longer.history_gate == base.history_gate
    with pytest.raises(ValueError):
        apply_history_window(base, 3)


def test_all_time_history_is_only_ever_an_explicit_setting(window):
    """``0``: the earlier whole-extract verdict for an OAR row. It is what the setting says, never a fallback."""
    explicit = apply_history_window(PolicyDocument(), 0)
    assert explicit.consumption_window.history_over_window is False
    row = _attribute_row("9000000021", *OAR)
    old = [month(i, date(2024, 1, 1)) for i in range(0, 5)]
    recent = [date(2026, 4, 1), date(2026, 5, 1)]
    key = (row.sap_material_number, row.sap_plant_code)
    rows = [(m, Decimal(10), "EA") for m in old + recent]
    events = [(m, 1, 0) for m in old + recent]
    explicit_out = _build_one(row, {key: rows}, {key: events}, {}, {}, LEGACY_WINDOW, explicit, 1, FeatureBuildResult(),
                              consumption_window=window)
    default_out, _ = build(row, old + recent, window)
    assert explicit_out["history_status"] == "SUFFICIENT" and default_out["history_status"] == "COLD_START"


def test_the_run_records_the_window_length(window):
    run = FeatureBuildRun()
    _record_window(run, window, PolicyDocument())
    assert run.history_window_months == 24

    explicit = FeatureBuildRun()
    _record_window(explicit, window, apply_history_window(PolicyDocument(), 0))
    assert explicit.history_window_months == 0

    longer = FeatureBuildRun()
    _record_window(longer, window, apply_history_window(PolicyDocument(), 36))
    assert longer.history_window_months == 36
