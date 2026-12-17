"""Check generated and legacy synthetic SQLite snapshots across public boundaries."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import mcp_server, service
from app.audit import AuditStore
from app.main import app
from app.report_export import render_export
from app.report_workflow import ResearchReportWorkflow


@pytest.mark.parametrize("legacy", [True, False])
def test_sqlite_demo_identity_reaches_reports_and_mcp(monkeypatch, tmp_path, legacy):
    path = tmp_path / "demo.sqlite"
    script = Path(__file__).parents[1] / "scripts" / "create_demo.py"
    subprocess.run([sys.executable, str(script), "--output", str(path)], check=True)
    with sqlite3.connect(path) as db:
        if legacy:
            db.execute("UPDATE metadata SET value=? WHERE key='data_kind'", (json.dumps("SYNTHETIC: legacy demo"),))
            db.execute("UPDATE documents SET text=? WHERE id='herb:H0003668'",
                       ("合成演示数据：黄芩的程序构造关系为2条。不是实际研究事实。",))
            for cid in ("C0000001", "C0000002"):
                db.execute("UPDATE documents SET text=? WHERE id=?",
                           (f"程序构造 H0003668 → {cid}；不能用作科研事实。", f"hc:H0003668:{cid}"))
        else:
            kind, = db.execute("SELECT value FROM metadata WHERE key='data_kind'").fetchone()
            assert json.loads(kind) == "synthetic"
    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    monkeypatch.setenv("ETHNOMED_DB", str(path))
    client = TestClient(app)
    assert client.get("/api/stats").json()["snapshot"]["data_kind"] == "synthetic"
    for url in ("/api/stats", "/api/ready", "/api/entities/herb/H0003668"):
        record = client.get(url).json()
        assert record["backend"] == "sqlite-baseline" and record["data_mode"] == "synthetic"
    with service.request_scope() as context:
        assert context is None and service.snapshot_kind() == "synthetic"
    facade = mcp_server.ReadOnlyMCPFacade()
    assert facade.read_resource(mcp_server.CONTEXT_URI)["data_mode"] == "synthetic"
    assert facade.call_tool("search_herbs", {"query": "黄芩"})["data_mode"] == "synthetic"
    report = ResearchReportWorkflow(AuditStore(tmp_path / "audit.sqlite"))
    state = report.start("黄芩的成分有哪些？", subjects=["黄芩"])
    assert state["data_kind"] == "synthetic" and state["data_backend"] == "sqlite-baseline"
    run_id = state["run_id"]
    report.advance(run_id)
    scope = report.advance(run_id)
    assert scope["status"] == "waiting_scope_review", scope.get("error")
    report.approve_scope(run_id, reviewer="scope", content_hash=scope["scope_hash"])
    draft = report.advance(run_id)
    assert draft["status"] == "waiting_final_review", draft.get("error")
    report.approve_final(run_id, reviewer="final", content_hash=draft["report_hash"])
    completed = report.advance(run_id)
    claims = " ".join(row["text"] for row in completed["report"]["claims"])
    assert ("C0000001" if legacy else "合成示例成分甲") in claims
    if legacy:
        assert "合成示例成分甲" not in claims

    for fmt in ("json", "markdown", "csv", "bibtex"):
        exported, _, _ = render_export(completed, fmt)
        assert "synthetic" in exported
