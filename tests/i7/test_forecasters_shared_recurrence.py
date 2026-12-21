"""SES and SBA now share one recurrence with their in-sample helpers; their final rates must not have moved.

``reference/ses_before.py`` and ``reference/sba_before.py`` are verbatim copies of the modules before the change. Every
output the old code gave -- ``fit_level``, ``smooth``, ``select_alpha`` and the whole ``forecast`` result -- is compared with
the new code over seeded random series, including the awkward ones (all zero, one event, negative first value never occurs).
"""

import random
from decimal import Decimal

import pytest

from app.initiatives.i7.contracts import ConsumptionObservation  # noqa: F401  (documents the unit the series carries)
from app.initiatives.i7.forecasting import sba, ses
from app.initiatives.i7.forecasting.series import PreparedSeries
from app.initiatives.i7.forecasting.types import DemandPoint
from tests.i7.reference import sba_before, ses_before

D = Decimal


def prepared(values) -> PreparedSeries:
    points, year, month = [], 2024, 6
    for value in values:
        from datetime import date

        points.append(DemandPoint(period=date(year, month, 1), quantity=D(value)))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return PreparedSeries(points=tuple(points), unit="EA")


def random_series(rng: random.Random):
    length = rng.choice([1, 2, 3, 5, 8, 12, 13, 24])
    kind = rng.choice(["smooth", "intermittent", "lumpy", "zeros", "one_event", "constant"])
    if kind == "zeros":
        return [D(0)] * length
    if kind == "one_event":
        values = [D(0)] * length
        values[rng.randrange(length)] = D(rng.randint(1, 50))
        return values
    if kind == "constant":
        return [D(rng.randint(1, 9))] * length
    if kind == "smooth":
        return [D(rng.randint(3, 15)) for _ in range(length)]
    if kind == "intermittent":
        return [D(rng.choice([0, 0, 0, rng.randint(1, 9)])) for _ in range(length)]
    return [D(rng.choice([0, 0, 0, 0, rng.randint(1, 5), rng.randint(40, 200)])) for _ in range(length)]


SERIES = [random_series(random.Random(seed)) for seed in range(600)]
SERIES += [[D(x) for x in row] for row in ([4, 6, 5, 7, 6, 8, 7, 9, 8, 10, 9, 11], [0, 3, 0, 0, 4, 0, 0, 0, 2, 0, 5, 0], [2, 0, 0, 0], [7])]


def forecast_fields(result):
    return (result.status, result.rate, result.parameters, result.model_version, result.training_start, result.training_end)


@pytest.mark.parametrize("alpha", [D("0.05"), D("0.3"), D("0.95")])
def test_ses_final_level_is_unchanged(alpha):
    for values in SERIES:
        assert ses.fit_level(values, alpha) == ses_before.fit_level(values, alpha), values


def test_ses_alpha_choice_and_forecast_are_unchanged():
    for values in SERIES:
        if len(values) >= 2:
            assert ses.select_alpha(values) == ses_before.select_alpha(values), values
            assert ses._in_sample_error(values, D("0.4")) == ses_before._in_sample_error(values, D("0.4")), values
        series = prepared(values)
        assert forecast_fields(ses.forecast(series, 3)) == forecast_fields(ses_before.forecast(series, 3)), values
        assert forecast_fields(ses.forecast(series, 3, D("0.2"))) == forecast_fields(ses_before.forecast(series, 3, D("0.2")))


@pytest.mark.parametrize("alpha", [D("0.05"), D("0.1"), D("0.2"), D("0.5")])
def test_sba_final_state_is_unchanged(alpha):
    for values in SERIES:
        assert sba.smooth(values, alpha) == sba_before.smooth(values, alpha), values


def test_sba_alpha_choice_and_forecast_are_unchanged():
    for values in SERIES:
        for alpha in sba.ALPHA_GRID:
            assert sba._in_sample_error(values, alpha) == sba_before._in_sample_error(values, alpha), values
        if len(values) >= 1:
            assert sba.select_alpha(values) == sba_before.select_alpha(values), values
        series = prepared(values)
        assert forecast_fields(sba.forecast(series, 3)) == forecast_fields(sba_before.forecast(series, 3)), values


def test_pinned_values_from_the_old_code():
    """Numbers worked out by hand before the change (see docs/i07_oar_sizing_methods.md, section 13)."""
    level = ses.fit_level([D(x) for x in (4, 6, 5, 7, 6, 8, 7, 9, 8, 10, 9, 11)], D("0.3"))
    assert level == D("9.226542186039998") or abs(level - D("9.2265421860")) < D("1e-9")
    z, p, n = sba.smooth([D(x) for x in (0, 3, 0, 0, 4, 0, 0, 0, 2, 0, 5, 0)], D("0.1"))
    assert (z, p, n) == (D("3.191"), D("2.261"), 4)


# --- the new helpers -------------------------------------------------------------------------------------------------


def test_ses_one_step_forecasts_are_the_level_before_each_point():
    values = [D(x) for x in (4, 6, 5, 7)]
    out = ses.one_step_forecasts(values, D("0.5"))
    # level: 4, 5, 5, 6 -> the forecast for point i is the level after point i-1
    assert out == [None, D(4), D(5), D(5)]
    assert ses.levels(values, D("0.5")) == [D(4), D(5), D(5), D(6)]
    assert ses.one_step_forecasts([], D("0.5")) == []


def test_sba_states_and_forecasts_by_hand():
    """Series 0,3,0,0,4,0,0,0,2,0,5,0 at alpha 0.1. Events: month 2 (gap 2, size 3), month 5 (gap 3, size 4),
    month 9 (gap 4, size 2), month 11 (gap 2, size 5).
    After month 5:  p = 0.1 x 3 + 0.9 x 2 = 2.1,     z = 0.1 x 4 + 0.9 x 3 = 3.1
    After month 9:  p = 0.1 x 4 + 0.9 x 2.1 = 2.29,  z = 0.1 x 2 + 0.9 x 3.1 = 2.99
    After month 11: p = 0.1 x 2 + 0.9 x 2.29 = 2.261, z = 0.1 x 5 + 0.9 x 2.99 = 3.191
    Rate = (1 - 0.05) x z / p."""
    values = [D(x) for x in (0, 3, 0, 0, 4, 0, 0, 0, 2, 0, 5, 0)]
    alpha = D("0.1")
    fitted = sba.states(values, alpha)
    assert [i for i, state in enumerate(fitted) if state is None] == [0, 1, 2, 3]  # no state until the second event (month 5)
    assert fitted[4] == (D("3.1"), D("2.1"), 2)
    assert fitted[8] == (D("2.99"), D("2.29"), 3)
    assert fitted[10] == (D("3.191"), D("2.261"), 4)
    assert fitted[5] == fitted[4] and fitted[11] == fitted[10]  # zero months leave the state alone
    forecasts = sba.one_step_forecasts(values, alpha)
    assert len(forecasts) == 12 and all(f is None for f in forecasts[:5])
    assert forecasts[5] == D("0.95") * D("3.1") / D("2.1")  # month 6 is predicted from the state after month 5
    assert forecasts[9] == D("0.95") * D("2.99") / D("2.29")
    assert forecasts[11] == D("0.95") * D("3.191") / D("2.261")


def test_sba_has_no_forecast_with_fewer_than_two_events():
    values = [D(0), D(0), D(5), D(0), D(0)]
    assert sba.states(values, D("0.1")) == [None] * 5
    assert sba.one_step_forecasts(values, D("0.1")) == [None] * 5
    assert sba.smooth([], D("0.1")) is None and sba.one_step_forecasts([], D("0.1")) == []
