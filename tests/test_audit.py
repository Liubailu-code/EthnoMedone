import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from app.audit import AuditStore, AuditUnavailable
from app.workflows import IngestionWorkflow, ResearchReportWorkflow, WorkflowError


@pytest.fixture(params=["sqlite", "postgresql"])
def store_factory(request, tmp_path, monkeypatch):
    db_path = tmp_path / "audit.sqlite"
    if request.param == "sqlite":
        monkeypatch.delenv("ETHNOMED_AUDIT_DATABASE_URL", raising=False)
        monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(db_path))
        yield AuditStore.from_env
        return

    url = os.getenv("ETHNOMED_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("requires an isolated PostgreSQL test database")
    import psycopg
    from psycopg import sql

    schema = f"audit_test_{uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            scoped_dsn = psycopg.conninfo.make_conninfo(url, options=f"-c search_path={schema}")
            monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(db_path))
            yield lambda: AuditStore(database_url=scoped_dsn)
            assert not db_path.exists()
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_checkpoint_approval_and_events_survive_new_store(store_factory):
    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    initial = workflow.start("Research evidence", release_id="release-1", operation_key="demo")
    run_id = initial["run_id"]
    assert initial["release_id"] == "release-1"

    revised = {**initial, "status": "waiting_scope_review"}
    store.update_run(run_id, revised, status=revised["status"],
                     event=("state_changed", {"status": revised["status"]}))
    content = {"entities": ["H1"]}
    store.approve(run_id=run_id, gate="scope", decision="approved", content=content,
                  release_id="release-1", reviewer="reviewer")
    store.record_tool(run_id, "search_herbs", {"query": "herb"}, {"citations": [], "status": "ok"}, 2.3)

    reopened = store_factory()
    assert reopened.get_run(run_id)["state"] == revised
    assert ResearchReportWorkflow(reopened).start("Research evidence", operation_key="demo") == revised
    assert reopened.approval_valid(run_id=run_id, gate="scope", content=content, release_id="release-1")
    assert not reopened.approval_valid(run_id=run_id, gate="scope", content=content, release_id="release-2")
    assert not reopened.approval_valid(run_id=run_id, gate="scope", content={}, release_id="release-1")
    assert [(e["sequence"], e["type"]) for e in reopened.replay_events(run_id, after=1, limit=1)] == [(2, "state_changed")]


def test_concurrent_creation_and_ordered_event_replay(store_factory):
    def start_run(_):
        store = store_factory()
        return store.create_run(run_id=uuid4().hex, operation_key="race", workflow="test",
                                state={}, event=("created", {}))["run_id"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = set(pool.map(start_run, range(12)))
        assert len(ids) == 1
        run_id = ids.pop()

        def append(index):
            return store_factory().append_event(run_id, "progress", {"index": index})

        assert {event["sequence"] for event in pool.map(append, range(20))} == set(range(2, 22))
    events = store_factory().replay_events(run_id)
    assert [event["sequence"] for event in events] == list(range(1, 22))
    assert [event["type"] for event in events].count("created") == 1


def test_state_and_event_commit_together(store_factory, monkeypatch):
    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    state = workflow.start("Original question", operation_key="original")
    run_id = state["run_id"]
    append = store._append_event

    def fail_after_insert(*args):
        append(*args)
        raise RuntimeError("injected event failure")

    monkeypatch.setattr(store, "_append_event", fail_after_insert)
    with pytest.raises(RuntimeError, match="injected"):
        workflow.start("New question", operation_key="new")
    assert store.get_run_by_operation("new") is None

    with pytest.raises(RuntimeError, match="injected"):
        store.update_run(run_id, {"status": "failed"}, status="failed", event=("failed", {}))
    assert store.get_run(run_id)["state"] == state
    assert [e["type"] for e in store.replay_events(run_id)] == ["workflow_started"]


def test_invalid_postgres_configuration_does_not_fall_back(monkeypatch, tmp_path):
    path = tmp_path / "must-not-be-created.sqlite"
    monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(path))
    monkeypatch.setenv("ETHNOMED_AUDIT_DATABASE_URL", "not-a-postgres-url")
    with pytest.raises(AuditUnavailable, match="must be a PostgreSQL URL"):
        AuditStore.from_env()
    assert not path.exists()


def test_unavailable_postgres_does_not_fall_back(monkeypatch, tmp_path):
    psycopg = pytest.importorskip("psycopg")
    path = tmp_path / "must-not-be-created.sqlite"
    monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(path))
    monkeypatch.setenv("ETHNOMED_AUDIT_DATABASE_URL", "postgresql://test:example-secret@localhost/test")

    def unavailable(*args, **kwargs):
        raise psycopg.OperationalError("example-secret")

    monkeypatch.setattr(psycopg, "connect", unavailable)
    with pytest.raises(AuditUnavailable, match="storage is unavailable") as error:
        AuditStore.from_env()
    assert "example-secret" not in str(error.value)
    assert not path.exists()


def test_shared_sqlite_store_does_not_confuse_workflow_types(tmp_path):
    source = tmp_path / "fixture.md"
    source.write_text("# Synthetic\nSample", encoding="utf-8")
    store = AuditStore(tmp_path / "audit.sqlite")
    ingestion = IngestionWorkflow(store)
    report = ResearchReportWorkflow(store)
    ingest_run = ingestion.stage(source, operation_key="ingest")
    report_run = report.start("Research evidence")
    assert report.get(ingest_run["run_id"]) is None
    with pytest.raises(WorkflowError, match="different workflow"):
        report.start("Research evidence", operation_key="ingest")
    with pytest.raises(WorkflowError, match="unknown ingestion"):
        ingestion.reject(report_run["run_id"], reviewer="reviewer", reason="test")


def test_report_event_routes_use_configured_store(store_factory, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import main

    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    # Use a separate filename to model the normal PostgreSQL/local split.
    staging = IngestionWorkflow(AuditStore(tmp_path / "staging.sqlite"))
    monkeypatch.setattr(main, "audit_store", store)
    monkeypatch.setattr(main, "report_workflow", workflow)
    monkeypatch.setattr(main, "ingestion_workflow", staging)

    state = workflow.start("Report event fixture")
    run_id = state["run_id"]
    source = tmp_path / "sample.md"
    source.write_text("# Synthetic\nSample", encoding="utf-8")
    staging_run = staging.stage(source)["run_id"]
    assert store.get_run(staging_run) is None

    client = TestClient(main.app)
    assert client.get(f"/api/workflows/reports/{run_id}").json() == state
    assert client.get(f"/api/workflows/{run_id}/events").json()["events"][0]["type"] == "workflow_started"
    assert client.get(f"/api/workflows/{run_id}/events/stream?after=1").text == ""
    assert client.get(f"/api/workflows/{staging_run}/events").json()["events"][0]["type"] == "staged"
    assert client.get(f"/api/workflows/reports/{staging_run}").status_code == 404
