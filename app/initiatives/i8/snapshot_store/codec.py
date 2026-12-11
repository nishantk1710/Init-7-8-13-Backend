"""The I08 snapshot to gzip-compressed JSON and back, exactly.

Self-describing: every value carries what it was, so decoding needs no schema
and gives back equal objects -- ``decode(encode(s)) == s`` for any snapshot.

    Decimal       {"$d": "1200.50"}         digits and exponent kept, so 1 != 1.000
    date          {"$date": "2026-10-01"}
    datetime      {"$dt": "2026-10-01T05:00:00+00:00"}
    tuple         {"$tuple": [...]}         a frozen dataclass's tuples stay tuples
    dict          {"$map": [[k, v], ...]}   keys may themselves be tuples
    dataclass     {"$t": "module:Class", "f": {field: value}}
    Enum          {"$enum": "module:Class", "v": value}

Only classes under ``app.initiatives.i8`` are ever constructed on decode. The
payload comes from our own table, but a codec that would import whatever a
row names is one bad row away from a problem.

``CODEC_VERSION`` is stored with each run: a version written by an older
layout is never decoded, the next build replaces it.
"""

from __future__ import annotations

import dataclasses
import gzip
import importlib
import json
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

# 2 since 19-Oct-2026: RepairLine lost its receipt, delivery-flag and blocked
# fields and the Snapshot its vendor turnaround, so a version-1 payload no
# longer constructs. Raise it whenever a stored dataclass changes shape.
#
# 3 since 21-Oct-2026: RegisterStats gained excluded_rfq_lines. A version-2
# payload would still construct, the field has a default -- but it was built
# before RFQs were left out, and would go on serving the RFQ line as open until
# the source data next changed. Raising the version makes the deploy rebuild.
#
# 4 since 27-Oct-2026 (the I08 complete-flow branch; later items on it extend
# this note rather than raising the version again): the Snapshot gained
# repair_requests (requisitions.RepairRequest, the open repair PRs with no PO
# yet) and RegisterStats their counts. A version-3 payload would construct --
# both default -- but would serve no repair PRs until the source data next
# changed. On the same branch UniverseRow gained its stock split by condition
# (usable_stock, damaged_stock, stock_by_condition, stock_condition_source) and
# UniverseStats with_stock_condition; a version-3 payload would serve every
# part's split as unknown until the next rebuild. And NewAcquisition gained
# document_type and requested_by: the purchases are now the new-buy PRs and the
# direct PO lines, so a version-3 payload's acquisitions -- PO lines dated by an
# ERDAT the live data does not carry -- would go on checking nothing.
#
# 5 since 27-Oct-2026 (phases 2-3 of the same branch; later shape changes on it
# extend this note): RepairLine gained pr_requested_on and pr_department, its
# repair PR's date and department. A version-4 payload would construct -- both
# default -- but every PO row would lose its requester until the next rebuild.
# The Snapshot gained repair_references (the R-reference on the repair order,
# as plain tuples); a version-4 payload would link no declaration that way.
# And session_jobs (session_jobs.SessionJob, the job reservation lines naming a
# session, with their 261/262); a version-4 payload would show no job.
# And unreferenced_lines (session_jobs.UnreferencedLine, the job lines with no
# R-reference) with session_check_start; a version-4 payload raises no
# MISSING_SESSION_ID until the next rebuild.
# And (29-Oct-2026, the complete-flow switch) NewAcquisition gained
# line_created_on, EKPO.ERDAT on a direct PO; a version-5 payload reads it as
# None, which is what the live data carries, so that change kept version 5.
#
# 6 since 29-Oct-2026: RepairLine gained currency, EKKO.WAERS of its net price.
# A version-5 payload would construct -- it defaults -- but every repair cost
# would be served with no currency, so with no symbol, until the next rebuild.
#
# 7 since 3-Nov-2026: UniverseStats gained stock_condition_mismatch, and the
# universe keeps a stock split only where it adds up to MARD's total. A
# version-6 payload would construct -- the field defaults -- but would go on
# serving a split that disagrees with MARD until the source data next changed.
# On the same release (extending this note rather than raising the version
# again) the exception queue was removed: the Snapshot lost unreferenced_lines
# and session_check_start, and NewAcquisition lost line_created_on. A version-6
# payload naming them would no longer construct.
#
# 8 since 4-Nov-2026: RepairLine gained received_qty, and the register leaves
# out a line received in full and nets the 542s off its dispatches. A version-7
# payload would construct -- the field defaults -- but would go on serving
# received lines as out for repair, and reversed dispatches as at the vendor,
# until the next rebuild.
# 9 since 1-Dec-2026: the Snapshot gained purchase_lines (the new-purchase PO
# lines of the unified register) and RepairLine gained line_type. A version-8
# payload constructs -- both default -- and that is precisely the problem: the
# register would serve repairs only, with every row typed REPAIR, until the
# source data next changed. Seen on the first local run of the branch, where
# turning I8_UNIFIED_REGISTER_ENABLED on changed nothing because the stored
# snapshot was still being served.
# 10 since 2-Dec-2026: the Snapshot gained new_item_prices (MaterialPrice,
# what each register part costs new) and RepairChain a `flagged` row marker. A
# version-9 payload constructs -- it defaults to empty -- and would serve a
# register that flags nothing and never raises the repair-above-new-price
# signal, with no way to tell that from a register with nothing to say.
# 11 since 7-Dec-2026: RepairLine and RepairRequest gained
# reservation_created_by, RESB.USNAM of the reservation behind the line -- the
# requester a repair has never been able to name. A version-10 payload
# constructs, the field defaults to None, and that is the problem: every
# repair row would say "Not recorded" for a requester SAP has been sending
# since its December transport, until the source data next changed.
# 12 since 7-Dec-2026: RepairLine and RepairRequest gained
# reservation_goods_recipient (RESB.WEMPF, the register's Requester). Same
# reason as 11: a version-11 payload would say "Not recorded" on every row.
# 13 since 8-Dec-2026: RepairLine and RepairRequest gained reservation_item
# (RESB.RSPOS) and RepairLine po_created_by (EKKO.ERNAM). A version-12 payload
# would show every reservation without its item and every PO without a
# creator, until the source data next changed.
# 14 since 9-Dec-2026: the Snapshot gained new_purchase_requests -- the 673
# new-purchase PRs nobody has ordered yet. A version-13 payload holds none of
# them, so the register would go on showing a new purchase only once it had
# become a PO line, which is the whole thing this fixes.
# 15 since 11-Dec-2026: RepairLine LOST lead_time_status and
# days_over_lead_time, and RegisterStats lost lines_beyond_lead_time, when the
# "beyond lead time" verdict was removed. Unlike every raise above, a
# version-14 payload does not merely go stale -- it does not construct at all:
# `_dec` calls RepairLine(**fields) with the fields the old shape wrote, and
# raises `TypeError: RepairLine.__init__() got an unexpected keyword argument
# 'lead_time_status'`. That is what nonprod served after the deploy: every I08
# screen down behind "I08 data could not be prepared", because load_or_build
# finds a READY row, decodes it, and never reaches the build that would have
# replaced it.
#
# The lesson is the one at the top of this file and it was missed: raise this
# whenever a stored dataclass changes shape, REMOVALS included. An addition
# degrades quietly; a removal takes the initiative down.
CODEC_VERSION = 15
_ALLOWED = "app.initiatives.i8."


def _name(cls: type) -> str:
    return f"{cls.__module__}:{cls.__qualname__}"


def _class(name: str) -> type:
    module, _, qualname = name.partition(":")
    if not module.startswith(_ALLOWED):
        raise ValueError(f"I08 snapshot codec: refusing to construct {name}")
    obj: Any = importlib.import_module(module)
    for part in qualname.split("."):
        obj = getattr(obj, part)
    return obj


def _enc(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, Enum):
        return {"$enum": _name(type(value)), "v": _enc(value.value)}
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, Decimal):
        return {"$d": str(value)}
    if isinstance(value, datetime):
        return {"$dt": value.isoformat()}
    if isinstance(value, date):
        return {"$date": value.isoformat()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            "$t": _name(type(value)),
            "f": {f.name: _enc(getattr(value, f.name)) for f in dataclasses.fields(value) if f.init},
        }
    if isinstance(value, tuple):
        return {"$tuple": [_enc(v) for v in value]}
    if isinstance(value, list):
        return [_enc(v) for v in value]
    if isinstance(value, dict):
        return {"$map": [[_enc(k), _enc(v)] for k, v in value.items()]}
    raise TypeError(f"I08 snapshot codec: cannot store a {type(value).__name__}")


def _dec(value: Any) -> Any:
    if isinstance(value, list):
        return [_dec(v) for v in value]
    if not isinstance(value, dict):
        return value
    if "$d" in value:
        return Decimal(value["$d"])
    if "$dt" in value:
        return datetime.fromisoformat(value["$dt"])
    if "$date" in value:
        return date.fromisoformat(value["$date"])
    if "$tuple" in value:
        return tuple(_dec(v) for v in value["$tuple"])
    if "$map" in value:
        return {_hashable(_dec(k)): _dec(v) for k, v in value["$map"]}
    if "$enum" in value:
        return _class(value["$enum"])(_dec(value["v"]))
    if "$t" in value:
        return _class(value["$t"])(**{k: _dec(v) for k, v in value["f"].items()})
    raise ValueError(f"I08 snapshot codec: unknown value {sorted(value)}")


def _hashable(key: Any) -> Any:
    return tuple(key) if isinstance(key, list) else key


def encode(value: Any) -> bytes:
    """``value`` as gzip-compressed JSON."""
    raw = json.dumps(_enc(value), separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return gzip.compress(raw, compresslevel=6)


def decode(payload: bytes) -> Any:
    """What :func:`encode` was given."""
    return _dec(json.loads(gzip.decompress(payload)))
