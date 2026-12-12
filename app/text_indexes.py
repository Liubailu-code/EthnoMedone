"""Administrator-only index setup and immutable embedding import."""
import json
import math
import struct
from itertools import zip_longest
from pathlib import Path
from typing import Annotated

from neo4j import unit_of_work
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StringConstraints, model_validator

from app import graph
from app.corpus import encode, sha256
from app.text_release import DEFAULT_TEXT_CHUNKS, MAX_TEXT_CHUNKS, resolve_text, text_chunk_budget

FULLTEXT = "published_text_fulltext_v1"
VECTOR = "published_text_vector_v1"
_INDEXES = {FULLTEXT: ("FULLTEXT", "PublishedTextChunk", "text"),
            VECTOR: ("VECTOR", "ChunkEmbedding", "embedding")}
_DDL = (
    "CREATE CONSTRAINT chunk_embedding_id IF NOT EXISTS FOR (e:ChunkEmbedding) "
    "REQUIRE (e.release_id,e.model_revision,e.chunk_id) IS UNIQUE",
    "CREATE FULLTEXT INDEX published_text_fulltext_v1 IF NOT EXISTS "
    "FOR (c:PublishedTextChunk) ON EACH [c.text] "
    "OPTIONS {indexConfig:{`fulltext.analyzer`:'cjk',`fulltext.eventually_consistent`:false}}",
    "CREATE VECTOR INDEX published_text_vector_v1 IF NOT EXISTS "
    "FOR (e:ChunkEmbedding) ON (e.embedding) OPTIONS {indexConfig:{`vector.similarity_function`:'cosine'}}",
)
_ROWS = """MATCH (c:Chunk {release_id:$id})
    WHERE c.review_status='approved' AND c.safety_class='research'
    RETURN c.id AS id,c.content_hash AS hash ORDER BY id"""


class EmbeddingRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunk_id: str = Field(pattern=r"^chunk:[0-9a-f]{32}$")
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    vector: list[StrictFloat] = Field(min_length=1, max_length=4096)


class EmbeddingBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text_release_id: str = Field(pattern=r"^text-[0-9a-f]{32}$")
    model_revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    dimensions: int = Field(ge=1, le=4096, strict=True)
    rows: list[EmbeddingRow] = Field(min_length=1, max_length=MAX_TEXT_CHUNKS)

    @model_validator(mode="after")
    def check_vectors(self):
        if len(self.rows) * self.dimensions > MAX_TEXT_CHUNKS * 512:
            raise ValueError("embedding bundle exceeds the coordinate budget")
        if len({row.chunk_id for row in self.rows}) != len(self.rows):
            raise ValueError("duplicate embedding chunk ID")
        for row in self.rows:
            if len(row.vector) != self.dimensions:
                raise ValueError("embedding dimension mismatch")
            validate_cosine_vector(row.vector)
        return self


def validate_cosine_vector(vector: list[float]) -> None:
    if not all(map(math.isfinite, vector)):
        raise ValueError("embedding has non-finite values")
    # Lucene's cosine index operates on float32 coordinates.
    try:
        values = [struct.unpack("f", struct.pack("f", value))[0] for value in vector]
    except OverflowError:
        raise ValueError("embedding value exceeds float32 range") from None
    norm = math.hypot(*values)
    if norm == 0 or norm > 3.4028234663852886e38:
        raise ValueError("embedding must have a positive finite float32 norm")


def load_embeddings(path: Path) -> EmbeddingBundle:
    budget = 40 if text_chunk_budget() == DEFAULT_TEXT_CHUNKS else 128
    with path.open("rb") as stream:
        payload = stream.read(budget * 1024 * 1024 + 1)
    if len(payload) > budget * 1024 * 1024:
        raise ValueError(f"embedding file exceeds the {budget} MiB input budget")
    return EmbeddingBundle.model_validate_json(payload)


def index_status(tx):
    rows = {row["name"]: row.data() for row in tx.run("""SHOW INDEXES
        YIELD name,type,state,labelsOrTypes,properties,options
        WHERE name IN $names RETURN name,type,state,labelsOrTypes,properties,options""", names=list(_INDEXES))}
    for name, (kind, label, prop) in _INDEXES.items():
        row = rows.get(name)
        if not row or (row["type"], row["labelsOrTypes"], row["properties"]) != (kind, [label], [prop]):
            raise ValueError(f"missing or incompatible text index: {name}")
        config = row["options"]["indexConfig"]
        if (name == FULLTEXT and (config.get("fulltext.analyzer") != "cjk" or config.get("fulltext.eventually_consistent"))
                or name == VECTOR and (str(config.get("vector.similarity_function")).casefold() != "cosine"
                                       or "vector.dimensions" in config)):
            raise ValueError(f"incompatible text index settings: {name}")
    return {name: rows[name]["state"] for name in _INDEXES}


def ensure_indexes() -> dict:
    def schema(tx):
        for statement in _DDL:
            tx.run(statement).consume()

    def wait(tx):
        for name in _INDEXES:
            tx.run("CALL db.awaitIndex($name, 30)", name=name).consume()
        return index_status(tx)

    with graph.session() as handle:
        handle.execute_write(schema)
        states = handle.execute_read(unit_of_work(timeout=65)(wait))
    if set(states.values()) != {"ONLINE"}:
        raise ValueError("text indexes are not online")
    return states


def _approved_release(tx, core, release_id):
    snapshot = resolve_text(tx, core, release_id)
    rows = [row.data() for row in tx.run(_ROWS, id=release_id)]
    if len(rows) != json.loads(snapshot["counts_json"])["chunks"] or not rows:
        raise ValueError("approved chunk count differs from the published text snapshot")
    return rows


def prepare_fulltext(core_release_id: str, text_release_id: str) -> dict:
    """Backfill the index label for a release published before index support."""
    @unit_of_work(timeout=15)
    def write(tx):
        rows = _approved_release(tx, core_release_id, text_release_id)
        tagged = tx.run("""UNWIND $ids AS id MATCH (c:Chunk {release_id:$release,id:id})
            WHERE c.review_status='approved' AND c.safety_class='research'
            SET c:PublishedTextChunk RETURN count(c) AS total""",
            release=text_release_id, ids=[row["id"] for row in rows]).single()["total"]
        if tagged != len(rows):
            raise ValueError("full-text labels did not reconcile with the approved release")
        return tagged

    with graph.session() as handle:
        count = handle.execute_write(write)
    return {"text_release_id": text_release_id, "indexed_chunks": count}


def import_embeddings(core_release_id: str, bundle: EmbeddingBundle) -> dict:
    if len(bundle.rows) > text_chunk_budget():
        raise ValueError("embedding rows exceed the configured text release budget")
    incoming = sorted(bundle.rows, key=lambda row: row.chunk_id)
    rows = [{"chunk_id": row.chunk_id, "content_hash": row.content_hash, "embedding": row.vector,
             "embedding_sha256": sha256(encode(row.vector)), "dimensions": bundle.dimensions} for row in incoming]
    params = {"id": bundle.text_release_id, "model": bundle.model_revision}

    @unit_of_work(timeout=60)
    def write(tx):
        approved = _approved_release(tx, core_release_id, bundle.text_release_id)
        if approved != [{"id": row.chunk_id, "hash": row.content_hash} for row in incoming]:
            raise ValueError("embedding IDs and content hashes must match the complete approved release")
        batch_size = min(250, 65_536 // bundle.dimensions)
        for start in range(0, len(rows), batch_size):
            tx.run("""UNWIND $rows AS row
                MERGE (e:ChunkEmbedding {release_id:$id,model_revision:$model,chunk_id:row.chunk_id})
                ON CREATE SET e += row""", **params, rows=rows[start:start + batch_size]).consume()
        actual = tx.run("""MATCH (e:ChunkEmbedding {release_id:$id,model_revision:$model})
            RETURN properties(e) AS item ORDER BY e.chunk_id""", params)
        for record, row in zip_longest(actual, rows):
            if record is None or row is None or record["item"] != {
                **row, "release_id": params["id"], "model_revision": params["model"]
            }:
                raise ValueError("embedding revision already exists with different content")

    with graph.session() as handle:
        states = handle.execute_read(index_status)
        if states[VECTOR] != "ONLINE":
            raise ValueError("vector index is not online; initialize indexes before import")
        handle.execute_write(write)
    return {"text_release_id": bundle.text_release_id, "model_revision": bundle.model_revision,
            "dimensions": bundle.dimensions, "embeddings": len(rows)}
