"""List and run EthnoMedOne's grouped project scripts."""

import argparse
import subprocess
import sys
from pathlib import Path

GROUPS = {
    "ops": (
        "start.ps1",
        "dev_stack.ps1",
        "neo4j.ps1",
        "local_neo4j_control.py",
        "run_report_worker.py",
        "switch_release.py",
        "check_graph.py",
        "check_evidence_sources.py",
        "validate_recovery.py",
    ),
    "ingest": (
        "extract_snapshot.py",
        "export_graph.py",
        "import_graph.py",
        "export_evidence.py",
        "import_evidence.py",
        "identities.py",
        "entity_profiles.py",
        "fetch_publications.py",
        "chunk_corpus.py",
        "suggest_corpus_links.py",
        "audit_pubmed_pilot.py",
        "stage_pdf.py",
        "review_pdf_relations.py",
        "index_text_corpus.py",
        "publish_text_corpus.py",
    ),
    "eval": (
        "evaluate.py",
        "evaluate_retrieval.py",
        "check_holdout.py",
        "prepare_evaluation_pilot.py",
        "run_evaluation_pilot.py",
        "run_synthetic_benchmark.py",
        "score_holdout.py",
        "benchmark_queries.py",
        "benchmark_agent_tool_reads.py",
        "verify_public_text.py",
        "verify_pdf_relation_release.py",
        "validate_independent.py",
        "verify_graph_api.py",
        "verify_evidence_api.py",
        "validate_entity_details.py",
        "check_report_ui.py",
        "check_research_ui.py",
        "verify_mcp_stdio.py",
    ),
    "demo": ("create_demo.py", "synthetic_demo.py", "serve_local.py", "run_research_workflow.py", "mcp_smoke.py"),
    "assets": ("export_physical_design.py",),
}


def main() -> int:
    scripts = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", nargs="?", choices=GROUPS)
    parser.add_argument("script", nargs="?")
    parser.add_argument("args", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    groups = {options.group: GROUPS[options.group]} if options.group else GROUPS
    if not options.script:
        for group, names in groups.items():
            print(f"{group}: {', '.join(names)}")
        return 0
    if options.script not in GROUPS[options.group]:
        parser.error("script is not in the specified group")
    path = scripts / options.script
    command = ["pwsh", "-NoProfile", "-File", str(path)] if path.suffix == ".ps1" else [sys.executable, str(path)]
    return subprocess.run([*command, *options.args], cwd=scripts.parent, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
