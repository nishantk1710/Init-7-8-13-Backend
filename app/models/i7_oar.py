"""I07 OAR similarity persistence.

Three tables: one per run, one row per selected neighbour, one row per target's
overall result. Neighbours are stored individually -- Phase 7 needs the full
evidence list to explain a recommendation, not just the winning score.

Portable constructs only: no ``JSONB``, no ``ARRAY``. Traces are short
delimited strings, matching every earlier phase.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

SCORE = Numeric(9, 6)
QUANTITY = Numeric(18, 6)


class OarRun(Base):
    """One execution of the OAR similarity engine."""

    __tablename__ = "i7_oar_run"
    __table_args__ = (
        UniqueConstraint(
            "feature_run_id",
            "inventory_run_id",
            "policy_id",
            "policy_version",
            "algorithm_version",
            "embedding_model_version",
            name="uq_i7_oar_run_inputs",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    status: Mapped[str] = mapped_column(String(32), index=True)

    feature_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    policy_id: Mapped[str] = mapped_column(String(64))
    policy_version: Mapped[int] = mapped_column(Integer)
    algorithm_version: Mapped[str] = mapped_column(String(64))

    embedding_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_model_version: Mapped[str] = mapped_column(String(64))
    """``none`` when the embedding library is unavailable -- distinct from the
    real model's own version string, so a run made without text similarity is
    never mistaken for one that had it."""

    structured_weight: Mapped[Decimal] = mapped_column(SCORE)
    text_weight: Mapped[Decimal] = mapped_column(SCORE)
    business_weight: Mapped[Decimal] = mapped_column(SCORE)
    top_k: Mapped[int] = mapped_column(Integer)
    minimum_history_months: Mapped[int] = mapped_column(Integer)

    retrieval_config: Mapped[str | None] = mapped_column(String(500), nullable=True)
    """How candidates were found (``oar.retrieval.RetrievalConfig.describe``):
    ``mode=exhaustive``, or the two-stage pool sizes. Part of the reuse key, so a
    run is never reused for a different retrieval configuration. NULL on runs
    made before it existed."""

    targets_evaluated: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<OarRun {self.id} status={self.status} targets={self.targets_evaluated}>"


class OarTargetResult(Base):
    """One cold-start target's overall outcome."""

    __tablename__ = "i7_oar_target"
    __table_args__ = (
        UniqueConstraint(
            "oar_run_id", "sap_material_number", "sap_plant_code",
            name="uq_i7_oar_target_key",
        ),
        Index("ix_i7_oar_target_status", "status", "confidence"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    oar_run_id: Mapped[int] = mapped_column(Integer, index=True)
    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))

    status: Mapped[str] = mapped_column(String(32), index=True)
    confidence: Mapped[str] = mapped_column(String(16))

    candidates_considered: Mapped[int] = mapped_column(Integer, default=0)
    eligible_candidates: Mapped[int] = mapped_column(Integer, default=0)
    neighbour_count: Mapped[int] = mapped_column(Integer, default=0)
    best_similarity: Mapped[Decimal | None] = mapped_column(SCORE, nullable=True)

    rejection_summary: Mapped[str | None] = mapped_column(String(500), nullable=True)
    """``reason=count;reason=count`` -- the rejection profile for this target's
    candidate population, so a systemic gap (missing criticality) is visible
    per target, not only in the run-level aggregate."""

    estimate_status: Mapped[str] = mapped_column(String(48), index=True)
    estimate_label: Mapped[str | None] = mapped_column(String(32), nullable=True)
    safety_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rop: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_eligible_neighbours: Mapped[int] = mapped_column(Integer, default=0)
    inventory_ineligible_neighbours: Mapped[int] = mapped_column(Integer, default=0)
    estimate_trace: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    detail: Mapped[str | None] = mapped_column(String(500), nullable=True)

    low_evidence_candidates: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Eligible candidates refused as neighbours because their score rested on
    too little evidence. NULL on rows written before oar-similarity-2."""
    shortlisted_candidates: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Candidates that received the exact score -- all eligible ones under
    exhaustive retrieval, the merged shortlist under two-stage."""

    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class OarNeighbour(Base):
    """One selected neighbour for one target."""

    __tablename__ = "i7_oar_neighbour"
    __table_args__ = (
        UniqueConstraint(
            "oar_run_id",
            "sap_material_number",
            "sap_plant_code",
            "neighbour_material",
            "neighbour_plant",
            name="uq_i7_oar_neighbour_key",
        ),
        Index(
            "ix_i7_oar_neighbour_target",
            "oar_run_id",
            "sap_material_number",
            "sap_plant_code",
            "rank",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    oar_run_id: Mapped[int] = mapped_column(Integer, index=True)
    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))

    neighbour_material: Mapped[str] = mapped_column(String(40))
    neighbour_plant: Mapped[str] = mapped_column(String(8))
    rank: Mapped[int] = mapped_column(Integer)

    combined_similarity: Mapped[Decimal | None] = mapped_column(SCORE, nullable=True)
    structured_similarity: Mapped[Decimal | None] = mapped_column(SCORE, nullable=True)
    text_similarity: Mapped[Decimal | None] = mapped_column(SCORE, nullable=True)
    business_similarity: Mapped[Decimal | None] = mapped_column(SCORE, nullable=True)
    score_completeness: Mapped[Decimal | None] = mapped_column(SCORE, nullable=True)

    same_circuit: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    same_material_group: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    criticality: Mapped[str | None] = mapped_column(String(16), nullable=True)
    history_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    safety_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rop: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_eligible: Mapped[bool] = mapped_column(Boolean, default=False)
    """Whether this neighbour's Phase 5 values may contribute to the weighted
    estimate -- distinct from being an eligible similarity candidate."""

    score_explanation: Mapped[str | None] = mapped_column(String(500), nullable=True)
    """``oar.scoring.explain``: the features that entered the score, the ones
    that could not be compared, the renormalised weights, the text status and
    the evidence verdict. NULL on rows written before oar-similarity-2."""

    def __repr__(self) -> str:
        return (
            f"<OarNeighbour {self.sap_material_number}/{self.sap_plant_code} "
            f"-> {self.neighbour_material}/{self.neighbour_plant} rank={self.rank}>"
        )


class OarDonorExclusion(Base):
    """A user's decision that one donor must not be used for one target.

    Keyed by the **target material-plant**, not by run: the decision has to survive every later OAR run,
    so it cannot point at a run-scoped row, and there are no foreign keys. It never changes what the
    similarity engine scores or how it ranks -- ``oar.service.finalise_target`` simply skips the donor
    when it picks the final neighbours, so the next-best already-scored donor takes the slot.

    A restore does not delete the row: ``restored_at`` / ``restored_by`` are filled in and
    ``active_slot`` moves from 0 to the row's own id. ``active_slot`` is what makes "at most one active
    exclusion per target and donor" a plain portable unique constraint -- every active row has 0, every
    restored row has a value no other row can have, so any number of restored rows may coexist with one
    active one.
    """

    __tablename__ = "i7_oar_donor_exclusion"
    __table_args__ = (
        UniqueConstraint(
            "sap_material_number",
            "sap_plant_code",
            "donor_material",
            "donor_plant",
            "active_slot",
            name="uq_i7_oar_donor_exclusion_active",
        ),
        Index("ix_i7_oar_donor_exclusion_target", "sap_material_number", "sap_plant_code"),
    )

    ACTIVE_SLOT = 0

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    sap_material_number: Mapped[str] = mapped_column(String(40))
    sap_plant_code: Mapped[str] = mapped_column(String(8))
    """The target the donor is removed from -- the exclusion applies to this material-plant only."""

    donor_material: Mapped[str] = mapped_column(String(40))
    donor_plant: Mapped[str] = mapped_column(String(8))

    donor_similarity: Mapped[Decimal | None] = mapped_column(SCORE, nullable=True)
    donor_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The donor's score and rank when it was removed, so the list can still show what was removed
    after the target's neighbour rows have been re-selected without it."""

    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    restored_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    active_slot: Mapped[int] = mapped_column(Integer, default=ACTIVE_SLOT, server_default="0")

    @property
    def is_active(self) -> bool:
        return self.active_slot == self.ACTIVE_SLOT

    def __repr__(self) -> str:
        return (
            f"<OarDonorExclusion {self.sap_material_number}/{self.sap_plant_code} "
            f"-/-> {self.donor_material}/{self.donor_plant} active={self.is_active}>"
        )


class OarEmbedding(Base):
    """A description embedding, kept so the next OAR run does not recompute it.

    Keyed by ``oar.text_similarity.cache_key``, which covers the normalised
    description, the model name, the model version and the preprocessing
    version. A change to any of them is a different key, so a stale vector is
    never looked up -- nothing here has to be invalidated by hand, and old rows
    are only dead weight until pruned (``oar.embedding_store``).

    The vector is little-endian float32 bytes (768 x 4 = 3,072 bytes for
    BGE-base), not text: a binary column is the portable way to hold it, and it
    round-trips exactly.
    """

    __tablename__ = "i7_oar_embedding"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_name: Mapped[str] = mapped_column(String(128))
    model_version: Mapped[str] = mapped_column(String(128))
    preprocessing_version: Mapped[str] = mapped_column(String(32))
    text_hash: Mapped[str] = mapped_column(String(32), index=True)
    """``text_similarity.description_hash`` of the normalised description."""
    dimensions: Mapped[int] = mapped_column(Integer)
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("ix_i7_oar_embedding_model", "model_name", "model_version", "preprocessing_version"),
    )

    def __repr__(self) -> str:
        return f"<OarEmbedding {self.cache_key[:12]} {self.model_name}@{self.model_version}>"


class OarLightgbmModel(Base):
    """A trained LightGBM artifact for sizing OAR materials (``oar_model``, feature version ``lead-time-demand-1``).

    Written by the training entry point (``python -m app.initiatives.i7.oar_lightgbm train``), never by a pipeline run, and never
    changed afterwards: a new training is a new row. The models are stored as text (``booster.model_to_string()``), so a
    version scores identically wherever it is loaded.

    **Approved** means ``gate_passed`` (at least one demand-pattern segment beat SES / SBA on held-out pinball loss with coverage
    within the tolerance of the service-level target) AND ``I7_OAR_LIGHTGBM_ENABLED=true``. Only the segments listed in
    ``segments_passed`` may use it; the metrics behind that are in ``metrics``.
    """

    __tablename__ = "i7_oar_lightgbm_model"
    __table_args__ = (UniqueConstraint("version", name="uq_i7_oar_lightgbm_model_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[str] = mapped_column(String(64))
    """The text stamped on every recommendation row this artifact sizes (``sizing_model_version``)."""
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    feature_version: Mapped[str] = mapped_column(String(32))
    feature_names: Mapped[str] = mapped_column(Text)
    """JSON list, in column order."""
    training_window_start: Mapped[date] = mapped_column(Date)
    training_window_end: Mapped[date] = mapped_column(Date)
    training_series: Mapped[int] = mapped_column(Integer)
    training_rows: Mapped[int] = mapped_column(Integer)

    quantile_levels: Mapped[str] = mapped_column(String(200))
    """The distinct signed service levels, comma-separated: one quantile model each."""
    model_count: Mapped[int] = mapped_column(Integer)
    """Quantile models plus the Tweedie model."""
    seed: Mapped[int] = mapped_column(Integer)
    params: Mapped[str] = mapped_column(Text)
    """JSON: the booster parameters and the folds the gate was measured on."""
    policy_id: Mapped[str] = mapped_column(String(64))
    policy_version: Mapped[int] = mapped_column(Integer)

    metrics: Mapped[str] = mapped_column(Text)
    """JSON: per demand-pattern segment, the held-out rolling-origin pinball loss, coverage against target, MAE and bias of F for
    LightGBM and for the SES / SBA baseline on the same rows, and the gate verdict."""
    segments_passed: Mapped[str] = mapped_column(String(200))
    """Demand patterns, comma-separated, whose gate passed. Empty when none did."""
    gate_passed: Mapped[bool] = mapped_column(Boolean)

    backtest_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    """True for an artifact trained with ``--train-until``: only on months up to ``train_until``, so the Phase 7 backtest can replay the months after it
    out of sample. The sizer NEVER uses one (``load_approved`` leaves it out whatever its gate or the switch say)."""
    train_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    """The last month (first day) a backtest-only artifact was allowed to see. NULL on a production artifact."""

    models_text: Mapped[str] = mapped_column(Text)
    """JSON of the boosters (``forecasting.lightgbm_model.models_to_json``)."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<OarLightgbmModel {self.version} gate_passed={self.gate_passed} segments={self.segments_passed!r}>"
