"""The before / after comparison of the history-window snapshot is pure: dicts in, changed figures out."""

from scripts.i7_history_window_snapshot import diff_counts


def test_only_the_figures_that_changed_are_reported_with_their_change():
    before = {"donors_by_criticality": {"CRITICAL": 228, "NORMAL": 1654}, "run": {"oar_run": 18}, "total": 10}
    after = {"donors_by_criticality": {"CRITICAL": 88, "NORMAL": 1654}, "run": {"oar_run": 20}, "total": 10}

    rows = diff_counts(before, after)

    assert ("donors_by_criticality/CRITICAL", 228, 88, -140) in rows
    assert ("run/oar_run", 18, 20, 2) in rows
    assert not [r for r in rows if r[0] in ("total", "donors_by_criticality/NORMAL")]


def test_a_figure_that_appears_or_disappears_counts_from_zero():
    rows = diff_counts({"a": {"x": 1}}, {"a": {"y": 5}})

    assert ("a/x", 1, None, -1) in rows
    assert ("a/y", None, 5, 5) in rows


def test_a_non_numeric_change_has_no_arithmetic_change():
    rows = diff_counts({"run": {"window_status": "USABLE"}}, {"run": {"window_status": "MISSING_DATA"}})

    assert rows == [("run/window_status", "USABLE", "MISSING_DATA", None)]
