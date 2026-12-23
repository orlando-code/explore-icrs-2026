"""Tests for backend/offset_api.py: pledges, ledger safety, backups and startup guards."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import offset_api  # noqa: E402

ORIGIN = "https://orlando-codes.com"


@pytest.fixture
def env(tmp_path, monkeypatch):
    ids = tmp_path / "delegate_ids.csv"
    ids.write_text("name,delegate_id\nAda Lovelace,1234\nGrace Hopper,5678\n", encoding="utf-8")
    excluded = tmp_path / "emissions_excluded.json"
    excluded.write_text(json.dumps({"person_keys": [], "names": ["excluded person"]}), encoding="utf-8")
    values = {
        "OFFSET_DB_PATH": str(tmp_path / "data" / "offsets.db"),
        "OFFSET_BACKUP_DIR": str(tmp_path / "data" / "backups"),
        "OFFSET_BACKUP_KEEP": "500",
        "ALLOWED_ORIGINS": ORIGIN,
        "REQUIRE_ORIGIN": "1",
        "REQUIRE_DELEGATE_ID": "1",
        "DELEGATE_IDS_PATH": str(ids),
        "EMISSIONS_EXCLUDED_PATH": str(excluded),
        "SKIP_TURNSTILE_VERIFY": "1",
        "CLIENT_IP_HEADER": "",
        "REVIEW_THRESHOLD_PER_HOUR": "60",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    for key in ("PROXY_SHARED_SECRET", "OFFSET_ALLOW_NEW_DB", "BACKUP_WEBHOOK_URL", "ADMIN_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    offset_api._rate_windows.clear()
    offset_api._global_windows.clear()
    offset_api._emissions_excluded_cache = None
    return tmp_path


@pytest.fixture
def server(env):
    offset_api._init_db()
    httpd = offset_api.BoundedThreadingHTTPServer(("127.0.0.1", 0), offset_api.OffsetHandler, max_concurrent=4)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    _wait_for_backups()


def _wait_for_backups(timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not any(t.name == "offset-backup" and t.is_alive() for t in threading.enumerate()):
            return
        time.sleep(0.02)


def _request(base, path, *, method="GET", body=None, origin=ORIGIN, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if origin:
        request.add_header("Origin", origin)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, (json.loads(raw) if raw else None)


def _pledge(base, attendee_id="offset-0000abcd", name="Ada Lovelace", delegate_id="1234", **extra):
    body = {"id": attendee_id, "name": name, "delegate_id": delegate_id,
            "affiliation_key": "university of somewhere", "pool": "speakers", **extra}
    return _request(base, "/api/offsets", method="POST", body=body)


# --- pledge flow (unchanged behaviour) ---------------------------------------------

def test_pledge_counts_once_and_duplicate_is_idempotent(server):
    status, payload = _pledge(server)
    assert status == 201 and payload["created"] is True and payload["pending"] is False
    status, payload = _pledge(server)
    assert status == 200 and payload["created"] is False
    status, totals = _request(server, "/api/offsets")
    assert status == 200
    assert totals["totals"] == {"speakers": 1, "delegates": 0}
    assert totals["counts"]["speakers"] == {"university of somewhere": 1}
    assert "offset-0000abcd" not in json.dumps(totals)  # ids are never published


def test_same_person_new_attendee_id_is_not_double_counted(server):
    assert _pledge(server, attendee_id="offset-00000001")[0] == 201
    status, payload = _pledge(server, attendee_id="offset-00000002")
    assert status == 200 and payload["created"] is False
    assert _request(server, "/api/offsets")[1]["totals"]["speakers"] == 1


def test_rejections(server):
    assert _pledge(server, delegate_id="9999")[0] == 403
    assert _pledge(server, attendee_id="not-an-id")[0] == 400
    assert _pledge(server, name="Excluded Person")[0] == 403
    status, _ = _request(server, "/api/offsets", method="POST", body={"id": "offset-0000abcd"},
                         origin="https://evil.example")
    assert status == 403
    assert _request(server, "/api/offsets")[1]["totals"]["speakers"] == 0


def test_revoked_pledge_can_be_republished_and_history_is_kept(server):
    assert _pledge(server)[0] == 201
    conn = sqlite3.connect(offset_api._db_path())
    conn.execute("UPDATE registrations SET status='revoked', revoked=1")
    conn.commit()
    conn.close()
    assert _request(server, "/api/offsets")[1]["totals"]["speakers"] == 0
    status, payload = _pledge(server)
    assert status == 201 and payload["reactivated"] is True
    conn = sqlite3.connect(offset_api._db_path())
    events = [row[0] for row in conn.execute("SELECT event FROM registration_events ORDER BY id")]
    conn.close()
    assert events == ["created", "republished"]


def test_rate_limit_still_applies(server, monkeypatch):
    monkeypatch.setattr(offset_api, "POST_LIMIT_PER_HOUR", 2)
    assert _pledge(server, attendee_id="offset-00000001")[0] == 201
    assert _pledge(server, attendee_id="offset-00000002", name="Grace Hopper", delegate_id="5678")[0] == 201
    assert _pledge(server, attendee_id="offset-00000003")[0] == 429


# --- backups ------------------------------------------------------------------------

def test_pledge_writes_complete_backups_atomically(server, env):
    assert _pledge(server)[0] == 201
    _wait_for_backups()
    backups = Path(offset_api._backup_dir())
    latest = json.loads((backups / "offsets-latest.json").read_text())
    assert [row["attendee_id"] for row in latest["registrations"]] == ["offset-0000abcd"]
    conn = sqlite3.connect(backups / "offsets-latest.db")
    assert conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0] == 1
    conn.close()
    assert len(list(backups.glob("offsets-2*.db"))) == 1
    assert len(list(backups.glob("offsets-2*.json"))) == 1
    assert not list(backups.glob(".*tmp*")), "temporary files must not be left behind"


def test_backup_skipped_when_disk_nearly_full(env, monkeypatch):
    offset_api._init_db()
    monkeypatch.setattr(offset_api, "_disk_free_mb", lambda path: 1.0)
    offset_api._write_registration_backup(reason="test")
    assert not Path(offset_api._backup_dir()).exists() or not list(Path(offset_api._backup_dir()).glob("offsets-*"))


def test_backup_does_not_leak_connections(env):
    offset_api._init_db()
    import gc
    before = len([o for o in gc.get_objects() if isinstance(o, sqlite3.Connection)])
    for _ in range(5):
        offset_api._write_registration_backup(reason="test")
    gc.collect()
    open_after = 0
    for obj in gc.get_objects():
        if isinstance(obj, sqlite3.Connection):
            try:
                obj.execute("SELECT 1")
                open_after += 1
            except sqlite3.ProgrammingError:
                pass  # closed
    assert open_after <= before


def _touch_snapshot(directory: Path, stamp: str) -> None:
    for suffix in ("json", "db"):
        (directory / f"offsets-{stamp}.{suffix}").write_text("x")


def test_prune_keeps_recent_all_and_old_daily(tmp_path):
    directory = tmp_path
    now = time.mktime(time.strptime("20260301T120000", "%Y%m%dT%H%M%S"))
    for stamp in ("20260101T010000Z", "20260101T020000Z", "20260101T030000Z",  # old day: keep last
                  "20260102T010000Z",                                          # old day: single
                  "20260228T010000Z", "20260228T020000Z"):                     # recent: keep all
        _touch_snapshot(directory, stamp)
    (directory / "offsets-latest.json").write_text("x")
    removed = offset_api._prune_backup_snapshots(directory, 500, recent_days=14, now=now)
    assert removed == 4  # two old json + two old db
    names = sorted(p.name for p in directory.glob("offsets-*.json"))
    assert names == ["offsets-20260101T030000Z.json", "offsets-20260102T010000Z.json",
                     "offsets-20260228T010000Z.json", "offsets-20260228T020000Z.json",
                     "offsets-latest.json"]


def test_prune_count_cap_never_removes_newest(tmp_path):
    for hour in range(5):
        _touch_snapshot(tmp_path, f"20260228T0{hour}0000Z")
    offset_api._prune_backup_snapshots(tmp_path, 1, recent_days=0)
    assert sorted(p.name for p in tmp_path.glob("offsets-*.db")) == ["offsets-20260228T040000Z.db"]
    offset_api._prune_backup_snapshots(tmp_path, 0, recent_days=0)  # 0 = keep all
    assert len(list(tmp_path.glob("offsets-*.db"))) == 1


# --- schema / migrations ------------------------------------------------------------

def test_legacy_schema_is_migrated_without_losing_rows(env):
    db = Path(offset_api._db_path())
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE registrations (attendee_id TEXT PRIMARY KEY, name TEXT, created_at TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)")
    conn.execute("INSERT INTO registrations VALUES ('offset-00000001','A','2026-08-01T00:00:00+00:00',0)")
    conn.execute("INSERT INTO registrations VALUES ('offset-00000002','B','2026-08-01T00:00:00+00:00',1)")
    conn.commit()
    conn.close()
    offset_api._init_db()
    offset_api._init_db()  # idempotent
    conn = sqlite3.connect(db)
    rows = dict(conn.execute("SELECT attendee_id, status FROM registrations"))
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    conn.close()
    assert rows == {"offset-00000001": "published", "offset-00000002": "revoked"}
    assert version == offset_api.SCHEMA_VERSION


# --- startup guard ------------------------------------------------------------------

def test_startup_refuses_missing_db_when_backups_exist(env):
    backups = Path(offset_api._backup_dir())
    backups.mkdir(parents=True)
    (backups / "offsets-latest.db").write_bytes(b"x")
    with pytest.raises(SystemExit):
        offset_api._check_database_before_start()
    assert not Path(offset_api._db_path()).exists(), "guard must not create a database"


def test_startup_refuses_empty_db_file_when_backups_exist(env):
    db = Path(offset_api._db_path())
    db.parent.mkdir(parents=True)
    db.write_bytes(b"")
    db.with_name("offsets.db.bak").write_bytes(b"x")
    with pytest.raises(SystemExit):
        offset_api._check_database_before_start()


def test_startup_allows_fresh_install_and_explicit_override(env, monkeypatch):
    offset_api._check_database_before_start()  # nothing anywhere: first deploy
    backups = Path(offset_api._backup_dir())
    backups.mkdir(parents=True)
    (backups / "offsets-20260101T000000Z.json").write_text("{}")
    monkeypatch.setenv("OFFSET_ALLOW_NEW_DB", "1")
    offset_api._check_database_before_start()


def test_startup_refuses_corrupt_db(env):
    db = Path(offset_api._db_path())
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is not a sqlite database" * 100)
    with pytest.raises(SystemExit):
        offset_api._check_database_before_start()


def test_startup_accepts_healthy_db(env):
    offset_api._init_db()
    offset_api._check_database_before_start()


# --- health ---------------------------------------------------------------------------

def test_health_reads_the_database(server, env, monkeypatch):
    status, payload = _request(server, "/health", origin=None)
    assert status == 200 and payload["ok"] is True and payload["db"] == "ok"
    monkeypatch.setenv("OFFSET_DB_PATH", str(env / "missing" / "nope.db"))
    status, payload = _request(server, "/health", origin=None)
    assert status == 503 and payload["ok"] is False


# --- client address behind the Worker -------------------------------------------------

def _handler_with(headers: dict[str, str]):
    handler = offset_api.OffsetHandler.__new__(offset_api.OffsetHandler)
    message = Message()
    for key, value in headers.items():
        message[key] = value
    handler.headers = message
    handler.client_address = ("10.0.0.1", 1234)
    return handler


def test_proxy_ip_trusted_only_with_secret(env, monkeypatch):
    forwarded = {"X-ICRS-Client-IP": "203.0.113.9", "X-ICRS-Proxy-Auth": "s3cret"}
    assert _handler_with(forwarded)._client_ip() == "10.0.0.1"  # no secret configured
    monkeypatch.setenv("PROXY_SHARED_SECRET", "s3cret")
    assert _handler_with(forwarded)._client_ip() == "203.0.113.9"
    assert _handler_with({**forwarded, "X-ICRS-Proxy-Auth": "wrong"})._client_ip() == "10.0.0.1"
    assert _handler_with({**forwarded, "X-ICRS-Client-IP": "bad value!"})._client_ip() == "10.0.0.1"
    monkeypatch.setenv("CLIENT_IP_HEADER", "Fly-Client-IP")
    assert _handler_with({"Fly-Client-IP": "198.51.100.7"})._client_ip() == "198.51.100.7"


# --- bounded concurrency ----------------------------------------------------------------

def test_bounded_server_releases_slots(server):
    for _ in range(12):  # more than max_concurrent=4; would hang if slots leaked
        assert _request(server, "/api/offsets")[0] == 200


# --- off-site backup and restore (scripts/deploy) ------------------------------------

DEPLOY = Path(__file__).resolve().parents[1] / "scripts" / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

import backup_offsets  # noqa: E402
import import_offset_registrations as importer  # noqa: E402


def _table(db: Path, table: str, order: str) -> list[dict]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")]
    finally:
        conn.close()


def _seed_ledger(server) -> None:
    assert _pledge(server, attendee_id="offset-00000001")[0] == 201
    assert _pledge(server, attendee_id="offset-00000002", name="Grace Hopper", delegate_id="5678",
                   pool="delegates", affiliation_key="navy")[0] == 201
    # Revoke one the way manage_offset_registrations.py does: status + audit event.
    conn = sqlite3.connect(offset_api._db_path())
    conn.execute("UPDATE registrations SET status = 'revoked' WHERE attendee_id = 'offset-00000002'")
    conn.execute(
        "INSERT INTO registration_events (attendee_id, event, source, created_at) "
        "VALUES ('offset-00000002', 'revoked', 'test', '2026-03-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()


def test_backup_pull_and_restore_round_trip(server, env, monkeypatch, capsys):
    _seed_ledger(server)
    monkeypatch.setenv("ADMIN_TOKEN", "t" * 32)
    dest = env / "offsite"
    assert backup_offsets.main(["--url", server + "/api/admin/export", "--dir", str(dest)]) == 0
    snaps = sorted(dest.glob("offsets-*.json"))
    assert len(snaps) == 1

    live = Path(offset_api._db_path())
    restored = env / "restored" / "offsets.db"
    restored.parent.mkdir()
    result = importer.import_snapshot(snaps[0], restored)
    assert result["conflicts"] == [] and result["snapshot"] is None
    assert _table(restored, "registrations", "attendee_id") == _table(live, "registrations", "attendee_id")
    assert _table(restored, "registration_events", "id") == _table(live, "registration_events", "id")

    again = importer.import_snapshot(snaps[0], restored)
    assert again["registrations_added"] == 0 and again["events_added"] == 0
    assert again["snapshot"] and Path(again["snapshot"]).is_file()


def test_backup_wrong_token_fails_and_writes_nothing(server, env, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "t" * 32)
    dest = env / "offsite"
    real_fetch = backup_offsets.fetch_export
    monkeypatch.setattr(backup_offsets, "fetch_export", lambda url, token: real_fetch(url, "wrong"))
    assert backup_offsets.main(["--url", server + "/api/admin/export", "--dir", str(dest)]) == 1
    assert list(dest.iterdir()) == []


def test_import_tops_up_without_touching_existing_rows(server, env):
    _seed_ledger(server)
    live = Path(offset_api._db_path())
    _wait_for_backups()
    latest = Path(offset_api._backup_dir()) / "offsets-latest.json"  # a pledge snapshot works too
    assert latest.is_file()

    target = env / "target.db"
    conn = sqlite3.connect(live)
    conn.execute("UPDATE registrations SET name = 'Edited locally' WHERE attendee_id = 'offset-00000001'")
    conn.commit()
    conn.close()
    import shutil
    shutil.copy(live, target)
    conn = sqlite3.connect(target)
    conn.execute("DELETE FROM registrations WHERE attendee_id = 'offset-00000002'")
    conn.execute("DELETE FROM registration_events WHERE attendee_id = 'offset-00000002'")
    conn.execute(
        "INSERT INTO registrations (attendee_id, name, created_at, status) "
        "VALUES ('offset-local01', 'Local Only', '2026-03-01T00:00:00+00:00', 'published')"
    )
    conn.commit()
    conn.close()

    preview = importer.import_snapshot(latest, target, dry_run=True)
    assert preview["registrations_added"] == 1
    assert {r["attendee_id"] for r in _table(target, "registrations", "attendee_id")} == {
        "offset-00000001", "offset-local01"}

    result = importer.import_snapshot(latest, target)
    assert result["registrations_added"] == 1 and result["conflicts"] == []
    rows = {r["attendee_id"]: r for r in _table(target, "registrations", "attendee_id")}
    assert set(rows) == {"offset-00000001", "offset-00000002", "offset-local01"}
    assert rows["offset-00000001"]["name"] == "Edited locally"  # existing row untouched
    snap = Path(result["snapshot"])
    assert {r["attendee_id"] for r in _table(snap, "registrations", "attendee_id")} == {
        "offset-00000001", "offset-local01"}


def test_backup_from_local_db_never_overwrites_and_prunes_only_own_files(env, monkeypatch):
    offset_api._init_db()
    db = Path(offset_api._db_path())
    dest = env / "offsite"
    dest.mkdir()
    (dest / "offsets-prepush-20260101T000000Z.db").write_text("keep me")
    (dest / "notes.txt").write_text("keep me")
    stamps = iter(["20260101T000000Z", "20260101T000000Z", "20260102T000000Z", "20260103T000000Z"])
    monkeypatch.setattr(backup_offsets, "_stamp", lambda: next(stamps))
    for _ in range(4):
        assert backup_offsets.main(["--db", str(db), "--dir", str(dest), "--keep", "2"]) == 0
    names = sorted(p.name for p in dest.iterdir())
    assert names == [
        "notes.txt",
        "offsets-20260102T000000Z.db", "offsets-20260102T000000Z.json",
        "offsets-20260103T000000Z.db", "offsets-20260103T000000Z.json",
        "offsets-prepush-20260101T000000Z.db",
    ]
    assert not [p for p in dest.iterdir() if p.name.startswith(".")]


def test_backup_refuses_to_prune_when_ledger_shrinks(env, monkeypatch):
    offset_api._init_db()
    db = Path(offset_api._db_path())
    dest = env / "offsite"
    dest.mkdir()
    old = dest / "offsets-20250101T000000Z.json"
    old.write_text(json.dumps({"registrations": [{"attendee_id": "x"}] * 3, "events": []}))
    older = dest / "offsets-20240101T000000Z.json"
    older.write_text(json.dumps({"registrations": [], "events": []}))
    assert backup_offsets.main(["--db", str(db), "--dir", str(dest), "--keep", "1"]) == 3
    assert old.exists() and older.exists()
