"""Check copied app/web code against a running loopback synthetic graph, without installing data.

Set NEO4J_URI and NEO4J_PASSWORD or use check_recovery.py to start a disposable graph.
Pass --postgres only with a separate ETHNOMED_TEST_POSTGRES_URL on a non-default local port.
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def audit_only(allowed):
    connect = sqlite3.connect

    def guarded(database, *args, **kwargs):
        if allowed is None or Path(database).resolve() != allowed:
            raise AssertionError("SQLite business data access is forbidden in Neo4j mode")
        return connect(database, *args, **kwargs)

    with patch.object(sqlite3, "connect", guarded):
        yield


def verify():
    from fastapi.testclient import TestClient

    postgres = bool(os.environ.get("ETHNOMED_AUDIT_DATABASE_URL"))
    audit = None if postgres else Path(os.environ["ETHNOMED_AUDIT_DB"]).resolve()
    with audit_only(audit):
        from app.main import app

        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            store = app.state.audit_store
            assert store.backend == ("postgresql" if postgres else "sqlite")
            ready = client.get("/api/ready").raise_for_status().json()
            assert ready["backend"] == "neo4j" and ready["data_mode"] == "synthetic"
            client.get("/").raise_for_status()
            result = client.post("/api/ask", json={"question": "合成甲药和合成乙药有哪些共同成分？"}).raise_for_status().json()
            assert result["backend"] == "neo4j" and "1 个共同成分" in result["answer"]
            assert store.get_run(result["run_id"]) and result["citations"]
            for citation in result["citations"]:
                item = client.get("/api/evidence/" + citation["id"]).raise_for_status().json()
                assert item["text"] == citation["text"]
            subgraph = client.get("/api/graph/herbs/H0000001/subgraph").raise_for_status().json()
            assert subgraph["nodes"] and subgraph["edges"]
            return {"passed": True, "audit_backend": store.backend, "business_backend": "neo4j",
                    "read_context": result["read_context"], "citations": len(result["citations"])}


@contextmanager
def test_schema(url):
    if not url:
        yield None
        return
    parsed = urlsplit(url)
    if (parsed.scheme not in ("postgresql", "postgres") or parsed.hostname != "127.0.0.1"
            or not parsed.port or parsed.port == 5432 or parsed.query or parsed.fragment):
        raise ValueError("Use an isolated PostgreSQL test URL on a non-default loopback port without query options")
    import psycopg
    from psycopg import sql

    name = "independent_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            yield parsed._replace(query=urlencode({"options": "-c search_path=" + name}, quote_via=quote)).geturl()
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


def run(uri, password, *, postgres_url=None):
    parsed = urlsplit(uri)
    if (parsed.scheme != "bolt" or parsed.hostname != "127.0.0.1" or not parsed.port
            or parsed.port in {7687, 17687} or parsed.username or parsed.path or parsed.query or parsed.fragment
            or not password):
        raise ValueError("Use an explicit isolated loopback Bolt URI and password")
    with TemporaryDirectory(prefix="ethnomed-independent-") as folder, test_schema(postgres_url) as scoped:
        target = Path(folder)
        for name in ("app", "web"):
            shutil.copytree(ROOT / name, target / name, ignore=shutil.ignore_patterns("__pycache__", ".env*"))
        shutil.copyfile(__file__, target / "smoke.py")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("ETHNOMED_", "NEO4J_", "LLM_", "PYTHON", "OTEL_"))}
        env.update(NEO4J_URI=uri, NEO4J_PASSWORD=password, ETHNOMED_BACKEND="neo4j", PYTHONUTF8="1",
                   ETHNOMED_DB=str(target / "missing.sqlite"), ETHNOMED_AUDIT_DB=str(target / "audit.sqlite"))
        if scoped:
            env["ETHNOMED_AUDIT_DATABASE_URL"] = scoped
        child = subprocess.run([sys.executable, "smoke.py", "--child"], cwd=target, env=env,
                               capture_output=True, text=True, encoding="utf-8", timeout=90)
        if child.returncode:
            raise RuntimeError(child.stderr[-1400:])
        return json.loads(child.stdout.splitlines()[-1])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(verify()))
    else:
        url = os.environ["ETHNOMED_TEST_POSTGRES_URL"] if args.postgres else None
        print(json.dumps(run(os.getenv("NEO4J_URI", ""), os.getenv("NEO4J_PASSWORD", ""), postgres_url=url)))
