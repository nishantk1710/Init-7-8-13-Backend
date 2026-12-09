"""The SQL Server application lock keeps its connection alive (9 Dec 2026).

The lock lives on its own connection, idle for the whole run. Azure SQL closed
it after about 30 minutes during I13 builds, the lock went with it, and other
workers saw no build and started their own.
"""

from __future__ import annotations

import logging
import threading
import time

import pytest

from app.ingest import scheduler


class _Cursor:
    def __init__(self, connection: _Connection) -> None:
        self._connection = connection

    def execute(self, sql: str, *params) -> None:
        if self._connection.fail and sql == "SELECT 1":
            raise RuntimeError("Communication link failure")
        self._connection.executed.append(sql)

    def fetchone(self):
        return [0]  # sp_getapplock: granted

    def fetchall(self):
        return [(1,)]


class _Connection:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.executed: list[str] = []
        self.closed = False

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def invalidate(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def connection(monkeypatch):
    conn = _Connection()

    class _Engine:
        def raw_connection(self):
            return conn

    monkeypatch.setattr(scheduler, "get_engine", lambda: _Engine())
    monkeypatch.setattr(scheduler, "LOCK_KEEPALIVE_SECONDS", 0.02)
    return conn


def _wait_for(condition, seconds: float = 2.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_a_held_lock_touches_its_connection(connection) -> None:
    lock = scheduler._Lock("test-lock")
    assert lock.acquire()
    assert _wait_for(lambda: connection.executed.count("SELECT 1") >= 2)
    lock.release()
    assert connection.closed
    assert any("sp_releaseapplock" in sql for sql in connection.executed)
    assert not any(t.name == "applock-keepalive-test-lock" for t in threading.enumerate())


def test_release_stops_the_touches(connection) -> None:
    lock = scheduler._Lock("test-lock")
    assert lock.acquire()
    lock.release()
    count = connection.executed.count("SELECT 1")
    time.sleep(0.1)
    assert connection.executed.count("SELECT 1") == count


def test_a_failed_touch_says_the_lock_is_gone(connection, caplog) -> None:
    connection.fail = True
    lock = scheduler._Lock("test-lock")
    with caplog.at_level(logging.ERROR):
        assert lock.acquire()
        assert _wait_for(lambda: "released the lock" in caplog.text)
    lock.release()
    assert connection.closed


def test_a_refused_lock_starts_nothing(monkeypatch) -> None:
    class _Refused(_Cursor):
        def fetchone(self):
            return [-1]

    conn = _Connection()
    conn.cursor = lambda: _Refused(conn)  # type: ignore[method-assign]

    class _Engine:
        def raw_connection(self):
            return conn

    monkeypatch.setattr(scheduler, "get_engine", lambda: _Engine())
    lock = scheduler._Lock("refused-lock")
    assert not lock.acquire()
    assert not any(t.name == "applock-keepalive-refused-lock" for t in threading.enumerate())
    lock.release()  # nothing held: a no-op
