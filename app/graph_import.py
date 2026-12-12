"""Offline writer, deliberately separate from the online read-only tool registry."""
import logging
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from neo4j import unit_of_work

from app import graph
from app.graph_bundle import EXPORTS, add_record_hash, load_manifest

logger = logging.getLogger(__name__)

LABELS = {"herbs": "Herb", "compounds": "Compound", "targets": "Target"}
RELATIONSHIPS = {"herb_compound": ("Herb", "herb_id", "CONTAINS", "Compound", "compound_id"),
                 "compound_target": ("Compound", "compound_id", "HAS_TARGET_ASSOCIATION", "Target", "target_id")}
CONSTRAINTS = [
    "CREATE CONSTRAINT snapshot_id IF NOT EXISTS FOR (n:Snapshot) REQUIRE n.id IS UNIQUE",
    "CREATE CONSTRAINT graph_state_id IF NOT EXISTS FOR (n:GraphState) REQUIRE n.id IS UNIQUE",
] + [f"CREATE CONSTRAINT {label.lower()}_release_id IF NOT EXISTS FOR (n:{label}) REQUIRE (n.release_id,n.id) IS UNIQUE"
     for label in LABELS.values()] + [
    f"CREATE CONSTRAINT {rel.lower()}_release_id IF NOT EXISTS FOR ()-[r:{rel}]-() REQUIRE (r.release_id,r.id) IS UNIQUE"
    for _, _, rel, _, _ in RELATIONSHIPS.values()]

WRITES = {kind: f"""UNWIND $rows AS row
    MERGE (n:{label} {{release_id:$release_id,id:row.id}}) SET n += row
    RETURN count(n) AS count""" for kind, label in LABELS.items()}
WRITES.update({kind: f"""UNWIND $rows AS row
    MATCH (a:{start} {{release_id:$release_id,id:row.{start_id}}})
    MATCH (b:{end} {{release_id:$release_id,id:row.{end_id}}})
    MERGE (a)-[r:{rel} {{release_id:$release_id,id:row.id}}]->(b) SET r += row
    RETURN count(r) AS count""" for kind, (start, start_id, rel, end, end_id) in RELATIONSHIPS.items()})


def initialize(handle):
    def apply(tx, statement):
        tx.run(statement).consume()
    for statement in CONSTRAINTS:
        handle.execute_write(apply, statement)
    handle.run("CALL db.awaitIndexes(120)").consume()


def _audit(tx, manifest: dict) -> dict:
    release_id, results = manifest["release_id"], {}
    for kind in EXPORTS:
        if kind in LABELS:
            statement = f"MATCH (n:{LABELS[kind]} {{release_id:$release_id}}) RETURN properties(n) AS row"
        else:
            rel = RELATIONSHIPS[kind][2]
            statement = f"MATCH ()-[n:{rel} {{release_id:$release_id}}]->() RETURN properties(n) AS row"
        count, fingerprint = 0, 0
        for record in tx.run(statement, release_id=release_id):
            row = dict(record["row"])
            row.pop("release_id", None)
            fingerprint = add_record_hash(fingerprint, row)
            count += 1
        info = manifest["files"][kind]
        results[kind] = {"count": count, "record_hash_sum": f"{fingerprint:064x}",
                         "passed": count == info["count"] and f"{fingerprint:064x}" == info["record_hash_sum"]}
    for kind, (start, start_id, rel, end, end_id) in RELATIONSHIPS.items():
        bad = tx.run(f"""MATCH (a)-[r:{rel} {{release_id:$release_id}}]->(b)
            WHERE NOT a:{start} OR NOT b:{end} OR a.id<>r.{start_id} OR b.id<>r.{end_id}
                OR a.release_id<>$release_id OR b.release_id<>$release_id
            RETURN count(*) AS count""", release_id=release_id).single()["count"]
        results[kind]["invalid_endpoints"] = bad
        results[kind]["passed"] &= bad == 0
    cases = []
    for case in manifest["comparison_cases"]:
        ids = [r["id"] for r in tx.run(graph.QUERIES["compare"], release_id=release_id,
            first_id=case["first_id"], second_id=case["second_id"])]
        cases.append({"names": case["names"], "expected_total": case["total"], "actual_total": len(ids),
                      "passed": ids == case["compound_ids"]})
    return {"release_id": release_id, "datasets": results, "comparisons": cases,
            "passed": all(r["passed"] for r in results.values()) and all(c["passed"] for c in cases)}


def audit(manifest: dict) -> dict:
    with graph.session() as handle:
        return handle.execute_read(unit_of_work(timeout=180)(_audit), manifest)


def import_bundle(bundle: Path, *, publish: bool = False, batch_size: int = 1000, activate: bool = True) -> dict:
    if not 1 <= batch_size <= 5000:
        raise ValueError("batch_size must be between 1 and 5000")
    manifest = load_manifest(bundle)
    release_id, token = manifest["release_id"], uuid.uuid4().hex
    with graph.session() as handle:
        initialize(handle)

        @unit_of_work(timeout=15)
        def acquire(tx):
            row = tx.run("""MERGE (s:Snapshot {id:$id}) ON CREATE SET s.status='building'
                SET s._mutex=true RETURN properties(s) AS item""", id=release_id).single()["item"]
            if row.get("source_sha256", manifest["source_sha256"]) != manifest["source_sha256"]:
                raise ValueError("Snapshot identity collision")
            if row.get("writer_token"):
                raise ValueError("Snapshot has an active/interrupted writer; inspect before recovering")
            if row["status"] == "published":
                tx.run("MATCH (s:Snapshot {id:$id}) REMOVE s._mutex", id=release_id).consume()
                return False
            tx.run("""MATCH (s:Snapshot {id:$id}) SET s.writer_token=$token,s.status='building',
                s.source_sha256=$hash,s.source_version=$source_version,s.data_kind=$data_kind,
                s.scope='core-projection',s.source_ledger_migrated=false REMOVE s._mutex""",
                id=release_id, token=token, hash=manifest["source_sha256"],
                source_version=manifest["source_version"], data_kind=manifest["data_kind"]).consume()
            return True

        acquired = handle.execute_write(acquire)
        try:
            if acquired:
                @unit_of_work(timeout=60)
                def write(tx, kind, rows):
                    row = tx.run("MATCH (s:Snapshot {id:$id,writer_token:$token,status:'building'}) RETURN s.id AS id",
                                 id=release_id, token=token).single()
                    if not row:
                        raise ValueError("Writer no longer owns snapshot")
                    count = tx.run(WRITES[kind], rows=rows, release_id=release_id).single()["count"]
                    if count != len(rows):
                        raise ValueError("Unresolved endpoints in batch")

                # JSON object ordering must not determine whether endpoints already exist.
                for kind in EXPORTS:
                    info = manifest["files"][kind]
                    rows = []
                    with (bundle / info["name"]).open(encoding="utf-8") as stream:
                        for line in stream:
                            rows.append(json.loads(line))
                            if len(rows) == batch_size:
                                handle.execute_write(write, kind, rows)
                                rows = []
                    if rows:
                        handle.execute_write(write, kind, rows)
                    logger.info("import_completed", extra={"fields": {"kind": kind, "rows": info["count"]}})

            # Revalidation and publication share a transaction, not two separate commands.
            @unit_of_work(timeout=180)
            def finish(tx):
                checked = _audit(tx, manifest)
                if not checked["passed"]:
                    raise ValueError("Graph audit failed; current release is unchanged")
                if acquired:
                    tx.run("""MATCH (s:Snapshot {id:$id,writer_token:$token})
                        SET s.status=$status,s.validated_at=$now,s.counts_json=$counts
                        REMOVE s.writer_token,s._mutex""", id=release_id, token=token,
                        status="published" if publish else "ready",
                        now=datetime.now(timezone.utc).isoformat(),
                        counts=json.dumps({k: i["count"] for k, i in manifest["files"].items()})).consume()
                if publish and activate:
                    tx.run("MERGE (s:GraphState {id:'current'}) SET s.release_id=$id", id=release_id).consume()
                return {**checked, "published": publish, "already_imported": not acquired}

            return handle.execute_write(finish)
        finally:
            if acquired:
                def release(tx):
                    tx.run("MATCH (s:Snapshot {id:$id,writer_token:$token}) REMOVE s.writer_token,s._mutex",
                           id=release_id, token=token).consume()
                handle.execute_write(release)
