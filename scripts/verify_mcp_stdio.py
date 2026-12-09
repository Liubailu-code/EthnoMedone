"""Exercise the real MCP subprocess over stdio using an isolated synthetic fixture."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT
from app.mcp_server import CONTEXT_URI, NAME

QUERY = "atlas copper"
REVISION = "mcp-smoke-fixture-v1"
NEO4J_ENV = ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD", "NEO4J_DATABASE")


@asynccontextmanager
async def client(*, text=False, sharing=False, database=True):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {key: os.environ[key] for key in NEO4J_ENV if database and key in os.environ}
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp_server"], cwd=ROOT, env={
        **env, "ETHNOMED_BACKEND": "neo4j", "ETHNOMED_TEXT_RETRIEVAL": str(int(text)),
        "ETHNOMED_AGENT_TEXT_SHARING": str(int(sharing)), "PYTHONUTF8": "1",
    })
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=30)) as session:
            handshake = await session.initialize()
            assert handshake.serverInfo.name == NAME
            yield session


async def current(session):
    from pydantic import AnyUrl

    resources = await session.list_resources()
    assert [(str(resource.uri), resource.mimeType) for resource in resources.resources] == [
        (CONTEXT_URI, "application/json")]
    result = await session.read_resource(AnyUrl(CONTEXT_URI))
    content, = result.contents
    assert content.mimeType == "application/json"
    return json.loads(content.text)


async def call(session, name, **args):
    result = await session.call_tool(name, args)
    if result.isError or result.structuredContent is None:
        raise ValueError(f"stdio tool failed: {name}")
    return result.structuredContent


async def probe_fixture(session):
    resource = await current(session)
    assert resource["data_mode"] == "synthetic" and resource["read_only"]
    ctx = resource["read_context"]
    release = resource["text_release_id"]
    assert ctx and release
    discovered = {item.name: item for item in (await session.list_tools()).tools}
    assert set(discovered) == set(resource["capabilities"])
    assert all(item.annotations.readOnlyHint for item in discovered.values())
    resolved = await call(session, "resolve_entity", query="Synthetic alpha", entity_type="Herb", read_context=ctx)
    assert resolved["items"][0]["item"]["id"] == "H0000001"
    profile = await call(session, "get_entity_profile", entity_type="Herb", entity_id="H0000001", read_context=ctx)
    assert profile["item"]["id"] == "H0000001"
    compared = await call(session, "compare_many_herbs", herb_ids=["H0000001", "H0000002"], read_context=ctx)
    assert compared["total"] == 1
    summary = await call(session, "summarize_herb_targets", herb_id="H0000001", read_context=ctx)
    assert summary["distinct_targets"] == 1
    compounds = await call(session, "get_compounds", herb_id="H0000001", read_context=ctx)
    relation = compounds["items"][0]["relation_id"]
    sources = await call(session, "get_relation_evidence", relation_id=relation, read_context=ctx)
    record = sources["items"][0]["record"]
    verified = await call(session, "verify_source_record", record_id=record["id"], read_context=ctx)
    assert verified["item"] == sources["items"][0] and "source_path" not in record
    found = await call(session, "search_evidence_hybrid", query=QUERY, mode="hybrid", model_revision=REVISION,
                       query_vector=[1.0, 0.0, 0.0], text_release_id=release, read_context=ctx)
    assert (found["strategy"], found["status"], found["text_release_id"]) == ("graph-rrf", "ok", release)
    assert found["items"] and found["items"] == found["citations"]
    assert all(result["read_context"] == ctx for result in (resolved, profile, compared, summary, sources, verified, found))
    return {"passed": True, "transport": "stdio", "sdk": version("mcp"), "data_mode": "synthetic",
            "read_context": ctx, "text_release_id": release, "tool_count": len(discovered),
            "many_herb_intersection": compared["total"], "distinct_targets": summary["distinct_targets"],
            "source_round_trip": True, "retrieval_strategy": found["strategy"], "retrieved": len(found["items"])}


async def main():
    async with client(text=True, sharing=True) as session:
        print(json.dumps(await probe_fixture(session), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
