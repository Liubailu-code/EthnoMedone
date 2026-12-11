"""Explicit local publication of reviewed corpus chunks; no online write API."""
import json
from app.settings import env_text
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from neo4j import unit_of_work
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app import graph
from app.corpus import encode, sha256
from app.corpus_bundle import select_bundle_rows, verify_bundle
from app.read_context import InvalidContext, resolve

SCOPE = "text-corpus"
DEFAULT_TEXT_CHUNKS = 500
MAX_TEXT_CHUNKS = 12_000
_MAX_BATCH_BYTES = 1024 * 1024
_MAX_BATCH_ROWS = 250
EntityId = Annotated[str, StringConstraints(pattern=r"^[HCT][0-9]{7}$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
_LABELS = {"H": "Herb", "C": "Compound", "T": "Target"}
_CONSTRAINTS = (
    "CREATE CONSTRAINT text_state_id IF NOT EXISTS FOR (n:TextState) REQUIRE n.id IS UNIQUE",
    "CREATE CONSTRAINT text_document_id IF NOT EXISTS FOR (n:Document) REQUIRE (n.release_id,n.id) IS UNIQUE",
    "CREATE CONSTRAINT text_chunk_id IF NOT EXISTS FOR (n:Chunk) REQUIRE (n.release_id,n.id) IS UNIQUE",
)


def text_chunk_budget() -> int:
    try:
        budget = int(env_text("ETHNOMED_TEXT_MAX_CHUNKS", str(DEFAULT_TEXT_CHUNKS)))
    except ValueError:
        budget = 0
    if not DEFAULT_TEXT_CHUNKS <= budget <= MAX_TEXT_CHUNKS:
        raise ValueError(f"ETHNOMED_TEXT_MAX_CHUNKS must be between {DEFAULT_TEXT_CHUNKS} and {MAX_TEXT_CHUNKS}")
    return budget


class ReviewedChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunk_id: str = Field(pattern=r"^chunk:[0-9a-f]{32}$")
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    use_basis: NonBlank
    entity_ids: list[EntityId] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def links_are_unique(self):
        if len(self.entity_ids) != len(set(self.entity_ids)):
            raise ValueError("duplicate entity link")
        return self


class CorpusReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bundle_id: str = Field(pattern=r"^corpus:[0-9a-f]{32}$")
    core_release_id: str = Field(pattern=r"^core-[0-9a-f]{24}$")
    reviewer: NonBlank
    approved_chunks: list[ReviewedChunk] = Field(min_length=1, max_length=MAX_TEXT_CHUNKS)

    @model_validator(mode="after")
    def chunks_are_unique(self):
        ids = [item.chunk_id for item in self.approved_chunks]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate chunk approval")
        return self


_DOCUMENT_FIELDS = ("id", "doc_kind", "title", "source_name", "source_sha256", "locator",
                    "book_name", "drug_key", "ethnic_system", "source_url", "external_id", "doi",
                    "journal", "pub_year", "mesh_terms", "copyright_notice", "license", "collected_at",
                    "collection_query", "abstract_sha256", "parser_revision", "retraction_status")
_CHUNK_FIELDS = ("id", "document_id", "section_type", "text", "locator", "safety_class",
                 "source_name", "source_sha256", "content_hash", "chunker_version", "heading_path")


def _projection(row, fields):
    return {**{key: row[key] for key in fields if row.get(key) is not None}, "review_status": "approved"}


def prepare_release(folder: Path, review: CorpusReview) -> dict:
    budget = text_chunk_budget()
    if len(review.approved_chunks) > budget:
        raise ValueError("approved chunks exceed the configured text release budget")
    manifest = verify_bundle(folder)
    if review.bundle_id != manifest["bundle_id"]:
        raise ValueError("review does not match this corpus bundle")
    approvals = {item.chunk_id: item for item in review.approved_chunks}
    chunks = select_bundle_rows(folder, manifest, "chunks", set(approvals))
    if chunks.keys() != approvals.keys():
        raise ValueError("every approved chunk must exist in the research partition")
    docs = select_bundle_rows(folder, manifest, "documents", {row["document_id"] for row in chunks.values()})
    if any(doc.get("retraction_status") in {"retracted", "retraction_notice", "expression_of_concern"}
           for doc in docs.values()):
        raise ValueError("review includes a publication flagged by PubMed for retraction or concern")
    locations = {key: _projection(row, _DOCUMENT_FIELDS) for key, row in sorted(docs.items())}
    content, mentions, decisions = [], [], []
    for key, row in sorted(chunks.items()):
        approval = approvals[key]
        if row["safety_class"] != "research" or row["content_hash"] != approval.content_hash:
            raise ValueError("reviewed chunk content or safety class mismatch")
        content.append({**_projection(row, _CHUNK_FIELDS), "use_basis": approval.use_basis})
        links = sorted(approval.entity_ids)
        mentions.extend({"chunk_id": key, "entity_id": entity} for entity in links)
        decisions.append({**approval.model_dump(), "entity_ids": links})
    review_payload = {**review.model_dump(exclude={"approved_chunks"}), "approved_chunks": decisions}
    projection = {"documents": list(locations.values()), "chunks": content, "mentions": mentions}
    projection_bytes = encode(projection)
    max_bytes = (8 if budget == DEFAULT_TEXT_CHUNKS else 64) * 1024 * 1024
    if len(projection_bytes) > max_bytes:
        raise ValueError("reviewed text projection exceeds the configured byte budget")
    digest, review_hash = sha256(projection_bytes), sha256(encode(review_payload))
    release_id = "text-" + sha256(encode([review_hash, digest]))[:32]
    return {**projection, "release_id": release_id, "projection_sha256": digest,
            "review_sha256": review_hash, "review_json": encode(review_payload).decode("utf-8"),
            "core_release_id": review.core_release_id, "bundle_id": review.bundle_id}


def release_summary(release: dict) -> dict:
    counts = {key: len(release[key]) for key in ("documents", "chunks", "mentions")}
    return {**{key: release[key] for key in ("release_id", "core_release_id", "bundle_id",
                                             "projection_sha256", "review_sha256")}, "counts": counts}


def _verify_projection(tx, release, params):
    for label, key in (("Document", "documents"), ("Chunk", "chunks")):
        rows = tx.run(f"MATCH (n:{label} {{release_id:$id}}) RETURN properties(n) AS item ORDER BY n.id", params)
        expected = [{**row, "release_id": params["id"]} for row in release[key]]
        if [row["item"] for row in rows] != expected:
            raise ValueError(f"published {label} projection failed reconciliation")
    docs = tx.run("""MATCH (c:Chunk {release_id:$id})-[r:FROM_DOCUMENT]->(d)
        RETURN c.id AS chunk_id,d.id AS document_id,d.release_id AS release_id, labels(d) AS labels
        ORDER BY chunk_id,document_id""", params)
    expected = [{"chunk_id": row["id"], "document_id": row["document_id"],
                 "release_id": params["id"], "labels": ["Document"]} for row in release["chunks"]]
    if [row.data() for row in docs] != expected:
        raise ValueError("document endpoints failed reconciliation")
    links = tx.run("""MATCH (c:Chunk {release_id:$id})-[r:MENTIONS]->(e)
        RETURN c.id AS chunk_id,e.id AS entity_id,e.release_id AS core,labels(e) AS labels,
            r.link_method AS method ORDER BY chunk_id,entity_id""", params)
    expected = [{**row, "core": params["core"], "labels": [_LABELS[row["entity_id"][0]]],
                 "method": "manual_review"} for row in release["mentions"]]
    if [row.data() for row in links] != expected:
        raise ValueError("entity endpoints failed reconciliation")


def _batches(rows):
    batch, total = [], 0
    for row in rows:
        size = len(encode(row)) + 1
        if size > _MAX_BATCH_BYTES:
            raise ValueError("a projection row exceeds the batch byte budget")
        if batch and (total + size > _MAX_BATCH_BYTES or len(batch) >= _MAX_BATCH_ROWS):
            yield batch
            batch, total = [], 0
        batch.append(row)
        total += size
    if batch:
        yield batch


def publish(folder: Path, review: CorpusReview, *, expected_current: str | None = None) -> dict:
    release = prepare_release(folder, review)
    summary = release_summary(release)
    params = {"id": release["release_id"], "core": review.core_release_id}
    snapshot = {**{key: value for key, value in summary.items() if key not in ("release_id", "counts")},
                "id": params["id"], "scope": SCOPE,
                "counts_json": encode(summary["counts"]).decode("utf-8"), "review_json": release["review_json"]}
    endpoints = {prefix: sorted({row["entity_id"] for row in release["mentions"]
                                 if row["entity_id"].startswith(prefix)}) for prefix in _LABELS}
    operations = [
        ("""UNWIND $rows AS row MERGE (d:Document {release_id:$id,id:row.id})
            ON CREATE SET d += row""", release["documents"]),
        ("""UNWIND $rows AS row MATCH (d:Document {release_id:$id,id:row.document_id})
            MERGE (c:Chunk {release_id:$id,id:row.id}) ON CREATE SET c += row
            MERGE (c)-[:FROM_DOCUMENT]->(d)""", release["chunks"]),
    ]
    for prefix, label in _LABELS.items():
        operations.append((f"""UNWIND $rows AS row
            MATCH (c:Chunk {{release_id:$id,id:row.chunk_id}})
            MATCH (e:{label} {{release_id:$core,id:row.entity_id}})
            MERGE (c)-[:MENTIONS {{link_method:'manual_review'}}]->(e)""",
            [row for row in release["mentions"] if row["entity_id"].startswith(prefix)]))
    batches = [(query, batch) for query, rows in operations for batch in _batches(rows)]

    def lock_current(tx):
        return tx.run("""MERGE (s:TextState {id:$core})
            SET s._publish_lock=true REMOVE s._publish_lock
            RETURN s.release_id AS current""", params).single()["current"]

    def lock_snapshot(tx):
        return tx.run("""MATCH (s:Snapshot {id:$id})
            SET s._publish_lock=true REMOVE s._publish_lock RETURN properties(s) AS item""", params).single()

    def check_state(tx):
        # Always take locks in this order when both are needed.
        previous, existing = lock_current(tx), lock_snapshot(tx)
        status = None
        if existing is not None:
            stored = existing["item"]
            status = stored.get("status")
            if status not in {"building", "published"} or any(stored.get(key) != val for key, val in snapshot.items()):
                raise ValueError("text release collision or altered snapshot")
        if status != "published" and previous != expected_current:
            raise ValueError("current text release changed; explicit replacement is required")
        return previous, status

    def replay(tx, previous):
        _verify_projection(tx, release, params)
        return {**summary, "already_published": True, "current_release_id": previous}

    @unit_of_work(timeout=60)
    def begin(tx):
        resolve(tx, {"core_release_id": review.core_release_id})
        previous, status = check_state(tx)
        if status == "published":
            return replay(tx, previous)
        if status is None:
            for prefix, label in _LABELS.items():
                ids = endpoints[prefix]
                if ids:
                    found = tx.run(f"""UNWIND $ids AS id MATCH (e:{label} {{release_id:$core,id:id}})
                        RETURN count(e) AS total""", core=params["core"], ids=ids).single()["total"]
                    if found != len(ids):
                        raise ValueError("entity endpoints failed reconciliation")
            tx.run("CREATE (s:Snapshot) SET s=$snapshot,s.status='building'", snapshot=snapshot).consume()
        return None

    @unit_of_work(timeout=30)
    def stage(tx, query, rows):
        # An interrupted job can replay the same immutable review without touching public indexes.
        record = tx.run("""MATCH (s:Snapshot {id:$id,scope:'text-corpus'})
            SET s._publish_lock=true REMOVE s._publish_lock RETURN s.status AS status""", params).single()
        if not record or record["status"] not in {"building", "published"}:
            raise ValueError("staged text snapshot is missing or invalid")
        if record["status"] == "building":
            tx.run(query, **params, rows=rows).consume()

    @unit_of_work(timeout=60)
    def finish(tx):
        previous, status = check_state(tx)
        if status == "published":
            return replay(tx, previous)
        if status != "building":
            raise ValueError("staged text snapshot is missing")
        _verify_projection(tx, release, params)
        tx.run("""MATCH (c:Chunk {release_id:$id}) SET c:PublishedTextChunk""", params).consume()
        tx.run("""MATCH (state:TextState {id:$core}), (s:Snapshot {id:$id})
            SET s.status='published',s.published_at=$time,state.release_id=$id""",
            **params, time=datetime.now(timezone.utc).isoformat()).consume()
        return {**summary, "already_published": False, "current_release_id": params["id"]}

    with graph.session() as handle:
        def ensure_constraints(tx):
            for statement in _CONSTRAINTS:
                tx.run(statement).consume()

        handle.execute_write(ensure_constraints)
        existing = handle.execute_write(begin)
        if existing:
            return existing
        for query, rows in batches:
            handle.execute_write(stage, query, rows)
        return handle.execute_write(finish)


def resolve_text(tx, core_release_id: str, release_id: str | None = None) -> dict | None:
    """Read a compatible text release without altering the three-field ReadContext."""
    row = tx.run("""OPTIONAL MATCH (state:TextState {id:$core}) WITH state
        MATCH (s:Snapshot {id:coalesce($id,state.release_id),scope:'text-corpus',
            status:'published',core_release_id:$core})
        RETURN s{.id,.core_release_id,.bundle_id,.projection_sha256,.counts_json} AS item""",
        id=release_id, core=core_release_id).single()
    if release_id and not row:
        raise InvalidContext("text release is not published for this core")
    if not row:
        return None
    return row["item"]
