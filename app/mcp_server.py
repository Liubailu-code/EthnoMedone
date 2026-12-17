"""Read-only MCP over local stdio. The plain facade is also usable without the SDK."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import graph, hybrid_retrieval, service, tools
from app.guards import inspect_online_input
from app.interactive_agent import reviewed_text_enabled
from app.read_context import InvalidContext

NAME = "ethnomedone-readonly"
CONTEXT_URI = "ethnomedone://releases/current"
READ_ONLY_TOOLS = (
    "search_herbs", "resolve_entity", "get_entity_profile", "get_compounds", "compare_herbs",
    "compare_many_herbs", "get_targets", "summarize_herb_targets", "reverse_target", "reverse_compound",
    "search_evidence", "get_relation_evidence", "verify_source_record", tools.REVIEWED_TEXT_TOOL,
)


class PinnedContext(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    core_release_id: str = Field(pattern=r"^core-[0-9a-f]{24}$")
    evidence_release_id: str = Field(pattern=r"^evidence-v1:[0-9a-f]{64}$")
    identity_release_id: str = Field(pattern=r"^identity-[0-9a-f]{32}$")


class LocalTextArgs(hybrid_retrieval.RetrievalRequest):
    limit: int = Field(default=4, ge=1, le=4)
    mode: Literal["lexical", "hybrid"] = "lexical"
    rerank: Literal[False] = False
    include_graph_context: Literal[False] = False


def _catalog():
    available = tools.registry(source_records=True)
    if reviewed_text_enabled():
        available = {**available, tools.REVIEWED_TEXT_TOOL: (
            LocalTextArgs, "Search approved text locally. Supply a matching query vector and model revision for "
            "hybrid search. The server does not call an embedding or rerank provider.", None,
        )}
    return {name: available[name] for name in READ_ONLY_TOOLS if name in available}


def _check_query(query):
    if not isinstance(query, str) or len(query) > 300:
        raise ValueError("invalid research query")
    if not inspect_online_input(query).allowed:
        raise ValueError("query is outside the research-only boundary")


def call_readonly(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    catalog = _catalog()
    if name not in catalog:
        raise ValueError("MCP tool is not in the read-only allowlist")
    args = dict(arguments)
    requested = args.pop("read_context", None)
    if requested is not None:
        if service.backend() != "neo4j":
            raise ValueError("release pinning requires the Neo4j backend")
        requested = PinnedContext.model_validate(requested).model_dump()
    if "query" in args:
        _check_query(args["query"])
    if args.get("after") and requested is None:
        raise ValueError("pagination requires a pinned read_context")
    if name == tools.REVIEWED_TEXT_TOOL:
        request = LocalTextArgs.model_validate(args)
        # Pydantic may coerce zero to Literal[False]; reject non-boolean control flags.
        if any(key in args and args[key] is not False for key in ("rerank", "include_graph_context")):
            raise ValueError("external reranking and graph expansion are not available through MCP")
    with service.request_scope(requested) as pinned:
        metadata = {"backend": service.backend(), "data_mode": service.data_mode()}
        if name == tools.REVIEWED_TEXT_TOOL:
            result = hybrid_retrieval.search(request, context=pinned.dict())
            safe = [item for item in result["items"] if inspect_online_input(item.get("text")).allowed]
            warnings = [*result.get("coverage_warnings", [])]
            if len(safe) != len(result["items"]):
                warnings.append("excerpt_blocked")
            return {**result, **metadata, "items": safe, "citations": safe, "coverage_warnings": warnings}
        result = tools.execute(name, args, source_records=name in tools.SOURCE_REGISTRY)
        return {**result, **metadata, "read_context": pinned.dict() if pinned else None}


class ReadOnlyMCPFacade:
    def list_tools(self) -> list[dict[str, Any]]:
        schemas = []
        for name, (model, description, _) in _catalog().items():
            params = model.model_json_schema()
            if service.backend() == "neo4j":
                params["properties"]["read_context"] = PinnedContext.model_json_schema()
            schemas.append({"type": "function", "function": {
                "name": name, "description": description, "parameters": params}})
        return schemas

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return call_readonly(name, arguments)

    def server_info(self) -> dict[str, Any]:
        return {
            "name": NAME, "backend": service.backend(), "transport": "stdio",
            "read_only": True, "reviewed_text_enabled": reviewed_text_enabled(),
            "capabilities": [item["function"]["name"] for item in self.list_tools()],
        }

    def read_resource(self, uri: str) -> dict[str, Any]:
        if uri != CONTEXT_URI:
            raise ValueError("unknown read-only resource")
        with service.request_scope() as pinned:
            return {
                **self.server_info(), "read_context": pinned.dict() if pinned else None,
                "data_mode": service.data_mode(),
                "text_release_id": hybrid_retrieval.pin_text_release(pinned.core_release_id)
                if pinned and reviewed_text_enabled() else None,
                "data_boundaries": [
                    "Research only. No clinical or treatment advice.",
                    "Identity levels and imported relationships do not establish efficacy or causality.",
                    "Text requires reviewed publication and explicit sharing opt-in. No external model calls.",
                    "Use the returned read_context to pin subsequent calls; also pin text_release_id for text search.",
                ],
            }


def build_server(*, authorize=None):
    """Register transport-neutral read handlers; the local stdio launcher owns process access."""
    try:
        from mcp import types
        from mcp.server import Server
        from mcp.server.lowlevel.helper_types import ReadResourceContents
    except ImportError:
        return ReadOnlyMCPFacade()
    from anyio import to_thread
    from pydantic import AnyUrl

    facade = ReadOnlyMCPFacade()
    server = Server(NAME)

    def check(operation, name):
        if authorize is not None and not authorize(operation, name):
            raise PermissionError("MCP read is not authorized")

    @server.list_tools()
    async def list_tools():
        check("list_tools", None)
        return [types.Tool(name=f["name"], description=f["description"], inputSchema=f["parameters"],
                           annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                                             idempotentHint=True, openWorldHint=False))
                for info in facade.list_tools() if (f := info["function"])]

    # Validate with the same Pydantic models as the facade, without reflecting input in errors.
    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            check("call_tool", name)
            return await to_thread.run_sync(facade.call_tool, name, arguments)
        except PermissionError:
            detail = "MCP read is not authorized."
        except (InvalidContext, ValidationError, ValueError):
            detail = "Unknown tool, invalid arguments, or disallowed request."
        except (graph.GraphUnavailable, hybrid_retrieval.RetrievalUnavailable):
            detail = "The requested published data or retrieval index is unavailable."
        except Exception:
            detail = "The read-only tool did not complete."
        return types.CallToolResult(content=[types.TextContent(type="text", text=detail)], isError=True)

    @server.list_resources()
    async def list_resources():
        check("list_resources", None)
        return [types.Resource(uri=AnyUrl(CONTEXT_URI), name="current-release", mimeType="application/json",
                               description="Current published read context and data boundaries.")]

    @server.read_resource()
    async def read_resource(uri):
        check("read_resource", str(uri))
        try:
            data = await to_thread.run_sync(facade.read_resource, str(uri))
        except (graph.GraphUnavailable, hybrid_retrieval.RetrievalUnavailable):
            raise ValueError("Current published context is unavailable") from None
        return [ReadResourceContents(content=json.dumps(data, ensure_ascii=False), mime_type="application/json")]

    return server


def main() -> None:
    server = build_server()
    if isinstance(server, ReadOnlyMCPFacade):
        raise RuntimeError("install the optional 'mcp' dependency to run the stdio MCP server")
    from mcp.server.stdio import stdio_server

    async def run():
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    try:
        asyncio.run(run())
    finally:
        graph.close()


if __name__ == "__main__":
    main()
