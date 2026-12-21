"""Thresholds the source documents DO specify.

Everything here has a documented value, so everything here has a default. That
is the opposite of :mod:`app.initiatives.i7.policy.unresolved`, where nothing
does and nothing may.

Defaults are the documented values, not opinions -- ADI 1.32 and CV-squared 0.49
are the Syntetos-Boylan cutoffs the Solution Design names. They are fields
rather than constants so calibration can move them without a code change, which
the FRS explicitly anticipates.

The confidence thresholds are kept exactly as documented even though the current
July/August data cannot satisfy HIGH: no material has the 24 months it requires.
Relaxing them to make the data look better would change what "high confidence"
means to an approver, which is a business decision and not ours.
"""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.criticality import CriticalityTier


class HistoryGatePolicy(BaseModel):
    """Stage 2b -- is there enough history to classify?"""

    model_config = ConfigDict(frozen=True)

    minimum_non_zero_periods: int = Field(default=5, ge=1)
    """Fewer than 5 non-zero demand periods routes to cold-start."""

    minimum_history_months: int = Field(default=6, ge=1)
    """Fewer than 6 months of history routes to cold-start."""


class ConsumptionWindowPolicy(BaseModel):
    """The demand observation window: how long it is, and when a month counts as delivered in full.

    The window is ``window_months`` calendar months ending at the latest **verified complete** month
    (:mod:`app.initiatives.i7.features.consumption_window`). A month is not complete merely because it has
    movement rows: a month is judged against the months before it, so a month that arrived with a small
    fraction of its usual volume (a partial reload, a delivery cut short) is ``MISSING_DATA`` and is
    neither read as zero consumption nor allowed to end the window.

    The ratio is a first setting, not a calibrated one: it separates a collapse (June 2026 held 14% of May's
    movements) from ordinary month-to-month movement, and an operator confirms or overrides the verdict
    per month with ``I7_DEMAND_VALIDATED_MONTHS``.
    """

    model_config = ConfigDict(frozen=True)

    window_months: int = Field(default=24, ge=1)
    """Calendar months in the window, every one of them a month in the series -- a month with no movement is a
    zero only when the month is complete."""

    completeness_reference_months: int = Field(default=6, ge=1)
    """A month is compared with the median volume of the (up to) this many complete months before it."""

    completeness_min_reference_months: int = Field(default=3, ge=1)
    """Complete months needed before a month can be compared at all. The opening months of a delivery have
    nothing before them, so they are accepted on having any movements (and say so)."""

    history_over_window: bool = True
    """``history_status`` and ``data_sufficiency`` are judged over this window, for every material-plant (target and donor
    alike). ``False`` is the earlier behaviour for an OAR row (the whole extract) and exists only as an explicit, approved
    configuration (``I7_HISTORY_WINDOW_MONTHS=0``); it is never a fallback when the window is unusable."""

    completeness_min_ratio: float = Field(default=0.25, gt=0, le=1)
    """A month holding less than this share of its reference volume is incomplete."""

    @model_validator(mode="after")
    def _reference_fits(self) -> "ConsumptionWindowPolicy":
        if self.completeness_min_reference_months > self.completeness_reference_months:
            raise ValueError("completeness_min_reference_months must not exceed completeness_reference_months")
        return self


class ClassificationPolicy(BaseModel):
    """Stage 2c/2d -- ADI and CV-squared cutoffs.

    The formulas themselves (``ADI = n / n_nz``, ``CV2 = (sigma_nz / mu_nz)^2``)
    are arithmetic and belong in the classification module. Only the cutoffs are
    policy.
    """

    model_config = ConfigDict(frozen=True)

    adi_cutoff: float = Field(default=1.32, gt=0)
    """ADI <= cutoff is frequent demand."""

    cv_squared_cutoff: float = Field(default=0.49, gt=0)
    """CV-squared <= cutoff is stable quantity."""


class ModelAdoptionPolicy(BaseModel):
    """Stage 3 -- when a challenger may replace a baseline.

    A challenger never becomes champion automatically; it must clear both bars
    over the backtest.
    """

    model_config = ConfigDict(frozen=True)

    minimum_backtest_origins: int = Field(default=12, ge=1)
    """Rolling origins required. The current 12-month extract cannot supply
    this -- a data problem, recorded as such, not a reason to lower the bar."""

    minimum_pinball_improvement: float = Field(default=0.05, gt=0)
    """Fractional improvement in pinball loss required (>5%)."""

    maximum_bias_deterioration: float = Field(default=0.05, ge=0)
    """Bias may not worsen by more than this fraction (<=5%)."""


SIMILARITY_FEATURES = (
    "material_group",
    "equipment_type",
    "base_unit_of_measure",
    "manufacturer",
    "unit_price",
    "description",
)
"""The features an OAR similarity score can rest on. Must equal
``app.initiatives.i7.oar.types.FEATURE_NAMES`` -- duplicated rather than
imported because the OAR package imports this module, and a test pins the two
together. Circuit is deliberately absent: there is no source for it."""


class ComponentTypeSpec(BaseModel):
    """One component type in the identity stage's vocabulary (``oar.identity``).

    ``patterns`` are the whole words or phrases that name the type in a material description
    ("SPRAY NOZZLE", "PROXIMITY SENSOR"). ``parent`` makes a more specific type compatible with the
    general one it belongs to: a PROXIMITY SENSOR is a SENSOR, so a description that says only SENSOR
    is not in conflict with one that says PROXIMITY SENSOR.
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    patterns: tuple[str, ...] = Field(min_length=1)
    parent: str | None = None


class SimilarityPolicy(BaseModel):
    """Stage 5 -- OAR cold-start similarity.

    Weights are the Solution Design's documented starting values, flagged there
    for empirical tuning.
    """

    model_config = ConfigDict(frozen=True)

    structural_weight: float = Field(default=0.40, ge=0, le=1)
    text_weight: float = Field(default=0.40, ge=0, le=1)
    business_weight: float = Field(default=0.20, ge=0, le=1)
    """0.40 / 0.40 / 0.20 since oar-similarity-9 (the Solution Design's starting values were 0.35 / 0.30 /
    0.35, flagged there for empirical tuning). 'Business' is price alone on this extract -- manufacturer
    is nearly always blank -- and two unrelated parts in the same price band score ~0.9 on it, so at 0.35
    price supplied over half the score of a poor match (the impact wrench's neighbours). What a part IS
    (material group, unit of measure, description) now carries 0.80 of the weight and price 0.20. Without
    a text model the weights renormalise to 0.67 structure / 0.33 price."""

    text_embedding_weight: float = Field(default=0.6, ge=0, le=1)
    text_fuzzy_weight: float = Field(default=0.4, ge=0, le=1)
    """oar-similarity-11: the text dimension is ``text_embedding_weight`` x the BGE cosine plus
    ``text_fuzzy_weight`` x the rapidfuzz average ``(token_set_ratio + token_sort_ratio) / 2 / 100``
    (``oar.text_match``), over normalised descriptions. They must sum to 1. A fuzzy weight of 0 is the embedding
    alone."""

    text_floors_calibrated: bool = False
    """Whether ``minimum_identity_text_similarity`` and ``same_group_minimum_text_similarity`` have been set for
    the CURRENT text score. Both were 0.50 when the score was a MiniLM cosine; BGE cosines run higher and the
    fuzzy half adds to them, so 0.50 admits far more. They are now a PROVISIONAL 0.65, derived from the random
    controls of a review sample (``scripts.oar_identity_review floors``), not confirmed against expert answers.
    Until this is set True -- after an expert review has confirmed a floor -- every OAR run logs a warning, and
    the identity gate should be read as provisional."""

    minimum_neighbours: int = Field(default=2, ge=1)
    """Hard admission gate: fewer than this many *qualifying* (>= minimum_similarity)
    neighbours blocks the estimate entirely -- see oar/estimate.py's
    NOT_EVALUABLE_INSUFFICIENT_NEIGHBOURS. Never relaxed by padding with
    low-similarity candidates.

    2, set 2026-10-22 (was 3, and 5 before 2026-10-19). The Solution Design and Formula
    Reference say K = 5-10; this is a deliberate business override, not a reading of them.
    Lowered from 3 together with the identity-match rule (``minimum_identity_text_similarity``),
    which removes cross-group look-alikes and so leaves fewer, genuine neighbours. An estimate
    from fewer than ``ConfidencePolicy.oar_medium_minimum_neighbours`` (3) neighbours is graded
    LOW by ``oar.confidence.grade``, so a two-neighbour estimate always says so.
    Every neighbour now carries SAP values to lend (see
    ``oar.repository.load_candidate_population``), so the minimum counts
    materials that actually contribute to the estimate."""

    maximum_neighbours: int = Field(default=5, ge=1)
    """Top-K cap. 5, set 2026-10-19 (was 10; the documents say 5-10)."""

    minimum_similarity: float = Field(default=0.60, ge=0, le=1)
    """Hard admission gate: a candidate with combined similarity below this
    value may not contribute to the OAR SS/ROP/Max weighted estimate, however
    many candidates are available. Applied with >=, so exactly 0.60 qualifies.
    Distinct from ConfidencePolicy.oar_medium_minimum_similarity, which grades
    confidence on an already-admitted neighbour set rather than deciding
    admission."""

    require_same_criticality: bool = True
    """Hard constraint: a neighbour must share the criticality class."""

    minimum_neighbour_history_months: int = Field(default=12, ge=1)
    """Hard constraint: a neighbour needs at least this much history."""

    minimum_evidence_features: int = Field(default=2, ge=0)
    """Admission gate (oar-similarity-2): a pair is admitted as a neighbour only
    if at least this many features were actually compared -- known on both
    sides. Renormalising over available features otherwise lets one feature
    alone produce a 1.0. 0 disables the count requirement."""

    identity_evidence_features: tuple[str, ...] = ("material_group", "description")
    """Admission gate (oar-similarity-2): at least one of these must have been
    compared. They say what a part IS; unit of measure and price only say how
    it is counted and what it costs, and thousands of unrelated parts share
    both. Empty disables the requirement."""

    minimum_identity_text_similarity: float | None = Field(default=0.65, ge=0, le=1)
    """Admission gate (oar-similarity-8): a neighbour must MATCH on identity, not merely have had an
    identity feature compared. It matches when it shares the target's material group, or when its
    description's text similarity to the target's is at least this value. ``identity_evidence_features``
    only asked that material group or description had been *compared* -- so a part in a different
    group with a weak text score (the impact wrench's five neighbours: other groups, text 0.31-0.46)
    still passed, carried over the 0.60 floor by price. With no embedding model the text route is
    closed and only the same-group route remains. ``None`` disables the rule (the pre-8 behaviour).

    **0.65 is PROVISIONAL (oar-similarity-11).** The floor was 0.50 for a MiniLM cosine. On the BGE + fuzzy text
    score 0.50 admits far more: of 150 random eligible donors, MiniLM at 0.50 admitted 1 (0.7%) and the new score
    at 0.50 admitted 18 (12%), and the first neighbours it let through were a self-locking nut for a taper lock
    bush and hoses for a bushing half (text 0.53-0.54). ``scripts.oar_identity_review floors`` put the floor
    that restores the old selectivity at 0.653 (0.546-0.653 allowing for sampling error); 0.65 is the top of
    that range. It rests on one pair and on easy negatives, so it is a stopgap, not a calibration:
    ``text_floors_calibrated`` stays False until an expert review confirms a floor."""

    identity_validation: bool = True
    """oar-similarity-10: identity is a stage of its own (``oar.identity``), run after scoring and before
    ranking, instead of a side effect of ``scoring.combine``. A shared material group is no longer proof
    of identity by itself, and two descriptions that name different component types are rejected. ``False``
    restores the oar-similarity-8/9 rule (same group, or text at or above
    ``minimum_identity_text_similarity``) exactly -- kept so a before/after comparison can be run on
    the same inputs."""

    same_group_minimum_text_similarity: float | None = Field(default=0.65, ge=0, le=1)
    """A candidate accepted through the same-group route needs description evidence too: its text
    similarity to the target at or above this value (or a shared part number, or a shared component type).
    Material group 308175 holds filters, spray nozzles, proximity sensors and wrenches, so membership of
    it says almost nothing about what a part is. 0.65, the same PROVISIONAL value as
    ``minimum_identity_text_similarity`` and for the same reason (see there): not a tuned number, a stopgap until
    expert-reviewed pairs scored with the real model (``oar.evaluation``, ``scripts.oar_identity_review
    evaluate``) confirm one. ``None`` drops the requirement, so a same-group candidate passes on group alone
    (the oar-similarity-8/9 behaviour)."""

    identity_component_conflict: bool = True
    """Reject a candidate whose description names a component type incompatible with the target's. Only
    types in the vocabulary count; a description that names none is *unknown*, never a conflict."""

    identity_component_types: tuple[ComponentTypeSpec, ...] | None = None
    """The component-type vocabulary. ``None`` uses ``oar.identity.DEFAULT_COMPONENT_TYPES``. Conservative
    on purpose: only types a description names unmistakably, because every entry is a way to reject a
    genuine equivalent."""

    identity_context_phrases: tuple[str, ...] | None = None
    """Phrases that name the equipment a part belongs to, not the part -- "FILTER PRESS" is a machine, so
    its word FILTER must not read as the component type. ``None`` uses
    ``oar.identity.DEFAULT_CONTEXT_PHRASES``."""

    identity_generic_terms: tuple[str, ...] | None = None
    """Words too common to show that two parts are alike (FILTER, ANDRITZ, ASSEMBLY, ...). Sharing only
    these is not distinctive overlap. ``None`` uses ``oar.identity.DEFAULT_GENERIC_TERMS``."""

    estimator: Literal["weighted_median", "weighted_mean"] = "weighted_median"
    """How the donors' SAP values become one estimate. ``weighted_median`` (oar-similarity-10, the default)
    takes the similarity-weighted median of each of safety stock, ROP and max stock, so one donor with an
    extreme value cannot drag the result. ``weighted_mean`` is the earlier similarity-weighted average,
    kept for comparison."""

    estimator_material_difference_ratio: float = Field(default=0.25, ge=0)
    """Diagnostic only: the robust and mean estimates are recorded side by side, and a difference of at
    least this fraction of the mean is flagged in the audit trace. Changes no number and no decision."""

    @field_validator("identity_evidence_features")
    @classmethod
    def _known_features(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        unknown = [name for name in value if name not in SIMILARITY_FEATURES]
        if unknown:
            raise ValueError(
                f"unknown similarity feature(s) {unknown}; expected some of {SIMILARITY_FEATURES}"
            )
        return value

    @model_validator(mode="after")
    def _weights_and_k(self) -> "SimilarityPolicy":
        total = self.structural_weight + self.text_weight + self.business_weight
        # Float tolerance: three float weights are not exactly 1.0 in binary.
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"similarity weights must sum to 1.0, got {total}")
        text_total = self.text_embedding_weight + self.text_fuzzy_weight
        if abs(text_total - 1.0) > 1e-9:
            raise ValueError(
                f"text_embedding_weight and text_fuzzy_weight must sum to 1.0, got {text_total}"
            )
        if self.minimum_neighbours > self.maximum_neighbours:
            raise ValueError("minimum_neighbours must not exceed maximum_neighbours")
        return self


class ConfidencePolicy(BaseModel):
    """Stage 6 -- confidence grade bands.

    Kept as documented. The July/August extract reaches at most 12 months, so
    nothing grades HIGH today; that is a finding about the data.
    """

    model_config = ConfigDict(frozen=True)

    high_minimum_history_months: int = Field(default=24, ge=1)
    high_minimum_purchase_orders: int = Field(default=5, ge=1)

    medium_minimum_history_months: int = Field(default=12, ge=1)
    medium_minimum_purchase_orders: int = Field(default=2, ge=1)

    oar_high_minimum_neighbours: int = Field(default=5, ge=1)
    oar_high_minimum_similarity: float = Field(default=0.80, ge=0, le=1)
    oar_medium_minimum_neighbours: int = Field(default=3, ge=1)
    oar_medium_minimum_similarity: float = Field(default=0.60, ge=0, le=1)

    # The Solution Design adds "a neighbour on the same circuit" to HIGH, but circuit is not a data
    # field anywhere, so with this on nothing can ever grade HIGH. Off: HIGH is the Formula
    # Reference's own band (>= 5 neighbours, best similarity > 0.80). Turn it back on once circuit
    # is supplied.
    oar_require_same_circuit_for_high: bool = False

    @model_validator(mode="after")
    def _bands_ordered(self) -> "ConfidencePolicy":
        if self.medium_minimum_history_months > self.high_minimum_history_months:
            raise ValueError("MEDIUM history threshold must not exceed HIGH")
        if self.medium_minimum_purchase_orders > self.high_minimum_purchase_orders:
            raise ValueError("MEDIUM purchase-order threshold must not exceed HIGH")
        if self.oar_medium_minimum_similarity > self.oar_high_minimum_similarity:
            raise ValueError("MEDIUM similarity threshold must not exceed HIGH")
        if self.oar_medium_minimum_neighbours > self.oar_high_minimum_neighbours:
            raise ValueError("MEDIUM neighbour threshold must not exceed HIGH")
        return self


class DemandSanityPolicy(BaseModel):
    """Diagnostic -- is a proposed OAR ROP plausible against the target's own consumption?

    A flag, never a gate: it changes no recommendation status and no number, and it is kept apart from
    similarity scoring and donor eligibility (``oar.demand_check``). The defaults are first settings for
    a diagnostic, not calibrated business thresholds.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = True

    window_months: int = Field(default=12, ge=1)
    """Observation window, ending at the latest month the source data holds (never the system date). A
    target with fewer observed months than this has an *incomplete* window: reported as insufficient
    data, not read as low or zero consumption."""

    service_z: float = Field(default=1.645, gt=0)
    """One-sided 95% normal quantile. The plausible requirement over the lead time is
    ``mean x LT + z x sigma x sqrt(LT)``, with the monthly mean and deviation over the window."""

    high_multiple: float = Field(default=2.0, ge=1)
    """A proposed ROP is flagged when it exceeds this multiple of that requirement. A ROP above
    annual consumption is NOT by itself a flag."""


class LeadTimePolicy(BaseModel):
    """Stage 3 -- lead-time validity bounds and fallback tiers."""

    model_config = ConfigDict(frozen=True)

    minimum_valid_days: int = Field(default=1, ge=0)
    maximum_valid_days: int = Field(default=730, ge=1)
    """Outside 1-730 days is a data error or an outlier."""

    full_statistics_minimum_orders: int = Field(default=5, ge=1)
    """>=5 POs supports full statistical analysis."""

    warning_minimum_orders: int = Field(default=2, ge=1)
    """2-4 POs is usable but flagged WARNING; below that, LIMITED and the
    planned delivery time stands in."""

    planned_delivery_variability_factor: float = Field(default=0.30, ge=0)
    """Documented conservative default: sigma_LT = 0.3 x planned lead time when
    there is no PO history to measure."""

    days_per_month: float = Field(default=30.44, gt=0)
    """Mean Gregorian month, for the day-to-month conversion."""

    @model_validator(mode="after")
    def _bounds_ordered(self) -> "LeadTimePolicy":
        if self.minimum_valid_days >= self.maximum_valid_days:
            raise ValueError("minimum_valid_days must be below maximum_valid_days")
        if self.warning_minimum_orders > self.full_statistics_minimum_orders:
            raise ValueError("warning tier must not require more orders than the full tier")
        return self


_KNOWN_CRITICALITY_TIERS = frozenset(tier.value for tier in CriticalityTier)


class ConversionTriggerPolicy(BaseModel):
    """Stage 5A -- when an OAR material may be recommended for Min-Max.

    Only for a material-plant Stage 1 already classified as OAR. Either
    trigger on its own is enough (OR):

    * more than ``consumption_count_threshold`` net issue transactions in the
      trailing ``consumption_count_months`` (12) months, **or**
    * a criticality tier in ``criticality_trigger_tiers``.

    A tier in ``excluded_criticality_tiers`` is never eligible, whatever the
    triggers say. There is no third trigger: the I13 HOD-approved request was
    removed from the rule, not merely switched off.
    """

    model_config = ConfigDict(frozen=True)

    consumption_count_months: int = Field(default=12, ge=1)
    consumption_count_threshold: int = Field(default=4, ge=0)
    """More than 4 net issue transactions in the trailing 12 months (it was 6 from 2026-10-22 until 2026-11-09, and 12 before). The count is stored on
    the feature and recommendation rows in columns still named ``consumption_count_12m`` -- a historical name."""

    criticality_trigger_tiers: tuple[str, ...] | None = None
    """The tiers that satisfy the criticality condition. **Unset** on the bare
    model, so a policy built without a decision cannot quietly pick one; while
    this is ``None`` the criticality condition evaluates UNKNOWN and
    ``PolicyDocument.unresolved_policies`` reports
    ``conversion_criticality_tiers``. The confirmed set lives in
    :func:`current_conversion_trigger_policy`."""

    excluded_criticality_tiers: tuple[str, ...] = (CriticalityTier.OBSOLETE.value,)
    """Tiers that are never eligible. OBSOLETE: a material being run down is
    not one to start stocking on Min-Max, however often it moved."""

    @field_validator("criticality_trigger_tiers", "excluded_criticality_tiers")
    @classmethod
    def _known_tiers(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        # A misspelt tier would match nothing and make every material
        # NOT_ELIGIBLE with no error anywhere, so refuse it at load.
        if value is None:
            return value
        unknown = [tier for tier in value if tier not in _KNOWN_CRITICALITY_TIERS]
        if unknown:
            raise ValueError(
                f"unknown criticality tier(s) {unknown}; expected some of "
                f"{sorted(_KNOWN_CRITICALITY_TIERS)}"
            )
        return value

    @model_validator(mode="after")
    def _excluded_tiers_never_qualify(self) -> "ConversionTriggerPolicy":
        overlap = set(self.criticality_trigger_tiers or ()) & set(self.excluded_criticality_tiers)
        if overlap:
            raise ValueError(
                f"criticality tier(s) {sorted(overlap)} cannot both qualify for and be "
                "excluded from Min-Max conversion"
            )
        return self


def current_conversion_trigger_policy() -> ConversionTriggerPolicy:
    """The rule in force: ``criticality_trigger_tiers=("CRITICAL", "IMPACT", "INSURANCE")``.

    Business-confirmed 2026-10-19: an OAR material-plant is eligible for
    Min-Max when it had more than 4 net issue transactions in the trailing 12
    months **or** is CRITICAL, IMPACT or INSURANCE. OBSOLETE is never eligible.
    Window changed from 12 to 6 months on 2026-10-22 (business instruction) and back to 12 on 2026-11-09; the criticality trigger and the
    OBSOLETE exclusion are unchanged. Replaces the 2026-10-18 rule (usage AND CRITICAL/IMPACT), which itself
    replaced usage OR NORMAL OR an I13 HOD approval.

    Matches :func:`app.initiatives.i7.policy.oar.current_oar_policy`'s pattern:
    the resolved rule lives in one function a reviewer can find, rather than a
    default silently baked into the schema.
    """
    return ConversionTriggerPolicy(
        criticality_trigger_tiers=(
            CriticalityTier.CRITICAL.value,
            CriticalityTier.IMPACT.value,
            CriticalityTier.INSURANCE.value,
        ),
    )


class PriceBandCap(BaseModel):
    """From ``min_unit_price`` upwards, the max stock may not exceed ``max_months_cover`` months of the material's own use."""

    model_config = ConfigDict(frozen=True)

    min_unit_price: float = Field(ge=0)
    max_months_cover: float = Field(gt=0)


class OarSizingPolicy(BaseModel):
    """How an OAR material that qualifies for Min-Max gets its proposed ROP and Max.

    One switch (``method``) picks the sizer; everything a sizer needs is a field here, never a literal in code. Phase 1
    holds the settings and the inputs only -- no sizer reads ``method`` yet, so nothing about a recommendation changes.
    See ``docs/i07_oar_sizing_methods.md``.

    * ``similarity`` -- the donor-material estimate, unchanged.
    * ``oar_statistic`` -- the material's own 24-month usage: normal approximation, compound-Poisson, Monte Carlo.
    * ``oar_model`` -- SES, SBA or LightGBM on the material's own usage.

    **Safety stock is not recommended by any method** (``SafetyStockPolicy.oar_enabled`` stays False). Defaults marked
    NEEDS SIGN-OFF are placeholders the business has not confirmed.
    """

    model_config = ConfigDict(frozen=True)

    method: Literal["similarity", "oar_statistic", "oar_model"] = "similarity"
    """``similarity`` until the business signs off on another: merging this changes nothing."""

    model_type: Literal["auto", "ses", "sba", "lightgbm"] = "auto"
    """Used only when ``method`` is ``oar_model``."""

    shadow: bool = True
    """Also compute the methods not selected, into the trace only. A shadow failure never fails the row."""

    lightgbm_enabled: bool = False
    """NEEDS SIGN-OFF. Also blocked on the signed service-level matrix: LightGBM's quantile is the service level."""

    lightgbm_model_version: str | None = None
    """Pins the ``i7_oar_lightgbm_model`` artifact to score with. Unset: the latest artifact whose saved gate passed. A run resolves it
    and stamps the version it found here, so the row identity (a hash of this policy) names the exact artifact."""

    lightgbm_min_effective_months: int = Field(default=12, ge=6)
    """Data rule at scoring: a material needs at least this many effective months for LightGBM to answer."""

    lightgbm_coverage_tolerance: float = Field(default=0.02, gt=0, lt=1)
    """Gate: a pattern segment passes only if the model's coverage of the held-out lead-time demand is within this of the target
    service level (as a fraction: 0.02 is two points)."""

    lightgbm_min_validation_rows: int = Field(default=200, ge=1)
    """Gate: a pattern segment needs at least this many held-out rows to pass. Fewer is not evidence."""

    donor_fallback_enabled: bool = False
    """Show donor values, labelled as a reference, on CRITICALITY_REVIEW rows. They never become the recommended values."""

    own_history_months: int = Field(default=24, ge=6)
    """The trailing window of the material's own usage. Equal to ``ConsumptionWindowPolicy.window_months``."""

    issue_line_history_months: int = Field(default=30, ge=6)
    """How many months of single-issue lines are staged, ending at the extract's latest staged month. The window is
    ``own_history_months``; the rest is slack, because the latest COMPLETE month can be earlier than the latest staged one."""

    exact_tail_below_events: float = Field(default=1.0, gt=0)
    """NEEDS SIGN-OFF. When a slow mover is expected to have fewer than this many demand events in its lead time, the
    normal approximation behind the compound-Poisson cover is not valid (at 0.17 expected events it asks for 2 units where
    1 already covers 98.7%), so the ROP is the exact service-level quantile of the compound Poisson instead."""

    ersda_shared_date_threshold: int = Field(default=100, ge=2)
    """NEEDS SIGN-OFF (calibrate on the real extract). A MARA creation date shared by at least this many materials is a
    mass migration or load, not the day a material was created, so it is not used as a material's age."""

    order_cycle_months: int = Field(default=3, ge=1)
    """NEEDS SIGN-OFF. ``Max = ROP + max(ceil(monthly demand x order_cycle_months), ceil(issue size))``."""

    insurance_min_rop: int = Field(default=0, ge=0)
    insurance_min_max: int = Field(default=1, ge=0)
    """NEEDS SIGN-OFF. The insurance minimum offered to a reviewer for a CRITICAL / IMPACT / INSURANCE material with no
    usable history. A reviewer's choice, never pre-selected."""

    criticality_review_roles: tuple[str, ...] = ("Inventory Controller", "Engineering Head")
    """NEEDS SIGN-OFF (a business question). The approval roles that may answer a criticality review (Normal, or the insurance
    minimum). The caller must also hold the role they claim. Values are approval-role names (``ApprovalRole``)."""

    lead_time_default_days: int | None = Field(default=None, ge=1)
    """Last step of the OAR-only lead-time fallback (PLIFZ, then the median PO lead time, then this). Unset: NOT_EVALUABLE."""

    max_cover_flag_months: int = Field(default=12, ge=1)
    """A Max above this many months of the material's own usage is flagged for review, never capped."""

    model_diverge_ratio: float = Field(default=3.0, gt=1)
    """A model ROP above this multiple of the statistic ROP, or below its inverse, is flagged for review."""

    ses_min_effective_months: int = Field(default=12, ge=2)
    sba_min_demand_months: int = Field(default=2, ge=2)
    min_error_points: int = Field(default=6, ge=2)
    """Forecast-error points needed to estimate the error spread; fewer falls back."""

    ses_alpha_grid: tuple[Decimal, ...] = tuple(Decimal(str(round(0.05 + 0.05 * step, 2))) for step in range(19))
    sba_alpha_grid: tuple[Decimal, ...] = (Decimal("0.05"), Decimal("0.10"), Decimal("0.15"), Decimal("0.20"))
    """The existing grids (``forecasting.ses.ALPHA_GRID`` and ``forecasting.sba.ALPHA_GRID``), held as policy."""

    @field_validator("criticality_review_roles")
    @classmethod
    def _known_roles(cls, roles: tuple[str, ...]) -> tuple[str, ...]:
        from app.initiatives.i7.recommendations.types import ApprovalRole

        known = {role.value for role in ApprovalRole}
        unknown = [role for role in roles if role not in known]
        if unknown or not roles:
            raise ValueError(f"criticality_review_roles must be a non-empty list of approval roles; unknown: {unknown}")
        return roles

    @model_validator(mode="after")
    def _consistent(self) -> "OarSizingPolicy":
        if self.insurance_min_max < self.insurance_min_rop:
            raise ValueError("insurance_min_max must be at least insurance_min_rop")
        if self.issue_line_history_months < self.own_history_months:
            raise ValueError("issue_line_history_months must cover own_history_months")
        return self


class OarBlendPolicy(BaseModel):
    """Credibility-weighted ROP / SS / Max for an OAR material that qualifies for Min-Max.

    Two independent estimates are blended: the material's own consumption (a bootstrap of its monthly
    buckets over the lead time) and the similar materials' policies, expressed as months of cover and
    projected onto this material's own demand. The own estimate's weight is ``n / (n + k * q)`` --
    ``n`` issue transactions in the window, ``q`` the similarity-weighted mean match squared -- so weak
    similar materials hand weight back to the material's own history (standard credibility / shrinkage).

    Every number here is a starting value to be tuned by a backtest, not a documented business figure.
    The whole blend is switched by ``I7_OAR_BLEND_ENABLED`` (off by default).
    """

    model_config = ConfigDict(frozen=True)

    window_months: int = Field(default=12, ge=2)
    """Own-consumption buckets: the last complete months, zeros included."""

    similarity_floor: float = Field(default=0.5, ge=0, lt=1)
    similarity_exponent: float = Field(default=3.0, gt=0)
    """Similar material j weighs ``max(0, similarity_j - floor) ** exponent``."""

    credibility_k: float = Field(default=4.0, gt=0)
    """``W_own = n / (n + k * q)``. 4.0 equals the Min-Max usage threshold."""

    service_percentile: float = Field(default=85.0, gt=50, lt=100)
    """The percentile of lead-time demand taken as the reorder point: the 85% service level (z = 1.04) on the cards."""

    bootstrap_draws: int = Field(default=20000, ge=1000)
    seed: int = 42
    """The generator is seeded from this and the material, so a rerun gives the same numbers."""

    lead_time_bucket_mode: Literal["whole_month", "prorated"] = "whole_month"
    """A lead time is shorter than the monthly buckets. ``whole_month`` samples ``ceil(LT / 30.44)`` buckets at
    full size -- the cautious reading for lumpy demand. ``prorated`` scales them by ``LT / 30.44 / buckets``."""

    own_estimator: Literal["bootstrap", "croston_sba"] = "bootstrap"
    """``croston_sba`` replaces the mean demand rate by Croston / Syntetos-Boylan (issue size / inter-arrival time,
    bias-corrected); the spread above the mean stays the bootstrap's."""

    croston_alpha: float = Field(default=0.1, gt=0, lt=1)
    """The smoothing constant of the SBA bias correction ``1 - alpha / 2``. ASSUMED: not specified in the brief."""

    max_ratio_floor: float = Field(default=1.2, ge=1)
    """Max = ROP x max(similar materials' Max/ROP, this) while no EOQ is available."""

    max_cover_flag_months: float = Field(default=6.0, gt=0)
    """A max above this many months of the material's own use is flagged."""

    issue_size_floor_percentile: float | None = Field(default=90.0, gt=0, le=100)
    """The reorder point is never below this percentile of the material's SINGLE issues in the window (MSEG lines,
    reversals netted), so one normal issue cannot empty the stock. ``None`` switches the floor off."""

    issue_outlier_multiple: float | None = Field(default=None, gt=1)
    """Optional, OFF by default and an ASSUMPTION: a single issue larger than this multiple of the median issue is
    ignored when the floor is worked out. The movement data has no project / WBS field and the order number carries
    no order type, so a one-off draw cannot be recognised by what it was booked to."""

    plant_default_lead_time_days: int | None = Field(default=None, ge=1)
    """Second step of the lead-time fallback chain; unset until the business names one."""

    max_cap_by_price: tuple[PriceBandCap, ...] = ()
    """Tighter max caps as the unit price rises. Empty until the business sets the bands."""


class DecliningDemandPolicy(BaseModel):
    """The declining-demand rule (v1): which materials' demand has been falling.

    Business thresholds, kept here so changing one is a policy edit and not a
    code change. The rule itself lives in
    :mod:`app.initiatives.i7.features.declining`. These values are a proposal
    that has not been validated on Vedanta history -- ``rule_version`` is stored
    with every evaluation so a later change can be told apart from this one.

    The window is split into two equal halves, earlier and recent. A material is
    flagged only when it had recurring demand in the earlier half, its months
    with demand at least halved in the recent half, and the most recent months
    are all empty.
    """

    model_config = ConfigDict(frozen=True)

    rule_version: str = "declining-v1"

    window_months: int = Field(default=12, ge=4)
    """Complete calendar months evaluated. Must be even: the window splits into
    an earlier and a recent half of ``window_months / 2`` each."""

    minimum_nonzero_months: int = Field(default=4, ge=1)
    """Months with demand needed across the whole window to evaluate at all."""

    minimum_early_nonzero_months: int = Field(default=3, ge=1)
    """Months with demand needed in the earlier half: recurring demand before
    the decline."""

    minimum_decline: float = Field(default=0.50, gt=0, le=1)
    """``1 - recent_rate / early_rate`` must reach this."""

    zero_latest_months: int = Field(default=3, ge=1)
    """The latest months that must all be empty."""

    @model_validator(mode="after")
    def _window_is_consistent(self) -> "DecliningDemandPolicy":
        if self.window_months % 2:
            raise ValueError("window_months must be even")
        half = self.window_months // 2
        if self.zero_latest_months > half:
            raise ValueError("zero_latest_months cannot exceed half the window")
        if self.minimum_early_nonzero_months > half:
            raise ValueError("minimum_early_nonzero_months cannot exceed half the window")
        if self.minimum_nonzero_months > self.window_months:
            raise ValueError("minimum_nonzero_months cannot exceed the window")
        return self


class ApprovalRoutingPolicy(BaseModel):
    """Which approval chain a ROP/Max recommendation follows, by criticality
    tier.

    Configuration, not API logic: a call site asks this policy for a tuple of
    role *values* and enforces it through the same ``workflow`` state machine
    every recommendation already uses -- it never branches on criticality
    itself. Roles are plain strings here (matching ``ApprovalRole``'s own
    string values) rather than the enum itself, to avoid a circular import
    between ``app.initiatives.i7.policy`` and
    ``app.initiatives.i7.recommendations``; ``recommendations.routing``
    converts them to ``ApprovalRole`` at the one seam that needs the enum.

    Defaults to the historical four-step chain's role values for every tier,
    so an unconfigured deployment behaves exactly as it did before this
    policy existed; a signed business decision to route CRITICAL materials
    through a shorter or different chain is a configuration edit here, not a
    code change.

    OAR conversion recommendations do not use this policy at all -- they
    always take the fixed OAR route required regardless of criticality (see
    ``recommendations.routing.route_for``).
    """

    model_config = ConfigDict(frozen=True)

    rop_max_route_by_tier: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    """Criticality tier value (e.g. ``"CRITICAL"``) -> its route, as role
    values. A tier absent from this mapping falls back to ``default_route``."""

    default_route: tuple[str, ...] = (
        "End User",
        "Engineering Manager",
        "Commercial Manager",
        "Warehouse Supervisor",
    )

    def route_for(self, criticality: str | None) -> tuple[str, ...]:
        """The configured route for this tier, or ``default_route`` if the
        tier is unset or has no specific override."""
        if criticality is None:
            return self.default_route
        return self.rop_max_route_by_tier.get(criticality, self.default_route)


class AdoptionPolicy(BaseModel):
    """Stage 5A -- detecting that VZI executed an approved change in SAP.

    Read-only. I07 never writes to SAP; these fields describe what to look for
    in the change documents, not anything to send.
    """

    model_config = ConfigDict(frozen=True)

    monitoring_window_days: int | None = 7
    """Default 7 days, per business direction (changed from 15 on 2026-11-05) -- the FRS calls
    the window configurable and to be tuned during calibration but never
    itself states a value, so this is a deliberate starting default, not a
    value drawn from the FRS. Still overridable per policy document.

    **The one place the length lives.** The window starts on the day the final approval hands
    the recommendation to SAP (see ``app/api/i7/adoption.py``) and runs this many days from it;
    the daily check, the end date on the API and the texts the page shows all read this field
    -- nothing else states a number of days."""

    converted_mrp_type: str = "VB"
    """Conversion is adopted when MRP type becomes VB with MINBE and MABST
    populated. ``VB`` is the one concrete MRP value the documents commit to."""

    tracked_fields: tuple[str, ...] = ("DISMM", "EISBE", "MINBE", "MABST")
    """The MARC fields FR-9 watches in CDPOS."""


class SafetyStockPolicy(BaseModel):
    """Whether I07 calculates and recommends safety stock (SS), per category.

    Safety stock is DEACTIVATED, not removed: the calculation code, its formulas and the SAP source data are
    all still here, and setting a flag back to ``True`` restores the previous behaviour for that category.

    * ``stock_item_enabled`` -- stock items (non-OAR). ``True``: ``ROP = E[LTD] + SS`` and
      ``Max = SS + EOQ`` (or ``ROP + rate x T``), as before. ``False``: ``ROP = ceil(rate x LT)``,
      ``Max = ceil(rate x (LT + T))``, no SS recommendation.
    * ``oar_enabled`` -- OAR materials. ``True``: SS is the similarity-weighted median of the donors' SS and the
      Max floor is ``ROP + SS``. ``False``: no SS estimate, and the Max floor is ``ROP``.

    **The model default is ``True`` (the previous behaviour) on purpose**, so a bare ``PolicyDocument()`` and every
    existing direct caller behave exactly as before. The deployed default is ``False`` and comes from
    ``Settings`` through ``policy.dev_fixtures.default_policy()``, which every pipeline entry point uses.
    Each stage derives its run identity from these flags, so a run made under one setting is never reused under
    another (see ``inventory.types.formula_version_for`` and ``oar.types.algorithm_version_for``).
    """

    model_config = ConfigDict(frozen=True)

    stock_item_enabled: bool = True
    oar_enabled: bool = True
