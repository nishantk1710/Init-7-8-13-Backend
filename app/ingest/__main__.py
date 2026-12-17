"""Command line entry point for live SAP ingestion.

    python -m app.ingest --list                  what would run, and what landed
    python -m app.ingest --fetch --all           CPI  -> storage
    python -m app.ingest --load  --all           storage -> Azure SQL
    python -m app.ingest --fetch --load --all    both, in order
    python -m app.ingest --fetch --set MaterialPlantSet
    python -m app.ingest --first-load --set ReservationRequestItemSet   whole, merged in blocks

Fetch and load are separate flags rather than one command because they fail for
unrelated reasons and recover differently. A load that fails can be rerun
against bytes already on disk; re-fetching to fix a driver problem would ask
SAP for a hundred thousand rows it already gave us.
"""

from __future__ import annotations

import argparse
import sys

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.storage import StorageNotConfiguredError, get_storage
from app.ingest.fetch import MODE_DELTA, MODE_FULL, fetch_set, read_manifest
from app.ingest.load import STATUS_FAILED, latest_prefixes, load_set
from app.ingest.manifest import (
    IngestSpec,
    check_delta_filters,
    spec_for,
    specs,
    verified_deltas,
)
from app.ingest.sweep import run_delta_sweep
from app.integrations.sap.client import SapClient

logger = get_logger(__name__)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.ingest",
        description="Pull entity sets from live SAP through CPI and load them.",
    )
    parser.add_argument("--fetch", action="store_true", help="pull from CPI into storage")
    parser.add_argument("--load", action="store_true", help="load landed files into Azure SQL")
    parser.add_argument(
        "--list",
        action="store_true",
        help="show every entity set and what has landed; touches nothing",
    )
    parser.add_argument(
        "--sap-system",
        action="store_true",
        help="show which SAP system this process calls (CPI_PATH), which "
        "discovery snapshot it uses, and which system the database holds",
    )
    parser.add_argument(
        "--adopt-sap-system",
        action="store_true",
        help="record the database as holding the configured CPI_PATH's data. Only "
        "after a wipe-and-reload from that system; see app/ingest/sap_system.py",
    )

    # --- The CSV route ----------------------------------------------------
    parser.add_argument(
        "--csv-pull",
        action="store_true",
        help=(
            "ask SAP for a full table over the CSV extract route, then wait for "
            "the chunks to land. Strictly one table at a time."
        ),
    )
    parser.add_argument(
        "--csv-load",
        action="store_true",
        help="file a reconciled CSV extract into raw_<table> in Azure SQL",
    )
    parser.add_argument(
        "--csv-delta",
        action="store_true",
        help=(
            "pull each table in CSV_DELTA_TABLES (or --table NAME) over the CSV "
            "route for the window [its mark, today] and merge the rows into "
            "raw_<table> by key -- appended, never replaced. A table with no "
            "mark is skipped. --since overrides the start for this run and "
            "--to-date bounds the end; the mark moves only when the window "
            "started on or before it."
        ),
    )
    parser.add_argument(
        "--table",
        metavar="NAME",
        help="one SAP table for the CSV verbs, e.g. EKPO. Omit with --all.",
    )

    # --- The daily OData refresh ------------------------------------------
    parser.add_argument(
        "--odata-refresh",
        action="store_true",
        help=(
            "re-read the sets in ODATA_REFRESH_SETS over OData -- whole, or the "
            "last N months by their own delta date -- and merge them into "
            "raw_<table> by key: changed rows updated, new rows inserted, nothing "
            "deleted, no watermark moved. With --set NAME, that one set (whole, "
            "or --window N{d|w|m|y})."
        ),
    )
    parser.add_argument(
        "--window",
        metavar="N{d|w|m|y}",
        help=(
            "with --odata-refresh --set NAME: read the last N days, weeks, months "
            "or years of the set's own delta date instead of the whole set, e.g. 12m"
        ),
    )
    parser.add_argument(
        "--no-open-rows",
        action="store_true",
        help=(
            "with --odata-refresh: skip the by-key re-read of rows still open in "
            "the table but older than the window (ODATA_REFRESH_OPEN_ROWS)"
        ),
    )

    # --- Open documents and the sync audit ----------------------------------
    parser.add_argument(
        "--open-docs",
        action="store_true",
        help=(
            "re-read by key the documents still open in raw_<table> (OPEN_DOCS_SETS: "
            "open requisitions, reservations and purchase orders, whatever their "
            "age) and merge them; report rows SAP no longer returns. With --set "
            "NAME, that one set."
        ),
    )
    parser.add_argument(
        "--sap-removed",
        action="store_true",
        help=(
            "list the rows SAP no longer returns that are tracked in sap_removed_row "
            "(missing, held, deleted, returned, kept) -- read-only"
        ),
    )
    parser.add_argument(
        "--sap-removed-restore",
        metavar="ID",
        type=int,
        help=(
            "put a deleted row (sap_removed_row ID) back into its raw table, whole, "
            "and keep it: the job never deletes it again. Waits for the delta's lock."
        ),
    )
    parser.add_argument(
        "--sync-audit",
        action="store_true",
        help=(
            "measure drift: sample documents per set (SYNC_AUDIT_SETS), read them "
            "from SAP by key and compare with raw_<table> field by field. "
            "Read-only unless --repair. With --set NAME, that one set."
        ),
    )
    parser.add_argument(
        "--first-load",
        action="store_true",
        help=(
            "with --set NAME: read the set whole over OData in key order and merge it "
            "into raw_<table> in blocks (--block rows at a time), then compare the keys "
            "read with SAP's $count. For the large OData-only tables the hourly delta "
            "waits for (the reservation requests), and to bring new columns to rows the "
            "nightly refresh does not reach. Safe to re-run. Holds the delta's lock."
        ),
    )
    parser.add_argument(
        "--block",
        metavar="N",
        type=int,
        help="with --first-load: rows merged at a time (default 20000)",
    )
    parser.add_argument(
        "--start-at",
        metavar="ROW",
        type=int,
        default=0,
        help="with --first-load: resume from this row, as a failed run reports it",
    )
    parser.add_argument(
        "--sample",
        metavar="N",
        type=int,
        help="with --sync-audit: documents per set (SYNC_AUDIT_SAMPLE when omitted)",
    )
    parser.add_argument(
        "--repair",
        action="store_true",
        help="with --sync-audit: also merge the sampled rows into raw_<table>",
    )
    parser.add_argument(
        "--max-rows",
        metavar="N",
        default="",
        help=(
            "cap the extract, e.g. 100. Empty (the default) means NO CAP -- "
            "omit it entirely for a full pull. Use a small value to prove a "
            "table delivers before asking for all of it."
        ),
    )
    parser.add_argument(
        "--from-date",
        metavar="YYYYMMDD",
        help=(
            "a fixed window start for this run, e.g. 20130101, applied to every "
            "table in it (master data too). Without it every table is pulled "
            "whole, unless CSV_PULL_WINDOW_YEARS or CSV_PULL_FROM_DATE/"
            "CSV_PULL_TO_DATE set a window for the transaction tables."
        ),
    )
    parser.add_argument(
        "--to-date",
        metavar="YYYYMMDD",
        help="override the window end, e.g. 20261231. Must be given with --from-date.",
    )
    parser.add_argument(
        "--years",
        type=int,
        metavar="N",
        help=(
            "limit the transaction tables to the last N years for this run; "
            "0 pulls them whole. Overrides the CSV_PULL_* window settings."
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        metavar="N",
        help=(
            "CSV sweep: fire N tables, wait until each is delivered and "
            "reconciled, then the next N (default CSV_PULL_BATCH_SIZE, 2). "
            "0 fires every table at once."
        ),
    )
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help=(
            "fire the extract(s) and return, instead of waiting for the "
            "chunks. Useful when the deliveries are being watched on the "
            "receiving side rather than here."
        ),
    )
    parser.add_argument(
        "--csv-status",
        action="store_true",
        help="show recent CSV extract requests and what landed for each",
    )
    parser.add_argument(
        "--csv-verify",
        action="store_true",
        help=(
            "walk the whole chain per table -- request, file in storage, rows "
            "in Azure SQL -- and report where each one stands"
        ),
    )
    parser.add_argument(
        "--abandon",
        action="store_true",
        help=(
            "close any open CSV request so a new one can be fired. For a "
            "delivery that died; it does not recover the rows."
        ),
    )
    parser.add_argument(
        "--csv-download",
        action="store_true",
        help=(
            "copy each table's newest landed CSV out of storage to local disk, "
            "named <TABLE>_<RequestId>.csv, with a manifest. On App Service the "
            "default is /home/csv_downloads/<stamp>/ -- download it as a zip "
            "from Kudu: /api/zip/csv_downloads/. Read-only against storage."
        ),
    )
    parser.add_argument(
        "--request-id",
        metavar="ID",
        help="with --csv-download and --table: copy this request's file instead of the newest",
    )
    parser.add_argument(
        "--download-to",
        metavar="DIR",
        help="with --csv-download: the folder to copy into (default /home/csv_downloads/<stamp>)",
    )

    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--all", action="store_true", help="every entity set")
    scope.add_argument("--set", metavar="NAME", help="one set, e.g. MaterialPlantSet")

    how = parser.add_mutually_exclusive_group()
    how.add_argument(
        "--full",
        action="store_true",
        help="read every row (the default)",
    )
    how.add_argument(
        "--delta",
        action="store_true",
        help=(
            "read only what changed since the stored watermark. With --all, "
            "only the sets whose delta can run (the rest belong to the CSV "
            "route); with --set, a set with no delta falls back to a full "
            "pull and says so. A set with neither a CSV-loaded raw_ table nor "
            "an odata_ table to merge into is pulled in full once, to build "
            "the baseline."
        ),
    )
    parser.add_argument(
        "--since",
        metavar="VALUE",
        help=(
            "override the stored watermark for this run, e.g. 2026-09-01. "
            "Does not change what is stored unless the run succeeds."
        ),
    )

    parser.add_argument(
        "--allow-unstable",
        action="store_true",
        help=(
            "load a fetch whose duplicate-key check failed, or (with "
            "--csv-load) a CSV extract whose row count did not reconcile. For "
            "inspecting a bad pull deliberately -- never for getting a sweep "
            "to finish."
        ),
    )
    return parser


def _sap_system() -> int:
    """Where this process points, and whether the database agrees."""
    from app.ingest import sap_system
    from app.integrations.sap.contract import discovery_dir, snapshot_info, snapshots

    settings = get_settings()
    print(f"CPI_PATH (calls go to)  : {settings.cpi_path}")
    try:
        folder = discovery_dir()
        info = snapshot_info(folder)
        print(
            f"discovery snapshot      : {folder.name}"
            + (f"  ({info.get('label')}, captured {info.get('captured_at')})" if info else "")
        )
    except Exception as exc:
        print(f"discovery snapshot      : NONE -- {exc}")
    for found, path in snapshots().items():
        print(f"  available             : {found.name:<16} <- {path}")
    try:
        held = sap_system.recorded()
    except Exception as exc:
        print(f"database holds          : ? ({type(exc).__name__}: {exc})")
        return 1
    print(f"database holds          : {held or '(not recorded yet -- the next load records it)'}")
    problem = sap_system.verdict(held, settings.cpi_path)
    if problem:
        print(f"\nMISMATCH: {problem}")
        return 1
    return 0


def _adopt_sap_system() -> int:
    from app.ingest import sap_system

    was, now = sap_system.adopt()
    print(f"database recorded as holding SAP data from CPI_PATH={now} (was {was or 'unrecorded'})")
    return 0


def _list() -> int:
    settings = get_settings()
    root = settings.ingest_prefix
    try:
        storage = get_storage()
    except StorageNotConfiguredError as exc:
        storage = None
        print(f"STORAGE_URL is not set, so landed files cannot be checked.\n  {exc}\n")

    # One listing for all 21, rather than a round trip per set.
    found: dict[str, str] = {}
    listing_error: str | None = None
    if storage is not None:
        try:
            found = latest_prefixes(storage, root=root)
        except Exception as exc:  # a listing problem must not stop the listing
            listing_error = f"{type(exc).__name__}: {exc}"

    print(f"{'ENTITY SET':<30} {'TABLE':<28} {'DELTA':<56} LANDED")
    for spec in specs():
        landed = "-" if listing_error is None else "?"
        prefix = found.get(spec.name)
        if prefix:
            try:
                manifest = read_manifest(storage, prefix)
                mark = "" if manifest.get("usable") else "  [UNUSABLE]"
                landed = (
                    f"{manifest.get('run_date')} "
                    f"{manifest.get('rows')} rows{mark}"
                )
            except Exception as exc:
                landed = f"? ({type(exc).__name__})"

        delta = spec.runnable_delta
        if delta is None:
            # Nothing incremental will run for this set; say why rather than
            # promise an increment the run will not perform.
            how = spec.why_not_runnable or "full pull only"
        else:
            parts = [f"{delta.field} ge ({delta.literal})"] if delta.direct else []
            if delta.derived:
                parts.append(f"+{delta.via_key} via {', '.join(delta.via)}")
            how = " ".join(parts)

        note = "" if spec.expects_rows else "  (empty in this client)"
        print(f"{spec.name:<30} {spec.raw_table:<28} {how:<56} {landed}{note}")

    if listing_error:
        print(f"\nCould not read the landing area: {listing_error}")

    problems = check_delta_filters()
    print(f"\n{len(specs())} entity sets. Landing area: {root}/ inside STORAGE_URL.")
    print(
        f"{sum(1 for s in specs() if s.delta)} have a delta; the rest pull in full."
    )
    if problems:
        print("\nDeltas whose filter is NOT verified honoured against live SAP:")
        for problem in problems:
            print(f"  {problem}")
    return 0


def _report(title: str, rows: list[tuple[str, str, int, float]]) -> None:
    print()
    print(f"{title:<30} {'STATUS':<12} {'ROWS':>10}  {'SECONDS':>8}")
    for name, status, count, seconds in rows:
        print(f"{name:<30} {status:<12} {count:>10,}  {seconds:>8.1f}")


def _csv_delta(args) -> int:
    """The CSV increment: each table's window pulled and merged by key."""
    from app.ingest import csv_delta

    names = [args.table.upper()] if args.table else None
    chosen = csv_delta.tables(names=names)
    if not chosen:
        print("No table to run: CSV_DELTA_TABLES is empty, or every table named has an OData delta.")
        return 2
    print(f"CSV delta for {', '.join(t.sap_table for t in chosen)}"
          + (f" since {args.since}" if args.since else " from each table's mark")
          + (f" up to {args.to_date}" if args.to_date else " up to today") + "\n")

    results = csv_delta.run_csv_delta(names, since=args.since, until=args.to_date)
    print(f"{'TABLE':<12} {'STATUS':<8} {'WINDOW':<20} {'RECEIVED':>9} {'CHANGED':>8} {'INSERTED':>9} {'MARK':<11} SECONDS")
    for r in results:
        window = f"{r.window[0]}..{r.window[1]}" if r.window else "-"
        changed = r.merge.updated if r.merge else 0
        inserted = r.merge.inserted if r.merge else 0
        print(f"{r.sap_table:<12} {r.status:<8} {window:<20} {r.received:>9,} {changed:>8,} {inserted:>9,} "
              f"{r.mark or '-':<11} {r.seconds:>7.1f}")
    for r in results:
        if r.error:
            print(f"  {r.sap_table}: {r.error}")
    return 1 if any(r.status == csv_delta.FAILED for r in results) else 0


def _odata_refresh(args) -> int:
    """The daily OData refresh, by hand: the configured list, or one set."""
    from app.ingest import refresh

    if args.window and not args.set:
        print("--window names one set: use it with --set NAME.")
        return 2
    if args.set:
        entries = [refresh.parse_entry(f"{args.set}:{args.window}" if args.window else args.set)]
    else:
        entries = refresh.parse_sets(get_settings().odata_refresh_sets)
    if not entries:
        print("Nothing to refresh: ODATA_REFRESH_SETS is empty and no --set was given.")
        return 2
    print("OData refresh: " + "; ".join(e.describe() for e in entries) + "\n")

    summary = refresh.run_odata_refresh_cycle(entries, open_rows=False if args.no_open_rows else None)
    print(f"{'SET':<30} {'STATUS':<7} {'WINDOW':<34} {'ROWS':>8} {'OPEN KEYS':>9} {'UNDATED':>8} "
          f"{'SECONDS':>8}  MERGE")
    for s in summary["sets"]:
        status = "ok" if s["error"] is None else "FAILED"
        print(f"{s['name']:<30} {status:<7} {s['window']:<34} {s['rows']:>8,} {s['open_keys']:>9,} "
              f"{s['undated_keys']:>8,} {s['seconds']:>8.1f}  {s['raw'] or '-'}")
    for error in summary["errors"]:
        print(f"  {error}")
    return 1 if summary["failed"] else 0


def _open_docs(args) -> int:
    """The open-documents re-read, by hand: the configured list, or one set."""
    from app.ingest import open_docs

    names = [args.set] if args.set else get_settings().open_docs_set_list
    if not names:
        print("Nothing to re-read: OPEN_DOCS_SETS is empty and no --set was given.")
        return 2
    print("Open documents re-read: " + ", ".join(names) + "\n")

    summary = open_docs.run_open_docs_cycle(names)
    print(f"{'SET':<26} {'STATUS':<7} {'KEYS':>7} {'ROWS':>8} {'REQ':>5} {'GONE IN SAP':>11} {'SECONDS':>8}  MERGE")
    for s in summary["sets"]:
        status = "ok" if s["error"] is None else "FAILED"
        print(f"{s['name']:<26} {status:<7} {s['keys']:>7,} {s['rows']:>8,} {s['requests']:>5,} "
              f"{s['missing_in_sap']:>11,} {s['seconds']:>8.1f}  {s['raw'] or '-'}")
        if s["missing_sample"]:
            print(f"    no longer in SAP, e.g. {', '.join(s['missing_sample'])}")
        removed = s.get("removed")
        if removed:
            print(f"    tracked: {removed['new']} new, {removed['returned']} returned, {removed['confirmed']} confirmed, "
                  f"{removed['would_delete']} would be deleted, {removed['held']} held"
                  + (f" -- {removed['error']}" if removed["error"] else "")
                  + "  (this run never deletes; see --sap-removed)")
    for error in summary["errors"]:
        print(f"  {error}")
    return 1 if summary["failed"] else 0


def _sap_removed_list() -> int:
    """What the SAP-removed pass is tracking, newest first."""
    from app.ingest import sap_removed

    s = get_settings()
    print(f"SAP_REMOVED_ENABLED={s.sap_removed_enabled}  SAP_REMOVED_APPLY={s.sap_removed_apply}  "
          f"sets: {', '.join(s.sap_removed_set_list) or '-'}\n")
    try:
        rows = sap_removed.tracked()
    except Exception as exc:
        print(f"Could not read sap_removed_row: {exc}")
        return 1
    if not rows:
        print("Nothing tracked.")
        return 0
    print(f"{'ID':>6}  {'TABLE':<12} {'ROW':<22} {'STATUS':<9} {'MISSES':>6}  {'FIRST MISSED':<16} "
          f"{'LAST MISSED':<16} {'DELETED':<16}  NOTE")

    def when(moment) -> str:
        return moment.strftime("%Y-%m-%d %H:%M") if moment else "-"

    for r in rows:
        print(f"{r['id']:>6}  {r['raw_table']:<12} {r['row_key']:<22} {r['status']:<9} {r['miss_count']:>6}  "
              f"{when(r['first_missing_at']):<16} {when(r['last_missing_at']):<16} {when(r['deleted_at']):<16}  "
              f"{r['note'] or ''}")
    return 0


def _sap_removed_restore(row_id: int) -> int:
    """Put one deleted row back, under the delta's lock (SQL Server)."""
    from app.core.db import get_engine
    from app.ingest import sap_removed
    from app.ingest.scheduler import FULL_PULL_DELTA_WAIT_MS, LOCK_NAME, _Lock

    lock = None
    if get_engine().dialect.name == "mssql":
        lock = _Lock(LOCK_NAME, timeout_ms=FULL_PULL_DELTA_WAIT_MS)
        if not lock.acquire():
            print("A delta cycle held the ingest lock too long; nothing restored. Try again.")
            return 1
    try:
        print(sap_removed.restore(row_id))
        return 0
    except (LookupError, ValueError) as exc:
        print(exc)
        return 2
    finally:
        if lock is not None:
            lock.release()


def _first_load(args) -> int:
    """One set read whole and merged in blocks, under the delta's lock."""
    from app.core.db import get_engine
    from app.ingest.first_load import DEFAULT_BLOCK_ROWS, first_load
    from app.ingest.scheduler import FULL_PULL_DELTA_WAIT_MS, LOCK_NAME, _Lock

    if not args.set:
        print("Name the set: --first-load --set NAME, e.g. ReservationRequestDetailsSet.")
        return 2
    spec = spec_for(args.set)
    if args.start_at < 0:
        print("--start-at is a row number, 0 or more.")
        return 2

    # The hourly cycle merges into the same tables. Held for the whole load:
    # a cycle that ticks meanwhile finds the lock taken and skips that hour.
    lock = None
    if get_engine().dialect.name == "mssql":
        lock = _Lock(LOCK_NAME, timeout_ms=FULL_PULL_DELTA_WAIT_MS)
        if not lock.acquire():
            print("A delta cycle held the ingest lock too long; nothing loaded. Try again.")
            return 1
    try:
        result = first_load(
            spec, block_rows=args.block or DEFAULT_BLOCK_ROWS, start_at=args.start_at,
            progress=lambda line: print(line, flush=True),
        )
    finally:
        if lock is not None:
            lock.release()
    print(result.describe())
    return 0 if result.complete or (result.error is None and result.start_at) else 1


def _sync_audit(args) -> int:
    """The sync audit, by hand: the configured list, or one set."""
    from app.ingest import sync_audit

    names = [args.set] if args.set else get_settings().sync_audit_set_list
    if not names:
        print("Nothing to audit: SYNC_AUDIT_SETS is empty and no --set was given.")
        return 2
    print("Sync audit: " + ", ".join(names) + ("  (with repair)" if args.repair else "  (read-only)") + "\n")

    summary = sync_audit.run_sync_audit_cycle(names, sample=args.sample, repair=True if args.repair else None)
    print(f"{'SET':<26} {'STATUS':<7} {'DOCS':>5} {'SAP':>6} {'OURS':>6} {'SAME':>6} {'DIFFER':>6} "
          f"{'DRIFT':>6} {'NOTATN':>6} {'EMPTY':>6} {'NOT HERE':>8} {'NOT IN SAP':>10}  FIELDS")
    for s in summary["sets"]:
        status = "ok" if s["error"] is None else "FAILED"
        fields = ", ".join(f"{k}x{v}" for k, v in list(s["fields"].items())[:5]) or "-"
        empty = ", ".join(f"{k}x{v}" for k, v in list(s["empty_fields"].items())[:5])
        print(f"{s['name']:<26} {status:<7} {s['documents']:>5} {s['sap_rows']:>6} {s['our_rows']:>6} "
              f"{s['same']:>6} {s['differ']:>6} {s['drift_rate'] * 100:>5.1f}% {s['notation']:>6} "
              f"{s['empty_here']:>6} {s['missing_here']:>8} {s['missing_in_sap']:>10}  {fields}"
              + (f"  | empty here: {empty}" if empty else ""))
        for example in s["examples"]:
            print(f"    {example}")
    for error in summary["errors"]:
        print(f"  {error}")
    return 1 if summary["failed"] else 0


def _csv(args) -> int:
    """The CSV route: pull, load, or both, for one table or all of them."""
    from app.ingest.csv_load import load_all, load_table
    from app.ingest.csv_pull import pull_all, pull_one
    from app.ingest.csv_tables import configured_window, enabled_tables

    if not (args.all or args.table):
        print("Nothing selected: pass --all or --table NAME. See --help.")
        return 2

    # --all is every ENABLED table; one named with --table runs regardless.
    names = (
        [t.sap_table for t in enabled_tables()] if args.all else [args.table.upper()]
    )
    failures = 0

    if args.csv_pull:
        # Both or neither: a start with no end silently falls back to the
        # computed window, which is the behaviour the flag exists to avoid.
        if bool(args.from_date) != bool(args.to_date):
            print("--from-date and --to-date must be given together.")
            return 2

        window = {
            "from_date": args.from_date,
            "to_date": args.to_date,
            "years": args.years,
        }
        if args.from_date:
            span = f"{args.from_date}..{args.to_date} (explicit, every table)"
        elif args.years is not None:
            span = (
                f"transaction tables: last {args.years} year(s) (--years); master data whole"
                if args.years else "every table whole (--years 0)"
            )
        else:
            try:
                years, start, end = configured_window()
            except ValueError as exc:
                print(f"The CSV pull window settings are unusable: {exc}")
                return 2
            if start:
                span = f"transaction tables: {start}..{end} (CSV_PULL_FROM_DATE/TO_DATE); master data whole"
            elif years:
                span = f"transaction tables: last {years} year(s) (CSV_PULL_WINDOW_YEARS); master data whole"
            else:
                span = "every table whole -- full history (no window set)"

        if len(names) == 1:
            shape = "single table"
        else:
            size = args.batch_size if args.batch_size is not None else get_settings().csv_pull_batch_size
            shape = (
                f"in batches of {size}, each collected before the next"
                if size and 0 < size < len(names) and not args.no_wait
                else "fired together, then collected"
            )
        if args.all:
            for t in enabled_tables():
                if t.blocked:
                    print(f"  {t.sap_table}: fired for the record, expect a timeout -- {t.blocked}")
        print(f"CSV pull: {len(names)} table(s), {shape}")
        print(f"  window : {span}")
        print(f"  rows   : {args.max_rows or 'no cap -- full pull'}")
        print()

        results = (
            pull_all(
                max_rows=args.max_rows,
                tables=names,
                wait=not args.no_wait,
                batch_size=args.batch_size,
                **window,
            )
            if len(names) > 1
            else [
                pull_one(
                    names[0],
                    max_rows=args.max_rows,
                    wait=not args.no_wait,
                    **window,
                )
            ]
        )
        for result in results:
            mark = "ok " if result.ok else "FAIL"
            expected = result.expected_rows
            print(
                f"  [{mark}] {result.sap_table:<8} {result.status:<9} "
                f"{result.received_rows:>9,} row(s)"
                + (f" of {expected:,}" if expected else " (count unverified)")
                + f"  {result.received_chunks} chunk(s)"
            )
            if result.error:
                print(f"         {result.error}")
            if not result.ok:
                failures += 1

    if args.csv_load:
        print(f"\nCSV load into Azure SQL\n")
        results = (
            load_all(names, allow_unreconciled=args.allow_unstable)
            if len(names) > 1
            else [load_table(names[0], allow_unreconciled=args.allow_unstable)]
        )
        for result in results:
            mark = "ok " if result.ok else "FAIL"
            print(
                f"  [{mark}] {result.sap_table:<8} {result.rows:>9,} row(s), "
                f"{result.columns} column(s) -> {result.table}"
                + (f"  watermark={result.watermark}" if result.watermark else "")
            )
            if result.error:
                print(f"         {result.error}")
            if not result.ok:
                failures += 1
        if args.all:
            failures += _odata_only_tables()

    if args.csv_verify:
        failures += _csv_verify(names)

    if args.csv_download:
        failures += _csv_download(names, args)

    return 1 if failures else 0


def _odata_only_tables() -> int:
    """The tables no CSV extract fills -- Department Codes and the other small
    reference sets (app/ingest/odata_tables.py) -- read whole over OData and
    merged, so ``--csv-load --all`` leaves no raw table behind. Their SAP table
    name is not one the CSV job is known to accept, so they cannot ride the CSV
    request itself. The large ones are left to ``--first-load``. Returns
    failures."""
    from app.ingest.odata_tables import ODATA_TABLES
    from app.ingest.scheduler import run_odata_full_pull_cycle

    names = [t.entity_set for t in ODATA_TABLES if not t.first_load]
    print(f"\nOData-only tables, read whole and merged: {', '.join(names)}\n")
    summary = run_odata_full_pull_cycle(names)
    if summary["pulled"]:
        print(f"  [ok ] {summary['pulled']} set(s) merged into their raw tables")
    for error in summary["errors"]:
        print(f"  [FAIL] {error}")
    return summary["failed"]


def _csv_download(names: list[str], args) -> int:
    """Copy the newest landed file per table to local disk. Returns failures."""
    from pathlib import Path

    from app.ingest.csv_download import download

    if args.request_id and len(names) != 1:
        print("--request-id names one request: use it with --table, not --all.")
        return 1

    target, results = download(
        names,
        Path(args.download_to) if args.download_to else None,
        request_id=args.request_id,
    )
    print(f"\nCSV download -> {target}\n")
    failures = 0
    for r in results:
        if r.ok:
            rows = (
                f"{r.received_rows:,} of {r.expected_rows:,} row(s)"
                if r.received_rows is not None and r.expected_rows
                else "untracked delivery"
            )
            print(f"  [ok ] {r.sap_table:<12} {Path(r.local_path).name:<34} "
                  f"{r.bytes:>12,} bytes  {r.status or '-':<9} {rows}")
        else:
            failures += 1
            print(f"  [FAIL] {r.sap_table:<12} {r.error}")
    print(f"\n  manifest: {target / '_download_manifest.csv'}")
    if str(target).startswith("/home/"):
        print(f"  download as a zip from Kudu: /api/zip/{target.relative_to('/home').as_posix()}/")
    return failures


def _csv_verify(names: list[str]) -> int:
    """Per table: did the request complete, is the file there, are rows in SQL?

    Returns the number of tables that did not make it the whole way. A table
    nobody has pulled yet is reported, not counted as a failure -- absence of a
    pull is not the same thing as a broken one.
    """
    from sqlalchemy import select, text

    from app.core.db import get_engine, get_sessionmaker
    from app.core.storage import get_storage
    from app.ingest.csv_tables import csv_table
    from app.models.csv_extract import CsvExtractRequest

    storage = get_storage()
    engine = get_engine()
    gaps = 0

    print("\n" + "=" * 96)
    print("VERIFY: request -> file in storage -> rows in Azure SQL")
    print("=" * 96)
    print(f"{'TABLE':<8}{'REQUEST':<12}{'RECEIVED':>10}{'EXPECTED':>10}"
          f"{'FILE':>14}{'SQL ROWS':>10}{'COLS':>6}  VERDICT")

    with get_sessionmaker()() as session:
        for name in names:
            spec = csv_table(name)

            record = session.scalars(
                select(CsvExtractRequest)
                .where(CsvExtractRequest.sap_table == spec.sap_table)
                .order_by(CsvExtractRequest.fired_at.desc())
            ).first()

            if record is None:
                print(f"{spec.sap_table:<8}{'-':<12}{'-':>10}{'-':>10}"
                      f"{'-':>14}{'-':>10}{'-':>6}  never pulled")
                continue

            # Storage
            size = "-"
            if record.data_key:
                try:
                    size = f"{storage.stat(record.data_key).size:,}"
                except Exception:
                    size = "MISSING"

            # Azure SQL
            rows = cols = "-"
            try:
                with engine.connect() as connection:
                    cols = connection.execute(
                        text(
                            "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                            "WHERE TABLE_NAME = :t"
                        ),
                        {"t": spec.raw_table},
                    ).scalar()
                    if cols:
                        # Table name comes from our own register, never input.
                        rows = connection.execute(
                            text(f"SELECT COUNT(*) FROM {spec.raw_table}")
                        ).scalar()
                    else:
                        cols, rows = 0, 0
            except Exception as exc:
                rows, cols = "ERR", "ERR"
                logger.debug("%s: could not read SQL (%s)", spec.sap_table, exc)

            verdict = _verdict_for(record, size, rows)
            if verdict != "ok":
                gaps += 1

            expected = f"{record.expected_rows:,}" if record.expected_rows else "?"
            print(
                f"{spec.sap_table:<8}{record.status:<12}"
                f"{record.received_rows:>10,}{expected:>10}"
                f"{size:>14}{rows if isinstance(rows, str) else f'{rows:,}':>10}"
                f"{cols:>6}  {verdict}"
            )

    print("=" * 96)
    print(
        f"{len(names) - gaps} of {len(names)} table(s) made it to Azure SQL."
        if not gaps
        else f"{gaps} of {len(names)} table(s) did not reach Azure SQL -- see above."
    )
    return gaps


def _verdict_for(record, size, rows) -> str:
    """One phrase saying where this table stopped."""
    if record.status == "open":
        return "delivery still open"
    if record.status == "timeout":
        return "SAP acked, delivered nothing"
    if record.status == "failed":
        return f"pull failed ({(record.error or '')[:40]})"
    if size == "MISSING":
        return "complete but the file is gone"
    if record.loaded_at is None:
        return "landed, not loaded -- run --csv-load"
    if isinstance(rows, str):
        return "loaded, SQL unreadable"
    if rows == 0:
        return "loaded 0 rows"
    return "ok"


def _csv_status() -> int:
    """Recent extract requests, newest first."""
    from sqlalchemy import select

    from app.core.db import get_sessionmaker
    from app.models.csv_extract import CsvExtractRequest

    with get_sessionmaker()() as session:
        rows = list(
            session.scalars(
                select(CsvExtractRequest)
                .order_by(CsvExtractRequest.fired_at.desc())
                .limit(25)
            )
        )

    if not rows:
        print("No CSV extract requests recorded yet.")
        return 0

    print(f"{'REQUEST':<22}{'TABLE':<8}{'STATUS':<10}{'ROWS':>12}"
          f"{'EXPECTED':>12}{'CHUNKS':>8}  LOADED")
    for row in rows:
        print(
            f"{row.request_id:<22}{row.sap_table:<8}{row.status:<10}"
            f"{row.received_rows:>12,}"
            f"{(f'{row.expected_rows:,}' if row.expected_rows else '-'):>12}"
            f"{row.received_chunks:>8}  "
            f"{'yes' if row.loaded_at else 'no'}"
        )
        if row.error:
            print(f"    {row.error}")
    return 0


def _abandon() -> int:
    from app.ingest.csv_pull import abandon_open

    closed = abandon_open()
    print(
        f"Closed {closed} open request(s)."
        if closed
        else "No open request; nothing to abandon."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings)

    if args.list:
        return _list()
    if args.sap_system:
        return _sap_system()
    if args.adopt_sap_system:
        return _adopt_sap_system()

    if args.abandon:
        return _abandon()
    if args.csv_status:
        return _csv_status()
    if args.csv_delta:
        return _csv_delta(args)
    if args.odata_refresh:
        return _odata_refresh(args)
    if args.open_docs:
        return _open_docs(args)
    if args.sap_removed:
        return _sap_removed_list()
    if args.sap_removed_restore is not None:
        return _sap_removed_restore(args.sap_removed_restore)
    if args.sync_audit:
        return _sync_audit(args)
    if args.first_load:
        return _first_load(args)
    if args.csv_pull or args.csv_load or args.csv_verify or args.csv_download:
        return _csv(args)

    if not (args.fetch or args.load):
        print("Nothing to do: pass --fetch, --load, or both. See --help.")
        return 2
    if not (args.all or args.set):
        print("Nothing selected: pass --all or --set NAME. See --help.")
        return 2

    try:
        # --all leaves out the sets INGEST_DISABLED_SETS switches off; one
        # named with --set runs regardless, so a switched-off set can still be
        # re-tested by hand.
        chosen: tuple[IngestSpec, ...] = (
            tuple(s for s in specs() if not s.disabled) if args.all else (spec_for(args.set),)
        )
    except KeyError as exc:
        print(exc)
        return 2

    root = settings.ingest_prefix
    mode = MODE_DELTA if args.delta else MODE_FULL
    failures = 0

    if mode == MODE_DELTA:
        # Refuse an unverified set before the first request rather than
        # after a "delta" has quietly pulled it whole. Per set, the same
        # rule the scheduler applies: the verified sets run, the others are
        # named. See manifest.verified_deltas.
        if args.all:
            # A set with no runnable delta is not "pulled in full as a
            # fallback" here: CDPOS was 940,000 rows over OData before it had
            # a date, and the CSV route covers such a set.
            runnable = [s for s in specs() if s.runnable_delta is not None]
            verified, unverified = verified_deltas(runnable)
            chosen = tuple(verified)
            blocked = [s for s in specs() if s.delta is not None and s.blocked]
            left_out = [
                s.name for s in specs()
                if s.runnable_delta is None and not (s.delta is not None and s.blocked)
            ]
            print(
                f"--delta --all: {len(chosen)} set(s) have a delta that can run "
                f"({', '.join(s.name for s in chosen)})."
            )
            for name, why in unverified.items():
                print(f"  {name}: delta declared but not measured HONOURED on this system -- {why}")
            for s in blocked:
                print(f"  {s.name}: delta declared but {s.blocked}")
            print(f"Left to the CSV route: {', '.join(left_out)}.\n")
            if not chosen:
                print("Nothing verified to run. Re-probe (python -m app.ingest.delta_probe), or run --full.")
                return 1
        else:
            _, unverified = verified_deltas(chosen)
            if unverified:
                print("This delta is not verified against live SAP on this system:")
                for name, why in unverified.items():
                    print(f"  {name}: {why}")
                print("\nRe-probe it (python -m app.ingest.delta_probe --set NAME), or run --full.")
                return 1

    loaded_by_sweep = False

    if args.fetch:
        try:
            storage = get_storage()
        except StorageNotConfiguredError as exc:
            print(f"Cannot reach storage.\n  {exc}")
            return 1

        client = SapClient()

        if mode == MODE_DELTA:
            report = run_delta_sweep(
                chosen, root=root, client=client, storage=storage,
                since=args.since, load=args.load,
            )
            _report("FETCHED", report.fetch_rows())
            if args.load:
                _report("LOADED", report.load_rows())
                loaded_by_sweep = True
                for outcome in report.outcomes:
                    if outcome.load is not None and outcome.load.raw:
                        print(f"  {outcome.name}: raw {outcome.load.raw}")
            for name in report.baselined:
                print(f"  {name}: no raw_ or odata_ table with rows yet, pulled in full to build the baseline")
            for name, mark in report.seeded.items():
                print(f"  {name}: no watermark; seeded {mark} from the day its table was loaded, ran as an increment")
            for name, mark in report.advanced.items():
                print(f"  {name}: watermark -> {mark}")
            for name, why in report.held.items():
                print(f"  {name}: watermark HELD -- {why}")
            for outcome in report.outcomes:
                if outcome.status != "ok" and outcome.detail:
                    print(f"  {outcome.name}: {outcome.detail}")
            failures += report.failures
        else:
            results = []
            for spec in chosen:
                outcome = fetch_set(
                    spec, root=root, client=client, storage=storage, mode=MODE_FULL
                )
                status = (
                    "ok" if outcome.ok
                    else ("UNSTABLE" if outcome.error is None else "FAILED")
                )
                failures += 0 if outcome.ok else 1
                results.append((spec.name, status, outcome.rows, outcome.seconds))
            _report("FETCHED", results)

    if args.load and not loaded_by_sweep:
        results = []
        outcomes = []
        for spec in chosen:
            outcome = load_set(
                spec, root=root, allow_unstable=args.allow_unstable
            )
            outcomes.append(outcome)
            failures += 1 if outcome.status == STATUS_FAILED else 0
            results.append((spec.name, outcome.status, outcome.rows, outcome.seconds))
        _report("LOADED", results)
        for outcome in outcomes:
            if outcome.raw:
                print(f"  {outcome.entity_set}: raw {outcome.raw}")

    if failures:
        print(f"\n{failures} set(s) did not complete. See the log above.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
