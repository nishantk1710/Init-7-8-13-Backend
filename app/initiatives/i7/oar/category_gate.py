"""OAR's use of the shared Category / Subcategory gate on the EXACT retrieval path.

The rule itself lives in ``app.shared.material_classification.compatibility.assess`` (through ``gate.decide``) -- one
pure function of two
classifications, shared with the vectorised path (``oar.retrieval``) and checked against it pair by pair in
``tests/i7/test_oar_category_gate.py``. This module only applies it to a list.

WHERE IT RUNS: after ``eligibility.filter_candidates`` (self, criticality, MTART, active, history -- all unchanged)
and before any scoring. A candidate it rejects is counted in the target's rejection summary under
``CATEGORY_MISMATCH`` or ``SUBCATEGORY_AXIS_MISMATCH``, so it can neither be scored nor take a shortlist slot.

HOW FAR A PAIR IS CHECKED depends on the classification confidence of BOTH materials (the table is in
``gate.py``, as ``checks_for``): LOW or missing on either side -> nothing; HIGH/MEDIUM with different categories ->
``CATEGORY_MISMATCH``; both HIGH and the same category -> also the approved hard axes.

WHAT IT NEVER DOES: block on a LOW classification, on a missing classification, on an unknown axis value, on an axis
when either side is MEDIUM, or on a soft / unapproved axis. With ``GateConfig.enabled`` false (the default) it does
nothing at all.
"""

from __future__ import annotations

from typing import Sequence

from app.initiatives.i7.oar.types import CandidateAttributes, EligibilityRejection
from app.shared.material_classification.gate import GateConfig, GateOutcome, decide

_REASON = {
    GateOutcome.CATEGORY_MISMATCH: EligibilityRejection.CATEGORY_MISMATCH.value,
    GateOutcome.SUBCATEGORY_AXIS_MISMATCH: EligibilityRejection.SUBCATEGORY_AXIS_MISMATCH.value,
}


def pair_outcome(target: CandidateAttributes, candidate: CandidateAttributes, gate: GateConfig) -> GateOutcome:
    """The gate's decision for one pair. ``PASS`` whenever the gate is off."""
    if not gate.enabled:
        return GateOutcome.PASS
    return decide(target.classification, candidate.classification, gate.hard_axes, rules=gate.rules)


def filter_eligible(
    target: CandidateAttributes, eligible: Sequence[CandidateAttributes], gate: GateConfig | None
) -> tuple[list[CandidateAttributes], dict[str, int]]:
    """``(kept, rejection_counts)``. With no gate or a disabled one: everything is kept and nothing is counted."""
    if gate is None or not gate.enabled:
        return list(eligible), {}
    kept: list[CandidateAttributes] = []
    counts: dict[str, int] = {}
    for candidate in eligible:
        outcome = pair_outcome(target, candidate, gate)
        if outcome is GateOutcome.PASS:
            kept.append(candidate)
        else:
            reason = _REASON[outcome]
            counts[reason] = counts.get(reason, 0) + 1
    return kept, counts
