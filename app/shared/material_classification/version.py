"""Classifier identity: the version stamped on every stored classification.

A stored row is only trusted for the classifier that wrote it. ``CLASSIFIER_VERSION`` therefore changes whenever
the taxonomy, the lexicon or the rules change, and ``fingerprint()`` is what a test pins to make forgetting that
impossible: edit ``taxonomy.py`` or ``lexicon.py`` without bumping ``TAXONOMY_VERSION`` (and ``EXPECTED_FINGERPRINT``
in the test) and the build fails.
"""

from __future__ import annotations

import hashlib

from app.shared.material_classification import lexicon, taxonomy

RULES_VERSION = "1"
"""Bump when ``engine.py`` or ``normalise.py`` change what a description classifies to."""

CLASSIFIER_VERSION = f"rules{RULES_VERSION}/{taxonomy.TAXONOMY_VERSION}"


def lexicon_fingerprint() -> str:
    h = hashlib.sha256()
    for name in sorted(vars(lexicon)):
        if name.startswith("_") or not name.isupper():
            continue
        value = getattr(lexicon, name)
        if isinstance(value, (frozenset, set)):
            value = sorted(value)
        elif isinstance(value, dict):
            value = sorted(value.items(), key=lambda kv: str(kv[0]))
        elif isinstance(value, tuple) and value and hasattr(value[0], "__len__") and not isinstance(value[0], str):
            value = [(getattr(p, "pattern", p), r) for p, r in value]
        h.update(f"{name}={value!r}".encode())
    return h.hexdigest()[:16]


def fingerprint() -> str:
    return hashlib.sha256((taxonomy.fingerprint() + lexicon_fingerprint() + RULES_VERSION).encode()).hexdigest()[:16]
