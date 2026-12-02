"""Rule-based material Category / Subcategory classification (shared by I07, I08 and I13).

Deterministic: no model, no fuzzy matching. The engine reads a versioned taxonomy and lexicon (both data) and turns
one description and MTART into a category, a subcategory and a HIGH / MEDIUM / LOW classification confidence that
says how far to trust it. A LOW result never carries a category -- the classifier does not force one.

Nothing here knows about OAR. OAR consumes :class:`ClassificationRef` and :func:`gate.decide`; see
``docs/i07_material_classification.md`` for how, and for the business decisions still open.
"""

from app.shared.material_classification.engine import (
    DEFAULT_CLASSIFIER,
    Classifier,
    ClassifierOptions,
    classify_material,
)
from app.shared.material_classification.gate import GateConfig, GateOutcome, PassReason, checks_for, decide, explain
from app.shared.material_classification.taxonomy import TAXONOMY, TAXONOMY_VERSION
from app.shared.material_classification.types import (
    Classification,
    ClassificationRef,
    Confidence,
    ItemClass,
)
from app.shared.material_classification.version import CLASSIFIER_VERSION

__all__ = [
    "CLASSIFIER_VERSION",
    "Classification",
    "ClassificationRef",
    "Classifier",
    "ClassifierOptions",
    "Confidence",
    "DEFAULT_CLASSIFIER",
    "GateConfig",
    "GateOutcome",
    "ItemClass",
    "PassReason",
    "TAXONOMY",
    "TAXONOMY_VERSION",
    "checks_for",
    "classify_material",
    "decide",
    "explain",
]
