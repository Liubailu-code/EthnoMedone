import json

import pytest
from fastapi.testclient import TestClient

from app import main
from app.audit import AuditStore
from app.corpus import VERSION, extract, sha256, stable_id
from app.corpus_bundle import build_bundle, verify_bundle
from app.workflows import IngestionWorkflow


def test_wrapped_book_maps_leaf_fields_and_preserves_json_pointers():
    record = {
        "chinese_common_name": "Synthetic entity",
        "source_and_research": {"textual_research": "Synthetic provenance", "unknown": "omit-me"},
        "ethnic_medical_theory": {"nature_and_flavor": "Synthetic model", "efficacy_and_indications": "restricted-a"},
        "application_and_modern_research": {
            "chemical_composition": "Synthetic record",
            "dosage_and_administration": "restricted-b",
            "traditional_formulas": "restricted-c",
            "pharmacological_effects": [{"details": {"traditional_formulas": "restricted-nested"}}],
        },
    }
    raw = json.dumps({"metadata": {"ethnic_system": "Demo"}, "drugs": {"A/~1": record, "B": record}}).encode()
    pairs = list(extract(raw, "json/book.json"))
    assert len(pairs) == 2
    doc, chunks = pairs[0]
    assert doc["locator"] == "/drugs/A~1~01"
    assert doc["ethnic_system"] == "Demo" and doc["drug_key"] == "A/~1"
    assert doc["source_sha256"] == sha256(raw)
    assert len({row["id"] for _, items in pairs for row in items}) == 14
    assert {row["text"] for row in chunks if row["safety_class"] == "research"} == {
        "Synthetic provenance", "Synthetic model", "Synthetic record",
    }
    assert not any("omit-me" in row["text"] for row in chunks)
    assert all(row["review_status"] == "extracted_unverified" and row["chunker_version"] == VERSION for row in chunks)


def test_markdown_preserves_hierarchy_and_final_section():
    lines = ["# 目录", "front", "## Children", "skip", "# Research", "", "synthetic body", "~~~",
             "# example, not a heading", "~~~", "",
             "## 用量", "restricted-a", "### Details", "restricted-b", "# Closing", "last line"]
    _, sections = next(extract("\n".join(lines).encode(), "book.md"))
    assert [row["locator"] for row in sections] == ["L7-L10", "L13-L13", "L15-L15", "L17-L17"]
    assert sections[2]["heading_path"] == ["Research", "用量", "Details"]
    assert [row["safety_class"] for row in sections] == ["research", "clinical_restricted", "clinical_restricted", "research"]
    assert sections[-1]["text"] == "last line"


def test_bundle_is_reproducible_and_refuses_partial_or_altered_payloads(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "one.md").write_text("# Synthetic\nDemo\n## 剂量\nrestricted marker", encoding="utf-8")
    (source / "empty.md").write_text("# 目录\nfront matter", encoding="utf-8")
    first, second = tmp_path / "first", tmp_path / "second"
    manifest = build_bundle(source, first)
    assert manifest == build_bundle(source, second) == verify_bundle(first)
    assert manifest["empty_sources"] == 1
    assert manifest["files"]["restricted_chunks"]["count"] == manifest["files"]["chunks"]["count"] == 1
    assert "restricted marker" not in (first / "chunks.jsonl").read_text(encoding="utf-8")
    source_hash = sha256((source / "one.md").read_bytes())
    assert source_hash == json.loads((first / "documents.jsonl").read_bytes())["source_sha256"]
    with pytest.raises(FileExistsError):
        build_bundle(source, first)
    # Even a re-hashed, internally consistent manifest cannot hide a dangling endpoint.
    filename = first / "chunks.jsonl"
    changed = json.loads(filename.read_bytes())
    changed["document_id"] = "document:missing"
    filename.write_text(json.dumps(changed) + "\n", encoding="utf-8")
    manifest["files"]["chunks"]["sha256"] = sha256(filename.read_bytes())
    manifest.pop("bundle_id")
    manifest["bundle_id"] = stable_id("corpus", manifest)
    (first / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="no matching source"):
        verify_bundle(first)
    (source / "broken.json").write_bytes(b"{bad")
    with pytest.raises(ValueError):
        build_bundle(source, tmp_path / "failed")
    assert not (tmp_path / "failed").exists()
    (source / "broken.json").unlink()
    assert build_bundle(source, tmp_path / "failed") == verify_bundle(tmp_path / "failed")


def test_http_staging_stays_opt_in_and_does_not_return_source_text(monkeypatch, tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    source = root / "one.md"
    source.write_text("# Dosage\nrestricted marker", encoding="utf-8")
    (tmp_path / "outside.md").write_text("# Synthetic\nOutside marker", encoding="utf-8")
    workflow = IngestionWorkflow(AuditStore(tmp_path / "stage.sqlite"))
    monkeypatch.setattr(main.app.state, "ingestion_workflow", workflow, raising=False)
    monkeypatch.delenv("ETHNOMED_INGEST_ROOT", raising=False)
    client = TestClient(main.app, client=("127.0.0.1", 50000))
    url = "/api/workflows/ingest/stage"
    assert client.post(url, json={"source_path": "one.md"}).status_code == 404
    monkeypatch.setenv("ETHNOMED_INGEST_ROOT", str(root))
    for candidate in ("../outside.md", str(source)):
        assert client.post(url, json={"source_path": candidate}).status_code == 422
    response = client.post(url, json={"source_path": "one.md"})
    assert response.status_code == 200 and "restricted marker" not in response.text
    assert response.json()["chunk_count"] == response.json()["restricted_chunk_count"] == 1
    staged = response.json()
    run_id = staged["run_id"]
    url = f"/api/workflows/ingest/{run_id}/approval"
    before = workflow.store.get_run(run_id)
    body = {"reviewer": "demo", "version": before["version"], "content_hash": staged["content_hash"]}
    for decision in (body, {**body, "reason": "reject"}):
        assert client.post(url, json={**decision, "content_hash": "0" * 64}).status_code == 409
        assert client.post(url, json={**decision, "version": before["version"] + 1}).status_code == 409
        for key in ("version", "content_hash"):
            assert client.post(url, json={k: v for k, v in decision.items() if k != key}).status_code == 422
    assert client.post(url, json={**body, "reason": " "}).status_code == 422
    assert workflow.store.get_run(run_id) == before
    assert staged["version"] == before["version"] == workflow.stage(source)["version"]
    approval = client.post(url, json=body)
    assert approval.status_code == 200 and "restricted marker" not in approval.text
    approved = workflow.store.get_run(run_id)
    assert approved["version"] == approval.json()["version"] == staged["version"] + 1
    assert approved["state"]["approval"]["content_hash"] == staged["content_hash"]
    assert workflow.store.approval_valid(run_id=run_id, gate="ingestion", content=approved["state"]["chunks"],
                                         release_id="staging")
    assert client.post(url, json={**body, "version": approved["version"], "reason": "late"}).status_code == 409
    assert workflow.store.get_run(run_id) == approved
    workflow.store.update_run(run_id, {**approved["state"], "status": "published_text"}, status="published_text")
    published = workflow.store.get_run(run_id)
    assert client.post(url, json={**body, "version": published["version"], "reason": "late"}).status_code == 409
    assert workflow.store.get_run(run_id) == published
    assert [row["type"] for row in workflow.store.replay_events(run_id)] == ["staged", "approved"]
