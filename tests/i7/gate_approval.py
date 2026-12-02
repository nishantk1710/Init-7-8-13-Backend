"""Test support: a category gate whose axes are APPROVED in the taxonomy, without approving anything for real.

An axis is approved only by ``Axis.status`` in the taxonomy, and every axis is ``proposed`` (nothing is approved). The
axis-checking tests still need a gate that applies axes, so they flip the status for exactly as long as the config is
being built, then put it back. This is the same thing a real approval does (edit the taxonomy), only temporary and
only inside a test: production code has no way to skip it.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace

from app.shared.material_classification.gate import GateConfig
from app.shared.material_classification.taxonomy import APPROVED, TAXONOMY


@contextmanager
def axes_approved(*axis_ids: str):
    """Mark these axes approved in the taxonomy inside the block, and restore them on the way out."""
    originals = {axis_id: TAXONOMY.axes[axis_id] for axis_id in axis_ids}
    for axis_id, axis in originals.items():
        TAXONOMY.axes[axis_id] = replace(axis, status=APPROVED)
    try:
        yield
    finally:
        TAXONOMY.axes.update(originals)


def approved_gate(*axis_ids: str) -> GateConfig:
    """An ENABLED gate for ``axis_ids``, built while they are temporarily approved."""
    with axes_approved(*axis_ids):
        return GateConfig(enabled=True, hard_axes=frozenset(axis_ids))
