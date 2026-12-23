#!/usr/bin/env python3
"""Compare offset ledgers so a push or restore can never drop pledges.

Every change to the ledger (pledge, revoke, approve, hold) writes a row to
``registration_events``, so a candidate database is safe to put live only if
it holds every registration and every event the live database has.

    python scripts/deploy/offsets_ledger.py compare LIVE.db CANDIDATE.db
        exit 0: CANDIDATE contains everything in LIVE
        exit 1: CANDIDATE is missing rows (they are listed)

    python scripts/deploy/offsets_ledger.py fingerprint DB
        prints {"registrations": N, "events": N, "max_event_id": N}

Read-only: both databases are opened with mode=ro.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

EVENT_KEY_COLUMNS = ("attendee_id", "event", "created_at")


def _connect_ro(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def fingerprint(path: Path) -> dict[str, int]:
    """Counts that change whenever the ledger changes."""
    conn = _connect_ro(path)
    try:
        regs = (
            conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]
            if _has_table(conn, "registrations")
            else 0
        )
        if _has_table(conn, "registration_events"):
            events, max_id = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM registration_events"
            ).fetchone()
        else:
            events, max_id = 0, 0
    finally:
        conn.close()
    return {"registrations": int(regs), "events": int(events), "max_event_id": int(max_id)}


def missing_from(live: Path, candidate: Path) -> dict[str, list[dict[str, Any]]]:
    """Rows in ``live`` that ``candidate`` lacks.

    Registrations are matched by attendee_id. Events are matched by content
    (attendee_id, event, created_at), counting repeats, so an event that a merge
    had to give a new id still counts as present.
    """
    live_conn = _connect_ro(live)
    cand_conn = _connect_ro(candidate)
    try:
        cand_regs: set[str] = set()
        if _has_table(cand_conn, "registrations"):
            cand_regs = {
                row["attendee_id"]
                for row in cand_conn.execute("SELECT attendee_id FROM registrations")
            }
        cand_events: Counter[tuple] = Counter()
        if _has_table(cand_conn, "registration_events"):
            cols = ", ".join(EVENT_KEY_COLUMNS)
            cand_events = Counter(
                tuple(row) for row in cand_conn.execute(f"SELECT {cols} FROM registration_events")
            )

        missing_regs: list[dict[str, Any]] = []
        if _has_table(live_conn, "registrations"):
            for row in live_conn.execute(
                "SELECT attendee_id, created_at FROM registrations ORDER BY created_at"
            ):
                if row["attendee_id"] not in cand_regs:
                    missing_regs.append(dict(row))

        missing_events: list[dict[str, Any]] = []
        if _has_table(live_conn, "registration_events"):
            cols = ", ".join(EVENT_KEY_COLUMNS)
            for row in live_conn.execute(
                f"SELECT id, {cols} FROM registration_events ORDER BY id"
            ):
                key = tuple(row[c] for c in EVENT_KEY_COLUMNS)
                if cand_events[key] > 0:
                    cand_events[key] -= 1
                else:
                    missing_events.append(dict(row))
    finally:
        live_conn.close()
        cand_conn.close()
    return {"registrations": missing_regs, "events": missing_events}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    cmp_parser = sub.add_parser("compare", help="Does CANDIDATE contain everything in LIVE?")
    cmp_parser.add_argument("live", type=Path)
    cmp_parser.add_argument("candidate", type=Path)
    fp_parser = sub.add_parser("fingerprint", help="Print row counts as JSON")
    fp_parser.add_argument("db", type=Path)
    args = parser.parse_args(argv)

    if args.command == "fingerprint":
        print(json.dumps(fingerprint(args.db), sort_keys=True))
        return 0

    missing = missing_from(args.live, args.candidate)
    regs, events = missing["registrations"], missing["events"]
    if not regs and not events:
        live_fp, cand_fp = fingerprint(args.live), fingerprint(args.candidate)
        print(
            f"OK: {args.candidate} contains all {live_fp['registrations']} registrations and "
            f"{live_fp['events']} events of {args.live} "
            f"(candidate has {cand_fp['registrations']} / {cand_fp['events']})."
        )
        return 0

    print(
        f"REFUSING: {args.candidate} is missing {len(regs)} registration(s) and "
        f"{len(events)} event(s) that exist in {args.live}:",
        file=sys.stderr,
    )
    for row in regs[:20]:
        print(f"  registration {row['attendee_id']}  created {row['created_at']}", file=sys.stderr)
    for row in events[:20]:
        print(
            f"  event #{row['id']} {row['event']} {row['attendee_id']}  {row['created_at']}",
            file=sys.stderr,
        )
    if len(regs) > 20 or len(events) > 20:
        print("  …", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
