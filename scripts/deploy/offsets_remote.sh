#!/usr/bin/env bash
# Look at or change pledges directly on the live Fly volume, without the
# download -> edit -> push round trip.
#
#   scripts/deploy/offsets_remote.sh recent [N]          # newest N rows (default 10)
#   scripts/deploy/offsets_remote.sh show ID              # one row + its audit trail
#   scripts/deploy/offsets_remote.sh revoke ID [REASON]   # exclude from totals
#   scripts/deploy/offsets_remote.sh approve ID [REASON]  # publish a pending row
#
# Rows are never deleted: revoke sets status=revoked and appends an event, the
# same as manage_offset_registrations.py. Before any change the live DB is
# copied to /data/manual-snapshots/ on the volume. A revoked id that pledges
# again through the site is simply republished.
#
# Env: FLY_APP (default icrs-offset-api).
set -euo pipefail

APP="${FLY_APP:-icrs-offset-api}"
CMD="${1:-}"
case "$CMD" in
  recent|show|revoke|approve) ;;
  *) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
shift
for arg in "$@"; do
  # Arguments travel through a remote shell: keep them to safe characters.
  if [[ ! "$arg" =~ ^[A-Za-z0-9._:\ -]{1,80}$ ]]; then
    echo "Refusing argument with unusual characters: $arg" >&2
    exit 2
  fi
done

read -r -d '' REMOTE_PY <<'PY' || true
import os, sqlite3, sys
from datetime import UTC, datetime

DB = os.environ.get("OFFSET_DB_PATH", "/data/offsets.db")
cmd, args = sys.argv[1], sys.argv[2:]
now = datetime.now(UTC)

def connect():
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn

def describe(r):
    return (f"{r['attendee_id']}  {r['status']:<9}  {r['created_at']}  "
            f"pool={r['pool'] or '-'}  name={r['name'] or '-'}  "
            f"affiliation={r['affiliation_key'] or '-'}")

def need_id():
    if not args or not args[0].startswith("offset-"):
        sys.exit("Give an attendee id like offset-1a2b3c4d.")
    return args[0]

if cmd == "recent":
    n = int(args[0]) if args else 10
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM registrations ORDER BY created_at DESC LIMIT ?", (n,)
        ).fetchall()
        counts = conn.execute(
            "SELECT status, COUNT(*) c FROM registrations GROUP BY status"
        ).fetchall()
    for r in rows:
        print(describe(r))
    print("Totals:", ", ".join(f"{c['status']} {c['c']}" for c in counts))
elif cmd == "show":
    aid = need_id()
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM registrations WHERE attendee_id = ?", (aid,)
        ).fetchone()
        events = conn.execute(
            "SELECT * FROM registration_events WHERE attendee_id = ? ORDER BY id",
            (aid,),
        ).fetchall()
    print(describe(row) if row else f"No registration {aid}.")
    for e in events:
        print(f"  {e['created_at']}  {e['event']:<10} source={e['source'] or '-'}")
else:
    aid = need_id()
    reason = " ".join(args[1:]) or "manual"
    status, event = ("revoked", "revoked") if cmd == "revoke" else ("published", "approved")
    snap_dir = "/data/manual-snapshots"
    os.makedirs(snap_dir, exist_ok=True)
    snap = f"{snap_dir}/offsets-before-{event}-{now:%Y%m%dT%H%M%SZ}.db"
    with connect() as src, sqlite3.connect(snap) as dst:
        src.backup(dst)
    with connect() as conn:
        cur = conn.execute(
            "UPDATE registrations SET status = ?, revoked = ? "
            "WHERE attendee_id = ? AND status != ?",
            (status, 1 if status == "revoked" else 0, aid, status),
        )
        if cur.rowcount != 1:
            print(f"No change: {aid} is missing or already {status}.")
            sys.exit(1)
        conn.execute(
            "INSERT INTO registration_events "
            "(attendee_id, event, name, source, client_hint, created_at) "
            "VALUES (?, ?, NULL, ?, NULL, ?)",
            (aid, event, reason, now.isoformat(timespec="seconds")),
        )
        row = conn.execute(
            "SELECT * FROM registrations WHERE attendee_id = ?", (aid,)
        ).fetchone()
    print(f"{event.capitalize()}: {describe(row)}")
    print(f"Snapshot before change: {snap}")
PY

B64="$(printf '%s' "$REMOTE_PY" | base64 | tr -d '\n')"
QUOTED_ARGS=""
for arg in "$CMD" "$@"; do QUOTED_ARGS+=" \"$arg\""; done
flyctl ssh console -a "$APP" --quiet -C \
  "sh -c 'echo $B64 | base64 -d > /tmp/offsets_remote.py && python /tmp/offsets_remote.py$QUOTED_ARGS'"
