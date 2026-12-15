"""``export``: another environment's Reservations tab, written to a file. READ-ONLY.

Runs here, against whatever ``DATABASE_URL`` points at -- prod, for this --
and never writes to it (no commit; the session is rolled back and closed).
Every row is produced by the Reservations route's own function
(``live_reservation_ledger``) against that database's newest ready I13
snapshot version, pinned for the whole run, page by page in the route's own
order. Material names, units, MRP types, expected delivery dates and SAP user
names are read from the same database first, so the rows say exactly what that
environment's screen says.

For the rows made through the assistant, the request line's recorded saving
(``quantity_saving``) and the stock and open PO its suggestion used
(``quantity_suggestion``) are added, one line per session.

The file (``.jsonl.gz``): a ``meta`` line, one ``row`` line per ledger row, one
``ai`` line per assistant session, and an ``end`` line with the row count --
the loader refuses a file without it.
"""

from __future__ import annotations

import gzip
import json
import struct
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.config import get_settings

#: ODBC pre-connect attribute that takes an Entra access token.
SQL_COPT_SS_ACCESS_TOKEN = 1256
#: A read waiting on another session's lock fails after this (error 1222) instead of hanging.
LOCK_WAIT_MS = 120_000


def token_session(login: str, tenant: str | None):
    """A read session on DATABASE_URL signed in with an Entra token fetched here
    (the ODBC driver's own interactive sign-in fails on a machine whose Windows
    account is not the Entra one). Same as the non-AI preview's."""
    import pyodbc
    from azure.identity import DeviceCodeCredential, InteractiveBrowserCredential
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import sessionmaker

    parsed = make_url(get_settings().database_url)
    if not parsed.drivername.startswith("mssql") or not parsed.host:
        raise SystemExit(
            f"DATABASE_URL points at {parsed.drivername}://{parsed.host or ''}, not an Azure SQL server. "
            'Set it in THIS terminal first, e.g. $env:DATABASE_URL = "mssql+pyodbc://<server>.database.windows.net:1433/'
            '<database>?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes"'
        )
    kw = {"tenant_id": tenant} if tenant else {}
    credential = (
        DeviceCodeCredential(**kw) if login == "device" else InteractiveBrowserCredential(login_hint=parsed.username or None, **kw)
    )
    print("Signing in (finish it in the browser tab if one opened)...", flush=True)
    token = credential.get_token("https://database.windows.net/.default").token.encode("utf-16-le")
    print(f"Signed in; reading {parsed.host}", flush=True)
    attrs = {SQL_COPT_SS_ACCESS_TOKEN: struct.pack(f"<I{len(token)}s", len(token), token)}
    options = {k: v for k, v in parsed.query.items() if k.lower() not in ("authentication", "driver")}
    options.setdefault("MARS_Connection", "Yes")
    driver = parsed.query.get("driver", "ODBC Driver 18 for SQL Server")
    odbc = ";".join(
        [f"Driver={{{driver}}}", f"Server=tcp:{parsed.host},{parsed.port or 1433}", f"Database={parsed.database}"]
        + [f"{k}={v}" for k, v in options.items()]
    ) + ";"

    def connect():
        conn = pyodbc.connect(odbc, attrs_before=attrs, timeout=60)
        conn.cursor().execute(f"SET LOCK_TIMEOUT {LOCK_WAIT_MS}")
        return conn

    engine = create_engine("mssql+pyodbc://", creator=connect, pool_pre_ping=True)
    return sessionmaker(bind=engine, autoflush=False)()


def prime_caches(db, progress=print) -> None:
    """Load the route's in-memory lookups (names, units, MRP types, delivery
    dates, SAP user names) from ``db`` and keep them: no background load."""
    from app.initiatives.i13 import expected_delivery
    from app.shared import material_facts, material_names, sap_user_names

    began = time.monotonic()
    names, _ = material_names.load_all(db)
    with material_names._lock:
        material_names._names = names
        material_names._next_load_at = float("inf")
    mrp_types, units, _ = material_facts.load_all(db)
    material_facts.set_for_tests(mrp_types, units)
    users, _ = sap_user_names.load_all(db)
    sap_user_names.set_for_tests(users)
    dates, _ = expected_delivery.load_all(db)
    with expected_delivery._lock:
        expected_delivery._dates = dates
        expected_delivery._next_load_at = float("inf")
    progress(
        f"Lookups: {len(names)} material names, {len(units)} units, {len(users)} SAP users, "
        f"{len(dates)} PO delivery dates ({time.monotonic() - began:.0f}s)"
    )


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def ai_records(db, session_ids: set[str], progress=print) -> dict[str, dict]:
    """The latest recorded saving of each session, with the stock and open PO
    its latest suggestion used. Empty (with a note) where the tables are not there."""
    from app.assistant.models import QuantitySavingRecord as S
    from app.assistant.models import QuantitySuggestionRecord as Q

    out: dict[str, dict] = {}
    ids = sorted(session_ids)
    try:
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            for s in db.scalars(select(S).where(S.session_id.in_(chunk)).order_by(S.recorded_at)):
                out[s.session_id] = {
                    "required_quantity": str(s.required_quantity),
                    "suggested_quantity": None if s.suggested_quantity is None else str(s.suggested_quantity),
                    "final_quantity": str(s.final_quantity),
                    "quantity_choice": s.quantity_choice,
                    "decision": s.decision,
                    "units_saved": None if s.units_saved is None else str(s.units_saved),
                    "unit_price": None if s.unit_price is None else str(s.unit_price),
                    "value_saved": None if s.value_saved is None else str(s.value_saved),
                    "price_missing_reason": s.price_missing_reason,
                    "recorded_at": _iso(s.recorded_at),
                }
            rows = db.execute(
                select(Q.session_id, Q.stock_on_hand, Q.open_po_quantity, Q.suggestion_reason)
                .where(Q.session_id.in_(chunk))
                .order_by(Q.suggested_at)
            ).all()
            for r in rows:
                if r.session_id in out:
                    out[r.session_id].update(
                        stock_on_hand=None if r.stock_on_hand is None else str(r.stock_on_hand),
                        open_po_quantity=None if r.open_po_quantity is None else str(r.open_po_quantity),
                        suggestion_reason=r.suggestion_reason,
                    )
    except DBAPIError as error:
        db.rollback()
        progress(f"Assistant savings not readable ({error.__class__.__name__}): AI rows will say 'No record'.")
        return {}
    return out


def export(db, out: Path, *, source: str = "prod", limit: int | None = None, page_size: int = 1000, progress=print) -> int:
    from fastapi import Response

    from app.api.i13.deps import CreatedRange
    from app.api.i13.reservation_ledger import live_reservation_ledger
    from app.initiatives.i13.snapshot_store import lifecycle
    from app.initiatives.i13.snapshot_store.reader import SqlSnapshot

    run = lifecycle.ready_run(db)
    if run is None:
        raise SystemExit("No ready I13 snapshot version in that database (or one built by different code).")
    snapshot = SqlSnapshot(db, run)
    progress(f"I13 snapshot v{run.version}, SAP data as of {run.reference_date}, built {run.built_at}")
    prime_caches(db, progress)

    began = time.monotonic()
    written = 0
    expected = None
    sessions: set[str] = set()
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8") as f:

        def line(obj: dict) -> None:
            f.write(json.dumps(obj, separators=(",", ":"), default=str) + "\n")

        line({
            "kind": "meta", "source": source, "exported_at": datetime.now(timezone.utc).isoformat(),
            "snapshot_version": run.version, "sap_as_of": _iso(run.reference_date),
            "snapshot_built_at": _iso(run.built_at),
        })
        offset = 0
        while True:
            size = page_size if limit is None else min(page_size, limit - written)
            if size <= 0:
                break
            response = Response()
            t = time.monotonic()
            rows = live_reservation_ledger(
                response=response, material=None, plant=None, reservation_number=None, pr_number=None,
                lifecycle_status=None, include_out_of_scope=False, session_id=None, ai=None,
                limit=size, offset=offset, created=CreatedRange(), db=db, snapshot=snapshot,
            )
            expected = int(response.headers.get("X-Total-Count", "0"))
            for r in rows:
                data = r.model_dump(mode="json")
                if data.get("session_id"):
                    sessions.add(data["session_id"])
                line({"kind": "row", "seq": written, "row": data})
                written += 1
            progress(f"  {written}/{expected if limit is None else min(expected, limit)} rows ({time.monotonic() - t:.1f}s for this page)")
            offset += len(rows)
            if len(rows) < size:
                break
        records = ai_records(db, sessions, progress)
        for sid, record in records.items():
            line({"kind": "ai", "session_id": sid, "record": record})
        line({"kind": "end", "rows": written})
    if limit is None and expected is not None and written != expected:
        progress(f"WARNING: wrote {written} rows but the ledger said {expected}: a rebuild may have pruned the version. Export again.")
    progress(
        f"Wrote {written} rows, {len(sessions)} assistant sessions ({len(records)} with a recorded saving) "
        f"to {out} in {time.monotonic() - began:.0f}s"
    )
    return 0
