"""Shadow mode for the OAR category gate: what WOULD change, without changing anything.

The gate is off by default (``OAR_CATEGORY_GATE_ENABLED``). Before anyone switches it on they need to see its effect
on real data, including the correct matches it would wrongly remove -- not only the wrong ones it would remove.
This module runs the same targets through the same engine twice, once as today (gate off) and once with the gate
on, entirely in memory, and compares:

* classification coverage (how many materials are HIGH / MEDIUM / LOW / unclassified, and in which categories);
* candidate pairs: how many pass the existing eligibility rules, how many the gate would keep, and how many it
  would reject by category and by each subcategory axis;
* targets: how many would lose every eligible candidate, how many would fall below the neighbours an estimate
  needs, and how many recommendations (neighbours, estimate status, ROP, max) would differ;
* a sample of the rejected pairs with both descriptions and classifications -- the list a reviewer reads to find
  out whether the gate removed something it should not have.

NOTHING IS WRITTEN. It reads what it is given, never touches ``i7_oar_*``, and the stored recommendations are not
affected whether or not it is run. The classification of the stored rows is the persisted one only if the caller
attached it (``repository.attach_classifications``), exactly as a gated run would.

This reports effect, not correctness. Whether a rejected pair was rightly rejected is for a human to judge from the
sample; no accuracy is claimed here.
"""

from __future__ import annotations

import dataclasses
import random
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable, Mapping, Sequence

from app.initiatives.i7.oar import category_gate, eligibility, engine
from app.initiatives.i7.oar.retrieval import RetrievalConfig
from app.initiatives.i7.oar.text_similarity import EmbeddingProvider
from app.initiatives.i7.oar.types import CandidateAttributes, EligibilityRejection, OarResult
from app.initiatives.i7.policy import PolicyDocument
from app.shared.material_classification import compatibility
from app.shared.material_classification.gate import GateConfig, GateOutcome, PassReason, conflicting_axes, explain
from app.shared.material_classification.types import ClassificationRef

CATEGORY = EligibilityRejection.CATEGORY_MISMATCH.value
AXIS = EligibilityRejection.SUBCATEGORY_AXIS_MISMATCH.value


@dataclass
class ClassificationSummary:
    materials: int = 0
    by_confidence: Counter = field(default_factory=Counter)
    unclassified: int = 0
    """Materials with no usable classification at all (none stored, stale, or LOW): they are never gated."""
    by_category: Counter = field(default_factory=Counter)
    by_subcategory: Counter = field(default_factory=Counter)


def summarise_classifications(refs: Iterable[ClassificationRef | None]) -> ClassificationSummary:
    summary = ClassificationSummary()
    for ref in refs:
        summary.materials += 1
        if ref is None:
            summary.by_confidence["NONE"] += 1
            summary.unclassified += 1
            continue
        summary.by_confidence[ref.confidence] += 1
        if ref.category is None:
            summary.unclassified += 1
            continue
        summary.by_category[ref.category] += 1
        if ref.subcategory:
            summary.by_subcategory[f"{ref.category}/{ref.subcategory}"] += 1
    return summary


@dataclass(frozen=True)
class BlockedPair:
    target: str
    donor: str
    outcome: str
    axes: tuple[str, ...]
    target_description: str | None
    donor_description: str | None
    target_classification: str
    donor_classification: str


def _label(ref: ClassificationRef | None) -> str:
    if ref is None:
        return "none"
    return f"{ref.category or '-'}/{ref.subcategory or '-'} {ref.confidence}"


@dataclass
class ShadowReport:
    gate_hard_axes: tuple[str, ...]
    targets_total: int = 0
    targets_classified: ClassificationSummary = field(default_factory=ClassificationSummary)
    donors_classified: ClassificationSummary = field(default_factory=ClassificationSummary)
    eligible_pairs: int = 0
    """Candidate pairs that pass every existing eligibility rule -- what the gate is applied to."""
    retained_pairs: int = 0
    rejected_by_category: int = 0
    rejected_by_axis: int = 0
    targets_with_a_rejection: int = 0
    targets_losing_all_eligible: int = 0
    targets_losing_the_estimate_minimum: int = 0
    """Had at least the neighbours an estimate needs before, and would have fewer after. Includes the targets that
    lose every candidate."""
    targets_with_different_neighbours: int = 0
    targets_with_different_estimate: int = 0
    estimate_status_changes: Counter = field(default_factory=Counter)
    blocked_sample: list[BlockedPair] = field(default_factory=list)
    sampled_targets: int = 0
    axis_rejections_in_sample: Counter = field(default_factory=Counter)
    unapproved_axes_preview: bool = False
    """True when the axes applied are a PREVIEW of unapproved proposals, not an approved list."""
    sample_pairs: int = 0
    sample_rejected_category: int = 0
    sample_rejected_axis: int = 0
    sample_passed_low: int = 0
    """Pairs that passed because at least one side is LOW or unclassified: nothing was checked."""
    sample_passed_medium: int = 0
    """Pairs that passed because the category matches and at least one side is MEDIUM: no hard axis was checked."""
    sample_passed_high: int = 0
    """Pairs that passed with both sides HIGH and the same category: no approved hard axis conflicted."""
    gate_rules: tuple[str, ...] = ()
    """Cross-axis compatibility rules applied (``compatibility.RULES`` ids)."""
    sample_compatibility: Counter = field(default_factory=Counter)
    """Sampled pairs by compatibility outcome: COMPATIBLE / INCOMPATIBLE / INSUFFICIENT_EVIDENCE."""
    rule_rejections_in_sample: Counter = field(default_factory=Counter)
    baseline: list[OarResult] = field(default_factory=list)
    proposed: list[OarResult] = field(default_factory=list)


def _estimate_key(result: OarResult) -> tuple:
    e = result.estimate
    return (e.status, e.rop, e.max_stock, e.safety_stock)


def build_report(
    targets: Sequence[CandidateAttributes],
    population: Sequence[CandidateAttributes],
    *,
    policy: PolicyDocument,
    provider: EmbeddingProvider,
    embeddings,
    price_range: Decimal | None,
    inventory_values: Mapping[tuple[str, str], dict],
    config: RetrievalConfig,
    gate: GateConfig,
    sample_targets: int = 300,
    seed: int = 1,
) -> ShadowReport:
    """Compare the recommendations with the gate off and on. ``gate`` is the configuration to evaluate; the baseline
    run is always made without any gate. Nothing is persisted.

    A normal ``gate`` carries only APPROVED axes (empty = category-only). To size a PROPOSAL, pass
    ``GateConfig.preview()``: the report is then headed as a preview of unapproved axes. That flag lives on the config,
    and a preview config is refused by ``GateConfig.ensure_approved``, so it can never reach a real OAR run."""
    # An enabled config is used as it is (it was validated, or flagged as a preview, when it was built). A disabled one
    # is enabled by ``replace``, which validates it again: approved stays approved, a preview stays a preview.
    on = gate if gate.enabled else dataclasses.replace(gate, enabled=True)

    def run(g):
        return list(
            engine.evaluate_targets(
                targets, population, provider=provider, embeddings=embeddings, price_range=price_range,
                inventory_values=dict(inventory_values), policy=policy, config=config, category_gate=g,
            )
        )

    baseline = run(None)
    proposed = run(on)

    report = ShadowReport(gate_hard_axes=tuple(sorted(on.hard_axes)), targets_total=len(targets),
                          baseline=baseline, proposed=proposed, unapproved_axes_preview=on.is_preview,
                          gate_rules=tuple(sorted(on.rules)))
    report.targets_classified = summarise_classifications(t.classification for t in targets)
    report.donors_classified = summarise_classifications(d.classification for d in population)
    minimum = policy.similarity.minimum_neighbours

    for before, after in zip(baseline, proposed):
        counts = dict(after.rejection_counts)
        category, axis = counts.get(CATEGORY, 0), counts.get(AXIS, 0)
        report.eligible_pairs += before.eligible_candidates
        report.retained_pairs += after.eligible_candidates
        report.rejected_by_category += category
        report.rejected_by_axis += axis
        if category or axis:
            report.targets_with_a_rejection += 1
        if before.eligible_candidates > 0 and after.eligible_candidates == 0:
            report.targets_losing_all_eligible += 1
        if len(before.neighbours) >= minimum and len(after.neighbours) < minimum:
            report.targets_losing_the_estimate_minimum += 1
        if {n.material for n in before.neighbours} != {n.material for n in after.neighbours}:
            report.targets_with_different_neighbours += 1
        if _estimate_key(before) != _estimate_key(after):
            report.targets_with_different_estimate += 1
            report.estimate_status_changes[f"{before.estimate.status.value} -> {after.estimate.status.value}"] += 1

    # The rejected pairs themselves, for a sample of targets: finding each one costs a pass over the donors.
    rng = random.Random(seed)
    chosen = rng.sample(list(targets), min(sample_targets, len(targets)))
    report.sampled_targets = len(chosen)
    for target in chosen:
        eligible, _ = eligibility.filter_candidates(target, list(population), policy.similarity.minimum_neighbour_history_months)
        for donor in eligible:
            outcome, why_passed = explain(target.classification, donor.classification, on.hard_axes, rules=on.rules)
            decision = compatibility.assess(target.classification, donor.classification, on.hard_axes, on.rules)
            report.sample_compatibility[decision.outcome.value] += 1
            if decision.reason == compatibility.CROSS_AXIS_CONFLICT:
                for rule_id in decision.conflicts:
                    report.rule_rejections_in_sample[rule_id] += 1
            report.sample_pairs += 1
            if outcome is GateOutcome.PASS:
                if why_passed is PassReason.NOT_CLASSIFIED_OR_LOW:
                    report.sample_passed_low += 1
                elif why_passed is PassReason.SAME_CATEGORY_MEDIUM:
                    report.sample_passed_medium += 1
                else:
                    report.sample_passed_high += 1
                continue
            if outcome is GateOutcome.CATEGORY_MISMATCH:
                report.sample_rejected_category += 1
            else:
                report.sample_rejected_axis += 1
            axes = tuple(conflicting_axes(target.classification, donor.classification, on.hard_axes)) if outcome is GateOutcome.SUBCATEGORY_AXIS_MISMATCH else ()
            if decision.reason == compatibility.CROSS_AXIS_CONFLICT:
                axes = decision.conflicts
            for axis_id in axes:
                report.axis_rejections_in_sample[axis_id] += 1
            report.blocked_sample.append(
                BlockedPair(
                    target=f"{target.sap_material_number}/{target.sap_plant_code}",
                    donor=f"{donor.sap_material_number}/{donor.sap_plant_code}",
                    outcome=outcome.value, axes=axes,
                    target_description=target.description, donor_description=donor.description,
                    target_classification=_label(target.classification), donor_classification=_label(donor.classification),
                )
            )
    return report


def render(report: ShadowReport, *, limit: int = 40) -> str:
    """The report as text. Percentages are shares of the counts shown; they are effects, not accuracy."""
    def pct(n, d):
        return f"{100 * n / d:.1f}%" if d else "n/a"

    lines = [
        "OAR CATEGORY GATE -- SHADOW REPORT (nothing was written; the stored recommendations are unchanged)",
        "These are the EFFECTS of the gate on the data, not a measurement of whether it is right.",
        (f"approved hard axes applied: {', '.join(report.gate_hard_axes)}" if report.gate_hard_axes
         else "approved hard axes applied: none -- the gate is category-only (no axis is approved)"),
    ]
    if report.unapproved_axes_preview:
        lines += [
            "*** PREVIEW OF UNAPPROVED AXES: the axes above are the taxonomy's PROPOSALS, shown to size their effect. "
            "They are NOT approved and the real gate never applies them. ***",
        ]
    lines.append(
        f"cross-axis compatibility rules applied ({compatibility.POLICY_VERSION}): "
        + (", ".join(report.gate_rules) if report.gate_rules else "none")
        + (" -- PREVIEW, not approved" if report.gate_rules and report.unapproved_axes_preview else "")
    )
    lines += [
        "",
        f"== Classification coverage  (targets: {report.targets_total})",
    ]
    for label, summary in (("targets", report.targets_classified), ("donors", report.donors_classified)):
        lines.append(
            f"  {label:8s} {summary.materials:>7} materials | "
            + " ".join(f"{k} {v} ({pct(v, summary.materials)})" for k, v in sorted(summary.by_confidence.items()))
            + f" | no usable category (never gated): {summary.unclassified} ({pct(summary.unclassified, summary.materials)})"
        )
    lines.append("  top categories among targets: " + ", ".join(f"{k} {v}" for k, v in report.targets_classified.by_category.most_common(15)))
    lines.append("  top subcategories among targets: " + ", ".join(f"{k} {v}" for k, v in report.targets_classified.by_subcategory.most_common(12)))
    lines += [
        "",
        "== Candidate pairs (after the existing eligibility rules)",
        f"  eligible pairs now          : {report.eligible_pairs}",
        f"  retained by the gate        : {report.retained_pairs} ({pct(report.retained_pairs, report.eligible_pairs)})",
        f"  rejected: different category: {report.rejected_by_category} ({pct(report.rejected_by_category, report.eligible_pairs)})",
        f"  rejected: subcategory axis  : {report.rejected_by_axis} ({pct(report.rejected_by_axis, report.eligible_pairs)})",
        "",
        "== Targets",
        f"  with at least one candidate rejected      : {report.targets_with_a_rejection} ({pct(report.targets_with_a_rejection, report.targets_total)})",
        f"  losing EVERY eligible candidate           : {report.targets_losing_all_eligible}",
        f"  falling below the neighbours an estimate needs: {report.targets_losing_the_estimate_minimum}",
        f"  whose neighbour set would differ          : {report.targets_with_different_neighbours}",
        f"  whose estimate (status / ROP / max) would differ: {report.targets_with_different_estimate}",
    ]
    for change, n in report.estimate_status_changes.most_common():
        lines.append(f"      {change}: {n}")
    sp = report.sample_pairs
    lines += [
        "",
        f"== Why pairs passed or were rejected  (eligible pairs of the {report.sampled_targets} sampled targets: {sp} pairs)",
        f"  rejected: different category (both HIGH/MEDIUM)  : {report.sample_rejected_category} ({pct(report.sample_rejected_category, sp)})",
        f"  rejected: hard-axis or cross-axis rule (both HIGH): {report.sample_rejected_axis} ({pct(report.sample_rejected_axis, sp)})",
        f"  passed: a side is LOW or unclassified (not checked): {report.sample_passed_low} ({pct(report.sample_passed_low, sp)})",
        f"  passed: same category, a side is MEDIUM (axes not checked): {report.sample_passed_medium} ({pct(report.sample_passed_medium, sp)})",
        f"  passed: same category, both HIGH, no approved axis conflicts: {report.sample_passed_high} ({pct(report.sample_passed_high, sp)})",
        "  (a pair passed for being LOW is not shown to be right: it is simply not checked)",
        "  compatibility outcome: " + ", ".join(
            f"{k} {report.sample_compatibility.get(k, 0)} ({pct(report.sample_compatibility.get(k, 0), sp)})"
            for k in (compatibility.Compatibility.COMPATIBLE, compatibility.Compatibility.INCOMPATIBLE,
                      compatibility.Compatibility.INSUFFICIENT_EVIDENCE)
        ),
        "  rejected by a cross-axis rule: " + (
            ", ".join(f"{k} {v}" for k, v in report.rule_rejections_in_sample.most_common()) or "none"
        ),
        "",
        f"== Rejected pairs to review (sampled from {report.sampled_targets} targets; {len(report.blocked_sample)} pairs found)",
        "  A reviewer must judge BOTH ways: wrong matches rightly removed, and correct matches wrongly removed.",
    ]
    if report.axis_rejections_in_sample:
        lines.append("  axis rejections in the sample: " + ", ".join(f"{k} {v}" for k, v in report.axis_rejections_in_sample.most_common()))
    shuffled = list(report.blocked_sample)
    random.Random(7).shuffle(shuffled)
    for pair in shuffled[:limit]:
        lines.append(f"  [{pair.outcome}{' ' + ','.join(pair.axes) if pair.axes else ''}]")
        lines.append(f"      T {pair.target:>16s} [{pair.target_classification}] {pair.target_description}")
        lines.append(f"      D {pair.donor:>16s} [{pair.donor_classification}] {pair.donor_description}")
    return "\n".join(lines)


def blocked_pairs_csv_rows(report: ShadowReport) -> list[dict]:
    """The sampled rejected pairs as rows for a review sheet (add a blind ``relevant`` column before sending it)."""
    return [
        {
            "target": p.target, "target_description": p.target_description, "target_classification": p.target_classification,
            "donor": p.donor, "donor_description": p.donor_description, "donor_classification": p.donor_classification,
            "outcome": p.outcome, "axes": ",".join(p.axes), "relevant": "",
        }
        for p in report.blocked_sample
    ]
