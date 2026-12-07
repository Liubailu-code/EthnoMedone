"""Workflow state, approvals, tool audit, and ordered event replay."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.config import runtime_path


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


_INITIAL_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS workflow_runs (
        run_id TEXT PRIMARY KEY, operation_key TEXT UNIQUE NOT NULL,
        workflow TEXT NOT NULL, status TEXT NOT NULL, release_id TEXT,
        content_hash TEXT, state_json TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS workflow_events (
        run_id TEXT NOT NULL, sequence BIGINT NOT NULL,
        event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL, PRIMARY KEY (run_id, sequence)
    )""",
    """CREATE TABLE IF NOT EXISTS tool_audit (
        id {audit_id}, run_id TEXT NOT NULL,
        tool_name TEXT NOT NULL, arguments_json TEXT NOT NULL,
        result_summary_json TEXT NOT NULL, elapsed_ms DOUBLE PRECISION NOT NULL,
        created_at DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS approvals (
        run_id TEXT NOT NULL, gate TEXT NOT NULL, decision TEXT NOT NULL,
        content_hash TEXT NOT NULL, release_id TEXT NOT NULL,
        reviewer TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (run_id, gate)
    )""",
)
REPORT_RUNNABLE_STATUSES = ("planning", "clarification_pending", "gathering", "approved_scope", "approved_final")
_WORKER_STATUSES = ",".join(f"'{status}'" for status in REPORT_RUNNABLE_STATUSES)
_WORKER_FILTER = ("workflow='research_report' AND (state_json::jsonb->>'report_engine')='langgraph' "
                  f"AND status IN ({_WORKER_STATUSES})")
_POSTGRES_MIGRATIONS = (_INITIAL_SCHEMA, (
    f"CREATE INDEX IF NOT EXISTS workflow_report_runnable ON workflow_runs (run_id) WHERE {_WORKER_FILTER}",
))


class AuditUnavailable(RuntimeError):
    """The configured audit backend could not be reached."""


class AuditConflict(RuntimeError):
    """The expected workflow checkpoint or decision is no longer current."""


class AuditStore:
    def __init__(self, path: str | Path | None = None, *, database_url: str | None = None):
        if path is not None and database_url is not None:
            raise ValueError("configure either an audit file or PostgreSQL")
        self._database_url = database_url
        self.backend = "postgresql" if database_url is not None else "sqlite"
        if database_url is not None:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError:
                raise AuditUnavailable("PostgreSQL audit storage requires the 'postgres' extra") from None
            self._pg = psycopg
            self._pg_row_factory = dict_row
        else:
            raw = path or os.getenv("ETHNOMED_AUDIT_DB", str(runtime_path() / "audit.sqlite"))
            self.path = Path(raw).expanduser().resolve()
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @classmethod
    def from_env(cls) -> AuditStore:
        url = os.getenv("ETHNOMED_AUDIT_DATABASE_URL", "").strip()
        if url and not url.startswith(("postgresql://", "postgres://")):
            raise AuditUnavailable("ETHNOMED_AUDIT_DATABASE_URL must be a PostgreSQL URL")
        return cls(database_url=url or None)

    @contextmanager
    def _transaction(self, *, write: bool = False):
        if self._database_url is not None:
            try:
                with self._pg.connect(self._database_url, row_factory=self._pg_row_factory, connect_timeout=5) as db:
                    db.isolation_level = self._pg.IsolationLevel.READ_COMMITTED
                    yield db
            except (self._pg.OperationalError, self._pg.InterfaceError):
                raise AuditUnavailable("Configured PostgreSQL audit storage is unavailable") from None
            return
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def _execute(self, db, sql: str, params: tuple = ()):
        # Only internal SQL literals use this placeholder conversion; values remain bound.
        return db.execute(sql.replace("?", "%s") if self._database_url is not None else sql, params)

    def _init(self) -> None:
        if self._database_url is None:
            with self._transaction(write=True) as db:
                for statement in _INITIAL_SCHEMA:
                    db.execute(statement.format(audit_id="INTEGER PRIMARY KEY AUTOINCREMENT"))
            return
        with self._transaction(write=True) as db:
            # Serialize first boot across API/worker processes, including creation of the ledger.
            db.execute("SELECT pg_advisory_xact_lock(482906321721)")
            db.execute("CREATE TABLE IF NOT EXISTS ethnomed_audit_migrations (version INTEGER PRIMARY KEY)")
            version = db.execute("SELECT COALESCE(MAX(version),0) AS version FROM ethnomed_audit_migrations").fetchone()["version"]
            if version > len(_POSTGRES_MIGRATIONS):
                raise AuditUnavailable("PostgreSQL audit schema is newer than this application")
            for next_version, statements in enumerate(_POSTGRES_MIGRATIONS[version:], start=version + 1):
                for statement in statements:
                    db.execute(statement.format(audit_id="BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"))
                db.execute("INSERT INTO ethnomed_audit_migrations VALUES (%s)", (next_version,))

    @staticmethod
    def _decode_run(row) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["state"] = json.loads(result.pop("state_json"))
        return result

    def create_run(self, *, run_id: str, operation_key: str, workflow: str,
                   state: dict[str, Any], release_id: str | None = None,
                   content_hash: str | None = None,
                   event: tuple[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        now = time.time()
        with self._transaction(write=True) as db:
            inserted = self._execute(db, """
                INSERT INTO workflow_runs
                    (run_id,operation_key,workflow,status,release_id,content_hash,state_json,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (operation_key) DO NOTHING
                RETURNING *
            """, (run_id, operation_key, workflow, state.get("status", "created"), release_id,
                  content_hash, _json(state), now, now)).fetchone()
            if inserted is not None:
                if event is not None:
                    self._append_event(db, run_id, *event)
            else:
                inserted = self._execute(db, "SELECT * FROM workflow_runs WHERE operation_key=?", (operation_key,)).fetchone()
            result = self._decode_run(inserted)
            if result is None:
                raise AuditUnavailable("Could not read the existing workflow run")
            return result

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._transaction() as db:
            return self._decode_run(self._execute(db, "SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone())

    def get_run_by_operation(self, operation_key: str) -> dict[str, Any] | None:
        with self._transaction() as db:
            return self._decode_run(self._execute(db, "SELECT * FROM workflow_runs WHERE operation_key=?", (operation_key,)).fetchone())

    def require_postgres(self) -> str:
        if self._database_url is None:
            raise AuditUnavailable("LangGraph reports require PostgreSQL audit storage")
        return self._database_url

    def runnable_reports(self, *, after: str = "", limit: int = 32) -> list[str]:
        self.require_postgres()
        with self._transaction() as db:
            rows = self._execute(db, f"SELECT run_id FROM workflow_runs WHERE {_WORKER_FILTER} "
                                 "AND run_id>? ORDER BY run_id LIMIT ?", (after, limit)).fetchall()
        return [row["run_id"] for row in rows]

    @contextmanager
    def report_worker_lock(self, run_id: str | None = None):
        self.require_postgres()
        with self._transaction() as db:
            if run_id is None:
                db.execute("SELECT pg_advisory_xact_lock(482906321722)")
                yield True
            else:
                acquired = self._execute(db, "SELECT pg_try_advisory_xact_lock(hashtextextended(?, 12643)) AS acquired",
                                         (run_id,)).fetchone()["acquired"]
                yield acquired

    def update_run(self, run_id: str, state: dict[str, Any], *, status: str | None = None,
                   event: tuple[str, dict[str, Any]] | None = None) -> None:
        with self._transaction(write=True) as db:
            self._execute(db, "UPDATE workflow_runs SET state_json=?, status=COALESCE(?,status), updated_at=? WHERE run_id=?",
                          (_json(state), status, time.time(), run_id))
            if event is not None:
                self._append_event(db, run_id, *event)

    def transition_report(self, before: dict, after: dict, *, approval: dict | None = None,
                          required_approval: dict | None = None, tool_audits=()) -> None:
        """Commit state and its side effects only if the exact prior checkpoint matches."""
        run_id = before["run_id"]
        with self._transaction(write=True) as db:
            cursor = self._execute(db, """UPDATE workflow_runs
                SET state_json=?,status=?,release_id=?,updated_at=?
                WHERE run_id=? AND workflow='research_report' AND state_json=?""",
                (_json(after), after["status"], after["release_id"], time.time(), run_id, _json(before)))
            if cursor.rowcount != 1:
                raise AuditConflict("Report checkpoint changed; reload the run")
            if required_approval:
                actual = self._execute(db, """SELECT decision,content_hash,release_id,reviewer FROM approvals
                    WHERE run_id=? AND gate=?""", (run_id, required_approval["gate"])).fetchone()
                expected = {key: required_approval[key] for key in ("decision", "content_hash", "release_id", "reviewer")}
                if actual is None or dict(actual) != expected:
                    raise AuditConflict("Report approval record is missing or changed")
            if approval:
                inserted = self._execute(db, """INSERT INTO approvals
                    (run_id,gate,decision,content_hash,release_id,reviewer,created_at)
                    VALUES (?,?,?,?,?,?,?) ON CONFLICT (run_id,gate) DO NOTHING""",
                    (run_id, approval["gate"], approval["decision"], approval["content_hash"],
                     approval["release_id"], approval["reviewer"], time.time()))
                if inserted.rowcount != 1:
                    raise AuditConflict("Report approval was already recorded")
            for audit in tool_audits:
                self._insert_tool(db, run_id, *audit)
            details = {"status": after["status"]}
            if approval:
                details.update(gate=approval["gate"], decision=approval["decision"])
            self._append_event(db, run_id, "state_changed", details)

    def _append_event(self, db, run_id: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        # Serialize writers for this run before allocating the next replay sequence.
        lock_query = ("SELECT run_id FROM workflow_runs WHERE run_id=? FOR UPDATE" if self._database_url is not None
                      else "SELECT run_id FROM workflow_runs WHERE run_id=?")
        if self._execute(db, lock_query, (run_id,)).fetchone() is None:
            raise ValueError("cannot append events to an unknown run")
        row = self._execute(db, "SELECT COALESCE(MAX(sequence),0)+1 AS sequence FROM workflow_events WHERE run_id=?",
                            (run_id,)).fetchone()
        sequence = int(row["sequence"])
        self._execute(db, "INSERT INTO workflow_events VALUES (?,?,?,?,?)",
                      (run_id, sequence, event_type, _json(payload), time.time()))
        return {"run_id": run_id, "sequence": sequence, "type": event_type, "payload": payload}

    def append_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._transaction(write=True) as db:
            return self._append_event(db, run_id, event_type, payload)

    def replay_events(self, run_id: str, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._transaction() as db:
            rows = self._execute(db, """
                SELECT sequence,event_type,payload_json,created_at FROM workflow_events
                WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT ?
            """, (run_id, max(0, after), max(1, min(limit, 1000)))).fetchall()
        return [{"run_id": run_id, "sequence": row["sequence"], "type": row["event_type"],
                 "payload": json.loads(row["payload_json"]), "created_at": row["created_at"]} for row in rows]

    def record_tool(self, run_id: str, name: str, arguments: dict[str, Any], summary: dict[str, Any], elapsed_ms: float) -> None:
        with self._transaction(write=True) as db:
            self._insert_tool(db, run_id, name, arguments, summary, elapsed_ms)

    def _insert_tool(self, db, run_id, name, arguments, summary, elapsed_ms):
        bounded = {"keys": sorted(summary), "citation_count": len(summary.get("citations", [])),
                   "status": summary.get("status")}
        self._execute(db, """
            INSERT INTO tool_audit(run_id,tool_name,arguments_json,result_summary_json,elapsed_ms,created_at)
            VALUES(?,?,?,?,?,?)
        """, (run_id, name, _json(arguments), _json(bounded), elapsed_ms, time.time()))

    def approve(self, *, run_id: str, gate: str, decision: str, content: Any,
                release_id: str, reviewer: str) -> dict[str, Any]:
        digest = hashlib.sha256(_json(content).encode("utf-8")).hexdigest()
        with self._transaction(write=True) as db:
            self._execute(db, """
                INSERT INTO approvals VALUES (?,?,?,?,?,?,?)
                ON CONFLICT (run_id, gate) DO UPDATE SET decision=excluded.decision,
                    content_hash=excluded.content_hash, release_id=excluded.release_id,
                    reviewer=excluded.reviewer, created_at=excluded.created_at
            """, (run_id, gate, decision, digest, release_id, reviewer, time.time()))
        return {"run_id": run_id, "gate": gate, "decision": decision, "content_hash": digest,
                "release_id": release_id, "reviewer": reviewer}

    def approval_valid(self, *, run_id: str, gate: str, content: Any, release_id: str) -> bool:
        digest = hashlib.sha256(_json(content).encode("utf-8")).hexdigest()
        with self._transaction() as db:
            row = self._execute(db, "SELECT decision,content_hash,release_id FROM approvals WHERE run_id=? AND gate=?",
                                (run_id, gate)).fetchone()
        return bool(row and row["decision"] == "approved" and row["content_hash"] == digest and row["release_id"] == release_id)
