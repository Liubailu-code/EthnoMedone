"""Read-only source export. Private bundles stay outside the code portfolio."""
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = os.environ.get("ETHNOMED_SOURCE_VERSION", "configured-source-v1")
FORMAT_VERSION = "ethnomedone-core-graph-v1"
DEFAULT_SOURCE = Path(os.environ.get("ETHNOMED_SOURCE", "data/source/tcmdb.sqlite"))
EXPECTED_COUNTS = dict(herbs=4429, compounds=109050, targets=17540,
                       herb_compound=415233, compound_target=92859)
EXPORTS = {
    "herbs": """SELECT herb_id AS id,cn_name AS name,latin_name,pinyin,family,
        family_cn,herb_key FROM herbs ORDER BY herb_id""",
    "compounds": """SELECT compound_id AS id,preferred_name AS name,inchikey,
        evidence_level AS identity_level,source_dbs AS sources,canonical_smiles,
        molecular_formula,molecular_weight FROM compounds ORDER BY compound_id""",
    "targets": """SELECT target_id AS id,preferred_name AS name,gene_symbol,
        uniprot_id,organism,evidence_level AS identity_level FROM targets
        WHERE target_id IN (SELECT target_id FROM compound_target) ORDER BY target_id""",
    "herb_compound": """SELECT herb_id,compound_id,source_dbs AS sources,
        matched_latin,via_synonym,n_sources FROM herb_compound ORDER BY herb_id,compound_id""",
    "compound_target": """SELECT compound_id,target_id,source_db AS source,
        activity_type,activity_relation,activity_value,activity_unit,reference,
        standard_value_nM,pchembl_value FROM compound_target
        ORDER BY compound_id,target_id,source_db,activity_type""",
}


def canonical(row: dict) -> bytes:
    # Neo4j does not store null properties. Use the same representation in audits.
    return (json.dumps({k: v for k, v in row.items() if v is not None},
                       ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("utf-8")


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def add_record_hash(total: int, row: dict) -> int:
    """Order-independent multiset fingerprint, together with count and file SHA256."""
    return (total + int.from_bytes(hashlib.sha256(canonical(row)).digest(), "big")) % (1 << 256)


def relation_id(kind: str, row: dict) -> str:
    keys = ("herb_id", "compound_id") if kind == "herb_compound" else (
        "compound_id", "target_id", "source", "activity_type")
    raw = json.dumps([row.get(k) for k in keys], ensure_ascii=False, separators=(",", ":"))
    return ("hc:" if kind == "herb_compound" else "ct:") + hashlib.sha256(raw.encode()).hexdigest()


@contextmanager
def source_connection(source: Path):
    db = sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def build_bundle(source: Path, output: Path, *, synthetic: bool = False) -> dict:
    source, output = source.resolve(strict=True), output.resolve()
    # Real imports use the explicitly configured source path.
    if not synthetic and source != DEFAULT_SOURCE.resolve():
        raise ValueError("Real imports must use the configured source path")
    if synthetic and source == DEFAULT_SOURCE.resolve():
        raise ValueError("The real source cannot be labelled synthetic")
    if source.is_relative_to(output) or (not synthetic and output.is_relative_to(source.parent)):
        raise ValueError("Output must be separate from the read-only source")
    output.mkdir(parents=True, exist_ok=False)
    source_digest = file_hash(source)
    manifest = {"format": FORMAT_VERSION, "source_version": SOURCE_VERSION if not synthetic else "synthetic-fixture",
                "data_kind": "private-research-core" if not synthetic else "synthetic",
                "source_sha256": source_digest,
                "release_id": "core-" + source_digest[:24],
                "built_at": datetime.now(timezone.utc).isoformat(), "files": {},
                "limitations": ["Core relationship projection; source ledger not yet migrated",
                    "Identity levels are entity matching, not efficacy evidence",
                    "Activity fields are source aggregates, not reconstructed individual experiments"],
                "omitted": ["derived herb_target", "book full text", "clinical herb fields", "unreferenced targets"]}
    with source_connection(source) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Source integrity check failed")
        checks = {
            "hc_missing_herb": "SELECT count(*) FROM herb_compound x LEFT JOIN herbs h ON h.herb_id=x.herb_id WHERE h.herb_id IS NULL",
            "hc_missing_compound": "SELECT count(*) FROM herb_compound x LEFT JOIN compounds c ON c.compound_id=x.compound_id WHERE c.compound_id IS NULL",
            "ct_missing_compound": "SELECT count(*) FROM compound_target x LEFT JOIN compounds c ON c.compound_id=x.compound_id WHERE c.compound_id IS NULL",
            "ct_missing_target": "SELECT count(*) FROM compound_target x LEFT JOIN targets t ON t.target_id=x.target_id WHERE t.target_id IS NULL",
        }
        manifest["orphan_checks"] = {key: db.execute(sql).fetchone()[0] for key, sql in checks.items()}
        if any(manifest["orphan_checks"].values()):
            raise ValueError("Orphan relationships in source")
        for kind, sql in EXPORTS.items():
            path, count, seen, fingerprint = output / (kind + ".jsonl"), 0, set(), 0
            with path.open("wb") as stream:
                for raw in db.execute(sql):
                    row = dict(raw)
                    if kind in ("herb_compound", "compound_target"):
                        row["id"] = relation_id(kind, row)
                    if not row["id"] or row["id"] in seen:
                        raise ValueError(f"Missing/duplicate stable ID in {kind}")
                    seen.add(row["id"])
                    stream.write(canonical(row))
                    fingerprint = add_record_hash(fingerprint, row)
                    count += 1
            if not synthetic and count != EXPECTED_COUNTS[kind]:
                raise ValueError(f"Unexpected configured-source {kind}: {count}")
            manifest["files"][kind] = {"name": path.name, "count": count, "sha256": file_hash(path),
                                       "record_hash_sum": f"{fingerprint:064x}"}
        cases = []
        for a, b in (("黄芩", "黄连"), ("甘草", "苦参"), ("金银花", "连翘")):
            ids = [list(db.execute("SELECT herb_id FROM herbs WHERE cn_name=?", (name,))) for name in (a, b)]
            if any(len(items) != 1 for items in ids):
                if synthetic:
                    continue
                raise ValueError("Ambiguous baseline herb identity")
            first, second = ids[0][0][0], ids[1][0][0]
            compounds = [r[0] for r in db.execute("""SELECT a.compound_id FROM herb_compound a
                JOIN herb_compound b ON a.compound_id=b.compound_id
                WHERE a.herb_id=? AND b.herb_id=? ORDER BY a.compound_id""", (first, second))]
            cases.append(dict(first_id=first, second_id=second, names=[a, b], compound_ids=compounds, total=len(compounds)))
        if not synthetic and cases[0]["total"] != 17:
            raise ValueError("Configured-source comparison baseline changed")
        manifest["comparison_cases"] = cases
    if file_hash(source) != source_digest:
        raise ValueError("Source changed during export; bundle is not publishable")
    # The manifest is the completion marker. An interrupted directory is never imported.
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def load_manifest(bundle: Path) -> dict:
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    if manifest["format"] != FORMAT_VERSION or set(manifest["files"]) != set(EXPORTS):
        raise ValueError("Unsupported or incomplete graph bundle")
    for kind, info in manifest["files"].items():
        if info["name"] != kind + ".jsonl" or file_hash(bundle / info["name"]) != info["sha256"]:
            raise ValueError("Bundle content hash mismatch: " + kind)
    return manifest
