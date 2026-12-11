import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from uuid import uuid4

import pytest

from app.audit import AuditStore, AuditUnavailable
from app.workflows import IngestionWorkflow, ResearchReportWorkflow, WorkflowConflict, WorkflowError


def test_research_refusal_persists_summary_in_configured_backend(store_factory, monkeypatch):
    from fastapi.testclient import TestClient
    from app.access import ResearchLimiter
    from app import main

    store = store_factory()
    monkeypatch.setattr(main.app.state, "audit_store", store, raising=False)
    monkeypatch.setattr(main.app.state, "research_agent", main.InteractiveResearchAgent(), raising=False)
    monkeypatch.setattr(main.app.state, "research_limiter", ResearchLimiter(), raising=False)
    query = "What dosage should I take? private-research-marker"
    client = TestClient(main.app, client=("127.0.0.1", 50000))
    result = client.post("/api/research", json={"question": query, "mode": "llm"}).json()
    row = store.get_run(result["run_id"])
    assert row["status"] == "refused" and row["workflow"] == "interactive_research"
    assert row["state"]["guard"] == {"category": "clinical", "reason": "input_blocked"}
    assert row["state"]["usage"]["model_calls"] == 0
    assert query not in str(row) and "answer" not in row["state"]
    assert store.replay_events(result["run_id"])[0]["payload"] == {"status": "refused"}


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
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    client = TestClient(main.app, client=("127.0.0.1", 50000))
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
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    client = TestClient(main.app, client=("127.0.0.1", 50000))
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
    with pytest.raises(WorkflowConflict, match="read-only"):
        workflow.cancel("old-report")


def test_report_worker_does_not_fall_back_to_sqlite(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import main

    store = AuditStore(tmp_path / "audit.sqlite")
    monkeypatch.setattr(main.app.state, "report_workflow", ResearchReportWorkflow(store), raising=False)
    monkeypatch.setenv("ETHNOMED_REPORT_ENGINE", "langgraph")
    result = TestClient(main.app, client=("127.0.0.1", 50000)).post("/api/workflows/reports", json={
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
    monkeypatch.setattr(main.app.state, "audit_store", store, raising=False)
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    monkeypatch.setenv("ETHNOMED_REPORT_ENGINE", "langgraph")
    client = TestClient(main.app, client=("127.0.0.1", 50000))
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


def test_llm_report_worker_requires_committed_consent_and_valid_selection(store_factory, report_tools, monkeypatch):
    import json
    import httpx
    from fastapi.testclient import TestClient
    from app import hybrid_retrieval, main, report_draft, tools
    from app.corpus import sha256
    from app.model_adapter import ModelAdapter
    from app.report_worker import open_worker

    store = store_factory()
    if store.backend != "postgresql":
        pytest.skip("LangGraph worker requires PostgreSQL")
    pytest.importorskip("langgraph.checkpoint.postgres")
    workflow = ResearchReportWorkflow(store)
    monkeypatch.setattr(main.app.state, "audit_store", store, raising=False)
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    for key, value in {"ETHNOMED_REPORT_ENGINE": "langgraph", "ETHNOMED_TEXT_RETRIEVAL": "1",
                       "LLM_BASE_URL": "https://fixture.invalid/v1", "LLM_MODEL": "fixture-draft",
                       "LLM_API_KEY": "synthetic-draft-secret"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ETHNOMED_REPORT_DRAFT_SHARING", raising=False)
    base = "/api/workflows/reports"
    body = {"question": "Research evidence", "subjects": ["H0000001"], "draft_mode": "llm", "include_reviewed_text": True}
    client = TestClient(main.app, client=("127.0.0.1", 50000))
    assert not client.get(f"{base}/options").json()["llm_draft_enabled"]
    assert client.post(base, json=body).status_code == 503
    monkeypatch.setenv("ETHNOMED_REPORT_DRAFT_SHARING", "1")
    assert client.get(f"{base}/options").json()["llm_draft_enabled"]

    release = "text-" + "a" * 32
    source = "Original synthetic research evidence."
    excerpt = {"id": "x:fixture", "text": source, "excerpt_truncated": False, "core_release_id": "core-1",
               "source_version": release, "content_hash": sha256(source.encode()), "source": "fixture-source"}
    monkeypatch.setattr(hybrid_retrieval, "pin_text_release", lambda _core: release)
    retrieved = [excerpt]

    def search(request, *, context):
        assert request.text_release_id == release and context["core_release_id"] == "core-1"
        return {"status": "ok", "text_release_id": release, "strategy": "graph-lexical", "coverage_warnings": [],
                "items": list(retrieved)}

    monkeypatch.setattr(hybrid_retrieval, "search", search)
    original_execute = tools.execute

    def execute(name, args, *, reviewed_text=None):
        if name == tools.REVIEWED_TEXT_TOOL:
            return reviewed_text(tools.ReviewedTextArgs.model_validate(args))
        return original_execute(name, args)

    monkeypatch.setattr(tools, "execute", execute)
    sent = []
    answer = ["E1"]

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"citation_order": answer})}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as provider, open_worker(store) as worker:
        monkeypatch.setattr(report_draft, "_adapter", lambda config: ModelAdapter(config, client=provider))

        def start(suffix):
            response = client.post(base, json={**body, "operation_key": "draft-" + suffix})
            assert response.status_code == 200, response.text
            run_id = response.json()["run_id"]
            assert worker.run(run_id)
            return run_id, f"{base}/{run_id}", workflow.get(run_id)

        run, url, scope = start("ok")
        assert scope["status"] == "waiting_scope_review" and scope["draft_candidate_ids"] == [excerpt["id"]]
        assert not sent and not worker.run(run)
        assert client.post(base, json={**body, "operation_key": "draft-ok", "draft_mode": "deterministic"}).status_code == 409
        approval = {"reviewer": "scope", "content_hash": scope["scope_hash"]}
        assert client.post(f"{url}/scope-approval", json=approval).status_code == 200
        assert client.post(f"{url}/resume", json={}).json()["status"] == "approved_scope"
        assert not sent
        with store._transaction(write=True) as db:
            store._execute(db, "UPDATE approvals SET reviewer=? WHERE run_id=? AND gate=?", ("tampered", run, "scope"))
        with pytest.raises(WorkflowConflict, match="approval changed"):
            worker.run(run)
        assert not sent
        with store._transaction(write=True) as db:
            store._execute(db, "UPDATE approvals SET reviewer=? WHERE run_id=? AND gate=?", ("scope", run, "scope"))
        assert worker.run(run)
        draft = workflow.get(run)
        assert draft["status"] == "waiting_final_review"
        assert draft["report"]["claims"] == [{"text": source, "citation_ids": [excerpt["id"]]}]
        assert json.loads(sent[0]["messages"][1]["content"]) == {
            "question": body["question"], "untrusted_source_data": True, "excerpts": [{"ref": "E1", "text": source}],
        }
        tampered = {**draft, "report": {**draft["report"], "claims": []}}
        store.update_run(run, tampered)
        final = {"reviewer": "final", "content_hash": draft["report_hash"]}
        assert client.post(f"{url}/final-approval", json=final).status_code == 409
        store.update_run(run, draft)
        assert client.post(f"{url}/final-approval", json=final).status_code == 200
        assert worker.run(run) and workflow.get(run)["status"] == "completed" and len(sent) == 1

        run, url, scope = start("drift")
        assert client.post(f"{url}/scope-approval", json={**approval, "content_hash": scope["scope_hash"]}).status_code == 200
        with monkeypatch.context() as changed:
            changed.setenv("LLM_MODEL", "different-provider-model")
            assert worker.run(run)
        assert workflow.get(run)["error"] == "draft_provider_unavailable" and len(sent) == 1

        run, url, scope = start("invalid")
        answer[:] = ["E99"]
        assert client.post(f"{url}/scope-approval", json={**approval, "content_hash": scope["scope_hash"]}).status_code == 200
        assert worker.run(run)
        rejected = workflow.get(run)
        assert rejected["status"] == "failed" and rejected["report"] is None
        assert rejected["error"] == "draft_selection_rejected" and len(sent) == 2

        retrieved.clear()
        _, _, empty = start("empty")
        assert empty["status"] == "failed" and empty["error"] == "draft_no_eligible_evidence" and len(sent) == 2


def test_worker_cli_recovers_from_process_death_at_three_boundaries(store_factory, monkeypatch, tmp_path):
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
                             capture_output=True, timeout=60)
        assert run.returncode == 0, run.stderr.decode("utf-8", errors="replace")

    @contextmanager
    def interrupted(boundary):
        fixture = ROOT / "tests/fixtures/report_worker_fault.py"
        expected = f"FAULT_READY:{boundary}\n".encode()
        with subprocess.Popen([sys.executable, str(fixture), run_id, boundary], cwd=ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
            def wait_for_marker():
                for line in process.stdout:
                    if line.replace(b"\r\n", b"\n") == expected:
                        return True
                return False

            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    assert pool.submit(wait_for_marker).result(timeout=45), f"Worker did not reach {boundary}"
                    yield
                    assert process.poll() is None
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=10)
                assert process.returncode != 0

    def tool_count():
        with store._transaction() as db:
            return store._execute(db, "SELECT count(*) AS total FROM tool_audit WHERE run_id=?",
                                  (run_id,)).fetchone()["total"]

    run_script("create_demo.py", "--output", str(snapshot))
    workflow = ResearchReportWorkflow(store)
    run_id = workflow.start("Research evidence", subjects=["H0003668", "H0001115"], engine="langgraph")["run_id"]
    with interrupted("scope_transaction"):
        assert store.run_status(run_id) == "gathering"
        assert tool_count() == 0
    run_script("run_report_worker.py", "--once")
    scope = workflow.get(run_id)
    assert scope["status"] == "waiting_scope_review"
    assert scope["tool_calls"] == tool_count() == 6

    workflow.approve_scope(run_id, reviewer="scope", content_hash=scope["scope_hash"])
    with interrupted("draft_transaction"):
        state = workflow.get(run_id)
        assert state["status"] == "approved_scope" and state["report"] is None
    run_script("run_report_worker.py", "--once")
    draft = workflow.get(run_id)
    assert draft["status"] == "waiting_final_review" and len(draft["report"]["citation_ids"]) == 2

    workflow.approve_final(run_id, reviewer="final", content_hash=draft["report_hash"])
    with interrupted("completion_committed"):
        completed = workflow.get(run_id)
        assert completed["status"] == "completed"
        assert completed["report_hash"] == draft["report_hash"]
    run_script("run_report_worker.py", "--once")
    assert workflow.get(run_id) == completed
    assert tool_count() == 6
    events = store.replay_events(run_id)
    assert [(event["sequence"], event["payload"]["status"]) for event in events] == list(enumerate(
        ("planning", "gathering", "waiting_scope_review", "approved_scope", "waiting_final_review",
         "approved_final", "completed"), start=1,
    ))
    with store._transaction() as db:
        approvals = store._execute(db, "SELECT gate, decision, content_hash FROM approvals WHERE run_id=?", (run_id,)).fetchall()
    assert {row["gate"]: (row["decision"], row["content_hash"]) for row in approvals} == {
        "scope": ("approved", scope["scope_hash"]), "final": ("approved", draft["report_hash"]),
    }


@pytest.mark.skipif(os.getenv("ETHNOMED_GRAPH_TESTS") != "1", reason="Requires isolated synthetic Neo4j")
def test_report_resume_with_real_neo4j_release_change(monkeypatch, tmp_path):
    from app import service
    from app.publication import switch
    from scripts.synthetic_demo import generate, install

    monkeypatch.setenv("ETHNOMED_BACKEND", "neo4j")
    fixture = tmp_path / "synthetic"
    v1, v2 = generate(fixture)
    install(fixture)
    switch(v1, reason="synthetic report fixture")
    path = tmp_path / "audit.sqlite"
    workflow = ResearchReportWorkflow(AuditStore(path))
    with service.request_scope(v1):
        run_id = workflow.start("Research evidence", subjects=["H0000001", "H0000002"])["run_id"]
    switch(v2, reason="synthetic report fixture release change")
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
    monkeypatch.setattr(main.app.state, "audit_store", store, raising=False)
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    monkeypatch.setattr(main.app.state, "ingestion_workflow", staging, raising=False)

    state = workflow.start("Report event fixture")
    run_id = state["run_id"]
    source = tmp_path / "sample.md"
    source.write_text("# Synthetic\nSample", encoding="utf-8")
    staging_run = staging.stage(source)["run_id"]
    assert store.get_run(staging_run) is None

    client = TestClient(main.app, client=("127.0.0.1", 50000))
    assert client.get(f"/api/workflows/reports/{run_id}").json() == state
    assert client.get(f"/api/workflows/{run_id}/events").json()["events"][0]["type"] == "workflow_started"
    assert client.get(f"/api/workflows/{run_id}/events/stream?after=1&follow=false").text == ""
    assert client.get(f"/api/workflows/{staging_run}/events").json()["events"][0]["type"] == "staged"
    assert client.get(f"/api/workflows/reports/{staging_run}").status_code == 404
    assert client.post(f"/api/workflows/reports/{staging_run}/cancel").status_code == 404


def test_report_stream_follows_until_cancel_and_reconnects(store_factory, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    monkeypatch.setattr(main.app.state, "audit_store", store, raising=False)
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    monkeypatch.setattr(main.reports, "_EVENT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(main.reports, "_EVENT_WINDOW_SECONDS", 4)
    run_id = workflow.start("Research evidence")["run_id"]
    stream_url = f"/api/workflows/{run_id}/events/stream"
    report_url = f"/api/workflows/reports/{run_id}"
    waiting = Event()
    replay = store.replay_events

    def observe(*args, **kwargs):
        events = replay(*args, **kwargs)
        waiting.set()
        return events

    monkeypatch.setattr(store, "replay_events", observe)
    # The first replay is empty; the event below must arrive after the subscription starts.
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(TestClient(main.app, client=("127.0.0.1", 50000)).get, f"{stream_url}?after=0", headers={"Last-Event-ID": "1"})
        assert waiting.wait(3)
        client = TestClient(main.app, client=("127.0.0.1", 50000))
        cancelled = client.post(f"{report_url}/cancel")
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        response = result.result(timeout=5)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert [line for line in response.text.splitlines() if line.startswith("id:")] == ["id: 2"]
    assert '"status": "cancelled"' in response.text
    assert client.post(f"{report_url}/cancel").json() == cancelled.json()
    assert client.post(f"{report_url}/resume", json={}).json() == cancelled.json()
    assert client.get(f"{stream_url}?after=2", headers={"Last-Event-ID": "1"}).text == ""
    assert [event["payload"]["status"] for event in replay(run_id)] == ["planning", "cancelled"]


def test_event_stream_drains_terminal_history_in_batches(store_factory, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    monkeypatch.setattr(main.app.state, "audit_store", store, raising=False)
    monkeypatch.setattr(main.app.state, "report_workflow", workflow, raising=False)
    monkeypatch.setattr(main.reports, "_EVENT_BATCH", 2)
    run_id = workflow.start("Research evidence")["run_id"]
    for _ in range(4):
        store.append_event(run_id, "state_changed", {"status": "gathering"})
    workflow.cancel(run_id)
    response = TestClient(main.app, client=("127.0.0.1", 50000)).get(f"/api/workflows/{run_id}/events/stream")
    assert [line for line in response.text.splitlines() if line.startswith("id:")] == [
        f"id: {sequence}" for sequence in range(1, 7)
    ]


def test_cancel_competes_atomically_with_final_completion(store_factory, report_tools, monkeypatch):
    store = store_factory()
    workflow = ResearchReportWorkflow(store)
    run_id = workflow.start("Research evidence", subjects=["HA"])["run_id"]
    workflow.advance(run_id)
    scope = workflow.advance(run_id)
    workflow.approve_scope(run_id, reviewer="scope", content_hash=scope["scope_hash"])
    draft = workflow.advance(run_id)
    workflow.approve_final(run_id, reviewer="final", content_hash=draft["report_hash"])
    transition = store.transition_report
    barrier = Barrier(2, timeout=10)

    def simultaneous_transition(*args, **kwargs):
        barrier.wait()
        return transition(*args, **kwargs)

    monkeypatch.setattr(store, "transition_report", simultaneous_transition)

    def race(fn):
        try:
            return fn(run_id)
        except WorkflowConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [state for state in pool.map(race, (workflow.advance, workflow.cancel)) if state]
    winner, = winners
    assert winner["status"] in {"cancelled", "completed"}
    assert workflow.get(run_id) == winner
    assert workflow.advance(run_id) == winner
    assert [event["payload"]["status"] for event in store.replay_events(run_id)][-2:] == [
        "approved_final", winner["status"]
    ]


def test_worker_stops_after_cancellation_during_tool(store_factory, report_tools, monkeypatch):
    from app import tools
    from app.report_worker import open_worker

    store = store_factory()
    if store.backend != "postgresql":
        pytest.skip("LangGraph worker requires PostgreSQL")
    workflow = ResearchReportWorkflow(store)
    run_id = workflow.start("Research evidence", subjects=["HA"], engine="langgraph")["run_id"]
    started, finish = Event(), Event()
    calls = []
    execute = tools.execute

    def blocked(name, args):
        calls.append(name)
        started.set()
        assert finish.wait(10)
        return execute(name, args)

    monkeypatch.setattr(tools, "execute", blocked)
    with open_worker(store) as worker, ThreadPoolExecutor(max_workers=1) as pool:
        inflight = pool.submit(worker.run, run_id)
        try:
            assert started.wait(8)
            assert workflow.cancel(run_id)["status"] == "cancelled"
        finally:
            finish.set()
        assert inflight.result(timeout=10)
        assert not worker.run(run_id)
        assert run_id not in worker.pending()
    assert calls == ["search_herbs"]
    state = workflow.get(run_id)
    assert state["status"] == "cancelled" and not state["evidence"]
    assert state["tool_calls"] == 0
    with store._transaction() as db:
        assert store._execute(db, "SELECT count(*) AS count FROM tool_audit WHERE run_id=?", (run_id,)).fetchone()["count"] == 0



def test_report_history_and_operator_identity(store_factory, report_tools, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    store = store_factory()
    with store._transaction(write=True) as db:
        for index in range(3):
            store._execute(db, "INSERT INTO workflow_runs (run_id, operation_key, workflow, status, state_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                           (str(index) * 32, f"history-{index}", "research_report", "planning", '{"question":"Fixture"}', index, index))
    monkeypatch.setattr(app.state, "audit_store", store, raising=False)
    workflow = ResearchReportWorkflow(store)
    monkeypatch.setattr(app.state, "report_workflow", workflow, raising=False)
    client = TestClient(app, client=("192.0.2.10", 51000))
    base = "/api/workflows/reports"
    assert client.get(base).status_code == 403
    monkeypatch.setenv("ETHNOMED_OPERATOR_TOKEN", "fixture-token")
    monkeypatch.setenv("ETHNOMED_OPERATOR_NAME", "bound-reviewer")
    headers = {"Authorization": "Bearer fixture-token"}
    assert client.get(base).status_code == 401
    first = client.get(base, params={"limit": 2}, headers=headers).json()
    assert [row["run_id"] for row in first["items"]] == ["2" * 32, "1" * 32]
    assert first["items"][0]["question_preview"] == "Fixture"
    last = client.get(base, params={"before": first["next_before"]}, headers=headers).json()
    assert [row["run_id"] for row in last["items"]] == ["0" * 32]
    run = workflow.start("Research evidence", subjects=["HA"])["run_id"]
    workflow.advance(run)
    scope = workflow.advance(run)
    response = client.post(f"{base}/{run}/scope-approval", headers=headers,
                           json={"reviewer": "spoofed", "content_hash": scope["scope_hash"]})
    assert response.status_code == 200, response.text
    with store._transaction() as db:
        record = store._execute(db, "SELECT reviewer FROM approvals WHERE run_id=? AND gate=?", (run, "scope")).fetchone()
    assert record["reviewer"] == "bound-reviewer"
    store.close()


def test_postgres_notifies_only_after_event_commit(store_factory):
    from app.postgres_events import PostgresListener

    from contextlib import closing

    with closing(store_factory()) as store:
        if store.backend != "postgresql":
            pytest.skip("requires PostgreSQL")
        ready, delivered = Event(), Event()
        run_id = uuid4().hex

        def wake(payload):
            if not payload:
                ready.set()
            elif payload == run_id:
                delivered.set()

        listener = PostgresListener(store.require_postgres(), wake)
        try:
            assert ready.wait(5)
            store.create_run(run_id=run_id, operation_key=run_id, workflow="test", state={"status": "started"})
            with store._transaction(write=True) as db:
                store._append_event(db, run_id, "test_event", {})
                assert not delivered.is_set()
            assert delivered.wait(3)
            assert store.replay_events(run_id)[0]["type"] == "test_event"
        finally:
            listener.close()
