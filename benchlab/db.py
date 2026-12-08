"""SQLite persistence: WAL mode, versioned migrations, short-lived connections, explicit write transactions.

Why SQLite for the distributed platform: one central process owns the database; agents never touch it directly. Write
volume is a heartbeat or progress update per agent every few seconds. Job claims run inside BEGIN IMMEDIATE
transactions, so two agents can never lease the same run (see tests/test_scheduler.py::test_concurrent_claims).
Online backups use the SQLite backup API (benchlab.cli backup), which is consistent while the service runs.
"""
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import config

SCHEMA_V1 = [
    """CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'admin', created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created REAL NOT NULL, expires REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS hosts(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, kind TEXT NOT NULL DEFAULT 'local',
  token_hash TEXT, inventory TEXT, inventory_at REAL, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS profiles(
  name TEXT PRIMARY KEY, config TEXT NOT NULL, builtin INTEGER NOT NULL DEFAULT 0, description TEXT DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, host_id INTEGER NOT NULL REFERENCES hosts(id), profile TEXT, label TEXT DEFAULT '',
  status TEXT NOT NULL, config TEXT NOT NULL, progress REAL DEFAULT 0, current_step TEXT DEFAULT '',
  created REAL NOT NULL, started REAL, finished REAL, error TEXT, env TEXT, source TEXT DEFAULT 'local')""",
    "CREATE INDEX IF NOT EXISTS runs_status ON runs(status)",
    """CREATE TABLE IF NOT EXISTS run_tests(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  test_id TEXT NOT NULL, seq INTEGER NOT NULL, status TEXT NOT NULL,
  started REAL, finished REAL, tool_version TEXT, commands TEXT, params TEXT,
  metrics TEXT, series TEXT, raw TEXT, error TEXT)""",
    "CREATE INDEX IF NOT EXISTS run_tests_run ON run_tests(run_id)",
    "CREATE TABLE IF NOT EXISTS procs(pgid INTEGER PRIMARY KEY, run_id INTEGER, tool TEXT, started REAL)",
    """CREATE TABLE IF NOT EXISTS candidates(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, cpu TEXT DEFAULT '', model TEXT DEFAULT '',
  price_gbp REAL NOT NULL, cores INTEGER, threads INTEGER, ram_gb REAL,
  watts REAL, watts_kind TEXT DEFAULT 'estimated', run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
  notes TEXT DEFAULT '', created REAL NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
]

# v2: distributed platform (agents, enrollment, leases, campaigns, snapshots, change history, audit).
SCHEMA_V2 = [
    "ALTER TABLE hosts ADD COLUMN uid TEXT",
    "ALTER TABLE hosts ADD COLUMN display_name TEXT",
    "ALTER TABLE hosts ADD COLUMN classification TEXT NOT NULL DEFAULT 'unknown'",
    "ALTER TABLE hosts ADD COLUMN site TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE hosts ADD COLUMN grp TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE hosts ADD COLUMN parent_id INTEGER REFERENCES hosts(id) ON DELETE SET NULL",
    "ALTER TABLE hosts ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE hosts ADD COLUMN removed REAL",
    "ALTER TABLE hosts ADD COLUMN cred_gen INTEGER",
    "ALTER TABLE hosts ADD COLUMN cred_pending INTEGER",
    "ALTER TABLE hosts ADD COLUMN revoked REAL",
    "ALTER TABLE hosts ADD COLUMN enrolled REAL",
    "ALTER TABLE hosts ADD COLUMN last_seen REAL",
    "ALTER TABLE hosts ADD COLUMN last_ip TEXT",
    "ALTER TABLE hosts ADD COLUMN agent_version TEXT",
    "ALTER TABLE hosts ADD COLUMN agent_state TEXT",
    "ALTER TABLE hosts ADD COLUMN heartbeat TEXT",
    "ALTER TABLE hosts ADD COLUMN machine_hash TEXT",
    "ALTER TABLE hosts ADD COLUMN policy TEXT",
    "ALTER TABLE hosts ADD COLUMN server_policy TEXT",
    "ALTER TABLE hosts ADD COLUMN notes TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE hosts ADD COLUMN fingerprint TEXT",
    "ALTER TABLE hosts ADD COLUMN redfish_key TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS hosts_uid ON hosts(uid) WHERE uid IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS enroll_tokens(
        id INTEGER PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, name TEXT NOT NULL DEFAULT '',
        classification TEXT NOT NULL DEFAULT 'vm', site TEXT NOT NULL DEFAULT '', grp TEXT NOT NULL DEFAULT '',
        parent_id INTEGER REFERENCES hosts(id) ON DELETE SET NULL, host_id INTEGER REFERENCES hosts(id) ON DELETE CASCADE,
        created REAL NOT NULL, expires REAL NOT NULL, used REAL, used_by INTEGER, used_ip TEXT, revoked REAL,
        created_by TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS host_changes(
        id INTEGER PRIMARY KEY, host_id INTEGER NOT NULL REFERENCES hosts(id) ON DELETE CASCADE, at REAL NOT NULL,
        diff TEXT NOT NULL, fingerprint TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS host_changes_host ON host_changes(host_id, at)",
    "CREATE TABLE IF NOT EXISTS agent_nonces(nonce TEXT PRIMARY KEY, expires REAL NOT NULL)",
    """CREATE TABLE IF NOT EXISTS campaigns(
        id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', profile TEXT, config TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'sequential', max_parallel INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL,
        created_by TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS audit(
        id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT,
        detail TEXT)""",
    "CREATE INDEX IF NOT EXISTS audit_at ON audit(at)",
    "ALTER TABLE runs ADD COLUMN campaign_id INTEGER REFERENCES campaigns(id) ON DELETE SET NULL",
    "ALTER TABLE runs ADD COLUMN seq INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE runs ADD COLUMN lease TEXT",
    "ALTER TABLE runs ADD COLUMN lease_expires REAL",
    "ALTER TABLE runs ADD COLUMN dispatched REAL",
    "ALTER TABLE runs ADD COLUMN last_progress REAL",
    "ALTER TABLE runs ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE runs ADD COLUMN confirm_saturation INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE runs ADD COLUMN timeout_s INTEGER",
    "ALTER TABLE runs ADD COLUMN snapshot TEXT",
    "ALTER TABLE runs ADD COLUMN power TEXT",
    "ALTER TABLE runs ADD COLUMN requested_by TEXT",
    "ALTER TABLE runs ADD COLUMN result_at REAL",
    "ALTER TABLE runs ADD COLUMN notes TEXT",
    "CREATE INDEX IF NOT EXISTS runs_host ON runs(host_id, status)",
    "CREATE INDEX IF NOT EXISTS runs_campaign ON runs(campaign_id)",
    "ALTER TABLE run_tests ADD COLUMN notes TEXT",
    "ALTER TABLE run_tests ADD COLUMN workload_v INTEGER",
    "ALTER TABLE run_tests ADD COLUMN power TEXT",
    # A completed run's configuration snapshot is write-once.
    """CREATE TRIGGER IF NOT EXISTS runs_snapshot_immutable BEFORE UPDATE OF snapshot ON runs
        WHEN OLD.snapshot IS NOT NULL AND (NEW.snapshot IS NULL OR NEW.snapshot != OLD.snapshot)
        BEGIN SELECT RAISE(ABORT, 'run snapshot is immutable'); END""",
    # Existing single-host data: the original local host becomes a historical record (no agent yet).
    "UPDATE hosts SET kind='legacy', display_name=COALESCE(display_name, name), classification='vm' WHERE kind='local'",
    "UPDATE runs SET source='local-legacy' WHERE source='local'",
    "DROP TABLE IF EXISTS procs",
]

# v3: memory methodology 2. Owner-supplied hardware annotation per run (e.g. DIMM population and memory speed, which
# a guest such as WSL2 cannot see). Added data only: measured results are never rewritten.
SCHEMA_V3 = [
    "ALTER TABLE runs ADD COLUMN hw_annotation TEXT",
]

# v4: resource flexibility. The operator's explicit confirmation for storage tests on a production host, stored with the
# run like confirm_saturation and sent to the agent, which re-checks it.
SCHEMA_V4 = [
    "ALTER TABLE runs ADD COLUMN confirm_production INTEGER NOT NULL DEFAULT 0",
]

MIGRATIONS = {1: SCHEMA_V1, 2: SCHEMA_V2, 3: SCHEMA_V3, 4: SCHEMA_V4}
LATEST = max(MIGRATIONS)


def connect():
    c = sqlite3.connect(str(config.DB_PATH), timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def backup_to(dest):
    """Consistent online copy using the SQLite backup API."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = connect()
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    dest.chmod(0o600)   # backups hold password hashes and session data
    return dest


def schema_version():
    c = connect()
    try:
        return c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()


def migrate():
    """Apply pending migrations, each in one transaction, after taking a backup of a database that holds data."""
    c = connect()
    try:
        cur = c.execute("PRAGMA user_version").fetchone()[0]
        has_data = bool(c.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='runs'").fetchone()[0])
        if cur == 0 and has_data:
            cur = 1      # pre-migration-framework database (the original single-host BenchLab schema)
            c.execute("PRAGMA user_version=1")
    finally:
        c.close()
    applied = []
    for v in range(cur + 1, LATEST + 1):
        if has_data:
            backup_to(config.BACKUP_DIR / f"pre-migration-v{v}-{time.strftime('%Y%m%d-%H%M%S')}.db")
        c = connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            for stmt in MIGRATIONS[v]:
                c.execute(stmt)
            c.execute(f"PRAGMA user_version={v}")
            c.execute("COMMIT")
            applied.append(v)
        except Exception:
            c.execute("ROLLBACK")
            raise
        finally:
            c.close()
    return applied


def init():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        config.DATA_DIR.chmod(0o750)
    except PermissionError:
        pass
    return migrate()


@contextmanager
def tx():
    """Write transaction taken up-front (BEGIN IMMEDIATE): serialises read-modify-write sequences such as job claims."""
    c = connect()
    try:
        c.execute("BEGIN IMMEDIATE")
        yield c
        c.execute("COMMIT")
    except BaseException:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        c.close()


def query(sql, args=()):
    c = connect()
    try:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()


def one(sql, args=()):
    rows = query(sql, args)
    return rows[0] if rows else None


def execute(sql, args=()):
    c = connect()
    try:
        return c.execute(sql, args).lastrowid
    finally:
        c.close()


def jl(s, default=None):
    if s is None or s == "":
        return default
    return json.loads(s)


def jd(v):
    return None if v is None else json.dumps(v, separators=(",", ":"))


def now():
    return time.time()


def audit(actor, action, target=None, detail=None):
    execute("INSERT INTO audit(at,actor,action,target,detail) VALUES(?,?,?,?,?)",
            (now(), actor, action, None if target is None else str(target), jd(detail)))
