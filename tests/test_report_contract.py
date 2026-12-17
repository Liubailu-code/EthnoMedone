"""Creation retries and published exports retain the original approval boundary."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import main
from app.audit import AuditStore
from app.report_workflow import ResearchReportWorkflow, WorkflowConflict
from scripts.extract_snapshot import SCHEMA

BASE = "/api/workflows/reports"


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    db = tmp_path / "synthetic.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO herbs VALUES ('H0000001','合成甲药','Alpha','fixture',0)")
        conn.execute("INSERT INTO documents VALUES ('herb:H0000001','范围','合成甲药（H0000001）有 0 条药材—成分关系。',"
                     "'TEST','H0000001','fixture','not_applicable')")
    monkeypatch.setenv("ETHNOMED_DB", str(db))
    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    monkeypatch.setenv("ETHNOMED_REPORT_ENGINE", "deterministic")
    report = ResearchReportWorkflow(AuditStore(tmp_path / "audit.sqlite"))
    monkeypatch.setattr(main.app.state, "report_workflow", report, raising=False)
    return report, TestClient(main.app, client=("127.0.0.1", 50000))


def test_replaying_creation_uses_original_request_after_clarification(fixture):
    report, client = fixture
    request = {"question": "  合成甲药有哪些成分？ ", "subjects": [], "operation_key": "new-report"}
    initial = client.post(BASE, json=request).json()
    assert initial["status"] == "waiting_input"
    run_id = initial["run_id"]
    report.advance(run_id, clarification=["H0000001"])
    events = report.store.replay_events(run_id)
    retry = client.post(BASE, json={**request, "question": request["question"].strip()}).json()
    assert retry["run_id"] == run_id and retry["subjects"] == ["H0000001"]
    for change in ({"question": "改为其他问题"}, {"subjects": ["H0000001"]}, {"include_reviewed_text": True}):
        assert client.post(BASE, json={**request, **change}).status_code == 409
    assert report.store.replay_events(run_id) == events


def test_conflict_after_concurrent_insert_and_explicit_release_check(fixture, monkeypatch):
    report, _ = fixture
    report.start("同一问题", subjects=[" 甲药 "], operation_key="race", release_id="v1")
    # Simulate the winner being inserted between the preflight read and INSERT.
    monkeypatch.setattr(report.store, "get_run_by_operation", lambda key: None)
    assert report.start("同一问题", subjects=["甲药"], operation_key="race")["release_id"] == "v1"
    with pytest.raises(WorkflowConflict):
        report.start("不同问题", subjects=["甲药"], operation_key="race")
    with pytest.raises(WorkflowConflict):
        report.start("同一问题", subjects=["甲药"], operation_key="race", release_id="v2")


def test_export_after_both_gates_preserves_signed_material(fixture):
    report, client = fixture
    run_id = report.start("合成甲药有哪些成分？", subjects=["H0000001"])["run_id"]
    path = f"{BASE}/{run_id}"
    report.advance(run_id)
    scope = report.advance(run_id)
    report.approve_scope(run_id, reviewer="scope", content_hash=scope["scope_hash"])
    draft = report.advance(run_id)
    assert client.get(path + "/export").status_code == 409
    report.approve_final(run_id, reviewer="final", content_hash=draft["report_hash"])
    final = report.advance(run_id)
    assert final["status"] == "completed"
    response = client.get(path + "/export")
    assert response.status_code == 200 and "attachment" in response.headers["content-disposition"]
    payload = response.json()
    assert payload["status"] == "completed" and "草稿" not in payload["display_title"]
    assert payload["report"] == draft["report"] and "草稿" not in payload["report"]["title"]
    assert payload["report_hash"] == payload["final_approval"]["content_hash"] == draft["report_hash"]
    assert payload["report_hash"] == report._review_hash(final, "final")
    markdown = client.get(path + "/export?format=markdown").text
    for value in (payload["display_title"], "终审", run_id, draft["report_hash"], "offline", "herb:H0000001",
                  payload["report"]["limitations"][0]):
        assert value in markdown
    csv = client.get(path + "/export?format=csv")
    assert "claim,citation_id" in csv.text and "herb:H0000001" in csv.text
    bibtex = client.get(path + "/export?format=bibtex")
    assert "@misc" in bibtex.text and "herb:H0000001" in bibtex.text
    assert report.get(run_id) == final


def test_legacy_title_and_markdown_excerpt_do_not_change_approved_body(fixture, monkeypatch):
    report, client = fixture
    title = "科研证据摘编（草稿）"
    context = {"core_release_id": "core-v1", "identity_release_id": "index-v1", "evidence_release_id": "records-v1"}
    state = {
        "run_id": "legacy", "status": "completed", "question": "核查原文", "release_id": "core-v1",
        "read_context": context, "report_hash": "abc", "final_approval": {"decision": "approved", "content_hash": "abc"},
        "report": {"title": title, "citation_ids": ["x:fixture"], "claims": [], "limitations": [],
                   "read_context": context, "reviewed_text": {"text_release_id": "text-v1", "citation_ids": ["x:fixture"]}},
        "evidence": [{"id": "x:fixture", "source_locator": "page 3", "text": "Original excerpt."}],
    }
    monkeypatch.setattr(report, "get", lambda run_id: state)
    path = f"{BASE}/legacy/export"
    payload = client.get(path).json()
    assert payload["report"]["title"] == title == state["report"]["title"]
    assert payload["display_title"] == "科研证据摘编"
    markdown = client.get(path + "?format=markdown").text
    for value in (*context.values(), "x:fixture", "text-v1", "Original excerpt.", "page 3"):
        assert value in markdown
    assert "草稿" not in markdown


@pytest.mark.parametrize("engine", ["temporal", "deterministic"])
def test_terminal_failure_cannot_be_manually_reopened(fixture, monkeypatch, engine):
    report, client = fixture
    state = {"status": "failed", "error": "retry_exhausted:draft_provider_unavailable",
             "report_engine": engine, "draft_generation": {"model": "fixture"},
             "checkpoint_version": report.checkpoint_version, "engine_version": report.temporal_version}
    monkeypatch.setattr(report, "get", lambda run_id: dict(state))
    response = client.post(f"{BASE}/failed/retry-draft", json={})
    assert response.status_code == 409 and "重新审批" in response.json()["detail"]
