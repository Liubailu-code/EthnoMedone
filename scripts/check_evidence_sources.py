"""Verify configured source hashes and the representative provenance policy."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.graph_bundle import DEFAULT_SOURCE, SOURCE_VERSION, file_hash, source_connection

if __name__ == "__main__":
    manifest = json.loads(Path("data/private/evidence-v1/manifest.json").read_text(encoding="utf-8"))
    ledger = DEFAULT_SOURCE.with_name("relation_sources.sqlite")
    checks = dict(source_sha256_unchanged=file_hash(DEFAULT_SOURCE) == manifest["source_sha256"],
                  ledger_sha256_unchanged=file_hash(ledger) == manifest["ledger_sha256"])
    with source_connection(ledger) as db:
        checks["version_matches_configured_source"] = dict(db.execute("SELECT key,value FROM metadata")).get("version") == SOURCE_VERSION
    old = json.loads(Path("data/manifest.json").read_text(encoding="utf-8"))
    checks["original_subset_unchanged"] = file_hash(Path("data/ethnomedone.sqlite")) == old["sha256"]
    report = dict(checked_at=datetime.now(timezone.utc).isoformat(), policy=manifest["policy"],
        source_sha256=manifest["source_sha256"], ledger_sha256=manifest["ledger_sha256"],
        ledger_audit=manifest["ledger_audit"], checks=checks, passed=all(checks.values()),
        limitation="CSV hashes are retained from the ledger; individual original CSV files were not rehashed")
    Path("reports/evidence-source-check.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)
