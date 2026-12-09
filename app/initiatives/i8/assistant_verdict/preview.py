"""Judge every 80-series requisition line and write the answers to a CSV.

READ-ONLY. Nothing is written to the database, no table is needed and no
migration has to be applied, so this runs against local, nonprod or prod
unchanged. Borrowed from I13's ``non_ai_suggestion/preview.py``, for the reason
that made it worth borrowing: the rules in :mod:`.rules` are guesses until
somebody counts how often each one fires, and a rule that fires on most of the
register is noise however well argued.

The CSV carries one column PER RULE rather than only the final outcome. That
is the whole point: "we would question 1,900 of 2,497" and "we would question
40" call for different products, and the per-rule columns say which rule is
responsible.

    python -m app.initiatives.i8.assistant_verdict preview --out verdicts.csv
"""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy.orm import Session

from app.initiatives.i8.assistant_verdict.asof import (
    dependable_po_as_of,
    open_po_as_of,
)
from app.initiatives.i8.assistant_verdict.rules import (
    CANNOT_TELL,
    LineFacts,
    OUTCOMES,
    PeerLine,
    RULE_CODES,
    judge,
)
from app.initiatives.i8.assistant_verdict.sources import VerdictInputs, load_inputs
from app.initiatives.i8.config import I8Settings, get_i8_settings
from app.initiatives.i8.register import NEW_PURCHASE, REPAIR
from app.initiatives.i13.session_link import session_ids_in

ZERO = Decimal("0")

#: ``RESB-CRDAT`` dates a repair by the day the faulty unit was booked out,
#: which is the day the decision was actually taken. ``EBAN-BADAT`` is the day
#: the requisition was typed -- the same day or a little later, and the only
#: date a new purchase has at all.
BASIS_CRDAT = "RESB_CRDAT"
BASIS_BADAT = "EBAN_BADAT"

COLUMNS = [
    "key", "line_type", "material", "plant", "day", "day_basis", "quantity",
    "session_id", "outcome", "reason", "rules",
    "stock_today", "usable_today", "damaged_today", "stock_on_day",
    "stock_is_floor", "stock_condition_unknown", "stock_type_move_after", "reorder_point",
    "open_po_on_day", "open_po_lines", "open_po_all", "po_dating_known",
    "line_value", "new_price", "peers",
]


@dataclass(frozen=True)
class Totals:
    rows: int
    outcomes: Counter
    rules: Counter
    by_type: Counter
    cannot_tell_reasons: Counter
    by_year: Counter
    """``(year of the day, outcome)``. The question this answers is the one
    that decides whether any of this can ship: the rewind necessarily fails
    once it runs out of movements, so if it fails only on old lines the
    register can judge the recent ones and say so about the rest."""


def _line_type(row, cfg: I8Settings) -> str:
    return REPAIR if (row["bsart"] or "").strip() == cfg.repair_pr_doc_type else NEW_PURCHASE


def _key(row) -> str:
    return f"PR-{row['banfn']}-{row['bnfpo']}"


def _session(text: str | None) -> str | None:
    """A checksum-valid assistant session named in the repair order's text.

    The checksum matters: without it a mistyped id is indistinguishable from
    never having used the assistant, and the person who did everything right
    gets judged. :mod:`app.initiatives.i13.session_link` owns the parsing and
    is reused rather than re-implemented.
    """
    if not (text or "").strip():
        return None
    valid = session_ids_in(text).valid
    return valid[0] if valid else None


def _po_key(row) -> tuple[str, str] | None:
    ebeln = (row["p_ebeln"] or row["b_ebeln"] or "").strip()
    ebelp = (row["p_ebelp"] or row["b_ebelp"] or "").strip()
    return (ebeln, ebelp) if ebeln else None


def _unit_price(row) -> Decimal | None:
    """NETPR is the price for PEINH units, never for one."""
    netpr, peinh = row["netpr"], row["peinh"]
    if netpr is None or peinh is None:
        return None
    netpr, peinh = Decimal(str(netpr)), Decimal(str(peinh))
    return None if peinh <= 0 else netpr / peinh


def _peers(inputs: VerdictInputs, rows: list, cfg: I8Settings) -> list[PeerLine]:
    out: list[PeerLine] = []
    for row in rows:
        po = _po_key(row)
        po_line = inputs.po_index.get(po) if po else None
        out.append(
            PeerLine(
                key=_key(row),
                line_type=_line_type(row, cfg),
                raised_on=row["res_crdat"] or row["badat"],
                ordered_on=po_line.created_on if po_line else None,
                due_date=inputs.promised.get(po) if po else None,
                received_on=inputs.first_receipt.get(po) if po else None,
                quantity=Decimal(str(row["menge"])) if row["menge"] is not None else ZERO,
            )
        )
    return out


def build_facts(inputs: VerdictInputs, cfg: I8Settings) -> list[LineFacts]:
    """One :class:`LineFacts` per requisition line, rebuilt as at its own day."""
    by_part: dict[tuple[str, str], list] = defaultdict(list)
    for row in inputs.lines:
        by_part[((row["matnr"] or "").strip(), (row["werks"] or "").strip())].append(row)

    peers_by_part = {part: _peers(inputs, rows, cfg) for part, rows in by_part.items()}

    facts: list[LineFacts] = []
    for part, rows in by_part.items():
        moves = inputs.moves.get(part, [])
        po_lines = inputs.po_lines.get(part, [])
        datable = any(line.created_on is not None for line in po_lines)
        damaged = inputs.damaged.get(part, ZERO)
        peers = peers_by_part[part]

        for row in rows:
            key = _key(row)
            day = row["res_crdat"] or row["badat"]
            basis = BASIS_CRDAT if row["res_crdat"] else BASIS_BADAT

            if day is None:
                stock, floor_hit, type_move = None, False, False
                open_po, open_lines, open_all = ZERO, 0, ZERO
            else:
                # READ, not rewound (9-Dec-2026). We used to take today's
                # balance and undo every movement posted on or after the
                # line's day. That was built to reach back before the capture
                # existed; with the cutover moved to the day we switch the
                # capture on, every line we store is one we see within the
                # hour, so there is a live figure to read and nothing worth
                # calculating.
                #
                # It also stops the repair's own 541 -- posted the same day on
                # 2,701 of 2,985 lines -- being subtracted back out and the row
                # being marked as an inference when it was read.
                stock, floor_hit, type_move = inputs.stock.get(part), False, False
                open_po, open_lines = dependable_po_as_of(po_lines, day)
                open_all, _ = open_po_as_of(po_lines, day)

            # Condition cannot be rebuilt: MSEG carries no valuation type. With
            # damaged units on the shelf today there is no honest way to say
            # how many of the rebuilt units were serviceable, so the rule is
            # told to stand down rather than counting them as serviceable. Only
            # 6 parts on the 2-Dec export -- but they carry far more lines than
            # 6 parts' worth, so this is reported, not waved through.
            po = _po_key(row)
            facts.append(
                LineFacts(
                    key=key,
                    line_type=_line_type(row, cfg),
                    material=part[0],
                    plant=part[1],
                    day=day,
                    day_basis=basis,
                    quantity=Decimal(str(row["menge"])) if row["menge"] is not None else ZERO,
                    session_id=_session(row["res_sgtxt"]),
                    usable_stock_on_day=stock,
                    stock_is_floor=floor_hit,
                    stock_condition_unknown=damaged > 0,
                    stock_type_move_after=type_move,
                    reorder_point=inputs.reorder_point.get(part),
                    open_po_on_day=open_po,
                    open_po_lines=open_lines,
                    open_po_all=open_all,
                    po_dating_known=datable,
                    line_value=_unit_price(row),
                    new_price=inputs.new_price.get(part),
                    peers=[p for p in peers if p.key != key],
                    # The documents themselves, so the findings can show their
                    # working rather than assert a total (9-Dec-2026). Already
                    # loaded and already in hand here -- the rules were simply
                    # never given them.
                    po_lines=po_lines,
                    moves=moves,
                    stock_today=inputs.stock.get(part),
                )
            )
    return facts


def _row(facts: LineFacts, inputs: VerdictInputs, verdict) -> dict:
    part = (facts.material, facts.plant or "")
    return {
        "key": facts.key,
        "line_type": facts.line_type,
        "material": facts.material,
        "plant": facts.plant,
        "day": facts.day.isoformat() if facts.day else "",
        "day_basis": facts.day_basis,
        "quantity": facts.quantity,
        "session_id": facts.session_id or "",
        "outcome": verdict.outcome,
        "reason": verdict.reason,
        "rules": "|".join(verdict.codes),
        "stock_today": inputs.stock.get(part, ""),
        "usable_today": inputs.usable.get(part, ""),
        "damaged_today": inputs.damaged.get(part, ""),
        "stock_on_day": "" if facts.usable_stock_on_day is None else facts.usable_stock_on_day,
        "stock_is_floor": facts.stock_is_floor,
        "stock_condition_unknown": facts.stock_condition_unknown,
        "stock_type_move_after": facts.stock_type_move_after,
        "reorder_point": "" if facts.reorder_point is None else facts.reorder_point,
        "open_po_on_day": facts.open_po_on_day,
        "open_po_lines": facts.open_po_lines,
        "open_po_all": facts.open_po_all,
        "po_dating_known": facts.po_dating_known,
        "line_value": "" if facts.line_value is None else facts.line_value,
        "new_price": "" if facts.new_price is None else facts.new_price,
        "peers": len(facts.peers),
    }


def run(db: Session, out_path: Path, cfg: I8Settings | None = None) -> Totals:
    """Judge every line, write the CSV, return the counts."""
    cfg = cfg or get_i8_settings()
    inputs = load_inputs(db, cfg)
    facts = build_facts(inputs, cfg)

    outcomes: Counter = Counter()
    rules: Counter = Counter()
    by_type: Counter = Counter()
    reasons: Counter = Counter()
    by_year: Counter = Counter()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        for fact in sorted(facts, key=lambda f: f.key):
            verdict = judge(fact)
            outcomes[verdict.outcome] += 1
            by_type[(fact.line_type, verdict.outcome)] += 1
            by_year[(fact.day.year if fact.day else 0, verdict.outcome)] += 1
            for code in verdict.codes:
                rules[code] += 1
            if verdict.outcome == CANNOT_TELL:
                reasons[verdict.reason] += 1
            writer.writerow(_row(fact, inputs, verdict))

    return Totals(len(facts), outcomes, rules, by_type, reasons, by_year)


def report(totals: Totals) -> str:
    """The counts, as the thing worth reading before any of this reaches a screen."""
    lines = [f"Lines judged: {totals.rows:,}", "", "Outcome:"]
    for outcome in OUTCOMES:
        n = totals.outcomes.get(outcome, 0)
        share = f"{n / totals.rows * 100:5.1f}%" if totals.rows else "    -"
        lines.append(f"  {outcome:<14} {n:7,}  {share}")

    lines += ["", "By line type:"]
    for line_type in (REPAIR, NEW_PURCHASE):
        total = sum(n for (t, _), n in totals.by_type.items() if t == line_type)
        lines.append(f"  {line_type} ({total:,})")
        for outcome in OUTCOMES:
            n = totals.by_type.get((line_type, outcome), 0)
            if n:
                lines.append(f"      {outcome:<14} {n:7,}  {n / total * 100:5.1f}%")

    lines += ["", "Rules fired (a line can fire more than one):"]
    for code in RULE_CODES:
        n = totals.rules.get(code, 0)
        share = f"{n / totals.rows * 100:5.1f}%" if totals.rows else "    -"
        lines.append(f"  {code:<20} {n:7,}  {share}")

    if totals.cannot_tell_reasons:
        lines += ["", "Why we could not tell:"]
        for reason, n in totals.cannot_tell_reasons.most_common():
            lines.append(f"  {n:7,}  {reason}")

    years = sorted({year for year, _ in totals.by_year})
    lines += ["", "By the year the line was raised (how far back the rewind holds):"]
    lines.append(f"  {'year':<8}{'lines':>8}{'judged':>9}{'questioned':>12}{'cannot tell':>13}")
    for year in years:
        total = sum(n for (y, _), n in totals.by_year.items() if y == year)
        questioned = totals.by_year.get((year, "QUESTIONED"), 0)
        cannot = totals.by_year.get((year, CANNOT_TELL), 0)
        judged = total - cannot
        label = "no date" if year == 0 else str(year)
        lines.append(
            f"  {label:<8}{total:>8,}{judged / total * 100:>8.0f}%"
            f"{questioned / total * 100:>11.0f}%{cannot / total * 100:>12.0f}%"
        )

    return "\n".join(lines)
