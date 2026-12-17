"""The I13 store's rebuild gap: automatic builds no more often than configured.

Pure-function tests; the gated check itself is exercised in
test_snapshot_store.py against a database.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from app.initiatives.i13.snapshot_store.lifecycle import last_full_build_at, too_soon

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)


def test_a_version_built_within_the_gap_holds_the_next_build() -> None:
    remaining = too_soon(NOW - timedelta(minutes=30), NOW, 120)
    assert remaining == timedelta(minutes=90)


def test_a_version_older_than_the_gap_lets_the_build_start() -> None:
    assert too_soon(NOW - timedelta(minutes=120), NOW, 120) is None
    assert too_soon(NOW - timedelta(hours=5), NOW, 120) is None


def test_nothing_served_means_no_gap() -> None:
    """The first build must never wait for a version that does not exist."""
    assert too_soon(None, NOW, 120) is None


def test_a_zero_gap_disables_the_hold() -> None:
    assert too_soon(NOW - timedelta(seconds=1), NOW, 0) is None


def test_a_naive_built_at_is_read_as_utc() -> None:
    """SQL Server hands datetimes back without a zone; the column holds UTC."""
    assert too_soon(NOW.replace(tzinfo=None) - timedelta(minutes=10), NOW, 120) == timedelta(minutes=110)


# --- the gap counts from the last FULL build (9 Dec 2026) -------------------------


class _Run:
    def __init__(self, version, built_at, reaged_from=None):
        self.version, self.built_at = version, built_at
        self.meta = json.dumps({"reaged_from": reaged_from} if reaged_from is not None else {"records": {}})


class _Db:
    def __init__(self, *runs):
        self.runs = {r.version: r for r in runs}

    def get(self, _model, version):
        return self.runs.get(version)


def test_a_full_build_counts_from_its_own_built_at() -> None:
    run = _Run(10, NOW - timedelta(hours=3))
    assert last_full_build_at(_Db(run), run) == NOW - timedelta(hours=3)


def test_a_re_aged_version_counts_from_the_full_build_behind_it() -> None:
    """A re-age writes a new built_at; measured from it, a daily re-age kept
    restarting a 24 h gap and no full build ever ran (30 Nov 2026)."""
    full = _Run(10, NOW - timedelta(hours=30))
    first = _Run(11, NOW - timedelta(hours=12), reaged_from=10)
    second = _Run(12, NOW - timedelta(minutes=5), reaged_from=11)
    assert last_full_build_at(_Db(full, first, second), second) == NOW - timedelta(hours=30)
    assert too_soon(last_full_build_at(_Db(full, first, second), second), NOW, 24 * 60) is None


def test_a_missing_source_falls_back_to_the_served_built_at() -> None:
    run = _Run(12, NOW - timedelta(minutes=5), reaged_from=11)
    assert last_full_build_at(_Db(run), run) == NOW - timedelta(minutes=5)


def test_unreadable_meta_counts_as_a_full_build() -> None:
    run = _Run(10, NOW - timedelta(hours=1))
    run.meta = "not json"
    assert last_full_build_at(_Db(run), run) == NOW - timedelta(hours=1)
