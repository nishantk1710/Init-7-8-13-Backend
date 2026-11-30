"""Persisted material classifications (Category / Subcategory) and the runs that build them.

One row per SAP material number -- the classification is a property of the *material*, not of a plant, so it is
shared by I07, I08 and I13. A row is only trusted for the classifier that wrote it (``classifier_version``) and for
the description it was written from (``description_hash``): a consumer ignores a row whose version is not the
current one or whose hash no longer matches the material's description, so a stale classification can never be
used. The rebuild (``app.shared.material_classification.store``) reclassifies exactly those.

Portable constructs only (no JSONB, no ARRAY): axis values and evidence are short delimited strings, as in every
other OAR table. ``review_status`` is reserved for the review process -- nothing writes anything but ``UNREVIEWED``
yet.
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

REVIEW_UNREVIEWED = "UNREVIEWED"


class MaterialClassification(Base):
    __tablename__ = "material_classification"
    __table_args__ = (
        Index("ix_material_classification_version", "classifier_version"),
        Index("ix_material_classification_cat_conf", "category", "confidence"),
    )

    sap_material_number: Mapped[str] = mapped_column(String(40), primary_key=True)
    material_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    item_class: Mapped[str] = mapped_column(String(24))

    description_hash: Mapped[str] = mapped_column(String(64))
    """SHA-256 of the description and MTART the row was classified from. A changed description changes it."""
    normalised_description: Mapped[str | None] = mapped_column(String(500), nullable=True)

    category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    """``None`` for every LOW row: the classifier never forces a category."""
    subcategory: Mapped[str | None] = mapped_column(String(80), nullable=True)
    axes: Mapped[str | None] = mapped_column(String(400), nullable=True)
    """``axis_id=value;axis_id=value`` -- only for HIGH rows."""
    confidence: Mapped[str] = mapped_column(String(8))
    """HIGH, MEDIUM or LOW. This is classification confidence, not OarConfidence."""
    reason: Mapped[str] = mapped_column(String(48))
    evidence: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    component_terms: Mapped[str | None] = mapped_column(String(400), nullable=True)
    tentative_category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    """Where a LOW row leans, for the reviewer. No rule reads it."""
    competing_categories: Mapped[str | None] = mapped_column(String(200), nullable=True)
    unresolved_words: Mapped[str | None] = mapped_column(String(300), nullable=True)
    ambiguous: Mapped[bool] = mapped_column(Boolean, default=False)
    multi_component: Mapped[bool] = mapped_column(Boolean, default=False)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)

    classifier_version: Mapped[str] = mapped_column(String(64))
    classified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    review_status: Mapped[str] = mapped_column(String(16), default=REVIEW_UNREVIEWED, server_default=REVIEW_UNREVIEWED)

    def __repr__(self) -> str:
        return f"<MaterialClassification {self.sap_material_number} {self.category} {self.confidence}>"


class MaterialClassificationRun(Base):
    """One execution of the classification rebuild, successful or not."""

    __tablename__ = "material_classification_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    classifier_version: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    materials_seen: Mapped[int] = mapped_column(Integer, default=0)
    classified: Mapped[int] = mapped_column(Integer, default=0)
    """New, changed or from an older classifier -- the rows (re)written."""
    unchanged: Mapped[int] = mapped_column(Integer, default=0)
    removed: Mapped[int] = mapped_column(Integer, default=0)
    high: Mapped[int] = mapped_column(Integer, default=0)
    medium: Mapped[int] = mapped_column(Integer, default=0)
    low: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    """Materials the classifier raised on. Each is stored as LOW / CLASSIFIER_ERROR -- never with a category."""
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<MaterialClassificationRun {self.id} {self.status} {self.classifier_version}>"
