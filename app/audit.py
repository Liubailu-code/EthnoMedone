"""Workflow state, approvals, tool audit, and ordered event replay."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from app.settings import env_text
from app.config import runtime_path
from app.postgres_events import notify
from app.workflow_common import _digest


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
REPORT_WORKER_ENGINES = frozenset({"temporal"})
_WORKER_STATUSES = ",".join(f"'{status}'" for status in REPORT_RUNNABLE_STATUSES)
_WORKER_FILTER = ("workflow='research_report' AND (state_json::jsonb->>'report_engine')='langgraph' "
                  f"AND status IN ({_WORKER_STATUSES})")
_RUN_COLUMNS = (
    ("version", "BIGINT NOT NULL DEFAULT 0"),
    ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
    ("max_attempts", "INTEGER NOT NULL DEFAULT 4"),
    ("next_retry_at", "DOUBLE PRECISION"),
)
_REPORT_LIST_INDEX = (
    "CREATE INDEX IF NOT EXISTS workflow_report_history ON workflow_runs (created_at DESC, run_id DESC) "
    "WHERE workflow='research_report'"
)
_POSTGRES_MIGRATIONS = (_INITIAL_SCHEMA, (
    "CREATE INDEX IF NOT EXISTS workflow_report_runnable ON workflow_runs (run_id) "
    "WHERE workflow='research_report' AND (state_json::jsonb->>'report_engine')='langgraph' "
    f"AND status IN ({_WORKER_STATUSES})",
), (
    """CREATE TABLE relation_candidates (
        source_namespace TEXT NOT NULL, candidate_id TEXT NOT NULL,
        candidate_sha256 TEXT NOT NULL, core_release_id TEXT NOT NULL, evidence JSONB NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', revision INTEGER NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL, PRIMARY KEY (source_namespace, candidate_id),
        CHECK ((status = 'pending' AND revision = 0) OR
               (status IN ('accepted', 'rejected') AND revision = 1) OR
               (status = 'withdrawn' AND revision = 2))
    )""",
    """CREATE INDEX relation_review_queue
        ON relation_candidates (source_namespace, status, candidate_id)""",
    """CREATE TABLE review_events (
        source_namespace TEXT NOT NULL, candidate_id TEXT NOT NULL, revision INTEGER NOT NULL,
        candidate_sha256 TEXT NOT NULL, core_release_id TEXT NOT NULL, content_hash TEXT NOT NULL,
        decision TEXT NOT NULL, reviewer TEXT NOT NULL, reason TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (source_namespace, candidate_id, revision),
        FOREIGN KEY (source_namespace, candidate_id) REFERENCES relation_candidates,
        CHECK ((decision IN ('accept', 'reject') AND revision = 1) OR
               (decision = 'withdraw' AND revision = 2))
    )""",
), (
    *(f"ALTER TABLE workflow_runs ADD COLUMN {column} {definition}" for column, definition in _RUN_COLUMNS),
    "DROP INDEX IF EXISTS workflow_report_runnable",
    f"CREATE INDEX workflow_report_runnable ON workflow_runs (run_id) WHERE {_WORKER_FILTER}",
), (_REPORT_LIST_INDEX,), (
    "DROP INDEX IF EXISTS workflow_report_runnable",
    """CREATE TABLE report_operations (
        operation_key TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
        workflow_id TEXT NOT NULL, temporal_run_id TEXT NOT NULL, version BIGINT NOT NULL,
        read_context_json TEXT NOT NULL, result_json TEXT NOT NULL
    )""",
))


class AuditUnavailable(RuntimeError):
    """The configured audit backend could not be reached."""


class AuditConflict(RuntimeError):
    """The expected workflow checkpoint or decision is no longer current."""


class ReportCheckpoint(dict):
    """Report payload with row metadata kept outside the serialized state."""

    def __init__(self, row: dict):
        super().__init__(row["state"])
        self.version = row["version"]
        self.attempt_count = row["attempt_count"]
        self.max_attempts = row["max_attempts"]
        self.next_retry_at = row["next_retry_at"]


class AuditStore:
    def __init__(self, path: str | Path | None = None, *, database_url: str | None = None, pool_size: int = 8):
        if path is not None and database_url is not None:
            raise ValueError("configure either an audit file or PostgreSQL")
        self._database_url = database_url
        self._pool = None
        self._worker_connection = ContextVar("report_worker_connection", default=None)
        self.backend = "postgresql" if database_url is not None else "sqlite"
        if database_url is not None:
            try:
                import psycopg
                from psycopg.rows import dict_row
                from psycopg_pool import ConnectionPool, PoolTimeout
            except ImportError:
                raise AuditUnavailable("PostgreSQL audit storage requires the 'postgres' extra") from None
            self._pg_errors = (psycopg.OperationalError, psycopg.InterfaceError, PoolTimeout)
            try:
                self._pool = ConnectionPool(database_url, min_size=1, max_size=pool_size, timeout=5,
                                             kwargs={"row_factory": dict_row, "connect_timeout": 5, "autocommit": True},
                                             open=False)
                self._pool.open(wait=True, timeout=5)
            except self._pg_errors:
                if self._pool is not None:
                    self._pool.close()
                raise AuditUnavailable("Configured PostgreSQL audit storage is unavailable") from None
        else:
            raw = path or env_text("ETHNOMED_AUDIT_DB", str(runtime_path() / "audit.sqlite"))
            self.path = Path(raw).expanduser().resolve()
            self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._init()
        except BaseException:
            self.close()
            raise

    @classmethod
    def from_env(cls, *, pool_size: int = 8) -> AuditStore:
        url = env_text("ETHNOMED_AUDIT_DATABASE_URL", "").strip()
        if url and not url.startswith(("postgresql://", "postgres://")):
            raise AuditUnavailable("ETHNOMED_AUDIT_DATABASE_URL must be a PostgreSQL URL")
        return cls(database_url=url or None, pool_size=pool_size)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()

    @contextmanager
    def _transaction(self, *, write: bool = False):
        if self._pool is not None:
            try:
                pinned = self._worker_connection.get()
                if pinned is not None:
                    with pinned.transaction():
                        yield pinned
                else:
                    with self._pool.connection() as db, db.transaction():
                        yield db
            except self._pg_errors:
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
                db.execute(_REPORT_LIST_INDEX)
                existing = {row["name"] for row in db.execute("PRAGMA table_info(workflow_runs)")}
                for column, definition in _RUN_COLUMNS:
                    if column not in existing:
                        db.execute(f"ALTER TABLE workflow_runs ADD COLUMN {column} {definition}")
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

    def record_research(self, outcome: dict[str, Any]) -> None:
        """Store one bounded execution summary without query, arguments, answer or excerpts."""
        run_id, status = outcome["run_id"], outcome["status"]
        context = outcome.get("read_context") or {}
        summary = {key: outcome[key] for key in ("run_id", "status", "mode", "engine", "backend", "degraded", "timing_ms")
                   if key in outcome}
        summary["read_context"] = {key: context[key] for key in ("core_release_id", "evidence_release_id", "identity_release_id")
                                   if key in context}
        summary["usage"] = {key: outcome["usage"][key] for key in ("model_calls", "input_tokens", "output_tokens", "estimated_cost_usd")
                            if key in outcome.get("usage", {})}
        guard = outcome.get("guard", {})
        if guard:
            summary["guard"] = {key: guard[key] for key in ("category", "reason") if key in guard}
        if "evidence_check" in outcome:
            check = outcome["evidence_check"]
            summary["evidence_check"] = {key: check[key] for key in ("status", "verdicts") if key in check}
        summary["tools"] = [{key: step[key] for key in ("tool", "status", "citation_count", "elapsed_ms") if key in step}
                            for step in outcome.get("trace", [])[:32]]
        self.create_run(run_id=run_id, operation_key=f"research:{run_id}", workflow="interactive_research",
                        state=summary, release_id=context.get("core_release_id"),
                        event=("research_finished", {"status": status}))

    def list_reports(self, *, before: str | None = None, limit: int = 20) -> dict[str, Any]:
        if not 1 <= limit <= 100:
            raise ValueError("Report list limit must be 1 to 100")
        # Page by the immutable creation time and ID so report updates do not move rows between pages.
        with self._transaction() as db:
            anchor = None
            if before is not None:
                anchor = self._execute(db, "SELECT created_at FROM workflow_runs WHERE run_id=? AND workflow='research_report'", (before,)).fetchone()
                if anchor is None:
                    raise ValueError("Unknown report history cursor")
            question = "state_json::jsonb ->> 'question'" if self.backend == "postgresql" else "json_extract(state_json, '$.question')"
            fields = f"run_id, status, release_id, created_at, updated_at, SUBSTR({question}, 1, 120) AS question_preview"
            query = f"SELECT {fields} FROM workflow_runs WHERE workflow='research_report'"
            ordering = " ORDER BY created_at DESC, run_id DESC LIMIT ?"
            rows = (self._execute(db, query + ordering, (limit + 1,)).fetchall() if anchor is None
                    else self._execute(db, query + " AND (created_at, run_id) < (?, ?)" + ordering,
                                       (anchor["created_at"], before, limit + 1)).fetchall())
        items = []
        for row in rows[:limit]:
            item = dict(row)
            if not isinstance(item["question_preview"], str):
                item["question_preview"] = ""
            items.append(item)
        return {"items": items, "next_before": items[-1]["run_id"] if len(rows) > limit else None}

    def run_status(self, run_id: str) -> str | None:
        with self._transaction() as db:
            row = self._execute(db, "SELECT status FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone()
        return row["status"] if row else None

    def get_run_by_operation(self, operation_key: str) -> dict[str, Any] | None:
        with self._transaction() as db:
            return self._decode_run(self._execute(db, "SELECT * FROM workflow_runs WHERE operation_key=?", (operation_key,)).fetchone())

    def require_postgres(self) -> str:
        if self._database_url is None:
            raise AuditUnavailable("Background reports require PostgreSQL audit storage")
        return self._database_url

    def report_operation(self, run_id: str, operation_key: str) -> dict | None:
        with self._transaction() as db:
            row = self._execute(db, "SELECT result_json FROM report_operations WHERE run_id=? AND operation_key=?",
                                (run_id, operation_key)).fetchone()
        return json.loads(row["result_json"]) if row else None

    @contextmanager
    def report_worker_lock(self, run_id: str):
        self.require_postgres()
        try:
            with self._pool.connection() as db:
                acquired = self._execute(db, "SELECT pg_try_advisory_lock(hashtextextended(?, 12643)) AS acquired",
                                         (run_id,)).fetchone()["acquired"]
                if not acquired:
                    yield False
                    return
                # All worker commits use this session, so losing the lock connection
                # also prevents the old worker from committing a transition.
                token = self._worker_connection.set(db)
                try:
                    yield True
                finally:
                    self._worker_connection.reset(token)
                    try:
                        self._execute(db, "SELECT pg_advisory_unlock(hashtextextended(?, 12643))", (run_id,))
                    except BaseException:
                        db.close()
                        raise
        except self._pg_errors:
            raise AuditUnavailable("Configured PostgreSQL audit storage is unavailable") from None

    def update_run(self, run_id: str, state: dict[str, Any], *, status: str | None = None,
                   event: tuple[str, dict[str, Any]] | None = None) -> None:
        with self._transaction(write=True) as db:
            self._execute(db, "UPDATE workflow_runs SET state_json=?, status=COALESCE(?,status), updated_at=?, version=version+1 WHERE run_id=?",
                          (_json(state), status, time.time(), run_id))
            if event is not None:
                self._append_event(db, run_id, *event)

    def transition_ingestion(self, state: dict, *, version: int, event: dict) -> None:
        """Record the first decision and its event only on the reviewed checkpoint."""
        run_id, approval = state["run_id"], state["approval"]
        with self._transaction(write=True) as db:
            changed = self._execute(db, """UPDATE workflow_runs
                SET state_json=?, status=?, updated_at=?, version=version+1
                WHERE run_id=? AND workflow='ingestion' AND status='waiting_review' AND version=?""",
                (_json(state), state["status"], time.time(), run_id, version))
            if changed.rowcount != 1:
                raise AuditConflict("Ingestion checkpoint changed")
            inserted = self._execute(db, """INSERT INTO approvals
                (run_id,gate,decision,content_hash,release_id,reviewer,created_at)
                VALUES (?, 'ingestion', ?, ?, ?, ?, ?) ON CONFLICT (run_id,gate) DO NOTHING""",
                (run_id, approval["decision"], approval["content_hash"], approval["release_id"],
                 approval["reviewer"], time.time()))
            if inserted.rowcount != 1:
                raise AuditConflict("Ingestion decision was already recorded")
            self._append_event(db, run_id, approval["decision"], event)

    def require_report_approval(self, state: dict, approval: dict) -> None:
        """Recheck committed consent before sending approved material outside the process."""
        with self._transaction() as db:
            row = self._execute(db, """SELECT 1 FROM workflow_runs AS r JOIN approvals AS a ON a.run_id=r.run_id
                WHERE r.run_id=? AND r.workflow='research_report' AND r.version=? AND r.status=?
                AND a.gate=? AND a.decision=? AND a.content_hash=? AND a.release_id=? AND a.reviewer=?""",
                (state["run_id"], getattr(state, "version", -1), state["status"], approval["gate"], approval["decision"], approval["content_hash"],
                 approval["release_id"], approval["reviewer"])).fetchone()
            if row is None:
                raise AuditConflict("Report checkpoint or approval changed; reload the run")

    def transition_report(self, before: dict, after: dict, *, approval: dict | None = None,
                          required_approval: dict | None = None, tool_audits=(),
                          attempt_count: int = 0, next_retry_at: float | None = None,
                          event_type: str = "state_changed", operation_key: str | None = None) -> None:
        """Commit the state and its side effects against the prior row version."""
        run_id = before["run_id"]
        with self._transaction(write=True) as db:
            cursor = self._execute(db, """UPDATE workflow_runs
                SET state_json=?,status=?,release_id=?,updated_at=?,version=version+1,attempt_count=?,next_retry_at=?
                WHERE run_id=? AND workflow='research_report' AND version=?""",
                (_json(after), after["status"], after["release_id"], time.time(), attempt_count, next_retry_at,
                 run_id, getattr(before, "version", -1)))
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
            if attempt_count:
                details.update(attempt_count=attempt_count, next_retry_at=next_retry_at, error=after["error"])
            if operation_key:
                version = before.version + 1
                receipt = report_position(after, version)
                self._execute(db, "INSERT INTO report_operations VALUES (?,?,?,?,?,?,?)",
                              (operation_key, run_id, after["workflow_id"], after["temporal_run_id"], version,
                               _json(after["read_context"]), _json(receipt)))
                details.update(workflow_id=after["workflow_id"], temporal_run_id=after["temporal_run_id"],
                               version=version, operation_key=operation_key, read_context=after["read_context"])
            self._append_event(db, run_id, event_type, details)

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
        if self._database_url is not None:
            notify(db, run_id)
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
        if gate == "ingestion":
            raise AuditConflict("Ingestion decisions require a reviewed checkpoint")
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
        if not row or row["decision"] != "approved" or row["release_id"] != release_id:
            return False
        # Historical ingestion approvals used the compact JSON audit digest.
        return row["content_hash"] == digest or (gate == "ingestion" and row["content_hash"] == _digest(content))


def report_position(state: dict, version: int) -> dict:
    """The report state carried by Temporal excludes the question and evidence."""
    return {"status": state["status"], "version": version, "scope_hash": state.get("scope_hash"),
            "report_hash": state.get("report_hash"), "graph_evidence_collected": bool(state.get("graph_evidence_collected")),
            "read_context": state.get("read_context"), "text_release_id": state.get("text_release_id")}
