"""The single-issue netting is one function, shared by the credibility blend and the issue-line staging."""

from datetime import date

from app.initiatives.i7 import issue_lines
from app.initiatives.i7.issue_lines import IssueLine, net_issue_sizes, net_issues
from app.initiatives.i7.oar import blend
from app.initiatives.i7.recommendations import blend_path

ISSUE = frozenset({"201", "261"})
REVERSAL = frozenset({"202", "262"})


def line(movement: str, qty: float, day: int, reservation: str | None = None) -> IssueLine:
    return IssueLine(movement, qty, reservation, date(2026, 5, day))


def test_blend_and_blend_path_use_the_one_function():
    assert blend.net_issue_sizes is issue_lines.net_issue_sizes
    assert blend.IssueLine is issue_lines.IssueLine
    assert blend_path.net_issue_sizes is issue_lines.net_issue_sizes
    assert blend_path.IssueLine is issue_lines.IssueLine


def test_net_issues_returns_surviving_issues_with_their_dates_oldest_first():
    lines = [line("261", 7, 20), line("201", 3, 2), line("201", 5, 11)]
    kept = net_issues(lines, ISSUE, REVERSAL)
    assert [(i.posted.day, i.quantity) for i in kept] == [(2, 3.0), (11, 5.0), (20, 7.0)]


def test_a_reversal_cancels_the_earliest_matching_issue():
    lines = [line("201", 30, 2), line("201", 30, 9), line("202", 30, 12)]
    kept = net_issues(lines, ISSUE, REVERSAL)
    assert [(i.posted.day, i.quantity) for i in kept] == [(9, 30.0)]


def test_a_reversal_matches_on_reservation_and_quantity():
    lines = [line("201", 30, 2, "R1"), line("201", 30, 3, "R2"), line("202", 30, 4, "R2")]
    assert [i.reservation for i in net_issues(lines, ISSUE, REVERSAL)] == ["R1"]
    # a different quantity cancels nothing
    assert len(net_issues([line("201", 30, 2), line("202", 29, 3)], ISSUE, REVERSAL)) == 1


def test_a_reversal_with_no_issue_in_the_window_is_ignored():
    assert net_issues([line("202", 30, 4)], ISSUE, REVERSAL) == []


def test_an_issue_of_zero_or_less_is_not_an_issue():
    assert net_issues([line("201", 0, 2), line("201", -4, 3)], ISSUE, REVERSAL) == []


def test_net_issue_sizes_is_the_sizes_of_net_issues():
    lines = [line("201", 30, 2), line("201", 12, 3), line("202", 30, 4)]
    assert net_issue_sizes(lines, ISSUE, REVERSAL) == [i.quantity for i in net_issues(lines, ISSUE, REVERSAL)] == [12.0]
