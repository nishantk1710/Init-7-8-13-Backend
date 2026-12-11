"""``i13_verdict_preview``: the OAR Verdict, worked out on prod, shown on non-prod.

**Temporary.** The I13 "AI on the day" calculation ran read-only against prod
(``python -m app.initiatives.i13.non_ai_suggestion preview``) and wrote a CSV:
for each Non-AI OAR reservation item raised since 1 Oct 2026, the stock and
open PO on the day it was raised, 24 months of use before it, the assistant's
quantity and the outcome. ``python -m app.initiatives.i13.verdict_preview
load`` puts that file in this table, judging each row (verdict, the quantity
bought new, the saving and why) as it goes. Only the Ledger's Reservations tab
reads it, and only while ``I13_VERDICT_PREVIEW_ENABLED`` is on.

No SAP table is copied: just one row of results per reservation item. To take
it away: switch the setting off (instant), ``... verdict_preview clear`` (the
data), or drop the table (the migration's downgrade).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class VerdictPreviewRow(Base):
    __tablename__ = "i13_verdict_preview"
    __table_args__ = (UniqueConstraint("reservation_number", "reservation_item", name="uq_i13_verdict_preview_item"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reservation_number: Mapped[str] = mapped_column(String(20), index=True)
    reservation_item: Mapped[str] = mapped_column(String(10))
    material: Mapped[str] = mapped_column(String(40), index=True)
    plant: Mapped[str] = mapped_column(String(10), index=True)
    #: RESB-CRDAT: the day everything below is "as of".
    raised_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    required_by: Mapped[date | None] = mapped_column(Date, nullable=True)
    window_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reserved: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    unit: Mapped[str | None] = mapped_column(String(8), nullable=True)
    #: Issued against the reservation by the time of the prod run.
    issued: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    pattern: Mapped[str | None] = mapped_column(String(24), nullable=True)
    #: Unrestricted stock and dependable open PO on the day, after what earlier
    #: reservations of the material raised the same day reserved first.
    stock_on_day: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    open_po_on_day: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    claimed_same_day: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    #: stock_on_day + open_po_on_day (never below 0).
    available: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    #: What the reservation had to have bought new: reserved less available.
    bought_new: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    #: The assistant's quantity that day (already net of stock and open PO).
    suggested: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    #: AI lower / Same / AI higher / Guide only / Not enough history / No suggestion.
    outcome: Mapped[str] = mapped_column(String(24), index=True)
    #: We disagree / No concern / Guide only / Not enough to tell.
    verdict: Mapped[str] = mapped_column(String(24), index=True)
    saving_qty: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    saving_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    #: One sentence: why there is (or is not) a saving, with the numbers.
    saving_reason: Mapped[str] = mapped_column(Text)
    #: How the assistant worked its quantity out, word for word.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_file: Mapped[str] = mapped_column(String(200))
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
