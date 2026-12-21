"""The OAR sizing methods: an interface, a registry and one sizer per method (``docs/i07_oar_sizing_methods.md``).

Importing this package registers the sizers that exist. Nothing in the pipeline calls them yet; they are wired in when
the recommendation builder is changed to read ``PolicyDocument.oar_sizing.method``.
"""

from app.initiatives.i7.oar.sizing.base import (
    CRITICALITY_REVIEW,
    SERVICE_LEVEL_UNSET,
    MaterialContext,
    OarSizer,
    SizingResult,
    SizingStatus,
)
from app.initiatives.i7.oar.sizing.registry import (
    SizerNotAvailable,
    UnknownSizingMethod,
    registered_methods,
    sizer_for,
    sizer_for_policy,
    similarity_run_needed,
)
from app.initiatives.i7.oar.sizing import similarity as _similarity  # noqa: F401  (registers "similarity")
from app.initiatives.i7.oar.sizing import statistic as _statistic  # noqa: F401  (registers "oar_statistic")
from app.initiatives.i7.oar.sizing import model as _model  # noqa: F401  (registers "oar_model")
from app.initiatives.i7.oar.sizing.model import ModelSizer
from app.initiatives.i7.oar.sizing.similarity import SimilaritySizer
from app.initiatives.i7.oar.sizing.statistic import StatisticSizer

__all__ = [
    "CRITICALITY_REVIEW",
    "SERVICE_LEVEL_UNSET",
    "MaterialContext",
    "ModelSizer",
    "OarSizer",
    "SimilaritySizer",
    "SizerNotAvailable",
    "SizingResult",
    "SizingStatus",
    "StatisticSizer",
    "UnknownSizingMethod",
    "registered_methods",
    "sizer_for",
    "sizer_for_policy",
    "similarity_run_needed",
]
