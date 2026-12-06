"""
Persistent store (SQLite, stdlib only).

Holds everything that must survive a server restart or be inspected after a failure:
  - audit       append-only record of every policy decision (rule ID, provenance, argument hash)
  - events      append-only event log: turns, model output, tool calls, failures, fallbacks
  - checkpoints per-session workflow state (step, obligations, staged request) for resume after restart
  - pending     read-backs awaiting "haan"
  - approvals   supervisor queue
  - committed   the undoable last commit per session
  - outbox      writes queued while the inventory system is unavailable, replayed with their idempotency key

Evals use ":memory:" so every run starts clean.
"""
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, session_id TEXT, turn_id INTEGER, trace_id TEXT,
  tool_call_id TEXT, action TEXT, decision TEXT, rule_id TEXT, reason TEXT, args_hash TEXT,
  provenance TEXT, args TEXT);
CREATE INDEX IF NOT EXISTS audit_session ON audit(session_id);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, session_id TEXT, turn_id INTEGER, trace_id TEXT,
  kind TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, ts);
CREATE TABLE IF NOT EXISTS checkpoints (session_id TEXT PRIMARY KEY, ts REAL, data TEXT);
CREATE TABLE IF NOT EXISTS pending (session_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS committed (session_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS approvals (approval_id TEXT PRIMARY KEY, session_id TEXT, ts REAL, data TEXT);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, session_id TEXT, idem_key TEXT UNIQUE, payload TEXT,
  status TEXT, attempts INTEGER, last_error TEXT, next_try REAL);
"""


def _dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, params)

    def _all(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def ping(self) -> bool:
        self._exec("SELECT 1")
        return True

    # --- append-only logs ---

    def add_audit(self, entry: dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO audit(ts, session_id, turn_id, trace_id, tool_call_id, action, decision, rule_id, reason,"
            " args_hash, provenance, args) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry.get("ts"), entry.get("session_id"), entry.get("turn_id"), entry.get("trace_id"),
             entry.get("tool_call_id"), entry.get("action"), entry.get("decision"), entry.get("rule_id"),
             entry.get("reason"), entry.get("args_hash"), _dumps(entry.get("provenance")), _dumps(entry.get("args_preview"))),
        )

    def recent_audit(self, session_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        q = "SELECT ts, session_id, turn_id, trace_id, tool_call_id, action, decision, rule_id, reason, args_hash, provenance FROM audit"
        params: tuple = ()
        if session_id:
            q += " WHERE session_id=?"
            params = (session_id,)
        rows = self._all(q + " ORDER BY id DESC LIMIT ?", params + (limit,))
        keys = ["ts", "session_id", "turn_id", "trace_id", "tool_call_id", "action", "decision", "rule_id", "reason", "args_hash", "provenance"]
        out = []
        for r in reversed(rows):
            d = dict(zip(keys, r))
            d["provenance"] = json.loads(d["provenance"] or "{}")
            out.append(d)
        return out

    def add_event(self, session_id: str | None, turn_id: int | None, trace_id: str | None, kind: str, detail: Any) -> None:
        self._exec(
            "INSERT INTO events(ts, session_id, turn_id, trace_id, kind, detail) VALUES (?,?,?,?,?,?)",
            (time.time(), session_id, turn_id, trace_id, kind, _dumps(detail)),
        )

    def count_events(self, kinds: list[str], since_ts: float) -> dict[str, int]:
        marks = ",".join("?" * len(kinds))
        rows = self._all(f"SELECT kind, COUNT(*) FROM events WHERE kind IN ({marks}) AND ts>=? GROUP BY kind", tuple(kinds) + (since_ts,))
        return {k: n for k, n in rows}

    def events_since(self, kinds: list[str], since_ts: float) -> list[dict[str, Any]]:
        marks = ",".join("?" * len(kinds))
        rows = self._all(f"SELECT ts, session_id, kind, detail FROM events WHERE kind IN ({marks}) AND ts>=? ORDER BY id",
                         tuple(kinds) + (since_ts,))
        return [{"ts": r[0], "session_id": r[1], "kind": r[2], "detail": json.loads(r[3])} for r in rows]

    def events(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._all("SELECT ts, turn_id, trace_id, kind, detail FROM events WHERE session_id=? ORDER BY id DESC LIMIT ?", (session_id, limit))
        return [{"ts": r[0], "turn_id": r[1], "trace_id": r[2], "kind": r[3], "detail": json.loads(r[4])} for r in reversed(rows)]

    # --- keyed state ---

    def _put(self, table: str, key_col: str, key: str, data: Any, extra: dict[str, Any] | None = None) -> None:
        cols = [key_col, "data"] + list((extra or {}).keys())
        vals = [key, _dumps(data)] + list((extra or {}).values())
        self._exec(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", tuple(vals))

    def _get(self, table: str, key_col: str, key: str) -> Any | None:
        rows = self._all(f"SELECT data FROM {table} WHERE {key_col}=?", (key,))
        return json.loads(rows[0][0]) if rows else None

    def _del(self, table: str, key_col: str, key: str) -> None:
        self._exec(f"DELETE FROM {table} WHERE {key_col}=?", (key,))

    def save_checkpoint(self, session_id: str, data: dict[str, Any]) -> None:
        self._put("checkpoints", "session_id", session_id, data, {"ts": time.time()})

    def load_checkpoint(self, session_id: str) -> dict[str, Any] | None:
        return self._get("checkpoints", "session_id", session_id)

    def delete_checkpoint(self, session_id: str) -> None:
        self._del("checkpoints", "session_id", session_id)

    def save_pending(self, session_id: str, data: dict[str, Any]) -> None:
        self._put("pending", "session_id", session_id, data)

    def delete_pending(self, session_id: str) -> None:
        self._del("pending", "session_id", session_id)

    def all_pending(self) -> dict[str, dict[str, Any]]:
        return {k: json.loads(v) for k, v in self._all("SELECT session_id, data FROM pending")}

    def save_committed(self, session_id: str, data: dict[str, Any]) -> None:
        self._put("committed", "session_id", session_id, data)

    def delete_committed(self, session_id: str) -> None:
        self._del("committed", "session_id", session_id)

    def all_committed(self) -> dict[str, dict[str, Any]]:
        return {k: json.loads(v) for k, v in self._all("SELECT session_id, data FROM committed")}

    def save_approval(self, item: dict[str, Any]) -> None:
        self._put("approvals", "approval_id", item["approval_id"], item, {"session_id": item["session_id"], "ts": item["created_at"]})

    def delete_approvals_for(self, session_id: str) -> None:
        self._exec("DELETE FROM approvals WHERE session_id=?", (session_id,))

    def all_approvals(self) -> dict[str, dict[str, Any]]:
        return {k: json.loads(v) for k, v in self._all("SELECT approval_id, data FROM approvals ORDER BY ts")}

    # --- outbox (writes waiting for the store's inventory system) ---

    def outbox_enqueue(self, session_id: str, idem_key: str, payload: dict[str, Any]) -> bool:
        try:
            self._exec(
                "INSERT INTO outbox(ts, session_id, idem_key, payload, status, attempts, last_error, next_try) VALUES (?,?,?,?,?,?,?,?)",
                (time.time(), session_id, idem_key, _dumps(payload), "QUEUED", 0, "", time.time()),
            )
            return True
        except sqlite3.IntegrityError:
            return False  # already queued: idempotent

    def outbox_due(self, now: float) -> list[dict[str, Any]]:
        rows = self._all("SELECT id, session_id, idem_key, payload, attempts FROM outbox WHERE status='QUEUED' AND next_try<=? ORDER BY id", (now,))
        return [{"id": r[0], "session_id": r[1], "idem_key": r[2], "payload": json.loads(r[3]), "attempts": r[4]} for r in rows]

    def outbox_update(self, item_id: int, status: str, attempts: int, last_error: str = "", next_try: float = 0.0) -> None:
        self._exec("UPDATE outbox SET status=?, attempts=?, last_error=?, next_try=? WHERE id=?", (status, attempts, last_error, next_try, item_id))

    def outbox_backlog(self, session_id: str | None = None) -> int:
        if session_id:
            return self._all("SELECT COUNT(*) FROM outbox WHERE status='QUEUED' AND session_id=?", (session_id,))[0][0]
        return self._all("SELECT COUNT(*) FROM outbox WHERE status='QUEUED'")[0][0]

    def outbox_queued_payloads(self) -> list[dict[str, Any]]:
        return [json.loads(r[0]) for r in self._all("SELECT payload FROM outbox WHERE status='QUEUED' ORDER BY id")]

    def outbox_cancel_for(self, session_id: str) -> int:
        cur = self._exec("UPDATE outbox SET status='CANCELLED' WHERE status='QUEUED' AND session_id=?", (session_id,))
        return cur.rowcount

    def clear_session(self, session_id: str) -> None:
        for table in ("checkpoints", "pending", "committed"):
            self._del(table, "session_id", session_id)
        self.delete_approvals_for(session_id)
        self._exec("DELETE FROM outbox WHERE session_id=?", (session_id,))
