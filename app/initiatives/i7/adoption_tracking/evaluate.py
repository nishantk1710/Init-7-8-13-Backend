"""Has SAP adopted an approved recommendation? Decided from SAP's CURRENT values -- pure functions, no database.

Three flows, each compared field by field against SAP's current MARC values (MATNR + WERKS):

* **Stock item** -- reorder point (MINBE) and max stock (MABST).
* **OAR to Stock item** -- the same two, and the MRP type (DISMM) must be one of the configured Min-Max types
  (``VB``/``VM``); values changed without that conversion do not count.
* **Stock item to OAR** -- only the MRP type: it must become one of the OAR types (``ND``/``PD``). SAP may keep the
  old reorder point and max stock, so they are not checked.

Safety stock (EISBE) is never part of it: it is not recommended.

Per quantity field, judged by DIRECTION from the baseline (what SAP held when the recommendation was generated):

* **exact** -- SAP holds the approved value.
* **toward** -- not exact, but SAP's value has moved from the baseline in the direction the recommendation asked for.
  An increase from 5 to 10 that SAP takes to 6 is toward; so is a decrease from 10 to 5 that SAP takes to 8. A move
  past the approved value (an increase to 12) is in the recommended direction too, so it is toward, not exact. No
  move, or a move the other way, is neither. There is no tolerance band: how far SAP moved does not matter, only
  which way.
* A field with no baseline has no direction, so only exact counts. A field whose approved value equals its baseline
  was not asked to move, so it is only ever exact or not.

Outcome:

* **ADOPTED** -- every field exact (a field that already held the approved value at generation counts as exact).
* **PARTIALLY_ADOPTED** -- not every field exact, but at least one field toward, or exact AND changed from the
  baseline. A field that already matched before and nothing else changed is not a partial adoption.
* **NOT_ADOPTED** -- otherwise (for OAR to Stock item, also whenever the MRP type is not a Min-Max type).
* **UNKNOWN** -- SAP has no MARC row for the material-plant: never read as Not adopted.
* ``already_satisfied`` -- the BASELINE already met the approved targets: no SAP change was needed. Reported as
  ADOPTED with that flag, so the existing status values stay as they are.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

ADOPTED = "ADOPTED"
PARTIALLY_ADOPTED = "PARTIALLY_ADOPTED"
NOT_ADOPTED = "NOT_ADOPTED"
UNKNOWN = "UNKNOWN"

STOCK_ITEM = "STOCK_ITEM"
OAR_TO_STOCK = "OAR_TO_STOCK"
STOCK_TO_OAR = "STOCK_TO_OAR"

RANK = {ADOPTED: 3, PARTIALLY_ADOPTED: 2, NOT_ADOPTED: 1, UNKNOWN: 0}
"""Which status is better, for keeping the best one seen in a window."""


@dataclass(frozen=True)
class SapValues:
    """MRP type, reorder point and max stock of one material-plant."""

    rop: Decimal | None = None
    max_stock: Decimal | None = None
    mrp_type: str | None = None


@dataclass(frozen=True)
class FieldCheck:
    """One field of one check."""

    key: str
    """``reorder_point``, ``maximum_stock`` or ``mrp_type``."""
    label: str
    approved: str
    """The target as text: ``10``, or ``VB / VM`` for an MRP type."""
    baseline: str | None
    current: str | None
    exact: bool
    toward: bool = False
    """Not exact, but moved from the baseline in the direction the recommendation asked for."""
    changed: bool = False
    """Different from the baseline."""
    direction: str | None = None
    """``up`` / ``down`` -- which way the recommendation asked this field to move from the baseline; ``None`` for no
    move asked, no baseline, or an MRP type."""

    @property
    def qualifies(self) -> bool:
        return self.exact or self.toward


@dataclass(frozen=True)
class Observation:
    """What one reading of SAP says."""

    status: str
    fields: tuple[FieldCheck, ...] = ()
    already_satisfied: bool = False
    detail: str = ""

    @property
    def matched(self) -> tuple[str, ...]:
        return tuple(f.key for f in self.fields if f.exact)

    @property
    def mismatched(self) -> tuple[str, ...]:
        return tuple(f.key for f in self.fields if not f.exact)


def direction(baseline: Decimal | None, approved: Decimal) -> str | None:
    """Which way the recommendation asks a quantity to move: ``up``, ``down``, or ``None`` (no move, or no baseline
    to move from)."""
    if baseline is None or approved == baseline:
        return None
    return "up" if approved > baseline else "down"


def moved_toward(baseline: Decimal | None, approved: Decimal, current: Decimal | None) -> bool:
    """SAP's value moved from the baseline in the recommended direction (exact or not)."""
    way = direction(baseline, approved)
    if way is None or current is None:
        return False
    return current > baseline if way == "up" else current < baseline


def _number(value: Decimal | None) -> str | None:
    return None if value is None else format(Decimal(value).normalize(), "f")


def _quantity_check(key: str, label: str, approved: Decimal, baseline: Decimal | None, current: Decimal | None) -> FieldCheck:
    exact = current is not None and current == approved
    changed = current != baseline
    toward = (not exact) and moved_toward(baseline, approved, current)
    return FieldCheck(
        key=key, label=label, approved=_number(approved), baseline=_number(baseline), current=_number(current),
        exact=exact, toward=toward, changed=changed, direction=direction(baseline, approved),
    )


def _mrp_check(targets: frozenset[str], baseline: str | None, current: str | None) -> FieldCheck:
    current_code = (current or "").strip().upper() or None
    baseline_code = (baseline or "").strip().upper() or None
    return FieldCheck(
        key="mrp_type", label="MRP type", approved=" / ".join(sorted(targets)), baseline=baseline_code,
        current=current_code, exact=current_code in targets, changed=current_code != baseline_code,
    )


def _line(f: FieldCheck) -> str:
    now = f.current if f.current is not None else "not set"
    if f.baseline is not None and f.changed:
        text = f"{f.label}: {f.baseline} → {now} in SAP"
    else:
        text = f"{f.label}: {now} in SAP" + (", unchanged" if f.baseline is not None else "")
    if f.exact:
        return text + ", as approved."
    if f.toward:
        way = "an increase" if f.direction == "up" else "a decrease"
        return text + f": {way}, as recommended, but {f.approved} was approved."
    return text + f", but {f.approved} was approved."


def _detail(fields: tuple[FieldCheck, ...]) -> str:
    return "\n".join(_line(f) for f in fields)


def evaluate_parameters(
    *,
    approved: SapValues,
    baseline: SapValues,
    current: SapValues | None,
    min_max_types: frozenset[str] | None = None,
) -> Observation:
    """Stock item (``min_max_types`` is ``None``) and OAR to Stock item (the configured Min-Max MRP types).

    ``approved`` holds the approved reorder point and max stock; a field with no approved value is not checked.
    """
    targets = [
        (key, label, value, getattr(baseline, attr), attr)
        for key, label, value, attr in (
            ("reorder_point", "Reorder point", approved.rop, "rop"),
            ("maximum_stock", "Max stock", approved.max_stock, "max_stock"),
        )
        if value is not None
    ]
    if not targets:
        return Observation(UNKNOWN, detail="No approved reorder point or max stock to compare.")

    def build(values: SapValues | None) -> tuple[FieldCheck, ...]:
        checks = []
        if min_max_types is not None:
            checks.append(_mrp_check(min_max_types, baseline.mrp_type, values.mrp_type if values else None))
        for key, label, value, base, attr in targets:
            checks.append(_quantity_check(key, label, value, base, getattr(values, attr) if values else None))
        return tuple(checks)

    # No change needed: SAP already held every approved value when the recommendation was generated.
    at_baseline = build(baseline)
    if all(f.exact for f in at_baseline):
        return Observation(
            ADOPTED, at_baseline, already_satisfied=True,
            detail="No SAP change was needed: SAP already held the approved values when the recommendation was made.",
        )

    if current is None:
        return Observation(UNKNOWN, detail="SAP has no MARC row for this material-plant.")

    fields = build(current)
    detail = _detail(fields)
    if min_max_types is not None and not fields[0].exact:
        # A conversion is adopted only once the MRP type is Min-Max; values changed without it do not count.
        return Observation(NOT_ADOPTED, fields, detail=detail)
    quantities = [f for f in fields if f.key != "mrp_type"]
    if all(f.exact for f in fields):
        return Observation(ADOPTED, fields, detail=detail)
    if any(f.qualifies and f.changed for f in quantities):
        return Observation(PARTIALLY_ADOPTED, fields, detail=detail)
    return Observation(NOT_ADOPTED, fields, detail=detail)


def evaluate_stock_to_oar(*, oar_types: frozenset[str], baseline_mrp_type: str | None, current: SapValues | None) -> Observation:
    """Stock item to OAR: adopted once SAP's MRP type is one of the OAR types. ROP and max stock are not checked --
    SAP may keep them after the conversion."""
    if _mrp_check(oar_types, None, baseline_mrp_type).exact:
        check = _mrp_check(oar_types, baseline_mrp_type, baseline_mrp_type)
        return Observation(
            ADOPTED, (check,), already_satisfied=True,
            detail="No SAP change was needed: the material was already on OAR ordering.",
        )
    if current is None:
        return Observation(UNKNOWN, detail="SAP has no MARC row for this material-plant.")
    check = _mrp_check(oar_types, baseline_mrp_type, current.mrp_type)
    return Observation(ADOPTED if check.exact else NOT_ADOPTED, (check,), detail=_line(check))


def better(current_best: str | None, observed: str) -> str:
    """The better of two statuses (``ADOPTED`` > ``PARTIALLY_ADOPTED`` > ``NOT_ADOPTED`` > ``UNKNOWN``)."""
    if current_best is None:
        return observed
    return observed if RANK[observed] > RANK.get(current_best, 0) else current_best
