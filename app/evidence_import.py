"""Private evidence writer. Publishes only against its matching frozen core snapshot."""
import logging
import json
import uuid
from datetime import datetime, timezone

from neo4j import unit_of_work

from app import graph
from app.evidence_bundle import DATASETS, load, rows
from app.graph_bundle import add_record_hash

logger = logging.getLogger(__name__)

LABELS = dict(source_releases="SourceRelease", hc_assertions="Assertion", ct_assertions="Assertion",
              source_records="SourceRecord", observations="ActivityObservation")
WRITES = {
    "source_releases": """UNWIND $rows AS row
        MERGE (n:SourceRelease {release_id:$release_id,id:row.id}) SET n += row RETURN count(n) AS count""",
    "source_records": """UNWIND $rows AS row
        MATCH (a:Assertion {release_id:$release_id,id:row.assertion_id})
        MATCH (s:SourceRelease {release_id:$release_id,id:row.source_release_id})
        MERGE (n:SourceRecord {release_id:$release_id,id:row.id}) SET n += row
        MERGE (a)-[:FROM_RECORD]->(n) MERGE (n)-[:IN_RELEASE]->(s) RETURN count(n) AS count""",
    "observations": """UNWIND $rows AS row
        MATCH (a:Assertion {release_id:$release_id,id:row.assertion_id})
        MATCH (r:SourceRecord {release_id:$release_id,id:row.record_id})
        MERGE (n:ActivityObservation {release_id:$release_id,id:row.id}) SET n += row
        MERGE (n)-[:FOR_ASSERTION]->(a) MERGE (n)-[:FROM_RECORD]->(r) RETURN count(n) AS count""",
}
for kind, subject, obj in (("hc_assertions", "Herb", "Compound"), ("ct_assertions", "Compound", "Target")):
    WRITES[kind] = f"""UNWIND $rows AS row
        MATCH (s:{subject} {{release_id:$core_release_id,id:row.subject_id}})
        MATCH (o:{obj} {{release_id:$core_release_id,id:row.object_id}})
        MATCH (v:Snapshot {{id:$release_id}})
        MERGE (n:Assertion {{release_id:$release_id,id:row.id}}) SET n += row
        MERGE (n)-[:SUBJECT]->(s) MERGE (n)-[:OBJECT]->(o)
        MERGE (n)-[:IN_SNAPSHOT]->(v) RETURN count(n) AS count"""

# Every linkage is checked by its endpoints and owning release, as well as counts.
LINK_CHECKS = {
    "subject": ("MATCH (a:Assertion {release_id:$release_id})-[e:SUBJECT]->(b)",
        "b.id<>a.subject_id OR b.release_id<>$core_release_id OR (a.predicate='CONTAINS' AND NOT b:Herb) OR (a.predicate='HAS_TARGET_ASSOCIATION' AND NOT b:Compound)"),
    "object": ("MATCH (a:Assertion {release_id:$release_id})-[e:OBJECT]->(b)",
        "b.id<>a.object_id OR b.release_id<>$core_release_id OR (a.predicate='CONTAINS' AND NOT b:Compound) OR (a.predicate='HAS_TARGET_ASSOCIATION' AND NOT b:Target)"),
    "in_snapshot": ("MATCH (a:Assertion {release_id:$release_id})-[e:IN_SNAPSHOT]->(b)", "b.id<>$release_id OR NOT b:Snapshot"),
    "assertion_record": ("MATCH (a:Assertion {release_id:$release_id})-[e:FROM_RECORD]->(b)", "b.assertion_id<>a.id OR b.release_id<>$release_id OR NOT b:SourceRecord"),
    "source_release": ("MATCH (a:SourceRecord {release_id:$release_id})-[e:IN_RELEASE]->(b)", "b.id<>a.source_release_id OR b.release_id<>$release_id OR NOT b:SourceRelease"),
    "observation_assertion": ("MATCH (a:ActivityObservation {release_id:$release_id})-[e:FOR_ASSERTION]->(b)", "b.id<>a.assertion_id OR b.release_id<>$release_id OR NOT b:Assertion"),
    "observation_record": ("MATCH (a:ActivityObservation {release_id:$release_id})-[e:FROM_RECORD]->(b)", "b.id<>a.record_id OR b.release_id<>$release_id OR NOT b:SourceRecord"),
}


def audit(tx, manifest):
    params = dict(release_id=manifest["release_id"], core_release_id=manifest["core_release_id"])
    datasets = {}
    for kind in DATASETS:
        extra = ",predicate:'CONTAINS'" if kind == "hc_assertions" else ",predicate:'HAS_TARGET_ASSOCIATION'" if kind == "ct_assertions" else ""
        statement = f"MATCH (n:{LABELS[kind]} {{release_id:$release_id{extra}}}) RETURN properties(n) AS row"
        count = fingerprint = 0
        for record in tx.run(statement, params):
            row = dict(record["row"])
            row.pop("release_id")
            fingerprint = add_record_hash(fingerprint, row)
            count += 1
        expected = manifest["files"][kind]
        datasets[kind] = dict(count=count, record_hash_sum=f"{fingerprint:064x}",
            passed=count == expected["count"] and f"{fingerprint:064x}" == expected["record_hash_sum"])
    counts = {key: info["count"] for key, info in manifest["files"].items()}
    assertions = counts["hc_assertions"] + counts["ct_assertions"]
    expected_links = dict(subject=assertions, object=assertions, in_snapshot=assertions,
        assertion_record=counts["source_records"], source_release=counts["source_records"],
        observation_assertion=counts["observations"], observation_record=counts["observations"])
    links = {}
    for name, (match, invalid) in LINK_CHECKS.items():
        invalid = "b.id IS NULL OR " + invalid
        if name != "in_snapshot":
            invalid = "b.release_id IS NULL OR " + invalid
        result = tx.run(match + " RETURN count(e) AS count,sum(CASE WHEN " + invalid + " THEN 1 ELSE 0 END) AS invalid", params).single()
        links[name] = dict(result)
        links[name]["passed"] = result["count"] == expected_links[name] and result["invalid"] == 0
    # Require every assertion to have provenance, not just the expected total number of links.
    uncovered = tx.run("""MATCH (a:Assertion {release_id:$release_id})
        WHERE NOT (a)-[:FROM_RECORD]->(:SourceRecord {release_id:$release_id}) RETURN count(a) AS count""", params).single()["count"]
    return dict(release_id=manifest["release_id"], core_release_id=manifest["core_release_id"],
                datasets=datasets, links=links, assertions_without_records=uncovered,
                passed=uncovered == 0 and all(i["passed"] for i in [*datasets.values(), *links.values()]))


def import_bundle(bundle, *, publish=False, audit_only=False, batch_size=1000):
    manifest = load(bundle)
    if not 1 <= batch_size <= 5000:
        raise ValueError("Invalid batch size")
    params = dict(release_id=manifest["release_id"], core_release_id=manifest["core_release_id"])
    with graph.session() as handle:
        if audit_only:
            return handle.execute_read(unit_of_work(timeout=300)(audit), manifest)
        for label in sorted(set(LABELS.values()) | {"EvidenceState"}):
            ddl = ("CREATE CONSTRAINT evidence_state_id IF NOT EXISTS FOR (n:EvidenceState) REQUIRE n.id IS UNIQUE" if label == "EvidenceState" else
                   f"CREATE CONSTRAINT {label.lower()}_release_id IF NOT EXISTS FOR (n:{label}) REQUIRE (n.release_id,n.id) IS UNIQUE")
            handle.execute_write(lambda tx, q: tx.run(q).consume(), ddl)
            if label != "EvidenceState":
                # Release-only audits must also find small staging versions efficiently.
                handle.execute_write(lambda tx, q: tx.run(q).consume(),
                    f"CREATE INDEX {label.lower()}_release IF NOT EXISTS FOR (n:{label}) ON (n.release_id)")
        handle.run("CALL db.awaitIndexes(120)").consume()
        token = uuid.uuid4().hex

        def acquire(tx):
            core = tx.run("MATCH (s:Snapshot {id:$core_release_id,status:'published'}) RETURN s.source_sha256 AS hash", params).single()
            if not core or core["hash"] != manifest["source_sha256"]:
                raise ValueError("Matching published core snapshot is required")
            state = tx.run("MERGE (s:Snapshot {id:$release_id}) ON CREATE SET s.status='building' SET s._mutex=true RETURN properties(s) AS item", params).single()["item"]
            if state.get("writer_token"):
                raise ValueError("Evidence has an active/interrupted writer")
            if state.get("status") == "published":
                tx.run("MATCH (s:Snapshot {id:$release_id}) REMOVE s._mutex", params).consume()
                return False
            tx.run("""MATCH (s:Snapshot {id:$release_id}) SET s.status='building',s.scope='source-evidence',
                s.writer_token=$token,s.core_release_id=$core_release_id,s.policy=$policy,
                s.ledger_sha256=$ledger_hash,s.source_sha256=$source_hash REMOVE s._mutex""",
                {**params, "token": token, "policy": manifest["policy"], "ledger_hash": manifest["ledger_sha256"], "source_hash": manifest["source_sha256"]}).consume()
            return True

        acquired = handle.execute_write(unit_of_work(timeout=15)(acquire))
        try:
            if acquired:
                @unit_of_work(timeout=60)
                def write(tx, kind, batch):
                    owner = tx.run("MATCH (s:Snapshot {id:$release_id,status:'building',writer_token:$token}) RETURN s.id", {**params, "token": token}).single()
                    if not owner:
                        raise ValueError("Evidence writer lost ownership")
                    n = tx.run(WRITES[kind], {**params, "rows": batch}).single()["count"]
                    if n != len(batch):
                        raise ValueError("Unresolved evidence endpoints")
                for kind in DATASETS:
                    batch, done = [], 0
                    for row in rows(bundle, kind):
                        batch.append(row)
                        if len(batch) == batch_size:
                            handle.execute_write(write, kind, batch)
                            done += len(batch)
                            batch = []
                            if done % 100000 == 0:
                                logger.info("import_progress", extra={"fields": {"kind": kind, "rows": done}})
                    if batch:
                        handle.execute_write(write, kind, batch)
                    logger.info("import_completed", extra={"fields": {"kind": kind, "rows": manifest["files"][kind]["count"]}})

            @unit_of_work(timeout=300)
            def finish(tx):
                report = audit(tx, manifest)
                if not report["passed"]:
                    raise ValueError("Evidence audit failed; published pointer unchanged")
                if acquired:
                    tx.run("""MATCH (s:Snapshot {id:$release_id,writer_token:$token})
                        SET s.status=$status,s.validated_at=$now,s.counts_json=$counts REMOVE s.writer_token""",
                        {**params, "token": token, "status": "published" if publish else "ready",
                         "now": datetime.now(timezone.utc).isoformat(), "counts": json.dumps({k: i["count"] for k, i in manifest["files"].items()})}).consume()
                if publish:
                    tx.run("MERGE (s:EvidenceState {id:$core_release_id}) SET s.release_id=$release_id", params).consume()
                return {**report, "published": publish, "already_imported": not acquired}
            return handle.execute_write(finish)
        finally:
            if acquired:
                handle.execute_write(lambda tx: tx.run("MATCH (s:Snapshot {id:$release_id,writer_token:$token}) REMOVE s.writer_token", {**params, "token": token}).consume())
