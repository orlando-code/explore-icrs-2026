"""Ledger comparison and push_offsets_db.sh safety (fake flyctl; nothing touches Fly)."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "deploy"))

import offsets_ledger  # noqa: E402

PUSH = ROOT / "scripts" / "deploy" / "push_offsets_db.sh"


def _make_db(path: Path, regs: list[str], events: list[tuple[str, str]]) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE registrations (attendee_id TEXT PRIMARY KEY, name TEXT,
            created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'published');
        CREATE TABLE registration_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
            attendee_id TEXT NOT NULL, event TEXT NOT NULL, name TEXT, source TEXT,
            client_hint TEXT, created_at TEXT NOT NULL);
        """
    )
    for i, attendee in enumerate(regs):
        conn.execute(
            "INSERT INTO registrations (attendee_id, name, created_at) VALUES (?, ?, ?)",
            (attendee, f"Person {attendee}", f"2026-01-01T00:00:{i:02d}+00:00"),
        )
    for i, (attendee, event) in enumerate(events):
        conn.execute(
            "INSERT INTO registration_events (attendee_id, event, created_at) VALUES (?, ?, ?)",
            (attendee, event, f"2026-01-01T00:01:{i:02d}+00:00"),
        )
    # Pad so the file clears the push script's 1 KiB sanity check.
    conn.execute("CREATE TABLE pad (x TEXT)")
    conn.execute("INSERT INTO pad VALUES (?)", ("x" * 4096,))
    conn.commit()
    conn.close()
    return path


def _add(path: Path, attendee: str, event: str = "published") -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO registrations (attendee_id, name, created_at) VALUES (?, 'New', '2026-02-01T00:00:00+00:00')",
        (attendee,),
    )
    conn.execute(
        "INSERT INTO registration_events (attendee_id, event, created_at) VALUES (?, ?, '2026-02-01T00:00:00+00:00')",
        (attendee, event),
    )
    conn.commit()
    conn.close()


def test_superset_is_accepted(tmp_path):
    live = _make_db(tmp_path / "live.db", ["a", "b"], [("a", "published"), ("b", "published")])
    cand = tmp_path / "cand.db"
    shutil.copy(live, cand)
    _add(cand, "c")
    assert offsets_ledger.missing_from(live, cand) == {"registrations": [], "events": []}
    assert offsets_ledger.main(["compare", str(live), str(cand)]) == 0


def test_missing_registration_and_event_are_reported(tmp_path):
    cand = _make_db(tmp_path / "cand.db", ["a", "b"], [("a", "published"), ("b", "published")])
    live = tmp_path / "live.db"
    shutil.copy(cand, live)
    _add(live, "c")
    missing = offsets_ledger.missing_from(live, cand)
    assert [r["attendee_id"] for r in missing["registrations"]] == ["c"]
    assert [e["attendee_id"] for e in missing["events"]] == ["c"]
    assert offsets_ledger.main(["compare", str(live), str(cand)]) == 1


def test_repeated_events_are_counted(tmp_path):
    live = _make_db(tmp_path / "live.db", ["a"], [("a", "published")])
    conn = sqlite3.connect(live)
    conn.execute("INSERT INTO registration_events (attendee_id, event, created_at) VALUES ('a', 'x', 't')")
    conn.execute("INSERT INTO registration_events (attendee_id, event, created_at) VALUES ('a', 'x', 't')")
    conn.commit()
    conn.close()
    cand = tmp_path / "cand.db"
    shutil.copy(live, cand)
    conn = sqlite3.connect(cand)
    conn.execute("DELETE FROM registration_events WHERE id = (SELECT MAX(id) FROM registration_events)")
    conn.commit()
    conn.close()
    assert len(offsets_ledger.missing_from(live, cand)["events"]) == 1


def test_revoke_only_on_live_is_reported(tmp_path):
    cand = _make_db(tmp_path / "cand.db", ["a"], [("a", "published")])
    live = tmp_path / "live.db"
    shutil.copy(cand, live)
    conn = sqlite3.connect(live)
    conn.execute("UPDATE registrations SET status = 'revoked'")
    conn.execute(
        "INSERT INTO registration_events (attendee_id, event, created_at) VALUES ('a', 'revoked', 'x')"
    )
    conn.commit()
    conn.close()
    missing = offsets_ledger.missing_from(live, cand)
    assert missing["registrations"] == []
    assert [e["event"] for e in missing["events"]] == ["revoked"]


def test_fingerprint_and_read_only(tmp_path):
    db = _make_db(tmp_path / "x.db", ["a", "b"], [("a", "published")])
    before = db.read_bytes()
    assert offsets_ledger.fingerprint(db) == {"registrations": 2, "events": 1, "max_event_id": 1}
    assert db.read_bytes() == before


# --- push_offsets_db.sh with a fake flyctl ---------------------------------

FAKE_FLYCTL = r"""#!/usr/bin/env bash
set -euo pipefail
echo "flyctl $*" >> "$FAKE_LOG"
args=("$@")
pos=()
cmd=""
i=0
while [[ $i -lt ${#args[@]} ]]; do
  a="${args[$i]}"
  case "$a" in
    -a|--machine) i=$((i+2)); continue ;;
    -C) cmd="${args[$((i+1))]}"; i=$((i+2)); continue ;;
    --json) i=$((i+1)); continue ;;
    *) pos+=("$a") ;;
  esac
  i=$((i+1))
done
case "${pos[0]} ${pos[1]}" in
  "machine list") echo '[{"id":"m-test"}]' ;;
  "machine restart") : ;;
  "ssh console")
    cmd="${cmd//\/data/$FAKE_DATA}"
    bash -c "$cmd" ;;
  "ssh sftp")
    remote_of() { echo "${1//\/data/$FAKE_DATA}"; }
    if [[ "${pos[2]}" == get ]]; then
      src="$(remote_of "${pos[3]}")"; [[ -f "$src" ]] || exit 1; cp "$src" "${pos[4]}"
    else
      dst="$(remote_of "${pos[4]}")"; [[ ! -e "$dst" ]] || { echo "exists" >&2; exit 1; }; cp "${pos[3]}" "$dst"
      if [[ -n "${FAKE_RACE:-}" ]]; then bash -c "$FAKE_RACE"; fi
    fi ;;
  *) echo "unexpected: $*" >&2; exit 2 ;;
esac
"""


def _fake_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "flyctl": FAKE_FLYCTL,
        "curl": "#!/usr/bin/env bash\necho '{\"fake\":true}'\n",
    }.items():
        f = bin_dir / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    data = tmp_path / "data"
    data.mkdir()
    env = dict(os.environ)
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}",
        FAKE_DATA=str(data),
        FAKE_LOG=str(tmp_path / "fly.log"),
        PYTHON=sys.executable,
    )
    env.pop("FLY_MACHINE", None)
    env.pop("FORCE_PUSH", None)
    return env


def _push(tmp_path: Path, local: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(PUSH), str(local)], cwd=tmp_path, env=env, capture_output=True, text=True
    )


needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@needs_bash
def test_push_refuses_when_live_has_extra_pledges(tmp_path):
    env = _fake_env(tmp_path)
    data = Path(env["FAKE_DATA"])
    local = _make_db(tmp_path / "local.db", ["a"], [("a", "published")])
    shutil.copy(local, data / "offsets.db")
    _add(data / "offsets.db", "live-only")
    live_before = (data / "offsets.db").read_bytes()

    result = _push(tmp_path, local, env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "live-only" in result.stderr
    assert (data / "offsets.db").read_bytes() == live_before
    assert not (data / "offsets-replacement.db").exists()
    assert not (data / "offsets-pushcheck.db").exists()
    assert "sftp put" not in Path(env["FAKE_LOG"]).read_text()
    saved = list((tmp_path / "backups").glob("offsets-prepush-*.db"))
    assert len(saved) == 1 and offsets_ledger.fingerprint(saved[0])["registrations"] == 2


@needs_bash
def test_push_swaps_superset_and_keeps_backup(tmp_path):
    env = _fake_env(tmp_path)
    data = Path(env["FAKE_DATA"])
    live = _make_db(data / "offsets.db", ["a"], [("a", "published")])
    live_before = live.read_bytes()
    local = tmp_path / "local.db"
    shutil.copy(live, local)
    _add(local, "b")

    result = _push(tmp_path, local, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (data / "offsets.db").read_bytes() == local.read_bytes()
    assert (data / "offsets.db.bak").read_bytes() == live_before
    assert not (data / "offsets-replacement.db").exists()
    assert "machine restart m-test" in Path(env["FAKE_LOG"]).read_text()


@needs_bash
def test_push_force_overrides_but_keeps_snapshot(tmp_path):
    env = _fake_env(tmp_path)
    env["FORCE_PUSH"] = "1"
    data = Path(env["FAKE_DATA"])
    local = _make_db(tmp_path / "local.db", ["a"], [("a", "published")])
    shutil.copy(local, data / "offsets.db")
    _add(data / "offsets.db", "live-only")

    result = _push(tmp_path, local, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (data / "offsets.db").read_bytes() == local.read_bytes()
    assert offsets_ledger.fingerprint(data / "offsets.db.bak")["registrations"] == 2
    saved = next((tmp_path / "backups").glob("offsets-prepush-*.db"))
    assert offsets_ledger.fingerprint(saved)["registrations"] == 2


@needs_bash
def test_push_aborts_if_a_pledge_lands_during_upload(tmp_path):
    env = _fake_env(tmp_path)
    data = Path(env["FAKE_DATA"])
    live = _make_db(data / "offsets.db", ["a"], [("a", "published")])
    local = tmp_path / "local.db"
    shutil.copy(live, local)
    env["FAKE_RACE"] = (
        f"{sys.executable} -c \"import sqlite3; c = sqlite3.connect('{live}'); "
        "c.execute(\\\"INSERT INTO registrations (attendee_id, name, created_at) VALUES ('late', 'L', 'x')\\\"); "
        "c.execute(\\\"INSERT INTO registration_events (attendee_id, event, created_at) VALUES ('late', 'published', 'x')\\\"); "
        "c.commit()\""
    )

    result = _push(tmp_path, local, env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "changed since the snapshot" in result.stderr
    assert offsets_ledger.fingerprint(live)["registrations"] == 2  # the late pledge is still live
    assert not (data / "offsets-replacement.db").exists()
    assert not (data / "offsets.db.bak").exists()


@needs_bash
def test_push_to_fresh_volume(tmp_path):
    env = _fake_env(tmp_path)
    data = Path(env["FAKE_DATA"])
    local = _make_db(tmp_path / "local.db", ["a"], [("a", "published")])
    result = _push(tmp_path, local, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (data / "offsets.db").read_bytes() == local.read_bytes()


@needs_bash
def test_refused_push_can_be_merged_then_pushed(tmp_path):
    """Download → local revoke → a pledge lands live → push refuses → merge → push works."""
    import import_offset_registrations as importer

    env = _fake_env(tmp_path)
    data = Path(env["FAKE_DATA"])
    live = _make_db(data / "offsets.db", ["a", "b"], [("a", "published"), ("b", "published")])
    local = tmp_path / "local.db"
    shutil.copy(live, local)
    conn = sqlite3.connect(local)
    conn.execute("UPDATE registrations SET status = 'revoked' WHERE attendee_id = 'b'")
    conn.execute(
        "INSERT INTO registration_events (attendee_id, event, created_at) VALUES ('b', 'revoked', 'r')"
    )
    conn.commit()
    conn.close()
    _add(live, "late")

    assert _push(tmp_path, local, env).returncode == 1
    prepush = next((tmp_path / "backups").glob("offsets-prepush-*.db"))
    result = importer.import_snapshot(prepush, local)
    assert result["registrations_added"] == 1 and result["conflicts"] == []
    assert result["events_renumbered"] == 1  # live's 'late' event id was taken by the local revoke

    assert offsets_ledger.missing_from(prepush, local) == {"registrations": [], "events": []}
    result = _push(tmp_path, local, env)
    assert result.returncode == 0, result.stdout + result.stderr
    conn = sqlite3.connect(data / "offsets.db")
    rows = dict(conn.execute("SELECT attendee_id, status FROM registrations"))
    conn.close()
    assert rows == {"a": "published", "b": "revoked", "late": "published"}


def test_import_keeps_repeated_identical_events(tmp_path):
    import import_offset_registrations as importer

    src = _make_db(tmp_path / "src.db", ["a"], [("a", "published")])
    conn = sqlite3.connect(src)
    for _ in range(2):
        conn.execute("INSERT INTO registration_events (attendee_id, event, created_at) VALUES ('a', 'x', 't')")
    conn.commit()
    conn.close()
    target = tmp_path / "restored.db"
    result = importer.import_snapshot(src, target)
    assert result["events_added"] == 3
    assert offsets_ledger.missing_from(src, target) == {"registrations": [], "events": []}
    again = importer.import_snapshot(src, target)
    assert again["events_added"] == 0 and again["events_present"] == 3
