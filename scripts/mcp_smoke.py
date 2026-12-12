"""Offline contract smoke test for the read-only MCP facade."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
from app.mcp_server import ReadOnlyMCPFacade


if __name__ == "__main__":
    server = ReadOnlyMCPFacade()
    print(json.dumps({"tools": [item["function"]["name"] for item in server.list_tools()],
                      "info": server.server_info()}, ensure_ascii=False))
