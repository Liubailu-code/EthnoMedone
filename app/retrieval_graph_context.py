"""Separate, ledger-backed one-hop context for final text search hits."""

from collections import defaultdict

from neo4j import unit_of_work

from app import evidence, graph

MAX_SEEDS = 8
PER_SEED = 3
MAX_RELATIONS = 12
LIMITATION = "Related graph records do not establish what the text claims, a causal mechanism, or clinical efficacy."

_INCIDENT = """UNWIND $seed_ids AS seed_id
    CALL (seed_id) {
        CALL (seed_id) {
            MATCH (seed:Herb {release_id:$core,id:seed_id}) RETURN seed
            UNION ALL
            MATCH (seed:Compound {release_id:$core,id:seed_id}) RETURN seed
            UNION ALL
            MATCH (seed:Target {release_id:$core,id:seed_id}) RETURN seed
        }
        MATCH (seed)-[r:CONTAINS|HAS_TARGET_ASSOCIATION {release_id:$core}]-
            (neighbor {release_id:$core})
        RETURN r.id AS relation_id,type(r) AS predicate,startNode(r).id AS subject_id,endNode(r).id AS object_id
        ORDER BY relation_id LIMIT $probe
    }
    RETURN seed_id,relation_id,predicate,subject_id,object_id
    ORDER BY seed_id,relation_id"""


def related_records(items, entity_ids, context) -> dict:
    from app.service import pointer

    # Seed order follows final text rank. Entity filtering must not expand co-mentions.
    allowed = set(entity_ids)
    hits = defaultdict(list)
    for item in items:
        for entity in item["entity_ids"]:
            if not allowed or entity in allowed:
                hits[entity].append(item["chunk_id"])
    seeds = list(hits)[:MAX_SEEDS]
    ledger = context["evidence_release_id"]
    core = context["core_release_id"]
    result = {"status": "ok", "evidence_release_id": ledger, "seed_entity_ids": seeds,
              "relations": [], "truncated": len(hits) > len(seeds), "limitation": LIMITATION}
    if not seeds or not ledger:
        return {**result, "status": "no_seeds" if not seeds else "evidence_release_unavailable"}

    @unit_of_work(timeout=5)
    def read(tx):
        by_seed = defaultdict(list)
        for row in tx.run(_INCIDENT, seed_ids=seeds, core=core, probe=PER_SEED + 1):
            by_seed[row["seed_id"]].append(row.data())
        # Round-robin keeps the first seed from using the whole relation budget.
        edges = {}
        edge_seeds = defaultdict(list)
        for rank in range(PER_SEED):
            for seed in seeds:
                if rank < len(by_seed[seed]):
                    row = by_seed[seed][rank]
                    identifier = row["relation_id"]
                    edges.setdefault(identifier, row)
                    edge_seeds[identifier].append(seed)
        if not edges:
            return {**result, "status": "no_records"}
        records = {row["rid"]: row for row in evidence.representative_records(
            tx, edges, core_release_id=core, evidence_release_id=ledger,
        )}
        relations = []
        for identifier, edge in edges.items():
            row = records.get(identifier)
            if not row or any(row[key] != edge[key] for key in ("subject_id", "object_id")):
                continue
            if row["assertion"]["predicate"] != edge["predicate"]:
                continue
            record = row["record"]
            matched = edge_seeds[identifier]
            relations.append({
                "relation_id": identifier, "predicate": edge["predicate"],
                "subject_id": edge["subject_id"], "object_id": edge["object_id"],
                "matched_entity_ids": matched,
                "text_chunk_ids": list(dict.fromkeys(chunk for seed in matched for chunk in hits[seed])),
                "source_record_id": record["id"],
                "evidence_id": pointer("g", {"release": ledger, "record": record["id"]}),
            })
        return {**result, "status": "ok" if relations else "no_records", "relations": relations[:MAX_RELATIONS],
                "truncated": (result["truncated"] or len(relations) > MAX_RELATIONS
                              or any(len(rows) > PER_SEED for rows in by_seed.values()))}

    with graph.session() as handle:
        return handle.execute_read(read)
