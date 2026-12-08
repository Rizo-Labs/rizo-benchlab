"""Schema migration from the original single-host BenchLab database (BenchLab 1.x)."""
import json
import sqlite3

import pytest

from benchlab import config, db


@pytest.fixture
def v1_db(tmp_path, monkeypatch):
    for k, v in {"DATA_DIR": tmp_path, "DB_PATH": tmp_path / "benchlab.db", "BACKUP_DIR": tmp_path / "backups"}.items():
        monkeypatch.setattr(config, k, v)
    c = sqlite3.connect(tmp_path / "benchlab.db")
    for stmt in db.SCHEMA_V1:
        c.execute(stmt)
    c.execute("INSERT INTO users(username,pw_hash,role,created) VALUES('admin','$argon2id$x','admin',0)")
    c.execute("INSERT INTO hosts(name,kind,inventory,created) VALUES('legacy-workstation','local',?,0)",
              (json.dumps({"summary": {"cpu": "Xeon", "threads": 12}, "sections": []}),))
    c.execute("INSERT INTO runs(host_id,profile,status,config,created,finished) VALUES(1,'quick','done',?,1,2)",
              (json.dumps({"duration": 3, "tests": ["cpu.int_single"], "max_threads": 12, "storage_mb": 256, "mem_mb": 128}),))
    c.execute("INSERT INTO run_tests(run_id,test_id,seq,status,metrics) VALUES(1,'cpu.int_single',0,'done',?)",
              (json.dumps([{"key": "eps", "label": "Events/s", "value": 776.6, "unit": "events/s", "hib": True}]),))
    c.commit()
    c.close()
    return tmp_path


def test_v1_database_migrates_with_backup_and_keeps_history(v1_db):
    assert db.init() == [2, 3, 4]
    assert db.schema_version() == db.LATEST
    assert list((v1_db / "backups").glob("pre-migration-v2-*.db")), "a backup must be taken before migrating"
    h = db.one("SELECT * FROM hosts WHERE id=1")
    assert h["kind"] == "legacy" and h["uid"] is None and h["display_name"] == "legacy-workstation"
    r = db.one("SELECT * FROM runs WHERE id=1")
    assert r["status"] == "done" and r["source"] == "local-legacy"
    assert json.loads(db.one("SELECT metrics FROM run_tests WHERE run_id=1")["metrics"])[0]["value"] == 776.6
    assert db.one("SELECT username FROM users")["username"] == "admin"
    assert db.init() == []           # idempotent


def test_backup_is_consistent_copy(v1_db):
    db.init()
    dest = v1_db / "copy.db"
    db.backup_to(dest)
    c = sqlite3.connect(dest)
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert c.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_cli_backup_and_retention(v1_db):
    from benchlab import cli
    db.init()
    for _ in range(3):
        assert cli.main(["backup", "--keep", "2"]) == 0
    import time
    time.sleep(1.1)
    cli.main(["backup", "--keep", "2"])
    assert len(list((v1_db / "backups").glob("benchlab-2*.db"))) <= 2


def test_admin_cli_refuses_to_create_a_database(tmp_path, monkeypatch, capsys):
    from benchlab import cli, config
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "missing" / "benchlab.db")
    assert cli.main(["enroll-command", "--name", "x"]) == 2
    assert not (tmp_path / "missing").exists()
