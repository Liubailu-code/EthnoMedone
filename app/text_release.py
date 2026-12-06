"""Explicit local publication of reviewed corpus chunks; no online write API."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from neo4j import unit_of_work
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app import graph
from app.corpus import encode, sha256
from app.corpus_bundle import verify_bundle
from app.read_context import InvalidContext, resolve

SCOPE = "text-corpus"
EntityId = Annotated[str, StringConstraints(pattern=r"^[HCT][0-9]{7}$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
_LABELS = {"H": "Herb", "C": "Compound", "T": "Target"}
_CONSTRAINTS = (
    "CREATE CONSTRAINT text_state_id IF NOT EXISTS FOR (n:TextState) REQUIRE n.id IS UNIQUE",
    "CREATE CONSTRAINT text_document_id IF NOT EXISTS FOR (n:Document) REQUIRE (n.release_id,n.id) IS UNIQUE",
    "CREATE CONSTRAINT text_chunk_id IF NOT EXISTS FOR (n:Chunk) REQUIRE (n.release_id,n.id) IS UNIQUE",
)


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
    approved_chunks: list[ReviewedChunk] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def chunks_are_unique(self):
        ids = [item.chunk_id for item in self.approved_chunks]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate chunk approval")
        return self


_DOCUMENT_FIELDS = ("id", "doc_kind", "title", "source_name", "source_sha256", "locator",
                    "book_name", "drug_key", "ethnic_system", "source_url", "external_id", "doi",
                    "journal", "pub_year", "mesh_terms", "copyright_notice", "license")
_CHUNK_FIELDS = ("id", "document_id", "section_type", "text", "locator", "safety_class",
                 "source_name", "source_sha256", "content_hash", "chunker_version", "heading_path")


def _selected(folder: Path, manifest: dict, key: str, ids: set[str]) -> dict:
    digest = hashlib.sha256()
    rows = {}
    with (folder / f"{key}.jsonl").open("rb") as stream:
        for line in stream:
            digest.update(line)
            row = json.loads(line)
            if row["id"] in ids:
                rows[row["id"]] = row
    if digest.hexdigest() != manifest["files"][key]["sha256"]:
        raise ValueError(f"corpus {key} changed during approval validation")
    return rows


def _projection(row, fields):
    return {**{key: row[key] for key in fields if row.get(key) is not None}, "review_status": "approved"}


def prepare_release(folder: Path, review: CorpusReview) -> dict:
    manifest = verify_bundle(folder)
    if review.bundle_id != manifest["bundle_id"]:
        raise ValueError("review does not match this corpus bundle")
    approvals = {item.chunk_id: item for item in review.approved_chunks}
    chunks = _selected(folder, manifest, "chunks", set(approvals))
    if chunks.keys() != approvals.keys():
        raise ValueError("every approved chunk must exist in the research partition")
    docs = _selected(folder, manifest, "documents", {row["document_id"] for row in chunks.values()})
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
    if len(projection_bytes) > 8 * 1024 * 1024:
        raise ValueError("reviewed text projection exceeds the 8 MiB transaction budget")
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


def publish(folder: Path, review: CorpusReview, *, expected_current: str | None = None) -> dict:
    release = prepare_release(folder, review)
    summary = release_summary(release)
    params = {"id": release["release_id"], "core": review.core_release_id}

    @unit_of_work(timeout=30)
    def write(tx):
        resolve(tx, {"core_release_id": review.core_release_id})
        # Take a write lock before comparing or changing the current text release.
        state = tx.run("""MERGE (s:TextState {id:$core})
            SET s._publish_lock=true REMOVE s._publish_lock
            RETURN s.release_id AS current""", params).single()
        previous = state["current"]
        existing = tx.run("MATCH (s:Snapshot {id:$id}) RETURN properties(s) AS item", params).single()
        if existing:
            stored = existing["item"]
            if (stored["status"], stored["scope"], stored["core_release_id"], stored["projection_sha256"],
                    stored["review_sha256"], stored["review_json"]) != ("published", SCOPE, params["core"],
                    release["projection_sha256"], release["review_sha256"], release["review_json"]):
                raise ValueError("text release collision or altered snapshot")
            _verify_projection(tx, release, params)
            return {**summary, "already_published": True, "current_release_id": previous}
        if previous != expected_current:
            raise ValueError("current text release changed; explicit replacement is required")
        tx.run("""UNWIND $rows AS row CREATE (d:Document)
            SET d=row,d.release_id=$id""", **params, rows=release["documents"]).consume()
        tx.run("""UNWIND $rows AS row MATCH (d:Document {release_id:$id,id:row.document_id})
            CREATE (c:Chunk:PublishedTextChunk)-[:FROM_DOCUMENT]->(d)
            SET c=row,c.release_id=$id""", **params, rows=release["chunks"]).consume()
        for prefix, label in _LABELS.items():
            rows = [row for row in release["mentions"] if row["entity_id"].startswith(prefix)]
            if rows:
                tx.run(f"""UNWIND $rows AS row
                    MATCH (c:Chunk {{release_id:$id,id:row.chunk_id}})
                    MATCH (e:{label} {{release_id:$core,id:row.entity_id}})
                    CREATE (c)-[:MENTIONS {{link_method:'manual_review'}}]->(e)""", **params, rows=rows).consume()
        _verify_projection(tx, release, params)
        snapshot = {**{key: value for key, value in summary.items() if key not in ("release_id", "counts")},
                    "id": params["id"], "scope": SCOPE, "status": "published",
                    "counts_json": encode(summary["counts"]).decode("utf-8"), "review_json": release["review_json"],
                    "published_at": datetime.now(timezone.utc).isoformat()}
        tx.run("""MATCH (state:TextState {id:$core})
            CREATE (s:Snapshot) SET s=$snapshot,state.release_id=$id""", **params, snapshot=snapshot).consume()
        return {**summary, "already_published": False, "current_release_id": params["id"]}

    with graph.session() as handle:
        def ensure_constraints(tx):
            for statement in _CONSTRAINTS:
                tx.run(statement).consume()

        handle.execute_write(ensure_constraints)
        return handle.execute_write(write)


def resolve_text(tx, core_release_id: str, release_id: str | None = None) -> dict | None:
    """Read a compatible text release without altering the three-field ReadContext."""
    row = tx.run("""OPTIONAL MATCH (state:TextState {id:$core}) WITH state
        MATCH (s:Snapshot {id:coalesce($id,state.release_id),scope:'text-corpus',
            status:'published',core_release_id:$core})
        RETURN properties(s) AS item""", id=release_id, core=core_release_id).single()
    if release_id and not row:
        raise InvalidContext("text release is not published for this core")
    if not row:
        return None
    item = row["item"]
    return {key: item[key] for key in ("id", "core_release_id", "bundle_id", "projection_sha256", "counts_json")}
