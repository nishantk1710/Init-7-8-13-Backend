"""What the assistant would have suggested for an OAR reservation raised
without it -- "AI on the day" (2 Dec 2026).

One row per Non-AI OAR reservation item (a NO_PLAN exception). Written once,
by the step that runs after detection (``app.initiatives.i13.non_ai_suggestion``),
and read by the Utilization Ledger and its card: the screens never work it out
per request, because the inputs are rebuilt from the whole movement history.

A row is not recomputed once written, unless the rule it was computed with
(``rule_version``) changes or a backfill is forced: stock and open PO "on the
day" are rebuilt from today's figures less what moved since, and rebuilding
them later, over a longer run of movements, only adds error.

``capture_kind`` says how the day's figures were found: ``Rebuilt`` (today's
figures less later movements). A later nightly baseline would write
``Captured`` into the same table.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, Float, Index, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

CAPTURE_REBUILT = "Rebuilt"

BASIS_CRDAT = "CRDAT"
BASIS_BDTER = "BDTER"
"""No RESB-CRDAT: the requirement date stands in, as for the Non-AI cutoff."""

WINDOW_BDTER = "BDTER"
WINDOW_DEFAULT = "DEFAULT"
"""No requirement date after the raised date: a one-month window."""


class NonAiSuggestionRecord(Base):
    """One Non-AI OAR reservation item, sized as the assistant would have sized it."""

    __tablename__ = "i13_non_ai_suggestion"
    __table_args__ = (
        UniqueConstraint("reservation_number", "reservation_item", name="uq_i13_non_ai_suggestion_key"),
        Index("ix_i13_non_ai_suggestion_material", "material", "plant"),
        Index("ix_i13_non_ai_suggestion_created", "created_on"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # --- the reservation -----------------------------------------------------
    reservation_number: Mapped[str] = mapped_column(String(20))
    reservation_item: Mapped[str] = mapped_column(String(10))
    material: Mapped[str] = mapped_column(String(40))
    plant: Mapped[str] = mapped_column(String(10))
    created_on: Mapped[date] = mapped_column(Date)
    """The day it was raised: RESB-CRDAT, else the requirement date (``created_on_basis``)."""
    created_on_basis: Mapped[str] = mapped_column(String(8))
    requirement_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    reserved_quantity: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    unit: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # --- history and pattern -------------------------------------------------
    history_last_month: Mapped[str] = mapped_column(String(7))
    series_json: Mapped[str] = mapped_column(Text)
    """The 24 months as ``[{"month": "2024-11", "quantity": 3.0}, ...]``, oldest first."""
    average: Mapped[float] = mapped_column(Float)
    issue_months: Mapped[int] = mapped_column(Integer)
    pattern: Mapped[str] = mapped_column(String(16))
    adi: Mapped[float | None] = mapped_column(Float, nullable=True)
    cv2: Mapped[float | None] = mapped_column(Float, nullable=True)

    # --- the window and the sizing (demand_pattern.PatternResult) -------------
    window_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    window_basis: Mapped[str] = mapped_column(String(8))
    service_level: Mapped[float] = mapped_column(Float)
    z: Mapped[float | None] = mapped_column(Float, nullable=True)
    spread: Mapped[float | None] = mapped_column(Float, nullable=True)
    buffer: Mapped[float | None] = mapped_column(Float, nullable=True)
    chance: Mapped[float | None] = mapped_column(Float, nullable=True)
    plan_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    typical_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    largest_month: Mapped[float | None] = mapped_column(Float, nullable=True)
    raw: Mapped[float | None] = mapped_column(Float, nullable=True)
    plan: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ceiling: Mapped[int | None] = mapped_column(Integer, nullable=True)
    capped: Mapped[bool] = mapped_column(Boolean, default=False)
    target: Mapped[float | None] = mapped_column(Float, nullable=True)

    # --- stock and open PO at the start of the day -----------------------------
    stock_on_day: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    open_po_on_day: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    held: Mapped[float] = mapped_column(Float)
    stock_rebuilt_negative: Mapped[bool] = mapped_column(Boolean, default=False)
    stock_type_moves_after: Mapped[bool] = mapped_column(Boolean, default=False)
    workings_json: Mapped[str] = mapped_column(Text)
    """Today's stock, the movements taken back off it, and every PO line with what it counted."""

    # --- the answer ----------------------------------------------------------
    suggested: Mapped[int | None] = mapped_column(Integer, nullable=True)
    advisory: Mapped[bool] = mapped_column(Boolean, default=False)
    counts_saving: Mapped[bool] = mapped_column(Boolean, default=False)
    difference: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    """Reserved less suggested; negative when the assistant would have suggested more."""
    saving_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    price_note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    saving_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(5), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(Text)
    """The working, word for word as ``demand_pattern.suggest`` returns it."""

    # --- audit ---------------------------------------------------------------
    capture_kind: Mapped[str] = mapped_column(String(12), default=CAPTURE_REBUILT)
    rule_version: Mapped[str] = mapped_column(String(40))
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
