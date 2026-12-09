"""The reads behind a verdict: five passes, each over the 80-series only.

Deliberately NOT part of the register's build. The register holds its lines in
a snapshot rebuilt whole every time; a verdict is a claim about a decision
somebody took, and a claim that quietly changes every rebuild because a pallet
moved is worse than no claim. So this reads its own inputs, and the preview
runner writes the answers out rather than folding them into the snapshot.

Five passes, because each has a different grain and joining them in SQL Server
costs more than looping in Python over a few thousand parts:

1. the requisition lines being judged (``v_eban``, with their reservation and
   their PO line),
2. today's stock, total and by condition (``v_mard``, ``v_mchb``),
3. every plant-level movement on an 80-series part (``v_mseg``),
4. every PO line of those parts and its goods receipts (``v_ekpo``, ``v_ekko``,
   ``v_ekbe``),
5. the reorder point and the new price (``v_marc``, ``v_mbew``).

The one subtlety worth stating twice
------------------------------------
Pass 3 excludes every row carrying a special-stock indicator. A 541 dispatch
posts two rows -- plant side (SHKZG H, no SOBKZ) and vendor side (SHKZG S,
SOBKZ O) -- and only the plant side moves what is on the shelf. Keeping both
nets every dispatch to zero and the rewind stops seeing repairs leave at all.
Measured on this extract: 3,831 rows each side, on 80-series parts alone.

What cannot be rebuilt, and is reported rather than guessed
-----------------------------------------------------------
**Condition.** MCHB carries it as the batch (NEW / REFURBISHD / DAMAGED) but
MSEG carries no valuation type, so a past day's stock can only be rebuilt in
total, never split by condition. On this extract that costs little -- 6 damaged
units against 1,110 usable across the whole series -- but a part with damaged
stock today is reported as such, and :mod:`.rules` declines to judge it rather
than counting damaged units as if they were serviceable.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.initiatives.i8.assistant_verdict.asof import PoLine, PoState, StockMove, line_created_on
from app.initiatives.i8.config import I8Settings, get_i8_settings
from app.initiatives.i8.material_number import is_eighty_series

ZERO = Decimal("0")

Part = tuple[str, str]


# --- 1. the lines being judged ---------------------------------------------

#: Every undeleted 80-series requisition line, with the repair order that
#: raised it (543) and the PO line it became. LEFT JOINs throughout: a line
#: with no reservation and no PO is still a line we must judge.
#:
#: The reservation join collapses in SQL (one repair order per PR item, lowest
#: reservation winning as it does in :mod:`app.initiatives.i8.requisitions`).
#: The PO join deliberately does NOT: a requisition item can be split across
#: several PO lines -- 368 of them on the 2-Dec-2026 export -- and collapsing it
#: here with ``outer apply`` correlates a subquery over 817k EKPO rows per
#: requisition and takes longer than the entire rest of the run. The duplicates
#: are dropped in :func:`load_inputs` instead, which costs nothing. They have
#: to be dropped somewhere: a register line judged twice is a line counted
#: twice in every figure below it, which is what the first run did.
_LINES_SQL = """
select
    b.banfn, b.bnfpo, b.matnr, b.werks, b.bsart, b.badat, b.lfdat, b.menge,
    b.ebeln as b_ebeln, b.ebelp as b_ebelp, b.afnam,
    r.rsnum, r.crdat as res_crdat, r.sgtxt as res_sgtxt,
    p.ebeln as p_ebeln, p.ebelp as p_ebelp, p.netpr, p.peinh, p.elikz, p.loekz as p_loekz
from v_eban b
left join (
    select banfn, bnfpo, min(rsnum) as rsnum, min(crdat) as crdat, min(sgtxt) as sgtxt
    from v_resb
    where bwart = :repair_movement and coalesce(xloek, '') = ''
    group by banfn, bnfpo
) r on r.banfn = b.banfn and r.bnfpo = b.bnfpo
left join v_ekpo p on p.banfn = b.banfn and p.bnfpo = b.bnfpo
where b.matnr like '80%'
  and coalesce(b.loekz, '') = ''
"""


# --- 2. today's stock -------------------------------------------------------

_STOCK_SQL = """
select matnr, werks, sum(labst) as labst
from v_mard
where matnr like '80%'
group by matnr, werks
"""

_CONDITION_SQL = """
select matnr, werks, charg, sum(clabs) as qty
from v_mchb
where matnr like '80%'
group by matnr, werks, charg
"""


# --- 3. the movements to rewind --------------------------------------------

#: Plant-level only: special stock is excluded (see the module docstring).
#: ``menge`` is unsigned in SAP and the direction lives in SHKZG, so it is
#: signed here once rather than at every call site.
_MOVES_SQL = """
select matnr, werks, bwart, budat,
       case when shkzg = 'S' then menge else -menge end as qty
from v_mseg
where matnr like '80%'
  and coalesce(sobkz, '') = ''
  and budat is not null
  and menge is not null
  and shkzg in ('S', 'H')
"""


# --- 4. supply and what arrived against it ---------------------------------

_PO_LINES_SQL = """
select
    p.ebeln, p.ebelp, p.matnr, p.werks, p.menge, p.elikz, p.loekz, p.erdat,
    k.aedat as k_aedat, k.bsart as k_bsart,
    b.badat as b_badat
from v_ekpo p
left join v_ekko k on k.ebeln = p.ebeln
left join v_eban b on b.banfn = p.banfn and b.bnfpo = p.bnfpo
where p.matnr like '80%'
"""

#: Receipts against a PO line. 101 in, 102 back out, 122 returned to the
#: vendor, 123 that return reversed -- the same four the register nets.
_RECEIPTS_SQL = """
select ebeln, ebelp, budat,
       sum(case when bwart in (:receipt, :return_reversal) then menge else -menge end) as qty
from v_mseg
where matnr like '80%'
  and ebeln is not null
  and budat is not null
  and bwart in (:receipt, :receipt_reversal, :return_to_vendor, :return_reversal)
group by ebeln, ebelp, budat
"""


# --- 5. planning parameters and price --------------------------------------

#: The date the vendor promised, per PO line: the earliest schedule line. A
#: line with no EKET row has no date agreed, which is not the same as late --
#: :data:`.rules.REPAIR_DUE_BACK` declines to fire on one rather than guessing.
_EKET_SQL = """
select ebeln, ebelp, min(eindt) as eindt
from v_eket
where eindt is not null
group by ebeln, ebelp
"""

#: Only a reorder point that is actually maintained. MINBE is 0 on a part that
#: does not use one, and zero read as a real level makes the guard in
#: :data:`.rules.STOCK_COVERED` vacuous -- "could issue it and stay at or above
#: 0" is true of every part with anything on the shelf, which is how that rule
#: fired 271 times before this filter.
#:
#: The MRP type settles it beyond doubt on the 2-Dec-2026 export: of 3,256
#: 80-series MARC rows, every one of the 295 with a positive MINBE is a
#: reorder-point type (VM 282, V1 9, VB 4) and not one PD (2,637) or ND (323)
#: row has one. So a zero is the absence of a reorder point, never a level of
#: zero -- and on a PD part MRP decides against forecast demand, which is not
#: something to second-guess from a stock balance.
_MARC_SQL = """
select matnr, werks, minbe from v_marc where matnr like '80%' and minbe > 0
"""

#: MBEW is keyed by valuation area, which is the plant here. The R1.00
#: placeholder is dropped at this boundary so no rule can ever see it.
#:
#: **The NEW row, where the part is split valuated** (9-Dec-2026). 2,525 of
#: 2,703 80-series parts carry more than one price -- NEW, REFURBISHD, and a
#: blank aggregate row -- and this query used to take whichever one the server
#: returned last. On material 8000000028 that is R195,681 (NEW) or R1,675,550
#: (REFURBISHD), so the same repair could be questioned one day and cleared
#: the next.
#:
#: Picking the lowest would be worse than arbitrary: on 8000002966 the repair
#: cost R1,275,249 against R2,436,421 new, which is cheaper than new and
#: nothing to query -- but against the REFURBISHD row it would have invented a
#: R715,646 "saving".
#:
#: NEW is the right row because of what the rule asks. The alternative to
#: repairing a unit is buying a new one; the refurbished valuation is what the
#: unit is worth AFTER the repair, not what you would have paid instead.
#:
#: Same rule as :mod:`app.initiatives.i8.new_item_price`, which the register's
#: New Item Price column already uses -- the two were disagreeing about what a
#: new one costs. A split part with no NEW row is left out rather than guessed
#: at, exactly as that module's ``NO_NEW_VALUATION`` does.
_MBEW_SQL = """
with rows_per_part as (
    select matnr, bwkey, count(*) as n
    from v_mbew where matnr like '80%' group by matnr, bwkey
)
select m.matnr, m.bwkey, m.verpr, m.peinh
from v_mbew m
join rows_per_part r on r.matnr = m.matnr and r.bwkey = m.bwkey
where m.matnr like '80%' and m.verpr is not null and m.verpr > 1
  and ( (r.n > 1 and upper(coalesce(m.bwtar, '')) = :new_valuation)
     or (r.n = 1 and coalesce(m.bwtar, '') = '') )
"""


@dataclass
class VerdictInputs:
    """Everything the rules need, indexed by part."""

    lines: list[Mapping] = field(default_factory=list)
    stock: dict[Part, Decimal] = field(default_factory=dict)
    usable: dict[Part, Decimal] = field(default_factory=dict)
    damaged: dict[Part, Decimal] = field(default_factory=dict)
    condition_known: set[Part] = field(default_factory=set)
    moves: dict[Part, list[StockMove]] = field(default_factory=lambda: defaultdict(list))
    po_lines: dict[Part, list[PoLine]] = field(default_factory=lambda: defaultdict(list))
    po_index: dict[tuple[str, str], PoLine] = field(default_factory=dict)
    """The same lines by (PO, item), so a requisition can find the one it became."""
    first_receipt: dict[tuple[str, str], date] = field(default_factory=dict)
    """When something first arrived against a PO line -- the only answer SAP
    gives to "was this line still open back then", since it records that a line
    is closed but never when it closed."""
    promised: dict[tuple[str, str], date] = field(default_factory=dict)
    reorder_point: dict[Part, Decimal] = field(default_factory=dict)
    new_price: dict[Part, Decimal] = field(default_factory=dict)


def _part(matnr: str | None, werks: str | None) -> Part:
    return ((matnr or "").strip(), (werks or "").strip())


def _dec(value) -> Decimal:
    if value is None:
        return ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _po_order(row: Mapping) -> tuple[str, str]:
    """Sort key picking one PO line out of a split requisition item. A line
    with no PO sorts last, so a row carrying an order always beats one that
    does not."""
    ebeln = (row["p_ebeln"] or "").strip()
    return (ebeln or "￿", (row["p_ebelp"] or "").strip())


def _po_state(row: Mapping, cfg: I8Settings) -> PoState:
    """A contract or RFQ was never supply; a completed or deleted line is not
    supply any more. Everything else is open and counts."""
    bsart = (row["k_bsart"] or "").strip().upper()
    if bsart in cfg.non_order_doc_type_set:
        return PoState.NOT_AN_ORDER
    if _dec(row["menge"]) <= 0:
        return PoState.NOT_AN_ORDER
    if (row["elikz"] or "").strip().upper() == "X" or (row["loekz"] or "").strip():
        return PoState.CLOSED
    return PoState.OPEN


def load_inputs(db: Session, cfg: I8Settings | None = None) -> VerdictInputs:
    """Five passes, 80-series only. Read-only: nothing here writes."""
    cfg = cfg or get_i8_settings()
    out = VerdictInputs()

    rows = db.execute(
        text(_LINES_SQL), {"repair_movement": cfg.repair_reservation_movement_type}
    ).mappings()
    # One row per requisition line. Where the item was split across PO lines
    # the earliest is kept, because it is the one that answered the request;
    # the others still count as supply, through _PO_LINES_SQL, which reads
    # every PO line of the part regardless of which requisition raised it.
    first: dict[tuple[str, str], Mapping] = {}
    for r in rows:
        if not is_eighty_series(r["matnr"], cfg):
            continue
        key = ((r["banfn"] or "").strip(), (r["bnfpo"] or "").strip())
        held = first.get(key)
        if held is None or _po_order(r) < _po_order(held):
            first[key] = r
    out.lines = list(first.values())

    for r in db.execute(text(_STOCK_SQL)).mappings():
        if is_eighty_series(r["matnr"], cfg):
            out.stock[_part(r["matnr"], r["werks"])] = _dec(r["labst"])

    usable_conditions = frozenset(cfg.usable_stock_condition_list)
    damaged_conditions = frozenset(cfg.damaged_stock_condition_list)
    for r in db.execute(text(_CONDITION_SQL)).mappings():
        if not is_eighty_series(r["matnr"], cfg):
            continue
        part = _part(r["matnr"], r["werks"])
        condition = (r["charg"] or "").strip().upper()
        qty = _dec(r["qty"])
        out.condition_known.add(part)
        if condition in usable_conditions:
            out.usable[part] = out.usable.get(part, ZERO) + qty
        elif condition in damaged_conditions:
            out.damaged[part] = out.damaged.get(part, ZERO) + qty

    for r in db.execute(text(_MOVES_SQL)).mappings():
        if not is_eighty_series(r["matnr"], cfg):
            continue
        out.moves[_part(r["matnr"], r["werks"])].append(
            StockMove(posted=r["budat"], quantity=_dec(r["qty"]), movement_type=(r["bwart"] or "").strip())
        )

    receipts: dict[tuple[str, str], list[tuple[date, Decimal]]] = defaultdict(list)
    for r in db.execute(
        text(_RECEIPTS_SQL),
        {
            "receipt": cfg.receipt_movement_type,
            "receipt_reversal": cfg.receipt_reversal_movement_type,
            "return_to_vendor": cfg.return_to_vendor_movement_type,
            "return_reversal": cfg.return_to_vendor_reversal_movement_type,
        },
    ).mappings():
        receipts[((r["ebeln"] or "").strip(), (r["ebelp"] or "").strip())].append(
            (r["budat"], _dec(r["qty"]))
        )

    for key, arrivals in receipts.items():
        landed = [posted for posted, qty in arrivals if qty > 0]
        if landed:
            out.first_receipt[key] = min(landed)

    # Promised dates first: a PO line is built with its own, so the rules never
    # have to look one up separately.
    for r in db.execute(text(_EKET_SQL)).mappings():
        out.promised[((r["ebeln"] or "").strip(), (r["ebelp"] or "").strip())] = r["eindt"]

    for r in db.execute(text(_PO_LINES_SQL)).mappings():
        if not is_eighty_series(r["matnr"], cfg):
            continue
        key = ((r["ebeln"] or "").strip(), (r["ebelp"] or "").strip())
        line = PoLine(
            po_number=key[0],
            po_item=key[1],
            created_on=line_created_on(r["erdat"], r["k_aedat"], r["b_badat"]),
            ordered=_dec(r["menge"]),
            state=_po_state(r, cfg),
            receipts=receipts.get(key, []),
            promised=out.promised.get(key),
        )
        out.po_lines[_part(r["matnr"], r["werks"])].append(line)
        out.po_index[key] = line

    for r in db.execute(text(_MARC_SQL)).mappings():
        if is_eighty_series(r["matnr"], cfg) and r["minbe"] is not None:
            out.reorder_point[_part(r["matnr"], r["werks"])] = _dec(r["minbe"])

    for r in db.execute(
        text(_MBEW_SQL), {"new_valuation": cfg.new_item_valuation_type.upper()}
    ).mappings():
        if not is_eighty_series(r["matnr"], cfg):
            continue
        peinh = _dec(r["peinh"])
        if peinh <= 0:
            continue
        out.new_price[_part(r["matnr"], r["bwkey"])] = _dec(r["verpr"]) / peinh

    return out
