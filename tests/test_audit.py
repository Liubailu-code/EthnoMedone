import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import pytest

from app.audit import AuditStore, AuditUnavailable
from app.workflows import IngestionWorkflow, ResearchReportWorkflow, WorkflowConflict, WorkflowError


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
            parsed = urlsplit(url)
            options = dict(parse_qsl(parsed.query, keep_blank_values=True))
            options["options"] = f"{options.get('options', '')} -c search_path={schema}".strip()
            scoped_dsn = parsed._replace(query=urlencode(options, quote_via=quote)).geturl()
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


@pytest.fixture
def report_tools(monkeypatch):
    from app import service, tools
    from app.read_context import ReadContext

    fixture = {"current": ReadContext("core-1", "evidence-1", "identity-1"), "requests": []}

    @contextmanager
    def scope(requested=None):
        fixture["requests"].append(requested)
        yield ReadContext(**requested) if requested else fixture["current"]

    def execute(name, arguments):
        if name == "search_herbs":
            if arguments["query"] == "ambiguous":
                return {"items": [{"id": "HA"}, {"id": "HB"}], "resolution": "ambiguous"}
            return {"items": [{"id": arguments["query"]}]}
        if name == "get_compounds":
            return {"citations": [{"id": "doc:" + arguments["herb_id"], "text": "Synthetic evidence"}]}
        assert name == "get_targets"
        return {"citations": []}

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    monkeypatch.setattr(service, "request_scope", scope)
    monkeypatch.setattr(tools, "execute", execute)
    return fixture


def test_report_keeps_graph_context_and_entity_citations_on_resume(store_factory, report_tools, monkeypatch):
    from app import service
    from app.read_context import ReadContext

    workflow = ResearchReportWorkflow(store_factory())
    run_id = workflow.start("Research evidence", subjects=["ambiguous"])["run_id"]
    pinned = workflow.advance(run_id)["read_context"]
    assert workflow.advance(run_id)["status"] == "waiting_input"
    report_tools["current"] = ReadContext("core-2", "evidence-2", "identity-2")

    workflow = ResearchReportWorkflow(store_factory())
    assert workflow.advance(run_id, clarification=["HA", "HB"])["candidates"] == []
    scope = workflow.advance(run_id)
    assert scope["status"] == "waiting_scope_review"
    assert scope["release_id"] == "core-1"
    assert scope["read_context"] == pinned
    assert report_tools["requests"] == [None, pinned, pinned]

    def unavailable(*args):
        pytest.fail("reviewed material should not re-read the graph")

    monkeypatch.setattr(service, "request_scope", unavailable)
    workflow.approve_scope(run_id, reviewer="scope reviewer", content_hash=scope["scope_hash"])
    draft = ResearchReportWorkflow(store_factory()).resume(run_id)
    assert draft["status"] == "waiting_final_review"
    assert draft["report"]["read_context"] == pinned
    assert [claim["citation_ids"] for claim in draft["report"]["claims"]] == [["doc:HA"], ["doc:HB"]]
    workflow.approve_final(run_id, reviewer="final reviewer", content_hash=draft["report_hash"])
    assert ResearchReportWorkflow(store_factory()).resume(run_id)["status"] == "completed"


def test_report_approval_race_and_rollback(store_factory, report_tools, monkeypatch):
    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    run_id = workflow.start("Research evidence", subjects=["HA"])["run_id"]
    gathering = workflow.advance(run_id)
    append = store._append_event

    def fail_after_insert(*args):
        append(*args)
        raise RuntimeError("injected event failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_append_event", fail_after_insert)
        with pytest.raises(RuntimeError, match="injected"):
            workflow.advance(run_id)
    assert store.get_run(run_id)["state"] == gathering
    scope = workflow.advance(run_id)
    digest = scope["scope_hash"]
    with monkeypatch.context() as patch:
        patch.setattr(store, "_append_event", fail_after_insert)
        with pytest.raises(RuntimeError, match="injected"):
            workflow.approve_scope(run_id, reviewer="failed", content_hash=digest)
    assert store.get_run(run_id)["state"] == scope

    barrier = Barrier(2, timeout=15)

    def decide(decision):
        contender = ResearchReportWorkflow(store_factory())
        transition = contender.store.transition_report

        def simultaneous_transition(*args, **kwargs):
            barrier.wait()
            return transition(*args, **kwargs)

        contender.store.transition_report = simultaneous_transition
        try:
            if decision == "approved":
                return contender.approve_scope(run_id, reviewer=decision, content_hash=digest)
            return contender.reject_scope(run_id, reviewer=decision, content_hash=digest, reason="out of scope")
        except WorkflowConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [state for state in pool.map(decide, ["approved", "rejected"]) if state]
    assert len(winners) == 1
    winner = winners[0]
    with store._transaction() as db:
        approvals = store._execute(db, "SELECT reviewer FROM approvals WHERE run_id=?", (run_id,)).fetchall()
        audits = store._execute(db, "SELECT tool_name FROM tool_audit WHERE run_id=?", (run_id,)).fetchall()
    assert [row["reviewer"] for row in approvals] == [winner["scope_approval"]["reviewer"]]
    assert sorted(row["tool_name"] for row in audits) == ["get_compounds", "get_targets", "search_herbs"]
    events = store.replay_events(run_id)
    assert [event["sequence"] for event in events] == [1, 2, 3, 4]
    assert events[-1]["payload"]["decision"] == winner["scope_approval"]["decision"]
    assert store.get_run(run_id)["state"] == winner


def test_report_api_requires_current_hash_and_checks_approval_row(store_factory, report_tools, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    monkeypatch.setattr(main, "report_workflow", workflow)
    client = TestClient(main.app)
    request = {"question": "Research evidence", "subjects": ["HA"], "operation_key": "report-demo"}
    run_id = client.post("/api/workflows/reports", json=request).json()["run_id"]
    url = f"/api/workflows/reports/{run_id}"
    scope = client.post(f"{url}/resume", json={}).json()
    assert scope["status"] == "waiting_scope_review"
    route = f"{url}/scope-approval"
    assert client.post(route, json={"reviewer": "reviewer"}).status_code == 422
    assert client.post(route, json={"reviewer": "reviewer", "content_hash": "0" * 64}).status_code == 409
    assert client.post(route, json={"reviewer": "reviewer", "content_hash": scope["scope_hash"]}).status_code == 200
    assert client.post(route, json={"reviewer": "reviewer", "content_hash": scope["scope_hash"]}).status_code == 409
    draft = client.post(f"{url}/resume", json={}).json()
    assert draft["status"] == "waiting_final_review"
    final_route = f"{url}/final-approval"
    assert client.post(final_route, json={"reviewer": "reviewer"}).status_code == 422
    assert client.post(final_route, json={"reviewer": "reviewer", "content_hash": draft["report_hash"]}).status_code == 200

    with store._transaction(write=True) as db:
        store._execute(db, "UPDATE approvals SET content_hash=? WHERE run_id=? AND gate=?", ("0" * 64, run_id, "final"))
    assert client.post(f"{url}/resume", json={}).status_code == 409
    assert workflow.get(run_id)["status"] == "approved_final"


@pytest.mark.parametrize("gate", ["scope", "final"])
def test_report_rejection_requires_reason_and_current_checkpoint(gate, tmp_path, report_tools, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    store = AuditStore(tmp_path / "report-rejection.sqlite")
    workflow = ResearchReportWorkflow(store)
    monkeypatch.setattr(main, "report_workflow", workflow)
    client = TestClient(main.app)
    run_id = workflow.start("Research evidence", subjects=["HA"])["run_id"]
    workflow.advance(run_id)
    scope = workflow.advance(run_id)
    digest = scope["scope_hash"]
    if gate == "final":
        workflow.approve_scope(run_id, reviewer="scope reviewer", content_hash=digest)
        digest = workflow.advance(run_id)["report_hash"]
    url = f"/api/workflows/reports/{run_id}/{gate}-rejection"
    payload = {"reviewer": "reviewer", "content_hash": digest, "reason": "Out of scope"}
    assert client.post(url, json={**payload, "reason": " "}).status_code == 422
    assert client.post(url, json={**payload, "content_hash": "0" * 64}).status_code == 409
    result = client.post(url, json=payload)
    assert result.status_code == 200
    assert result.json()["status"] == "rejected"
    assert result.json()["rejection_reason"] == "Out of scope"
    assert result.json()[f"{gate}_approval"]["decision"] == "rejected"
    assert client.post(url, json=payload).status_code == 409
    assert workflow.resume(run_id)["status"] == "rejected"
    assert store.replay_events(run_id)[-1]["payload"] == {"status": "rejected", "gate": gate, "decision": "rejected"}


def test_historical_report_can_be_read_but_not_reapproved(tmp_path):
    store = AuditStore(tmp_path / "audit.sqlite")
    state = {"run_id": "old-report", "status": "waiting_scope_review"}
    store.create_run(run_id="old-report", operation_key="old", workflow="research_report", state=state)
    workflow = ResearchReportWorkflow(store)
    assert workflow.get("old-report") == state
    with pytest.raises(WorkflowConflict, match="read-only"):
        workflow.approve_scope("old-report", reviewer="reviewer", content_hash="0" * 64)


def test_report_worker_does_not_fall_back_to_sqlite(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import main

    store = AuditStore(tmp_path / "audit.sqlite")
    monkeypatch.setattr(main, "report_workflow", ResearchReportWorkflow(store))
    monkeypatch.setenv("ETHNOMED_REPORT_ENGINE", "langgraph")
    result = TestClient(main.app).post("/api/workflows/reports", json={
        "question": "Research evidence", "operation_key": "no-fallback",
    })
    assert result.status_code == 503
    assert store.get_run_by_operation("no-fallback") is None


def test_langgraph_worker_recovers_and_respects_human_gates(store_factory, report_tools, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    from app.report_worker import open_worker

    store = store_factory()
    if store.backend != "postgresql":
        pytest.skip("LangGraph worker requires PostgreSQL")
    pytest.importorskip("langgraph.checkpoint.postgres")
    workflow = ResearchReportWorkflow(store)
    monkeypatch.setattr(main, "audit_store", store)
    monkeypatch.setattr(main, "report_workflow", workflow)
    monkeypatch.setenv("ETHNOMED_REPORT_ENGINE", "langgraph")
    client = TestClient(main.app)
    workflow.start("Other research", operation_key="deterministic")
    result = client.post("/api/workflows/reports", json={
        "question": "Research evidence", "subjects": ["ambiguous"], "operation_key": "worker-test",
    }).json()
    run_id = result["run_id"]
    url = f"/api/workflows/reports/{run_id}"
    config = {"configurable": {"thread_id": f"research-report:{run_id}"}}
    assert result["status"] == "planning" and not report_tools["requests"]
    with open_worker(store_factory()) as worker:
        assert list(worker.pending()) == [run_id]
        with store.report_worker_lock(run_id) as acquired:
            assert acquired and not worker.run(run_id)
        assert worker.run(run_id)
        assert not list(worker.pending())
        state = worker.graph.get_state(config)
        assert state.values == {"run_id": run_id, "status": "waiting_input"}
        assert state.tasks[0].interrupts[0].value == {"status": "waiting_input"}

    assert client.post(f"{url}/resume", json={"clarification": ["HA", "HB"]}).json()["status"] == "clarification_pending"
    assert client.post(f"{url}/resume", json={"clarification": ["HB"]}).status_code == 409
    with open_worker(store_factory()) as worker:
        advance = worker.workflow.advance

        def crash_after_commit(*args):
            state = advance(*args)
            if state["status"] == "waiting_scope_review":
                raise RuntimeError("injected loss after ledger commit")
            return state

        monkeypatch.setattr(worker.workflow, "advance", crash_after_commit)
        with pytest.raises(RuntimeError, match="injected loss"):
            worker.run(run_id)

    scope = workflow.get(run_id)
    assert scope["status"] == "waiting_scope_review" and scope["tool_calls"] == 7
    assert client.post(f"{url}/scope-approval", json={"reviewer": "scope", "content_hash": scope["scope_hash"]}).status_code == 200
    cursor = store.replay_events(run_id)[-1]["sequence"]
    with open_worker(store_factory()) as worker:
        assert worker.run(run_id)
        assert not worker.run(run_id)
        assert worker.graph.get_state(config).tasks[0].interrupts[0].value == {"status": "waiting_final_review"}
    draft = workflow.get(run_id)
    assert draft["tool_calls"] == 7 and len(draft["report"]["citation_ids"]) == 2
    assert client.post(f"{url}/final-approval", json={"reviewer": "final", "content_hash": draft["report_hash"]}).status_code == 200
    with open_worker(store_factory()) as worker:
        assert worker.run(run_id) and not worker.graph.get_state(config).next
    assert workflow.get(run_id)["status"] == "completed"
    events = store.replay_events(run_id, after=cursor)
    assert [event["payload"]["status"] for event in events] == ["waiting_final_review", "approved_final", "completed"]
    replay = client.get(f"/api/workflows/{run_id}/events/stream", headers={"Last-Event-ID": str(cursor)})
    assert [line for line in replay.text.splitlines() if line.startswith("id: ")] == [
        f"id: {event['sequence']}" for event in events
    ]
    with store._transaction() as db:
        assert store._execute(db, "SELECT count(*) AS count FROM tool_audit WHERE run_id=?", (run_id,)).fetchone()["count"] == 7


def test_worker_cli_resumes_across_processes(store_factory, monkeypatch, tmp_path):
    import subprocess
    import sys

    from app.config import ROOT

    store = store_factory()
    if store.backend != "postgresql":
        pytest.skip("LangGraph worker requires PostgreSQL")
    pytest.importorskip("langgraph.checkpoint.postgres")
    monkeypatch.setenv("ETHNOMED_BACKEND", "sqlite-baseline")
    monkeypatch.setenv("ETHNOMED_AUDIT_DATABASE_URL", store.require_postgres())
    snapshot = tmp_path / "synthetic.sqlite"
    monkeypatch.setenv("ETHNOMED_DB", str(snapshot))

    def run_script(name, *args):
        run = subprocess.run([sys.executable, str(ROOT / "scripts" / name), *args], cwd=ROOT,
                             capture_output=True, timeout=30)
        assert run.returncode == 0, run.stderr.decode("utf-8", errors="replace")

    run_script("create_demo.py", "--output", str(snapshot))
    workflow = ResearchReportWorkflow(store)
    run_id = workflow.start("Research evidence", subjects=["H0003668", "H0001115"], engine="langgraph")["run_id"]
    run_script("run_report_worker.py", "--once")
    scope = workflow.get(run_id)
    assert scope["status"] == "waiting_scope_review"
    workflow.approve_scope(run_id, reviewer="scope", content_hash=scope["scope_hash"])
    run_script("run_report_worker.py", "--once")
    draft = workflow.get(run_id)
    assert draft["status"] == "waiting_final_review" and len(draft["report"]["citation_ids"]) == 2
    workflow.approve_final(run_id, reviewer="final", content_hash=draft["report_hash"])
    run_script("run_report_worker.py", "--once")
    assert workflow.get(run_id)["status"] == "completed"


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires isolated synthetic Neo4j")
def test_report_resume_with_real_neo4j_release_change(monkeypatch, tmp_path):
    from app import service
    from scripts.synthetic_demo import generate, install

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    fixture = tmp_path / "synthetic"
    v1, v2 = generate(fixture)
    install(fixture)
    path = tmp_path / "audit.sqlite"
    workflow = ResearchReportWorkflow(AuditStore(path))
    with service.request_scope(v1):
        run_id = workflow.start("Research evidence", subjects=["H0000001", "H0000002"])["run_id"]
    with service.request_scope() as active:
        assert active.dict() == v2
    assert workflow.advance(run_id)["status"] == "gathering"
    workflow = ResearchReportWorkflow(AuditStore(path))
    scope = workflow.advance(run_id)
    assert scope["read_context"] == v1
    assert scope["data_kind"] == "synthetic"
    workflow.approve_scope(run_id, reviewer="reviewer", content_hash=scope["scope_hash"])
    draft = workflow.resume(run_id)["report"]
    assert draft["read_context"] == v1
    assert len(set(draft["citation_ids"])) == 2
    for citation_id in draft["citation_ids"]:
        assert service.get_evidence(citation_id) is not None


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
