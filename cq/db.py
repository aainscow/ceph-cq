"""The common work queue: one SQLite database, owned by the broker.

Only the broker writes it. Clients go through the broker's socket, so the database file can be root-only.
"""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY, uid INTEGER NOT NULL, user TEXT, name TEXT NOT NULL,
    first_seen REAL, last_seen REAL, UNIQUE(uid, name));
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY, client_id INTEGER NOT NULL, uid INTEGER NOT NULL, name TEXT NOT NULL,
    goal TEXT, spec TEXT NOT NULL, priority INTEGER DEFAULT 2, state TEXT DEFAULT 'active',
    created REAL, UNIQUE(client_id, name));
CREATE TABLE IF NOT EXISTS builds (
    id INTEGER PRIMARY KEY, plan_id INTEGER, uid INTEGER NOT NULL, name TEXT NOT NULL, tree TEXT NOT NULL,
    ref TEXT, sha TEXT NOT NULL, flavour TEXT DEFAULT 'default', shared INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending', path TEXT, built REAL, summary TEXT, deleted INTEGER DEFAULT 0,
    hold_until REAL DEFAULT 0, hold_by TEXT, hold_why TEXT);
CREATE TABLE IF NOT EXISTS tests (
    id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
    spec TEXT NOT NULL, build_id INTEGER, expect TEXT DEFAULT 'pass', compare_with TEXT,
    base_of INTEGER, status TEXT DEFAULT 'pending', priority INTEGER DEFAULT 2, created REAL,
    alone INTEGER DEFAULT 0, UNIQUE(plan_id, name));
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY, test_id INTEGER NOT NULL, n INTEGER NOT NULL, uid INTEGER NOT NULL,
    build_id INTEGER, sha TEXT, status TEXT DEFAULT 'queued', queued REAL, started REAL, ended REAL,
    summary TEXT, counts TEXT, failure TEXT, dir TEXT, logs_deleted INTEGER DEFAULT 0,
    hold_until REAL DEFAULT 0, hold_by TEXT, hold_why TEXT, ports TEXT, pid INTEGER);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, ts REAL, uid INTEGER, plan_id INTEGER, test_id INTEGER, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, ts REAL, from_client INTEGER, to_client INTEGER, thread INTEGER, subject TEXT,
    body TEXT, read REAL DEFAULT 0, plan_id INTEGER);
CREATE TABLE IF NOT EXISTS features (
    id INTEGER PRIMARY KEY, ts REAL, client_id INTEGER, title TEXT, body TEXT, state TEXT DEFAULT 'requested',
    notes TEXT DEFAULT '[]', updated REAL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS attempts_test ON attempts(test_id);
CREATE INDEX IF NOT EXISTS tests_plan ON tests(plan_id);
CREATE INDEX IF NOT EXISTS events_plan ON events(plan_id);
"""


class DB:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("BEGIN;\n" + SCHEMA + "\nCOMMIT;")   # one sync, not one per statement
        # columns added after the first release
        for table, col, decl in (("attempts", "unit", "TEXT"), ("builds", "unit", "TEXT"), ("builds", "opts", "TEXT"),
                                 ("tests", "stage", "INTEGER DEFAULT 0"), ("tests", "cond", "TEXT"),
                                 ("tests", "hist_from", "INTEGER DEFAULT 1"), ("plans", "review", "TEXT"), ("clients", "role", "TEXT"),
                                 ("clients", "seen", "TEXT"), ("clients", "news_seen", "REAL DEFAULT 0"),
                                 ("builds", "size_gb", "REAL")):
            cols = [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]
            if col not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    def q(self, sql, *args):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, *args):
        r = self.q(sql, *args)
        return r[0] if r else None

    def x(self, sql, *args):
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid

    def tx(self):
        """with db.tx(): several statements atomically."""
        return _Tx(self)

    def event(self, kind, text, uid=None, plan_id=None, test_id=None):
        self.x("INSERT INTO events(ts, uid, plan_id, test_id, kind, text) VALUES (?,?,?,?,?,?)",
               time.time(), uid, plan_id, test_id, kind, text)


class _Tx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        self.db.conn.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, et, ev, tb):
        try:
            self.db.conn.execute("ROLLBACK" if et else "COMMIT")
        finally:
            self.db.lock.release()


def jdump(o):
    return json.dumps(o, sort_keys=True)


def jload(s, default=None):
    return json.loads(s) if s else default
