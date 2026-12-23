# `scripts/deploy/`

Helpers for the offset-registration API on [Fly.io](https://fly.io/). Require `flyctl` and local secrets.

| Script | Purpose |
|--------|---------|
| `deploy_offset_api.sh` | Build and deploy the offset API. Ensures `backend/data/contacts.json` exists (from template if missing) and `delegate_ids.csv` is present (from `scripts/export_delegate_ids_csv.py`). |
| `push_offsets_db.sh` | Upload a local SQLite ledger to the Fly volume, swap it in as `/data/offsets.db`, and restart the machine. First saves the live ledger to `backups/offsets-prepush-*.db` and refuses if the upload lacks any live registration or event (`FORCE_PUSH=1` overrides); cancels the swap if a pledge lands mid-upload. |
| `backup_offsets.py` | Off-site copy: pull `/api/admin/export` (needs `ADMIN_TOKEN`) or snapshot a local `--db` into `--dir` (default `backups/`). Never overwrites; prunes only its own files to `--keep`; refuses to prune if the ledger shrank. Run it daily from cron/launchd. |
| `import_offset_registrations.py` | Restore: top up a database (`--db`, default `OFFSET_DB_PATH`) from a JSON export or `.db` copy. Inserts only missing rows, snapshots the target first; `--dry-run` previews. |
| `offsets_ledger.py` | `compare LIVE CANDIDATE` — does one ledger contain everything in another? `fingerprint DB` — row counts. Used by the push script. |
| `offsets_remote.sh` | Quick look or single-row change on the live volume, no download/push: `recent [N]`, `show ID`, `revoke ID [reason]`, `approve ID [reason]`. Snapshots the live DB to `/data/manual-snapshots/` before a change. |
| `manage_offset_registrations.py` | Inspect, approve, revoke, and audit offset registrations (`stats`, `list`, `history`, `revoke-matching`, …). See `backend/README.md` and `docs/OFFSETS-FLY-OPS.md`. |

**Local-only inputs (never commit):** `backend/data/contacts.json`, `backend/data/delegate_ids.csv`, `backend/offsets-live.db`, anything under `backups/` (ledger copies contain names).
