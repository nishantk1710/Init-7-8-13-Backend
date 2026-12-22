"""A material's open PO lines and when each is expected, for the request screen.

User review, Dec 2026: the requester sees the open PO quantity as one figure
and cannot tell when it arrives. The OAR request preview now lists every open
PO line -- number, item, quantity still to come, and the expected date.

Which lines, and how much is open
---------------------------------
The same lines and quantity as the open PO figure beside them (WATCH's
``_open_po_quantity_by_material_plant``): a PO line still open by the shared
rule (``app.initiatives.i13.po_lines``: not closed, deleted, blocked, or a
contract), and open for ordered less received. Read from the served I13
snapshot -- its legacy ledger already carries each line's procurement status
under that rule, and ``ordered_quantities_for`` the EKPO quantity -- so the
preview never queries the n_* views, which on the production extract run for
minutes.

Expected date
-------------
EKET-EINDT from :mod:`app.initiatives.i13.expected_delivery`: the earliest
schedule line not yet delivered. ``None`` until that background load lands,
or for a line with no schedule line.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.core.logging import get_logger
from app.initiatives.i13 import expected_delivery

logger = get_logger(__name__)

#: The legacy ledger's statuses for a PO line something can still arrive on.
_OPEN = frozenset({"OPEN", "PARTIALLY_RECEIVED"})


@dataclass(frozen=True)
class OpenPoLine:
    po_number: str
    po_item: str
    open_quantity: Decimal
    expected_date: date | None


def _status(entry: Any) -> str:
    status = getattr(entry, "procurement_status", None)
    return str(getattr(status, "value", status) or "")


def _entries(snapshot: Any, material: str, plant: str) -> list[Any]:
    """The material's legacy-ledger lines: a method on the SQL store, a tuple
    on the in-memory snapshot."""
    ledger = getattr(snapshot, "legacy_ledger", None)
    if callable(ledger):
        rows, _ = ledger(material=material, plant=plant, oar_only=False)
        return list(rows)
    return [e for e in (ledger or ()) if e.material == material and e.plant == plant]


def open_po_lines(snapshot: Any, material: str, plant: str) -> list[OpenPoLine]:
    """Every open PO line for one material at one plant, earliest expected
    first (lines with no date last). Empty when there are none, or when the
    snapshot cannot say -- never raises: the list is information, not a gate."""
    try:
        candidates: dict[tuple[str, str], Any] = {}
        for entry in _entries(snapshot, material, plant):
            if entry.po_number and entry.po_item and _status(entry) in _OPEN:
                candidates.setdefault((entry.po_number, entry.po_item), entry)
        if not candidates:
            return []
        ordered = snapshot.ordered_quantities_for(candidates.keys())
        dates = expected_delivery.expected_dates(candidates.keys())
        lines: list[OpenPoLine] = []
        for key, entry in candidates.items():
            if key not in ordered:
                continue
            open_quantity = Decimal(ordered[key]) - Decimal(entry.received_quantity or 0)
            if open_quantity > 0:
                lines.append(OpenPoLine(key[0], key[1], open_quantity, dates.get(key)))
    except Exception:  # noqa: BLE001 -- the preview still answers without the list
        logger.exception("Open PO lines for %s at %s could not be read", material, plant)
        return []
    return sorted(lines, key=lambda line: (line.expected_date is None, line.expected_date or date.max, line.po_number, line.po_item))


__all__ = ["OpenPoLine", "open_po_lines"]
