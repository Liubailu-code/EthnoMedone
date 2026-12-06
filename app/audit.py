"""Small append-only audit/checkpoint store for offline and CI workflows.

The primary graph remains Neo4j.  This store is only for workflow metadata,
SSE replay, approvals, and bounded tool summaries. It stores no raw source
corpus or model credentials. A PostgreSQL deployment can replace the store
behind the same interface; the default stays deterministic and offline.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.config import runtime_path


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


class AuditStore:
    def __init__(self, path: str | Path | None = None):
        raw = path or os.getenv("ETHNOMED_AUDIT_DB", str(runtime_path() / "audit.sqlite"))
        self.path = Path(raw).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        with self._connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS workflow_runs (
                    run_id TEXT PRIMARY KEY, operation_key TEXT UNIQUE NOT NULL,
                    workflow TEXT NOT NULL, status TEXT NOT NULL, release_id TEXT,
                    content_hash TEXT, state_json TEXT NOT NULL, created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workflow_events (
                    run_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                    event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL, PRIMARY KEY (run_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS tool_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL, arguments_json TEXT NOT NULL,
                    result_summary_json TEXT NOT NULL, elapsed_ms REAL NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    run_id TEXT NOT NULL, gate TEXT NOT NULL, decision TEXT NOT NULL,
                    content_hash TEXT NOT NULL, release_id TEXT NOT NULL,
                    reviewer TEXT NOT NULL, created_at REAL NOT NULL,
                    PRIMARY KEY (run_id, gate)
                );
            """)

    def create_run(self, *, run_id: str, operation_key: str, workflow: str,
                   state: dict[str, Any], release_id: str | None = None,
                   content_hash: str | None = None) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as db:
            existing = db.execute("SELECT * FROM workflow_runs WHERE operation_key=?", (operation_key,)).fetchone()
            if existing:
                # Rehydrate the same state shape returned for fresh runs.
                existing_id = existing["run_id"]
                return self.get_run(existing_id)  # type: ignore[return-value]
            db.execute("INSERT INTO workflow_runs VALUES (?,?,?,?,?,?,?,?,?)",
                       (run_id, operation_key, workflow, state.get("status", "created"), release_id,
                        content_hash, _json(state), now, now))
        return self.get_run(run_id)  # type: ignore[return-value]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["state"] = json.loads(result.pop("state_json"))
        return result

    def update_run(self, run_id: str, state: dict[str, Any], *, status: str | None = None) -> None:
        now = time.time()
        with self._lock, self._connect() as db:
            db.execute("UPDATE workflow_runs SET state_json=?, status=COALESCE(?,status), updated_at=? WHERE run_id=?",
                       (_json(state), status, now, run_id))

    def append_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT COALESCE(MAX(sequence),0)+1 AS sequence FROM workflow_events WHERE run_id=?", (run_id,)).fetchone()
            sequence = int(row["sequence"])
            db.execute("INSERT INTO workflow_events VALUES (?,?,?,?,?)", (run_id, sequence, event_type, _json(payload), time.time()))
        return {"run_id": run_id, "sequence": sequence, "type": event_type, "payload": payload}

    def replay_events(self, run_id: str, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT sequence,event_type,payload_json,created_at FROM workflow_events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                              (run_id, max(0, after), max(1, min(limit, 1000)))).fetchall()
        return [{"run_id": run_id, "sequence": row["sequence"], "type": row["event_type"],
                 "payload": json.loads(row["payload_json"]), "created_at": row["created_at"]} for row in rows]

    def record_tool(self, run_id: str, name: str, arguments: dict[str, Any], summary: dict[str, Any], elapsed_ms: float) -> None:
        # Keep only a bounded summary: prompts and raw document text are never
        # written to audit storage.
        bounded = {"keys": sorted(summary.keys()), "citation_count": len(summary.get("citations", [])) if isinstance(summary, dict) else 0,
                   "status": summary.get("status") if isinstance(summary, dict) else None}
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO tool_audit(run_id,tool_name,arguments_json,result_summary_json,elapsed_ms,created_at) VALUES(?,?,?,?,?,?)",
                       (run_id, name, _json(arguments), _json(bounded), elapsed_ms, time.time()))

    def approve(self, *, run_id: str, gate: str, decision: str, content: Any,
                release_id: str, reviewer: str) -> dict[str, Any]:
        digest = hashlib.sha256(_json(content).encode("utf-8")).hexdigest()
        with self._lock, self._connect() as db:
            db.execute("INSERT OR REPLACE INTO approvals VALUES (?,?,?,?,?,?,?)",
                       (run_id, gate, decision, digest, release_id, reviewer, time.time()))
        return {"run_id": run_id, "gate": gate, "decision": decision, "content_hash": digest,
                "release_id": release_id, "reviewer": reviewer}

    def approval_valid(self, *, run_id: str, gate: str, content: Any, release_id: str) -> bool:
        digest = hashlib.sha256(_json(content).encode("utf-8")).hexdigest()
        with self._connect() as db:
            row = db.execute("SELECT decision,content_hash,release_id FROM approvals WHERE run_id=? AND gate=?", (run_id, gate)).fetchone()
        return bool(row and row["decision"] == "approved" and row["content_hash"] == digest and row["release_id"] == release_id)
