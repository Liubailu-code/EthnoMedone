"""Read-only MCP facade over the canonical tool registry.

FastMCP is optional in the offline distribution.  The fallback facade keeps
the same call contract for local smoke tests without pretending to be a wire
server.  No model-supplied query string is ever accepted.
"""

from __future__ import annotations

from typing import Any

from app import service, tools


READ_ONLY_TOOLS = (
    "search_herbs", "get_compounds", "compare_herbs", "get_targets", "reverse_target",
    "reverse_compound", "search_evidence",
)


def call_readonly(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name not in READ_ONLY_TOOLS:
        raise ValueError("MCP tool is not in the read-only allowlist")
    return tools.execute(name, arguments)


class ReadOnlyMCPFacade:
    def list_tools(self) -> list[dict[str, Any]]:
        return [item for item in tools.schemas() if item["function"]["name"] in READ_ONLY_TOOLS]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return call_readonly(name, arguments)

    def server_info(self) -> dict[str, Any]:
        return {"name": "ethnomedone-readonly", "backend": service.backend(),
                "read_context": service.context().dict() if service.context() else None,
                "capabilities": ["entity-resolution", "graph-aggregation", "evidence-read"]}


def build_server():
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        return ReadOnlyMCPFacade()
    server = FastMCP("ethnomedone-readonly")
    for name in READ_ONLY_TOOLS:
        # FastMCP needs a Python callable with a stable annotation.  The
        # registry still performs Pydantic validation and the allowlist check.
        def handler(arguments: dict[str, Any], _name=name) -> dict[str, Any]:
            return call_readonly(_name, arguments)
        handler.__name__ = name
        server.tool(name=name, description=f"Read-only EthnoMedOne tool: {name}")(handler)
    return server


def main() -> None:
    server = build_server()
    if isinstance(server, ReadOnlyMCPFacade):
        raise RuntimeError("install the optional 'industrial' dependency to run the stdio MCP server")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
