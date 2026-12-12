"""Inspect actual server capabilities; does not create facts or enable vector search."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph

if __name__ == "__main__":
    try:
        with graph.session() as handle:
            report = handle.execute_read(lambda tx: {
                "components": [r.data() for r in tx.run("CALL dbms.components() YIELD name,versions,edition RETURN name,versions,edition")],
                "analyzers": [r["analyzer"] for r in tx.run("CALL db.index.fulltext.listAvailableAnalyzers() YIELD analyzer RETURN analyzer")],
                "indexes": [r.data() for r in tx.run("SHOW INDEXES YIELD name,type,state RETURN name,type,state")],
                "search_interfaces": [r["name"] for r in tx.run("SHOW PROCEDURES YIELD name WHERE name IN ['db.index.fulltext.queryNodes','db.index.vector.queryNodes'] RETURN name")],
            })
        output = Path(__file__).resolve().parents[1] / "reports/neo4j-environment.json"
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        graph.close()
