"""Build a private, immutable source-evidence layer over an audited core release."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from app.graph_bundle import (DEFAULT_SOURCE, SOURCE_VERSION, add_record_hash, canonical,
                              file_hash, load_manifest, relation_id, source_connection)

FORMAT = "ethnomedone-evidence-v1"
DATASETS = ("source_releases", "hc_assertions", "ct_assertions", "source_records", "observations")
POLICY = "first accepted record ordered by file_id,csv_record per herb-compound-source; retain group count"


def stable_id(prefix, *parts):
    return prefix + ":" + hashlib.sha256(canonical({"key": list(parts)})).hexdigest()


def rows(bundle, kind):
    with (bundle / (kind + ".jsonl")).open(encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


class Writer:
    def __init__(self, directory, kind):
        self.path = directory / (kind + ".jsonl")
        self.stream = self.path.open("wb")
        self.count = self.fingerprint = 0

    def write(self, row):
        self.stream.write(canonical(row))
        self.fingerprint = add_record_hash(self.fingerprint, row)
        self.count += 1

    def finish(self):
        self.stream.close()
        return dict(name=self.path.name, count=self.count, sha256=file_hash(self.path),
                    record_hash_sum=f"{self.fingerprint:064x}")


def build(core: Path, source: Path, ledger: Path, output: Path, *, synthetic=False):
    core_manifest = load_manifest(core)
    source, ledger, output = source.resolve(strict=True), ledger.resolve(strict=True), output.resolve()
    if not synthetic and (source != DEFAULT_SOURCE.resolve() or ledger != source.with_name("relation_sources.sqlite")):
        raise ValueError("Only the configured source and adjacent ledger are accepted")
    if synthetic and (source == DEFAULT_SOURCE.resolve() or core_manifest["data_kind"] != "synthetic"):
        raise ValueError("Synthetic evidence requires a synthetic core")
    if source.is_relative_to(output) or ledger.is_relative_to(output) or (not synthetic and output.is_relative_to(source.parent)):
        raise ValueError("Evidence output must be separate from the read-only originals")
    source_hash, ledger_hash = file_hash(source), file_hash(ledger)
    if source_hash != core_manifest["source_sha256"]:
        raise ValueError("Core bundle and source snapshot differ")
    output.mkdir(parents=True, exist_ok=False)
    manifest = dict(format=FORMAT, release_id=stable_id("evidence-v1", core_manifest["release_id"], ledger_hash),
                    core_release_id=core_manifest["release_id"], source_sha256=source_hash,
                    ledger_sha256=ledger_hash, data_kind=core_manifest["data_kind"],
                    built_at=datetime.now(timezone.utc).isoformat(), policy=POLICY, files={},
                    limitations=["accepted denotes identity/relation import status, not scientific review",
                                 "CT activity observations are source aggregates, not individual assays",
                                 "HC provenance locates query CSV records, not original experiments"])
    writers = {kind: Writer(output, kind) for kind in DATASETS}
    try:
        with source_connection(source) as db, source_connection(ledger) as provenance:
            version = dict(provenance.execute("SELECT key,value FROM metadata")).get("version")
            if version != core_manifest["source_version"] or (not synthetic and version != SOURCE_VERSION):
                raise ValueError("Ledger and core version mismatch")
            if provenance.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Ledger integrity check failed")
            catalog = {r["source_code"]: dict(r) for r in db.execute("SELECT * FROM sources")}
            releases = {}
            def release(code):
                if not code:
                    code = "not_assigned"
                if code not in releases:
                    entry = catalog.get(code, {})
                    identifier = stable_id("source", code, entry.get("version"), source_hash)
                    releases[code] = identifier
                    writers["source_releases"].write(dict(id=identifier, namespace=code,
                        version=entry.get("version"), name=entry.get("source_name"), url=entry.get("url"),
                        license=entry.get("license"), catalog_present=code in catalog))
                return releases[code]

            # Keep only IDs and source sets in memory; large record payloads stream to disk.
            hc = {}
            for row in rows(core, "herb_compound"):
                key = (row["herb_id"], row["compound_id"])
                hc[key] = (row["id"], frozenset(filter(None, (row.get("sources") or "").split("|"))))
                writers["hc_assertions"].write(dict(id=row["id"], relation_id=row["id"],
                    subject_id=key[0], object_id=key[1], predicate="CONTAINS",
                    review_status="source_record_accepted", scientific_review_status="not_reviewed"))
            expected_groups = sum(len(value[1]) for value in hc.values())
            covered, group_count, represented_rows = set(), 0, 0
            query = """SELECT selected.*,f.path,f.sha256 FROM (
                SELECT r.*,count(*) OVER (PARTITION BY herb_id,compound_id,source) AS source_record_count,
                    row_number() OVER (PARTITION BY herb_id,compound_id,source ORDER BY file_id,csv_record) AS rank
                FROM records r WHERE status='accepted') selected
                JOIN files f ON f.id=selected.file_id WHERE selected.rank=1"""
            for raw in provenance.execute(query):
                row = dict(raw)
                key = (row["herb_id"], row["compound_id"])
                if key not in hc or row["source"] not in hc[key][1]:
                    raise ValueError("Accepted ledger identity/source does not match the core HC projection")
                assertion_id = hc[key][0]
                covered.add(key)
                group_count += 1
                represented_rows += row["source_record_count"]
                writers["source_records"].write(dict(
                    id=stable_id("record", ledger_hash, row["file_id"], row["csv_record"]),
                    assertion_id=assertion_id, source_release_id=release(row["source"]),
                    source=row["source"], record_kind="query_csv", source_path=row["path"],
                    source_sha256=row["sha256"], csv_record=row["csv_record"], end_line=row["end_line"],
                    source_comp_id=row["source_comp_id"], query_name=row["query_name"],
                    matched_name=row["matched_name"], matching=row["matching"], reference=row["reference"],
                    original_evidence_label=row["evidence"], import_status="accepted",
                    source_record_count=row["source_record_count"], selection_policy=POLICY))
            if len(covered) != len(hc) or group_count != expected_groups:
                raise ValueError("Missing HC provenance coverage")
            accepted = provenance.execute("SELECT count(*) FROM records WHERE status='accepted'").fetchone()[0]
            if represented_rows != accepted:
                raise ValueError("Accepted ledger rows were not fully accounted for")
            manifest["ledger_audit"] = dict(accepted_rows=accepted, representative_records=group_count,
                represented_rows=represented_rows, covered_hc=len(covered),
                quarantined_rows=provenance.execute("SELECT count(*) FROM records WHERE status='quarantined'").fetchone()[0])

            for row in rows(core, "compound_target"):
                assertion_id = row["id"]
                record_id = stable_id("aggregate", source_hash, assertion_id)
                writers["ct_assertions"].write(dict(id=assertion_id, relation_id=assertion_id,
                    subject_id=row["compound_id"], object_id=row["target_id"], predicate="HAS_TARGET_ASSOCIATION",
                    review_status="source_imported", scientific_review_status="not_reviewed"))
                locator = json.dumps([row.get(k) for k in ("compound_id", "target_id", "source", "activity_type")], ensure_ascii=False)
                writers["source_records"].write(dict(id=record_id, assertion_id=assertion_id,
                    source_release_id=release(row.get("source")), source=row.get("source"),
                    record_kind="source_aggregate", source_path="configured-source:tcmdb.sqlite#compound_target",
                    source_sha256=source_hash, primary_key_json=locator, reference=row.get("reference"),
                    import_status="source_imported", source_record_count=1,
                    selection_policy="one existing composite-key CT row; underlying assays not reconstructed"))
                fields = {k: row.get(k) for k in ("activity_type", "activity_relation", "activity_value", "activity_unit", "standard_value_nM", "pchembl_value")}
                writers["observations"].write(dict(id=stable_id("observation", assertion_id), assertion_id=assertion_id,
                    record_id=record_id, measurement_granularity="source_aggregate", **fields))
        manifest["files"] = {kind: writer.finish() for kind, writer in writers.items()}
        if file_hash(source) != source_hash or file_hash(ledger) != ledger_hash:
            raise ValueError("Original source changed while building evidence")
        (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest
    finally:
        for writer in writers.values():
            writer.stream.close()


def load(bundle):
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    if manifest["format"] != FORMAT or set(manifest["files"]) != set(DATASETS):
        raise ValueError("Unsupported/incomplete evidence bundle")
    for kind, info in manifest["files"].items():
        if info["name"] != kind + ".jsonl" or file_hash(bundle / info["name"]) != info["sha256"]:
            raise ValueError("Evidence bundle content hash mismatch: " + kind)
    return manifest
