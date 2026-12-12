"""Real graph provenance checks through FastAPI; not an independent QA benchmark."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from app.main import app

if __name__ == "__main__":
    cases = []
    context = {}
    with TestClient(app) as client:
        def get(path, **params):
            response = client.get(path, params={**context,**params})
            assert response.status_code == 200, (path, response.text)
            return response.json()
        status = get("/api/graph/status")
        context = status["read_context"]
        assert status["capabilities"]["source_ledger"]
        core_id, evidence_id = status["snapshot"]["id"], status["evidence_snapshot"]["id"]
        counts = json.loads(status["evidence_snapshot"]["counts_json"])
        assert counts == dict(source_releases=7, hc_assertions=415233, ct_assertions=92859,
                              source_records=919438, observations=92859)
        cases.append("published full-core evidence coverage and counts")
        paths = get("/api/graph/herbs/H0003668/paths", limit=10)["items"]
        record_ids = set()
        for path in paths[:3]:
            for relation_id in (path["hc_relation_id"], path["association"]["id"]):
                result = get(f"/api/graph/relations/{relation_id}/evidence", core_release_id=core_id, limit=1)
                assert result["release_id"] == evidence_id and result["items"]
                records = result["items"]
                seen = set()
                while result["next_cursor"]:
                    result = get(f"/api/graph/relations/{relation_id}/evidence", core_release_id=core_id,
                                 after=result["next_cursor"], limit=1)
                    assert result["items"] and result["items"][0]["record"]["id"] not in seen
                    seen.update(r["record"]["id"] for r in result["items"])
                    records.extend(result["items"])
                    assert len(records) <= 20
                assert len({r["record"]["id"] for r in records}) == len(records)
                for item in records:
                    record = item["record"]
                    reread = get(f"/api/graph/evidence/{record['id']}", release_id=evidence_id)
                    assert reread["record"] == record and reread["observation"] == item["observation"]
                    assert item["assertion"]["scientific_review_status"] == "not_reviewed"
                    if record["record_kind"] == "query_csv":
                        assert record["csv_record"] >= 1 and len(record["source_sha256"]) == 64
                        assert record["import_status"] == "accepted" and record["source_record_count"] >= 1
                    else:
                        assert record["record_kind"] == "source_aggregate"
                        assert item["observation"]["measurement_granularity"] == "source_aggregate"
                        for key in ("activity_relation", "activity_value", "activity_unit"):
                            assert item["observation"].get(key) == path["association"].get(key)
                    record_ids.add(record["id"])
        cases.extend(["HC CSV provenance and representative counts", "CT primary keys and aggregate activity fields",
                      "exact published-version record replay", "source pagination without duplicate records"])
        assert client.get(f"/api/graph/evidence/{next(iter(record_ids))}", params={"release_id": core_id}).status_code == 404
        assert client.get("/api/graph/evidence/fake", params={"release_id": evidence_id}).status_code == 404
        assert client.get("/api/graph/evidence/fake").status_code == 422
        cases.append("unpublished/wrong version and unknown citation rejection")
        comparison = get("/api/graph/compare", first_id="H0003668", second_id="H0001115")
        assert comparison["total"] == 17
        cases.append("original common-compound baseline unchanged")
    report = dict(checked_at=datetime.now(timezone.utc).isoformat(), core_release_id=core_id,
                  release_id=evidence_id, passed=len(cases), distinct_records_checked=len(record_ids),
                  scope="Real local provenance API regression, not independent answer accuracy", cases=cases)
    Path("reports/evidence-api-validation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
