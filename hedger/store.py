"""Local position history and durable, symbol-scoped order intents."""
from contextlib import contextmanager
import fcntl
import json
import sqlite3
import time

from .model import HedgeError, decimal

BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY, observed_at INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL, level TEXT NOT NULL, detail TEXT NOT NULL
);
"""
CYCLES = """CREATE TABLE IF NOT EXISTS cycles (
    hour INTEGER NOT NULL, symbol TEXT NOT NULL, observed_at INTEGER NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY (hour,symbol)
)"""
INTENTS = """CREATE TABLE IF NOT EXISTS intents (
    client_id TEXT PRIMARY KEY, hour INTEGER NOT NULL, symbol TEXT NOT NULL,
    side TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT NOT NULL,
    position_before TEXT NOT NULL, created_at INTEGER NOT NULL,
    state TEXT NOT NULL, result TEXT, reserve TEXT NOT NULL,
    UNIQUE (hour,symbol), FOREIGN KEY (hour,symbol) REFERENCES cycles(hour,symbol)
)"""


@contextmanager
def writer_lock(directory):
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    with (directory / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HedgeError("Another worker owns this state directory") from None
        yield


def dumps(payload):
    return json.dumps(payload, default=str, separators=(",", ":"))


class Store:
    def __init__(self, directory, identity, read_only=False, legacy_identities=None):
        path = directory / "hedger.sqlite3"
        if read_only:
            if not path.is_file():
                raise HedgeError("No ledger yet. Run the worker or demo first.")
            self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=8)
        else:
            directory.mkdir(mode=0o750, parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, timeout=8)
        self.db.row_factory = sqlite3.Row
        try:
            if not read_only:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA synchronous=FULL")
                self.db.execute("PRAGMA foreign_keys=ON")
                self.db.executescript(BASE_SCHEMA)
                self.init_schema(identity, legacy_identities or {})
            self.legacy = "symbol" not in {row["name"] for row in self.db.execute("PRAGMA table_info(cycles)")}
            active = self.db.execute("SELECT value FROM metadata WHERE name='identity'").fetchone()
            acceptable = active and (active["value"] == identity or
                                     self.legacy and active["value"] in (legacy_identities or {}))
            if not acceptable:
                raise HedgeError("Ledger belongs to another QFEX subaccount or unmatched legacy setup")
        except Exception:
            self.db.close()
            raise

    def init_schema(self, identity, legacy_identities):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            active = self.db.execute("SELECT value FROM metadata WHERE name='identity'").fetchone()
            if not active:
                self.db.execute(CYCLES)
                self.db.execute(INTENTS)
                self.db.execute("INSERT INTO metadata VALUES ('identity', ?)", (identity,))
                return
            if "symbol" in {r["name"] for r in self.db.execute("PRAGMA table_info(cycles)")}:
                return
            symbol = legacy_identities.get(active["value"])
            if symbol is None:
                raise HedgeError("Legacy ledger migration requires the original pool and QFEX mapping")
            self.db.execute("ALTER TABLE intents RENAME TO old_intents")
            self.db.execute("ALTER TABLE cycles RENAME TO old_cycles")
            self.db.execute(CYCLES)
            self.db.execute(INTENTS)
            self.db.execute("INSERT INTO cycles SELECT hour, ?, observed_at, detail FROM old_cycles", (symbol,))
            rows = self.db.execute("SELECT * FROM old_intents").fetchall()
            self.db.executemany(
                "INSERT INTO intents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(r["client_id"], r["hour"], symbol, r["side"], r["quantity"], r["price"],
                  r["position_before"], r["created_at"], r["state"], r["result"],
                  str(decimal(r["quantity"]) * decimal(r["price"])) if r["side"] == "SELL" else "0")
                 for r in rows],
            )
            self.db.execute("DROP TABLE old_intents")
            self.db.execute("DROP TABLE old_cycles")
            self.db.execute("UPDATE metadata SET value=? WHERE name='identity'", (identity,))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def sample(self, payload, now=None):
        now = int(time.time()) if now is None else now
        with self.db:
            self.db.execute("INSERT INTO samples (observed_at, payload) VALUES (?, ?)", (now, dumps(payload)))

    def event(self, level, detail):
        with self.db:
            self.db.execute("INSERT INTO events (created_at,level,detail) VALUES (?,?,?)",
                            (int(time.time()), level, detail))

    def cycle_exists(self, hour, symbol):
        return self.db.execute("SELECT 1 FROM cycles WHERE hour=? AND symbol=?", (hour, symbol)).fetchone() is not None

    def cycle(self, hour, detail, now=None, *, symbol, client_id=None, order=None, position=None, reserve=0):
        now = int(time.time()) if now is None else now
        with self.db:
            self.db.execute("INSERT INTO cycles VALUES (?,?,?,?)", (hour, symbol, now, detail))
            if order is not None:
                self.db.execute("""
                    INSERT INTO intents (client_id,hour,symbol,side,quantity,price,position_before,created_at,state,reserve)
                    VALUES (?,?,?,?,?,?,?,?,'pending',?)
                """, (client_id, hour, symbol, order.side, str(order.quantity), str(order.price),
                      str(position), now, str(reserve)))

    def unresolved(self):
        return self.db.execute("SELECT * FROM intents WHERE state='pending' ORDER BY created_at").fetchall()

    def initial_margin(self, hour, available):
        name = f"margin:{hour}"
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES (?,?)", (name, str(available)))
            self.db.execute("DELETE FROM metadata WHERE name LIKE 'margin:%' AND name <> ?", (name,))
        return decimal(self.db.execute("SELECT value FROM metadata WHERE name=?", (name,)).fetchone()[0])

    def reserved(self, hour):
        return sum((decimal(row[0]) for row in self.db.execute("SELECT reserve FROM intents WHERE hour=?", (hour,))), decimal(0))

    def result(self, client_id, result, state):
        with self.db:
            if state == "resolved":
                row = self.db.execute("SELECT reserve, quantity FROM intents WHERE client_id=?", (client_id,)).fetchone()
                reserve = decimal(row["reserve"]) * decimal(result["filled"]) / decimal(row["quantity"])
                self.db.execute("UPDATE intents SET result=?,state=?,reserve=? WHERE client_id=? AND state='pending'",
                                (dumps(result), state, str(reserve), client_id))
            else:
                self.db.execute("UPDATE intents SET result=? WHERE client_id=? AND state='pending'",
                                (dumps(result), client_id))

    def observed(self, client_id, result):
        self.result(client_id, result, "pending")

    def read_dashboard(self, history=36):
        samples = self.db.execute("SELECT * FROM samples ORDER BY id DESC LIMIT ?", (history,)).fetchall()
        if self.legacy:
            cycles = self.db.execute("SELECT * FROM cycles ORDER BY hour DESC LIMIT 1").fetchall()
        else:
            cycles = self.db.execute("""
                SELECT c.* FROM cycles c
                JOIN (SELECT symbol, MAX(hour) AS hour FROM cycles GROUP BY symbol) latest USING(symbol,hour)
                ORDER BY symbol
            """).fetchall()
        last_order = self.db.execute("SELECT * FROM intents ORDER BY created_at DESC,rowid DESC LIMIT 1").fetchone()
        recent = self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 4").fetchall()
        return {
            "samples": [(row["observed_at"], json.loads(row["payload"])) for row in reversed(samples)],
            "cycle": dict(cycles[0]) if cycles else None,
            "cycles": [dict(row) for row in cycles],
            "order": dict(last_order) if last_order else None,
            "events": [dict(row) for row in recent],
        }
