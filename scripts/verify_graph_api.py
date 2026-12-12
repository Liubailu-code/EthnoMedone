"""Smoke-test the real published core through FastAPI, without a separate web server."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from app.graph_bundle import EXPECTED_COUNTS
from app.main import app

if __name__ == "__main__":
    cases = []
    context = {}
    with TestClient(app) as client:
        def get(path, **parameters):
            result = client.get(path, params={**context,**parameters})
            assert result.status_code == 200, (path, result.text)
            return result.json()
        status = get("/api/graph/status")
        context = status["read_context"]
        assert json.loads(status["snapshot"]["counts_json"]) == EXPECTED_COUNTS
        release_id = status["snapshot"]["id"]
        cases.append("published full-core counts")
        for first, second, total in (("H0003668", "H0001115", 17), ("H0001882", "H0003799", 33), ("H0002463", "H0001779", 42)):
            result = get("/api/graph/compare", first_id=first, second_id=second, limit=100)
            assert result["total"] == total and len(result["items"]) == total
            assert result["release_id"] == release_id
            cases.append(f"common compounds: {first}/{second}={total}")
        assert {r["item"]["id"] for r in get("/api/graph/herbs", q="黄芩")["items"]} == {"H0003667","H0003668"}
        assert not get("/api/graph/herbs", q="' MATCH (n) DETACH DELETE n //")["items"]
        cases.append("name search and query injection parameterization")
        page1 = get("/api/graph/herbs/H0003668/compounds", limit=20)
        page2 = get("/api/graph/herbs/H0003668/compounds", after=page1["items"][-1]["item"]["id"], limit=20)
        ids1, ids2 = [{r["item"]["id"] for r in page["items"]} for page in (page1, page2)]
        assert len(ids1) == len(ids2) == 20 and not ids1 & ids2
        cases.append("cursor pagination without overlaps")
        compound_id = page1["items"][0]["item"]["id"]
        assert get(f"/api/graph/compounds/{compound_id}/herbs")["items"]
        paths = get("/api/graph/herbs/H0003668/paths")["items"]
        assert paths and len(paths) <= 20 and all("source" in p["association"] for p in paths)
        cases.append("reverse compound lookup and bounded target paths")
        assert client.get("/graph.html").status_code == 200
        assert client.get("/graph.js").status_code == 200
        cases.append("graph UI assets")
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "release_id": release_id,
              "scope": "Real local Neo4j core API regression; not QA accuracy or performance benchmark",
              "passed": len(cases), "cases": cases}
    Path("reports/graph-api-validation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
