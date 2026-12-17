"""Keep API errors stable while the same tools retain their domain contracts."""
import pytest
from fastapi.testclient import TestClient

from app import graph_analysis
from app.main import app
from app.read_context import InvalidContext


@pytest.mark.parametrize("path,params,code", [
    ("compare-many", {"herb_ids": ["H0000001", "H0000001"]}, "duplicate_herb"),
    ("compare-many", {"herb_ids": ["H0000001", "黄连"]}, "invalid_herb_id"),
    ("target-summary", {"herb_id": "H0000001", "max_exact_value_nm": 20}, "missing_activity_type"),
])
def test_invalid_graph_analysis_input_is_actionable(path, params, code):
    result = TestClient(app).get(f"/api/graph/{path}", params=params)
    assert result.status_code == 422
    assert result.json()["error"] == code
    assert "药材" in result.json()["detail"] or "活性" in result.json()["detail"]
    assert "pydantic" not in result.text.lower()


@pytest.mark.parametrize("path,params,method", [
    ("compare-many", {"herb_ids": ["H0000001", "H9999999"]}, "compare_many"),
    ("target-summary", {"herb_id": "H9999999"}, "summarize_targets"),
])
def test_missing_graph_entity_and_invalid_release_are_not_success(monkeypatch, path, params, method):
    missing = {"error": "unknown_herb", "read_context": {"core_release_id": "pinned"}}
    if method == "compare_many":
        missing["missing_herb_ids"] = ["H9999999"]

    def run(args, *, context):
        if context.get("core_release_id") == "bad":
            raise InvalidContext("指定核心图不存在")
        return missing

    monkeypatch.setattr(graph_analysis, method, run)
    client = TestClient(app)
    result = client.get(f"/api/graph/{path}", params=params)
    assert result.status_code == 404 and "药材" in result.json()["detail"]
    assert missing.items() <= result.json().items()
    assert client.get(f"/api/graph/{path}", params={**params, "core_release_id": "bad"}).status_code == 409
