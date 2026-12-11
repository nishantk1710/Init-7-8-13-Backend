"""What the shelf held when a requisition line was raised, and what we made of it.

One row per 80-series requisition line raised on or after the cutover
(``I8_ASSISTANT_VERDICT_CUTOVER``, 1-Dec-2026). Written by
:mod:`app.initiatives.i8.assistant_verdict.runner` and read by the register,
which never works it out per request.

Why a table and not a snapshot field
------------------------------------
A verdict is a claim about a decision somebody made. The register's snapshot is
rebuilt whole every few hours and its inputs move underneath it: stock changes
with every goods movement. Recomputing a verdict on each build would let it
change silently -- "we disagree" on Monday, nothing on Tuesday, because a
pallet arrived in between. So the state is written down ONCE, when the line is
first seen, and never recomputed unless ``rule_version`` changes.

That is also the whole reason the historical half was dropped. Rebuilding a
past day from today's figures works (measured 8-Dec-2026: 98% of 2026 lines,
93% of 2025, decaying to 47% by 2018) but it is an inference, and a verdict
rests better on a record.

Two moments, not one
--------------------
``captured_at`` is when the shelf was read: within the hour of the line being
raised, because the OData delta re-reads stock for every material whose
movements moved (``app/ingest/manifest.py``).

``judged_at`` is when the rules ran, and it is LATER for a repair. Only
:data:`~app.initiatives.i8.assistant_verdict.rules.DEARER_THAN_NEW` needs a
price, the price lives on the purchase order, and the order comes after the
requisition -- so a repair waits for it (ruled 8-Dec-2026: complete rather than
quick). A new purchase has no price-dependent rule and is judged at once.

A line still waiting carries ``status`` ``AWAITING_PRICE`` and shows as
``Non-AI`` on the register, which is true of it: it did not go through the
assistant and does not have a verdict yet.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

#: How the day's figures were found.
CAPTURE_CAPTURED = "Captured"
"""Nothing has moved since the line's day, so today's balance IS that day's
and nothing had to be undone.

NOT "read within the hour", which is what this said until 9-Dec-2026 and was
never what the code did. It is decided by whether any movement was posted on
or after the line's day, so a month-old line on a dormant part reads
``Captured`` and a repair captured the same hour can read ``Rebuilt``."""
CAPTURE_REBUILT = "Rebuilt"
"""Today's figures less the movements posted on or after the line's day.

Common on repairs: the 541 posts the same day on 2,701 of 2,985 lines, so
there is almost always something to undo. Marked so a calculation is never
mistaken for a reading."""

#: Which date put the line on its day.
BASIS_CRDAT = "RESB_CRDAT"
"""The repair order's creation date: the day the faulty unit was booked out,
which is when the decision was actually taken."""
BASIS_BADAT = "EBAN_BADAT"
"""The requisition date. The only date a new purchase has."""

#: Waiting for the purchase order to bring a price (repairs only).
STATUS_AWAITING_PRICE = "AWAITING_PRICE"
STATUS_JUDGED = "JUDGED"


class AssistantVerdictRecord(Base):
    """One requisition line: the shelf as it stood, and the verdict on it."""

    __tablename__ = "i8_assistant_verdict"
    __table_args__ = (
        UniqueConstraint("requisition", "requisition_item", name="uq_i8_assistant_verdict_key"),
        Index("ix_i8_assistant_verdict_material", "material", "plant"),
        Index("ix_i8_assistant_verdict_status", "status"),
        Index("ix_i8_assistant_verdict_raised", "raised_on"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # --- which line -------------------------------------------------------
    requisition: Mapped[str] = mapped_column(String(10))
    requisition_item: Mapped[str] = mapped_column(String(5))
    material: Mapped[str] = mapped_column(String(18))
    plant: Mapped[str | None] = mapped_column(String(4), nullable=True)
    line_type: Mapped[str] = mapped_column(String(16))
    """REPAIR or NEW_PURCHASE, as the register means them."""

    raised_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    raised_on_basis: Mapped[str] = mapped_column(String(16))
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)

    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """The assistant session named in RESB-SGTXT, checksum-valid. Null on every
    row written so far: nobody has raised a repair through the assistant."""

    # --- the shelf, as at the day ----------------------------------------
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    capture_kind: Mapped[str] = mapped_column(String(16))

    stock_on_day: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    stock_is_floor: Mapped[bool] = mapped_column(Boolean, default=False)
    stock_condition_unknown: Mapped[bool] = mapped_column(Boolean, default=False)
    stock_type_move_after: Mapped[bool] = mapped_column(Boolean, default=False)
    reorder_point: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    """MARC-MINBE, and only where it is maintained. A zero means the part does
    not use a reorder point -- on this data 295 of 3,256 rows have one, all on a
    reorder-point MRP type -- so zero is stored as null, not as a level."""

    open_po_on_day: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    """Supply that could be relied on: ordered, undelivered, not past its date."""
    open_po_lines: Mapped[int] = mapped_column(Integer, default=0)
    open_po_all: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    """Everything still open, late and undated included. Kept for the working;
    no rule reads it."""
    po_dating_known: Mapped[bool] = mapped_column(Boolean, default=True)

    # --- the verdict ------------------------------------------------------
    status: Mapped[str] = mapped_column(String(20), default=STATUS_AWAITING_PRICE)
    judged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    outcome: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(400), nullable=True)
    rule_codes: Mapped[str | None] = mapped_column(String(200), nullable=True)
    """The rules that fired, pipe-separated, so the register can filter on one
    without opening the findings."""
    findings_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Headline, detail and evidence per finding -- what the line's own page
    shows. Text: evidence lists get long."""

    line_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    new_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    price_checked: Mapped[bool] = mapped_column(Boolean, default=False)
    """False where the verdict ran without a price -- a repair whose order never
    arrived. The page says so rather than implying the check passed."""

    rule_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """Bumped when the rules change, so stored rows are judged again rather
    than quietly disagreeing with the code that produced them."""
