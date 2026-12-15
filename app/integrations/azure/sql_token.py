"""A SQLAlchemy session on an Azure SQL database, signed in with an Entra
token fetched on this machine -- for the read-only tools run by hand against
another environment (``reservations_import export``).

The ODBC driver's own interactive sign-in fails on a machine whose Windows
account is not the Entra one (FA004), so the token is fetched here with
``azure.identity`` and handed to the driver before it connects.
"""

from __future__ import annotations

import struct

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
