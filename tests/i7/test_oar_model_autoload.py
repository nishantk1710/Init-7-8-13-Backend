"""Every pipeline run loads the OAR text model itself: an earlier failed load is retried, never needs a hand load."""

from __future__ import annotations

import sys
import types

import pytest

from app.initiatives.i7 import pipeline as pipeline_module
from app.initiatives.i7.oar import text_similarity
from app.initiatives.i7.oar.text_similarity import MODEL_NAME, BgeEmbeddingProvider, ensure_model_loaded


@pytest.fixture
def flaky_library(monkeypatch):
    """A sentence-transformers whose model load fails ``state['fail']`` times, then works."""
    state = {"fail": 0, "loads": 0}

    class SentenceTransformer:
        def __init__(self, name):
            state["loads"] += 1
            if state["fail"] > 0:
                state["fail"] -= 1
                raise OSError("download timed out")

    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = SentenceTransformer
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    monkeypatch.setattr(text_similarity, "_MODELS", {})
    monkeypatch.setattr(text_similarity, "_MODEL_FAILURES", set())
    return state


def test_a_failure_remembered_from_an_earlier_run_is_retried(flaky_library):
    flaky_library["fail"] = 1
    assert text_similarity._load_model(MODEL_NAME) is None  # the earlier run's failed load, remembered
    assert text_similarity._load_model(MODEL_NAME) is None  # ... and short-circuited within that run

    assert ensure_model_loaded(sleep=lambda s: None) is True
    assert BgeEmbeddingProvider().is_available or not text_similarity.text_match.available()
    assert MODEL_NAME in text_similarity._MODELS


def test_a_failing_load_is_retried_within_the_run(flaky_library):
    flaky_library["fail"] = 2
    waits = []
    assert ensure_model_loaded(attempts=3, retry_seconds=30, sleep=waits.append) is True
    assert waits == [30, 30]
    assert flaky_library["loads"] == 3


def test_it_gives_up_after_the_attempts_and_the_run_carries_on(flaky_library):
    flaky_library["fail"] = 99
    assert ensure_model_loaded(attempts=2, retry_seconds=0, sleep=lambda s: None) is False
    assert flaky_library["loads"] == 2


def test_a_loaded_model_is_reused_not_reloaded(flaky_library):
    assert ensure_model_loaded(sleep=lambda s: None) is True
    assert ensure_model_loaded(sleep=lambda s: None) is True
    assert flaky_library["loads"] == 1


def test_a_missing_library_is_not_waited_on(monkeypatch):
    monkeypatch.setattr(text_similarity, "_MODELS", {})
    monkeypatch.setattr(text_similarity, "_MODEL_FAILURES", set())
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    waits = []
    assert ensure_model_loaded(sleep=waits.append) is False
    assert waits == []


def test_the_pipeline_oar_stage_loads_the_model_before_scoring(monkeypatch):
    order = []
    monkeypatch.setattr(text_similarity, "ensure_model_loaded", lambda **kw: order.append(("load", kw)) or True)
    stage = pipeline_module._with_oar_model(lambda: order.append("oar") or "outcome")

    assert stage() == "outcome"
    assert order[0][0] == "load" and order[1] == "oar"
    assert order[0][1] == {"attempts": 3, "retry_seconds": 30.0}


def test_the_real_stage_table_wraps_oar():
    stages = pipeline_module._stage_callables()
    assert stages["oar"].__qualname__.startswith("_with_oar_model")
