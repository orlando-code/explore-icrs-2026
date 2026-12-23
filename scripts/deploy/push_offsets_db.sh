#!/usr/bin/env bash
# Push a local SQLite ledger to the Fly volume — without ever dropping live pledges.
#
#   scripts/deploy/push_offsets_db.sh [LOCAL_DB]          (default ./backend/offsets-live.db)
#
# Steps:
#   1. Take a consistent snapshot of the live /data/offsets.db and download it to
#      ./backups/offsets-prepush-<stamp>.db (kept: it is also a backup).
#   2. Refuse unless LOCAL_DB contains every registration and event in that
#      snapshot (scripts/deploy/offsets_ledger.py compare). FORCE_PUSH=1 overrides,
#      for a deliberate rollback — the downloaded snapshot still holds the rows.
#   3. Upload LOCAL_DB to a temp file and swap it in, but only if the live ledger
#      has not changed since step 1 (a pledge in between aborts the swap).
#      The previous live file is kept as offsets.db.bak (prior bak → .bak.prev).
#   4. Restart the machine so the API reopens the new file, then check /health.
#
# Why not stop the machine + sftp put /data/offsets.db?
#   - fly ssh sftp needs a running VM (fails when the machine is stopped)
#   - fly ssh sftp refuses to overwrite an existing path
#   - python:3.12-slim has no pkill
#
# Env: FLY_APP (default icrs-offset-api), FLY_MACHINE (default: the app's only
# machine, looked up with flyctl), FORCE_PUSH=1 (skip the step-2 refusal).

set -euo pipefail

APP="${FLY_APP:-icrs-offset-api}"
LOCAL_DB="${1:-./backend/offsets-live.db}"
REMOTE_TMP="/data/offsets-replacement.db"
REMOTE_CHECK="/data/offsets-pushcheck.db"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LEDGER="$SCRIPT_DIR/offsets_ledger.py"
PYTHON="${PYTHON:-python3}"

if [[ ! -f "$LOCAL_DB" ]]; then
  echo "Local database not found: $LOCAL_DB" >&2
  exit 1
fi
"$PYTHON" -c "
import sqlite3, sys
c = sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True)
r = c.execute('PRAGMA quick_check').fetchone()[0]
sys.exit(0 if r == 'ok' else 'integrity check failed: ' + r)
" "$LOCAL_DB"

if [[ -n "${FLY_MACHINE:-}" ]]; then
  MACHINE="$FLY_MACHINE"
else
  MACHINE="$(flyctl machine list -a "$APP" --json | "$PYTHON" -c '
import json, sys
ids = [m.get("id") for m in json.load(sys.stdin) if m.get("id")]
if len(ids) != 1:
    sys.exit("expected exactly one machine, found %d: %s (set FLY_MACHINE)" % (len(ids), ", ".join(ids)))
print(ids[0])
')"
fi
echo "App $APP, machine $MACHINE"

# --- 1. Snapshot the live ledger and download it ---------------------------
echo "Snapshotting live database"
flyctl ssh console -a "$APP" --machine "$MACHINE" -C "python3 -c \"
import os, sqlite3
d = '/data/offsets.db'
p = '$REMOTE_CHECK'
if os.path.exists(p):
    os.remove(p)
if os.path.exists(d) and os.path.getsize(d) > 0:
    s = sqlite3.connect('file:' + d + '?mode=ro', uri=True)
    t = sqlite3.connect(p)
    s.backup(t)
    t.close()
    s.close()
    print('snapshot ok')
else:
    print('no live database')
\""

mkdir -p ./backups
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
PREPUSH="./backups/offsets-prepush-$STAMP.db"
HAVE_LIVE=0
if flyctl ssh sftp get "$REMOTE_CHECK" "$PREPUSH" -a "$APP" --machine "$MACHINE" 2>/dev/null \
    && [[ -s "$PREPUSH" ]]; then
  HAVE_LIVE=1
  echo "Saved live snapshot: $PREPUSH"
  flyctl ssh console -a "$APP" --machine "$MACHINE" -C "rm -f $REMOTE_CHECK" >/dev/null
else
  echo "No live database to compare against (fresh volume)."
fi

# --- 2. Refuse if the upload would drop anything ----------------------------
if [[ "$HAVE_LIVE" == 1 ]]; then
  read -r EXP_REGS EXP_EVENTS EXP_MAX < <("$PYTHON" -c "
import json, subprocess, sys
fp = json.loads(subprocess.check_output([sys.executable, sys.argv[1], 'fingerprint', sys.argv[2]]))
print(fp['registrations'], fp['events'], fp['max_event_id'])
" "$LEDGER" "$PREPUSH")
  if ! "$PYTHON" "$LEDGER" compare "$PREPUSH" "$LOCAL_DB"; then
    if [[ "${FORCE_PUSH:-}" == 1 ]]; then
      echo "FORCE_PUSH=1: continuing; the rows above remain in $PREPUSH" >&2
    else
      echo "Aborted: nothing was uploaded. To keep your edits and the live rows, merge then rerun:" >&2
      echo "  python3 scripts/deploy/import_offset_registrations.py $PREPUSH --db $LOCAL_DB" >&2
      echo "(or FORCE_PUSH=1 to drop them deliberately; they stay in $PREPUSH)" >&2
      exit 1
    fi
  fi
else
  EXP_REGS=-1 EXP_EVENTS=-1 EXP_MAX=-1
fi

# --- 3. Upload and swap (only if live is unchanged since step 1) ------------
echo "Uploading $LOCAL_DB -> $REMOTE_TMP"
flyctl ssh sftp put "$LOCAL_DB" "$REMOTE_TMP" -a "$APP" --machine "$MACHINE"

echo "Swapping into /data/offsets.db"
flyctl ssh console -a "$APP" --machine "$MACHINE" -C "python3 -c \"
import os, sqlite3, sys
t = '$REMOTE_TMP'
d = '/data/offsets.db'
b = '/data/offsets.db.bak'
expected = ($EXP_REGS, $EXP_EVENTS, $EXP_MAX)
if not os.path.exists(t):
    print('missing upload: ' + t, file=sys.stderr)
    sys.exit(1)
size = os.path.getsize(t)
if size < 1024:
    os.remove(t)
    print('upload looks too small (%d bytes)' % size, file=sys.stderr)
    sys.exit(1)
if expected[0] >= 0:
    c = sqlite3.connect('file:' + d + '?mode=ro', uri=True)
    now = (c.execute('SELECT COUNT(*) FROM registrations').fetchone()[0],) + tuple(
        c.execute('SELECT COUNT(*), COALESCE(MAX(id), 0) FROM registration_events').fetchone())
    c.close()
    if now != expected:
        os.remove(t)
        print('live ledger changed since the snapshot %s -> %s; nothing swapped, rerun' % (expected, now), file=sys.stderr)
        sys.exit(1)
elif os.path.exists(d) and os.path.getsize(d) > 0:
    os.remove(t)
    print('a live database appeared since the snapshot; nothing swapped, rerun', file=sys.stderr)
    sys.exit(1)
if os.path.exists(b):
    os.replace(b, b + '.prev')
if os.path.exists(d):
    os.replace(d, b)
os.replace(t, d)
print('swapped %d bytes' % size)
\""

# --- 4. Restart and verify ---------------------------------------------------
echo "Restarting $MACHINE"
flyctl machine restart "$MACHINE" -a "$APP"

echo "Waiting for health check..."
HEALTHY=0
for _ in $(seq 1 20); do
  if curl -fsS "https://${APP}.fly.dev/health" >/dev/null 2>&1; then
    HEALTHY=1
    break
  fi
  sleep 2
done
if [[ "$HEALTHY" != 1 ]]; then
  echo "WARNING: /health did not return 200. Check: flyctl logs -a $APP" >&2
  echo "Previous live file is /data/offsets.db.bak; local copy $PREPUSH" >&2
fi

echo "Live totals:"
curl -sS "https://${APP}.fly.dev/api/offsets"
echo
