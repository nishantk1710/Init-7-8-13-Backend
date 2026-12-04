"""``preview``: size the Non-AI items against any database -- prod included --
and write a CSV here. READ-ONLY: nothing is written to the database, and the
``i13_non_ai_suggestion`` table is not needed (no migration).

    set DATABASE_URL=mssql+pyodbc://<you>@<server>.database.windows.net:1433/<db>?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes
    python -m app.initiatives.i13.non_ai_suggestion preview --login browser --tenant <tenant id> --out nonai.csv

The monthly history is built from the MSEG rows read for the run, with the
snapshot's own function, so another environment's stored snapshot (built by
other code) is never needed. Everything else is the nightly step's own code
(``runner.size_keys``).

``--login browser`` / ``device`` fetches an Entra token here and hands it to
the ODBC driver (the driver's own interactive sign-in fails on a machine whose
Windows account is not the Entra one, FA004); ``--tenant`` is the tenant the
SQL server trusts (a guest account otherwise gets error 18456).
"""

from __future__ import annotations

import csv
import struct
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path

from app.core.config import get_settings

#: ODBC pre-connect attribute that takes an Entra access token.
SQL_COPT_SS_ACCESS_TOKEN = 1256
#: A read waiting on another session's lock fails after this (error 1222) instead of hanging.
LOCK_WAIT_MS = 120_000

COLUMNS = [
    "reservation", "item", "material", "plant", "raised_on", "raised_basis", "required_by", "window_months",
    "window_basis", "reserved", "unit", "issued_so_far", "pattern", "issue_months", "average", "spread", "chance",
    "plan_months", "typical_size", "plan", "one_year_cap", "capped", "to_hold", "stock_today", "stock_on_day",
    "open_po_on_day", "held", "suggested", "difference", "outcome", "saving_qty", "unit_price", "saving_value",
    "price_note", "issued_more_than_suggested", "stock_rebuilt_negative", "stock_type_moves_after", "reason",
]


def token_session(login: str, tenant: str | None):
    """A read session on DATABASE_URL signed in with a token fetched here."""
    import pyodbc
    from azure.identity import DeviceCodeCredential, InteractiveBrowserCredential
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import sessionmaker

    parsed = make_url(get_settings().database_url)
    if not parsed.drivername.startswith("mssql") or not parsed.host:
        raise SystemExit(
            f"DATABASE_URL points at {parsed.drivername}://{parsed.host or ''}{':' + str(parsed.port) if parsed.port else ''}, "
            "not an Azure SQL server. Set it in THIS terminal first, e.g. "
            '$env:DATABASE_URL = "mssql+pyodbc://<server>.database.windows.net:1433/<database>'
            '?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes"'
        )
    kw = {"tenant_id": tenant} if tenant else {}
    credential = (
        DeviceCodeCredential(**kw) if login == "device" else InteractiveBrowserCredential(login_hint=parsed.username or None, **kw)
    )
    token = credential.get_token("https://database.windows.net/.default").token.encode("utf-16-le")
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


def _n(value) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, float):
        return f"{value:.4g}" if abs(value) < 1000 else f"{value:.0f}"
    return str(value)


def run(db, *, limit: int | None, out: Path) -> int:
    from app.initiatives.i13.movements import ISSUE_TYPES, net_standing_quantity
    from app.initiatives.i13.non_ai_suggestion import runner, sources

    began = time.monotonic()
    keys = runner.newest_first(sources.non_ai_keys(db))
    print(f"Non-AI items (NO_PLAN exceptions): {len(keys)}", flush=True)
    if limit:
        keys = keys[:limit]
        print(f"  sizing the newest {len(keys)}", flush=True)
    inputs: dict = {}
    rows, unsizable, no_day = runner.size_keys(db, keys, history_from=runner.movement_history, inputs_out=inputs)
    db.rollback()  # read-only: nothing to keep

    issued: dict = {}
    for day_inputs in inputs.values():
        by_reservation: dict = {}
        for r in day_inputs.issue_rows:
            by_reservation.setdefault((r["Rsnum"], r["Rspos"]), []).append(r)
        for key, rs in by_reservation.items():
            issued[key] = net_standing_quantity(rs, ISSUE_TYPES)

    out.parent.mkdir(parents=True, exist_ok=True)
    outcomes, windows, window_basis, raised_basis = Counter(), Counter(), Counter(), Counter()
    total_value, total_qty, over_issued = Decimal(0), Decimal(0), 0
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        for s in rows:
            v = s.values
            key = (v["reservation_number"], v["reservation_item"])
            iss = issued.get(key, Decimal(0))
            more = v["suggested"] is not None and iss > Decimal(v["suggested"])
            stock_today = inputs.get((v["material"], v["plant"]))
            outcomes[v["outcome"]] += 1
            windows[v["window_months"]] += 1
            window_basis[v["window_basis"]] += 1
            raised_basis[v["created_on_basis"]] += 1
            total_qty += v["saving_quantity"] or 0
            total_value += v["saving_value"] or 0
            over_issued += 1 if (more and v["outcome"] == "AI lower") else 0
            writer.writerow([_n(x) for x in (
                v["reservation_number"], v["reservation_item"], v["material"], v["plant"], v["created_on"],
                v["created_on_basis"], v["requirement_date"], v["window_months"], v["window_basis"],
                v["reserved_quantity"], v["unit"], iss, v["pattern"], v["issue_months"], v["average"], v["spread"],
                v["chance"], v["plan_months"], v["typical_size"], v["plan"], v["ceiling"], v["capped"], v["target"],
                stock_today.current_stock if stock_today else None, v["stock_on_day"], v["open_po_on_day"], v["held"],
                v["suggested"], v["difference"], v["outcome"], v["saving_quantity"], v["unit_price"],
                v["saving_value"], v["price_note"], more, v["stock_rebuilt_negative"], v["stock_type_moves_after"],
                v["reason"],
            )])

    print(f"\nSized {len(rows)} (not in RESB / deleted: {len(unsizable) - no_day}; "
          f"no raised date (CRDAT), not sized: {no_day}) in {time.monotonic() - began:.0f} s")
    print("Outcomes:          " + ", ".join(f"{k} {n}" for k, n in outcomes.most_common()))
    print("Raised date from:  " + ", ".join(f"{k} {n}" for k, n in raised_basis.most_common()))
    print("Window from:       " + ", ".join(f"{k} {n}" for k, n in window_basis.most_common())
          + "   (DEFAULT = no requirement date after the raised date -> 1 month)")
    print("Window months:     " + ", ".join(f"{k}: {n}" for k, n in sorted(windows.items(), key=lambda x: (x[0] is None, x[0]))))
    by_material: Counter = Counter()
    value_by_material: dict = {}
    for s in rows:
        m = s.values["material"]
        by_material[m] += 1
        value_by_material[m] = value_by_material.get(m, Decimal(0)) + (s.values["saving_value"] or 0)
    print("Top materials:     " + ", ".join(
        f"{m} ({n} lines, R {value_by_material[m]:,.0f})" for m, n in by_material.most_common(5)))
    print(f"Possible saving:   {_n(total_qty)} units, R {total_value:,.2f}")
    print(f"  of which issued more than suggested since: {over_issued} lines (the suggestion would have been short)")
    print(f"\nWritten: {out.resolve()}  (nothing was written to the database)")
    return 0
