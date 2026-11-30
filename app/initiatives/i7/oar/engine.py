"""Two-stage OAR matching over every cold-start target in one pass.

    Stage A  oar.retrieval  -- eligible partition, vectorised pre-score,
                               structured + semantic + fused shortlist
    Stage B  this module    -- the exact, explainable score for the shortlist
                               only, then the same ranking, confidence and
                               estimate as the exhaustive reference

Stage B calls exactly what :func:`oar.service.evaluate_target` calls --
``_score_pair`` for each candidate and ``finalise_target`` for the result -- so
the two paths can differ only in which candidates were scored. That is the
property the tests pin: on the same inputs, two-stage and exhaustive produce
the same neighbours, scores, confidence and estimate.

Work per run, for T targets and an eligible partition of P donors:

* each description is embedded at most once (``EmbeddingCache``), and only if
  no earlier run stored it;
* one float32 matrix product per batch of targets per partition for the
  description cosines, instead of a Python dot product per pair;
* a vectorised pre-score over P per target, instead of P exact ``Decimal``
  scores;
* exact scores for the shortlist only -- at most the sum of the pool sizes,
  usually fewer once the channels overlap.

Results are yielded one target at a time, in input order, so the caller can
write them in batches and never hold every neighbour row at once.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterator, Mapping, Sequence

import numpy as np

from app.initiatives.i7.oar import identity as identity_module
from app.initiatives.i7.oar import text_match
from app.initiatives.i7.oar.exclusions import excluded_for
from app.initiatives.i7.oar.retrieval import (
    DonorIndex,
    RetrievalConfig,
    cosine_block,
)
from app.initiatives.i7.oar.text_similarity import EmbeddingProvider
from app.initiatives.i7.oar.types import CandidateAttributes, EligibilityRejection, OarResult, RetrievalTally
from app.initiatives.i7.policy import PolicyDocument
from app.shared.material_classification.gate import GateConfig


@dataclass
class EngineStats:
    """What a pass did, for the run log and the benchmark."""

    targets: int = 0
    exhaustive_targets: int = 0
    shortlisted_pairs: int = 0
    eligible_pairs: int = 0
    low_evidence_pairs: int = 0
    shortlist_sizes: list[int] = field(default_factory=list)

    @property
    def scored_fraction(self) -> float:
        """Exact scores computed, as a share of what exhaustive would compute."""
        if not self.eligible_pairs:
            return 0.0
        return self.shortlisted_pairs / self.eligible_pairs


def build_index(
    population: Sequence[CandidateAttributes],
    *,
    price_range: Decimal | None,
    policy: PolicyDocument,
    embeddings: dict[str, np.ndarray] | None,
    category_gate: GateConfig | None = None,
) -> DonorIndex:
    similarity = policy.similarity
    return DonorIndex(
        population,
        minimum_history_months=similarity.minimum_neighbour_history_months,
        price_range=price_range,
        weights=(
            float(similarity.structural_weight),
            float(similarity.text_weight),
            float(similarity.business_weight),
        ),
        minimum_evidence_features=similarity.minimum_evidence_features,
        identity_evidence_features=tuple(similarity.identity_evidence_features),
        embeddings=embeddings,
        text_weights=(float(similarity.text_embedding_weight), float(similarity.text_fuzzy_weight)),
        # The oar-similarity-8/9 floor applies only with identity validation off; with it on, the
        # identity stage's own config does (and carries the same baseline floor for other-group donors).
        identity_text_floor=(
            None if similarity.identity_validation else similarity.minimum_identity_text_similarity
        ),
        identity=(
            identity_module.config_for(similarity) if similarity.identity_validation else None
        ),
        category_gate=category_gate,
    )


def evaluate_targets(
    targets: Sequence[CandidateAttributes],
    population: Sequence[CandidateAttributes],
    *,
    provider: EmbeddingProvider,
    embeddings: dict[str, np.ndarray] | None,
    price_range: Decimal | None,
    inventory_values: dict[tuple[str, str], dict],
    policy: PolicyDocument,
    config: RetrievalConfig,
    index: DonorIndex | None = None,
    stats: EngineStats | None = None,
    exclusions: Mapping[tuple[str, str], frozenset[tuple[str, str]]] | None = None,
    category_gate: GateConfig | None = None,
) -> Iterator[OarResult]:
    """Every target's :class:`OarResult`, in input order.

    ``exclusions`` maps a target to the donors a user removed from it (``oar.exclusions.load_active``).
    They are applied inside ``finalise_target``, after scoring, so retrieval, scoring and ranking are
    exactly what they were; ``None`` or an empty mapping changes nothing.

    ``provider`` is what exact scoring encodes with -- normally a
    ``PrecomputedEmbeddingProvider`` over ``embeddings``, so scoring never calls
    a model. ``embeddings`` is ``None`` when no model is available, which makes
    the text dimension unavailable for every pair, as in exact scoring.
    """
    # Imported here: service imports this module's callers, not the reverse.
    from app.initiatives.i7.oar.service import _score_pair, finalise_target, scored_entry

    index = index or build_index(
        population, price_range=price_range, policy=policy, embeddings=embeddings, category_gate=category_gate
    )
    stats = stats if stats is not None else EngineStats()
    # The donor pool is the de-duplicated one the index holds, so the count reported is the count scored.
    population_size = index.donor_count
    batch_size = max(1, config.target_batch_size)

    for start in range(0, len(targets), batch_size):
        batch = targets[start : start + batch_size]
        encodings = [index.encode_target(target) for target in batch]

        # One matrix product per partition for the whole batch.
        cosines: list[np.ndarray | None] = [None] * len(batch)
        by_partition: dict[str, list[int]] = {}
        for i, target in enumerate(batch):
            if target.criticality is not None and target.criticality in index.partitions:
                by_partition.setdefault(target.criticality, []).append(i)
        for criticality, positions in by_partition.items():
            rows = cosine_block(
                index.partitions[criticality], [encodings[i].vector for i in positions]
            )
            for i, row in zip(positions, rows):
                cosines[i] = row

        # The fuzzy half of the text score, one rapidfuzz call per partition for the whole batch.
        fuzzies: list[np.ndarray | None] = [None] * len(batch)
        if index.text_weights[1] > 0:
            for criticality, positions in by_partition.items():
                rows = text_match.fuzzy_matrix(
                    [encodings[i].text for i in positions], index.partitions[criticality].texts
                )
                for i, row in zip(positions, rows):
                    fuzzies[i] = row

        for i, target in enumerate(batch):
            stats.targets += 1
            eligible_count, rejections = index.profile.profile(target)
            partition = index.partition_for(target)

            if partition is None or eligible_count == 0:
                yield finalise_target(
                    target,
                    [],
                    population_size=population_size,
                    eligible_count=0,
                    rejections=rejections,
                    low_evidence=0,
                    shortlisted=0,
                    retrieval=config.mode,
                    policy=policy,
                    tally=RetrievalTally(duplicates_dropped=index.duplicates_dropped),
                )
                continue

            shortlist = index.shortlist(
                partition, target, encodings[i], cosines[i], config, fuzzy=fuzzies[i]
            )

            expected = (
                len(partition)
                - (
                    1
                    if (target.sap_material_number, target.sap_plant_code) in partition.index_by_key
                    else 0
                )
                - shortlist.type_conflicts
            )
            if expected != eligible_count:
                # The partition and the closed-form counts are two views of the
                # same eligibility rules. If they disagree, one of them is wrong,
                # and a result built on either would be silently off.
                raise RuntimeError(
                    f"OAR retrieval inconsistency for {target.sap_material_number}/"
                    f"{target.sap_plant_code}: {eligible_count} eligible by count, "
                    f"{expected} in the partition"
                )

            # What the category gate removed, on top of the existing eligibility rules: they are rejections like
            # any other (in the summary, out of the eligible count) and never reached scoring.
            gate_rejections = {
                reason: count
                for reason, count in (
                    (EligibilityRejection.CATEGORY_MISMATCH.value, shortlist.gate_category),
                    (EligibilityRejection.SUBCATEGORY_AXIS_MISMATCH.value, shortlist.gate_axis),
                )
                if count
            }
            if gate_rejections:
                rejections = {**rejections, **gate_rejections}
                eligible_count -= shortlist.gate_category + shortlist.gate_axis

            scored = [
                scored_entry(
                    target,
                    partition.donors[j],
                    _score_pair(
                        target, partition.donors[j], provider, price_range, policy.similarity
                    ),
                    inventory_values,
                )
                for j in shortlist.indices
            ]
            if len({(entry[0], entry[1]) for entry in scored}) != len(scored):
                # Donors are de-duplicated on entry, so this cannot happen -- and a donor scored twice
                # would weigh twice in the estimate, so it is checked rather than assumed.
                raise RuntimeError(
                    f"OAR retrieval scored a donor twice for {target.sap_material_number}/"
                    f"{target.sap_plant_code}"
                )

            stats.eligible_pairs += eligible_count
            stats.shortlisted_pairs += len(scored)
            stats.low_evidence_pairs += shortlist.low_evidence
            stats.shortlist_sizes.append(len(scored))
            if shortlist.exhaustive:
                stats.exhaustive_targets += 1

            yield finalise_target(
                target,
                scored,
                population_size=population_size,
                eligible_count=eligible_count,
                rejections=rejections,
                low_evidence=shortlist.low_evidence,
                shortlisted=len(scored),
                retrieval="exhaustive" if shortlist.exhaustive else "two_stage",
                policy=policy,
                tally=RetrievalTally(
                    duplicates_dropped=index.duplicates_dropped,
                    structure_shortlist=shortlist.structure_pool,
                    text_shortlist=shortlist.text_pool,
                    fused_shortlist=shortlist.fused_pool,
                    identity_conflicts=shortlist.identity_conflicts,
                    identity_insufficient=shortlist.identity_insufficient,
                ),
                excluded=excluded_for(exclusions, target.sap_material_number, target.sap_plant_code),
            )
