#!/usr/bin/env python3
"""Copy the offset ledger somewhere other than the Fly volume.

    # Pull from the live API (needs the ADMIN_TOKEN Fly secret):
    ADMIN_TOKEN=… python scripts/deploy/backup_offsets.py --dir ~/OneDrive/icrs-offset-backups

    # Or snapshot a local copy of the database (e.g. after flyctl ssh sftp get):
    python scripts/deploy/backup_offsets.py --db ./backend/offsets-live.db

Each run writes ``offsets-<UTC stamp>.json`` (plus ``.db`` with --db) atomically,
never overwrites an existing file, and then keeps the newest ``--keep`` (default 30)
of the snapshots this script made; other files in the folder are never touched.
Snapshots contain names, so the destination must be private (``backups/`` is
gitignored). Exits non-zero on any failure, so a scheduled run that breaks is
visible (cron mails the output; launchd logs it).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://icrs-offset-api.fly.dev/api/admin/export"
DEFAULT_DIR = Path("backups")
SNAPSHOT_RE = re.compile(r"^offsets-(\d{8}T\d{6}Z)(?:-(\d+))?\.(json|db)$")


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _unused_stem(directory: Path, stamp: str) -> str:
    """offsets-<stamp>, or offsets-<stamp>-N if that name (either extension) is taken."""
    stem = f"offsets-{stamp}"
    n = 1
    while (directory / f"{stem}.json").exists() or (directory / f"{stem}.db").exists():
        stem = f"offsets-{stamp}-{n}"
        n += 1
    return stem


def _write_new_file(path: Path, data: bytes) -> None:
    """Write via a temp file in the same folder; refuse to replace an existing file."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)  # fails if path exists: never overwrite
    finally:
        os.unlink(tmp)


def _validate(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("export is not a JSON object")
    for key in ("registrations", "events"):
        if not isinstance(payload.get(key), list):
            raise ValueError(f"export has no '{key}' list")
    return payload


def fetch_export(url: str, token: str, timeout: float = 60) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "icrs-offset-backup",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return _validate(json.loads(response.read().decode("utf-8")))


def export_local_db(db_path: Path) -> dict[str, Any]:
    """Same shape as /api/admin/export, read from a local file (read-only)."""
    if not db_path.is_file():
        raise FileNotFoundError(db_path)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        registrations = [
            dict(r) for r in conn.execute("SELECT * FROM registrations ORDER BY created_at ASC")
        ]
        events = [dict(r) for r in conn.execute("SELECT * FROM registration_events ORDER BY id ASC")]
    finally:
        conn.close()
    return {
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": str(db_path),
        "registrations": registrations,
        "events": events,
    }


def _copy_db(source: Path, target: Path) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    os.close(fd)
    try:
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.link(tmp, target)
    finally:
        os.unlink(tmp)


def prune(directory: Path, keep: int) -> list[Path]:
    """Keep the newest ``keep`` snapshot stems made by this script (0 = keep all)."""
    if keep <= 0:
        return []
    stems: dict[str, list[Path]] = {}
    for path in directory.iterdir():
        match = SNAPSHOT_RE.match(path.name)
        if match:
            key = (match.group(1), int(match.group(2) or 0))
            stems.setdefault(key, []).append(path)
    ordered = sorted(stems)
    removed: list[Path] = []
    for key in ordered[:-keep]:
        for path in stems[key]:
            path.unlink()
            removed.append(path)
    return removed


def _latest_registration_count(directory: Path) -> int | None:
    snaps = sorted(
        (p for p in directory.glob("offsets-*.json") if SNAPSHOT_RE.match(p.name)),
        key=lambda p: (SNAPSHOT_RE.match(p.name).group(1), int(SNAPSHOT_RE.match(p.name).group(2) or 0)),
    )
    if not snaps:
        return None
    try:
        return len(json.loads(snaps[-1].read_text(encoding="utf-8")).get("registrations") or [])
    except (OSError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Back up the offset ledger off the Fly volume.")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--url", default=None, help=f"admin export URL (default {DEFAULT_URL})")
    source.add_argument("--db", type=Path, help="snapshot this local SQLite file instead of the API")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="destination folder (private!)")
    parser.add_argument("--keep", type=int, default=30, help="snapshots to keep; 0 keeps all")
    args = parser.parse_args(argv)

    directory = args.dir.expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    previous = _latest_registration_count(directory)

    try:
        if args.db:
            payload = export_local_db(args.db.expanduser())
        else:
            token = os.environ.get("ADMIN_TOKEN", "").strip()
            if not token:
                print("ADMIN_TOKEN is not set (or use --db PATH).", file=sys.stderr)
                return 2
            payload = fetch_export(args.url or DEFAULT_URL, token)
    except (OSError, ValueError, urllib.error.URLError, sqlite3.Error) as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        return 1

    stem = _unused_stem(directory, _stamp())
    json_path = directory / f"{stem}.json"
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    _write_new_file(json_path, body)
    written = [json_path]
    if args.db:
        db_copy = directory / f"{stem}.db"
        _copy_db(args.db.expanduser(), db_copy)
        written.append(db_copy)

    count = len(payload["registrations"])
    print(
        f"Wrote {', '.join(str(p) for p in written)}: "
        f"{count} registrations, {len(payload['events'])} events."
    )
    if previous is not None and count < previous:
        # The API never deletes rows, so a shrinking ledger means something is
        # wrong upstream. Keep every older snapshot (no pruning) and fail loudly.
        print(
            f"WARNING: fewer registrations than the previous snapshot ({count} < {previous}); "
            "nothing pruned.",
            file=sys.stderr,
        )
        return 3
    removed = prune(directory, args.keep)
    if removed:
        print(f"Pruned {len(removed)} old file(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
