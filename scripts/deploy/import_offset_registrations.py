#!/usr/bin/env python3
"""Restore offset registrations from a JSON backup by topping up a database.

    python scripts/deploy/import_offset_registrations.py backups/offsets-20260801T030000Z.json
    python scripts/deploy/import_offset_registrations.py SNAPSHOT.json --db ./backend/offsets-live.db
    python scripts/deploy/import_offset_registrations.py SNAPSHOT.json --db ./restored.db   # new file
    python scripts/deploy/import_offset_registrations.py SNAPSHOT.json --dry-run
    python scripts/deploy/import_offset_registrations.py backups/offsets-prepush-….db --db EDITED.db

The source is a JSON export (/api/admin/export, backup_offsets.py, or a pledge
snapshot in /data/backups/) or a SQLite copy (*.db, opened read-only), e.g. the
backups/offsets-prepush-*.db that push_offsets_db.sh saves when it refuses. Only rows that are missing are inserted, with their
original timestamps, status and pool; existing rows are never changed or
deleted, so running it against a live copy is safe. Events keep their ids
where the id is free. An existing database is snapshotted first (in
``snapshots/`` next to it), and everything is applied in one transaction.

--db defaults to OFFSET_DB_PATH (as for manage_offset_registrations.py).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = PROJECT_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import offset_api  # noqa: E402

EVENT_MATCH = ("attendee_id", "event", "created_at")


def _load_db(path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        regs = [dict(r) for r in conn.execute("SELECT * FROM registrations")]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        events = (
            [dict(r) for r in conn.execute("SELECT * FROM registration_events ORDER BY id")]
            if "registration_events" in tables
            else []
        )
    finally:
        conn.close()
    return {"registrations": regs, "events": events}


def _load(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if path.suffix == ".db":
        payload: Any = _load_db(path)
    else:
        payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: not a JSON object")
    regs, events = payload.get("registrations"), payload.get("events")
    if not isinstance(regs, list):
        raise ValueError(f"{path}: no 'registrations' list")
    if events is None:
        events = []
    if not isinstance(events, list):
        raise ValueError(f"{path}: 'events' is not a list")
    for row in regs:
        if not isinstance(row, dict) or not row.get("attendee_id") or not row.get("created_at"):
            raise ValueError(f"{path}: registration without attendee_id/created_at: {row!r}")
    for row in events:
        if not isinstance(row, dict) or not all(row.get(k) for k in EVENT_MATCH):
            raise ValueError(f"{path}: event without attendee_id/event/created_at: {row!r}")
    return regs, events


def _snapshot(db: Path) -> Path:
    target_dir = db.parent / "snapshots"
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = target_dir / f"{db.stem}-{stamp}-import.db"
    n = 1
    while target.exists():
        target = target_dir / f"{db.stem}-{stamp}-import-{n}.db"
        n += 1
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def import_snapshot(
    snapshot: Path, db: Path, *, dry_run: bool = False
) -> dict[str, Any]:
    regs, events = _load(snapshot)
    existed = db.is_file() and db.stat().st_size > 0
    if dry_run and not existed:
        return {"registrations_added": len(regs), "events_added": len(events),
                "registrations_present": 0, "events_present": 0, "conflicts": [],
                "events_renumbered": 0, "snapshot": None, "dry_run": True}

    backup = _snapshot(db) if existed and not dry_run else None
    if not dry_run:
        previous = os.environ.get("OFFSET_DB_PATH")
        os.environ["OFFSET_DB_PATH"] = str(db)
        try:
            offset_api._init_db()  # same schema/migrations the server uses
        finally:
            if previous is None:
                os.environ.pop("OFFSET_DB_PATH", None)
            else:
                os.environ["OFFSET_DB_PATH"] = previous

    uri = f"file:{db}?mode=ro" if dry_run else str(db)
    conn = sqlite3.connect(uri, uri=dry_run)
    conn.row_factory = sqlite3.Row
    result: dict[str, Any] = {
        "registrations_added": 0, "registrations_present": 0, "conflicts": [],
        "events_added": 0, "events_present": 0, "events_renumbered": 0,
        "snapshot": str(backup) if backup else None, "dry_run": dry_run,
    }
    try:
        reg_cols = set(_columns(conn, "registrations"))
        existing_ids = {r[0] for r in conn.execute("SELECT attendee_id FROM registrations")}
        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
        for row in regs:
            if row["attendee_id"] in existing_ids:
                result["registrations_present"] += 1
                continue
            cols = [c for c in row if c in reg_cols]
            if dry_run:
                result["registrations_added"] += 1
                continue
            try:
                conn.execute(
                    f"INSERT INTO registrations ({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' for _ in cols)})",
                    [row[c] for c in cols],
                )
                existing_ids.add(row["attendee_id"])
                result["registrations_added"] += 1
            except sqlite3.IntegrityError as exc:
                # e.g. the same person already holds an active pledge under
                # another id. Leave the live row alone and report it.
                result["conflicts"].append({"attendee_id": row["attendee_id"], "error": str(exc)})

        event_cols = set(_columns(conn, "registration_events"))
        by_id = {
            r["id"]: tuple(r[k] for k in EVENT_MATCH)
            for r in conn.execute("SELECT id, attendee_id, event, created_at FROM registration_events")
        }
        present = Counter(by_id.values())  # counts, so repeated identical events survive
        for row in events:
            key = tuple(row[k] for k in EVENT_MATCH)
            if present[key] > 0:
                present[key] -= 1
                result["events_present"] += 1
                continue
            cols = [c for c in row if c in event_cols]
            if row.get("id") in by_id:
                cols.remove("id")  # id taken by a different event: append with a new id
                result["events_renumbered"] += 1
            if not dry_run:
                cursor = conn.execute(
                    f"INSERT INTO registration_events ({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' for _ in cols)})",
                    [row[c] for c in cols],
                )
                by_id[cursor.lastrowid] = key
            result["events_added"] += 1
        if not dry_run:
            conn.commit()
    except BaseException:
        if not dry_run:
            conn.rollback()
        raise
    finally:
        conn.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Top up an offsets database from a JSON backup.")
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--db", type=Path, default=None, help="target (default OFFSET_DB_PATH)")
    parser.add_argument("--dry-run", action="store_true", help="report only; change nothing")
    args = parser.parse_args(argv)
    db = (args.db or Path(offset_api._db_path())).expanduser()

    result = import_snapshot(args.snapshot.expanduser(), db, dry_run=args.dry_run)
    verb = "Would add" if args.dry_run else "Added"
    print(
        f"{verb} {result['registrations_added']} registration(s) and {result['events_added']} "
        f"event(s) to {db}; {result['registrations_present']} / {result['events_present']} "
        "already present."
    )
    if result["events_renumbered"]:
        print(f"{result['events_renumbered']} event(s) got new ids (their old id was taken).")
    if result["snapshot"]:
        print(f"Snapshot of the previous file: {result['snapshot']}")
    for conflict in result["conflicts"]:
        print(f"NOT imported {conflict['attendee_id']}: {conflict['error']}", file=sys.stderr)
    return 1 if result["conflicts"] else 0


if __name__ == "__main__":
    sys.exit(main())
