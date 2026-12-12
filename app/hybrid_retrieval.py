"""Bounded local retrieval from a pinned, approved Neo4j text release."""
from app.settings import env_flag
import re
from collections import defaultdict
from typing import Annotated, Literal

from neo4j import unit_of_work
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StringConstraints, model_validator

from app import graph, observability, retrieval_graph_context
from app.guards import inspect_input
from app.read_context import resolve
from app.text_indexes import FULLTEXT, VECTOR, validate_cosine_vector
from app.text_release import EntityId, resolve_text, text_chunk_budget
from app.text_rerank import MAX_CANDIDATES, RerankUnavailable, Reranker, configured_reranker

DocKind = Literal["book_json", "book_markdown", "pubmed_abstract", "pdf_article"]
TextId = Annotated[str, StringConstraints(pattern=r"^text-[0-9a-f]{32}$")]
EXACT_SCOPE_LIMIT = 200
MAX_POOL = 512
RRF_K = 60


class RetrievalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    text_release_id: TextId | None = None
    entity_ids: list[EntityId] = Field(default_factory=list, max_length=8)
    doc_kinds: list[DocKind] = Field(default_factory=list, max_length=4)
    limit: int = Field(default=6, ge=1, le=20)
    mode: Literal["lexical", "vector", "hybrid"] = "lexical"
    model_revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)] | None = None
    query_vector: list[StrictFloat] | None = Field(default=None, min_length=1, max_length=4096)
    rerank: StrictBool = False
    include_graph_context: StrictBool = False

    @model_validator(mode="after")
    def validate_mode(self):
        if self.rerank and self.mode != "hybrid":
            raise ValueError("reranking requires hybrid mode")
        if self.mode == "lexical":
            if self.model_revision is not None or self.query_vector is not None:
                raise ValueError("lexical mode does not accept a vector or model revision")
        else:
            if self.query_vector is None or self.model_revision is None:
                raise ValueError("vector and hybrid modes require a query vector and model revision")
            validate_cosine_vector(self.query_vector)
        return self


class TextPointer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    core: str = Field(pattern=r"^core-[0-9a-f]{24}$")
    release: TextId
    chunk: str = Field(pattern=r"^chunk:[0-9a-f]{32}$")


class QueryEmbedding(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    model_revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    query_vector: list[StrictFloat] = Field(min_length=1, max_length=4096)

    @model_validator(mode="after")
    def validate_vector(self):
        validate_cosine_vector(self.query_vector)
        return self


class RetrievalUnavailable(RuntimeError):
    pass


def enabled() -> bool:
    return env_flag("ETHNOMED_TEXT_RETRIEVAL")


def pin_text_release(core_release_id: str, release_id: str | None = None) -> str | None:
    @unit_of_work(timeout=5)
    def read(tx):
        snapshot = resolve_text(tx, core_release_id, release_id)
        return snapshot["id"] if snapshot else None

    with graph.session() as handle:
        return handle.execute_read(read)


def lexical_query(text: str) -> str:
    terms = []
    for token in re.findall(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+", text):
        if re.fullmatch(r"[\u3400-\u9fff]+", token) and len(token) > 1:
            terms.extend(token[i:i + 2] for i in range(len(token) - 1))
        else:
            terms.append(token)
    return " OR ".join(f'"{term}"' for term in list(dict.fromkeys(terms))[:24])


def fuse(*rankings):
    scores = defaultdict(float)
    for ranking in rankings:
        for rank, identifier in enumerate(dict.fromkeys(ranking), 1):
            scores[identifier] += 1 / (RRF_K + rank)
    return sorted(scores, key=lambda identifier: (-scores[identifier], identifier))


_APPROVED = """MATCH (c:Chunk {release_id:$release})-[:FROM_DOCUMENT]->(d:Document {release_id:$release})
    WHERE c.review_status='approved' AND c.safety_class='research' AND d.review_status='approved'
"""
_SCOPED = _APPROVED + """AND (size($kinds)=0 OR d.doc_kind IN $kinds)
    AND (size($entities)=0 OR EXISTS {
        MATCH (c)-[:MENTIONS {link_method:'manual_review'}]->(e {release_id:$core})
        WHERE e.id IN $entities
    })
    RETURN c.id AS id,c.content_hash AS hash LIMIT $bound"""
_CITATIONS = _APPROVED + """AND c.id IN $ids
    RETURN c.id AS chunk_id,d.title AS title,left(c.text,640) AS text,
        size(c.text)>640 AS excerpt_truncated,c.locator AS locator,c.source_name AS source,
        d.doc_kind AS doc_kind,d.source_url AS source_url,c.content_hash AS content_hash,
        [(c)-[:MENTIONS {link_method:'manual_review'}]->(e {release_id:$core}) | e.id] AS entity_ids"""
_LEXICAL = """CALL db.index.fulltext.queryNodes($index,$terms,{limit:$probe})
    YIELD node,score RETURN node.id AS id,node.release_id AS release,score ORDER BY score DESC,id"""
_DENSE_ROWS = """UNWIND $ids AS chunk_id
    MATCH (e:ChunkEmbedding {release_id:$release,model_revision:$model,chunk_id:chunk_id})
    WHERE e.dimensions=$dimensions AND size(e.embedding)=$dimensions
"""
_DENSE_EXACT = """UNWIND $expected AS row
    MATCH (e:ChunkEmbedding {release_id:$release,model_revision:$model,chunk_id:row.id})
    WHERE e.content_hash=row.hash AND e.dimensions=$dimensions AND size(e.embedding)=$dimensions
    WITH e.chunk_id AS id,vector.similarity.cosine(e.embedding,$vector) AS score
    ORDER BY score DESC,id
    RETURN count(*) AS verified,collect(id)[..$budget] AS ids"""
_ANN = """CALL db.index.vector.queryNodes($index,$probe,$vector)
    YIELD node,score RETURN node.chunk_id AS id,node.release_id AS release,
        node.model_revision AS model,node.content_hash AS hash,score ORDER BY score DESC,id"""


def _citation(row, core, release):
    from app.service import pointer
    ids = sorted(set(row["entity_ids"]))
    return {**row, "id": pointer("x", {"core": core, "release": release, "chunk": row["chunk_id"]}),
            "core_release_id": core, "source_version": release, "identity_level": "not_applicable",
            "entity_ids": ids, "entity_id": ids[0] if ids else "",
            "source_locator": f"{row['source']}:{row['locator']}"}


def _dense(tx, request, params, scope):
    params = {**params, "model": request.model_revision, "vector": request.query_vector,
              "dimensions": len(request.query_vector)}
    budget = request.limit * 4
    if len(scope) <= EXACT_SCOPE_LIMIT:
        ranked = tx.run(_DENSE_EXACT, {**params, "budget": budget,
                        "expected": [{"id": identifier, "hash": digest} for identifier, digest in scope.items()]}).single()
        if ranked["verified"] != len(scope):
            raise RetrievalUnavailable("Scoped embeddings are missing or incompatible with the requested model revision")
        return ranked["ids"], "exact", False
    params["ids"] = list(scope)
    valid = {row["id"]: row["hash"] for row in tx.run(
        _DENSE_ROWS + "RETURN e.chunk_id AS id,e.content_hash AS hash", params)}
    if valid != scope:
        raise RetrievalUnavailable("Scoped embeddings are missing or incompatible with the requested model revision")
    results = list(tx.run(_ANN, {**params, "index": VECTOR, "probe": MAX_POOL}))
    matches = [row["id"] for row in results if row["release"] == params["release"]
               and row["model"] == params["model"] and scope.get(row["id"]) == row["hash"] and row["id"] in scope]
    return matches[:budget], "ann_postfiltered", len(matches) < len(scope)


def search(request: RetrievalRequest, *, context=None, reranker: Reranker | None = None, diagnostics=False) -> dict:
    with observability.span("retrieval.search", "retriever", mode=request.mode) as note:
        result = _search(request, context=context, reranker=reranker, diagnostics=diagnostics)
        note(status=result["status"], strategy=result.get("strategy"), scope_chunks=result.get("scope_chunks", 0),
             citation_count=len(result["items"]))
        return result


def _search(request: RetrievalRequest, *, context=None, reranker: Reranker | None = None, diagnostics=False) -> dict:
    guard = inspect_input(request.query)
    if not guard.allowed:
        return {"items": [], "status": "refused", "reason": guard.category, "detail": guard.response}
    terms = lexical_query(request.query)
    if request.rerank:
        try:
            reranker = reranker or configured_reranker()
        except RerankUnavailable as exc:
            raise RetrievalUnavailable(str(exc)) from None
    candidate_limit = min(MAX_CANDIDATES, request.limit * 3) if request.rerank else request.limit

    @unit_of_work(timeout=10)
    def read(tx):
        pinned, _ = resolve(tx, context)
        core = pinned.core_release_id
        snapshot = resolve_text(tx, core, request.text_release_id)
        if snapshot is None:
            return {"status": "text_release_unavailable", "items": [], "text_retrieval_available": False,
                    "read_context": pinned.dict(), "text_release_id": None, "backend": "neo4j"}
        release = snapshot["id"]
        try:
            scope_limit = text_chunk_budget()
        except ValueError as exc:
            raise RetrievalUnavailable(str(exc)) from None
        params = {"core": core, "release": release, "entities": request.entity_ids,
                  "kinds": request.doc_kinds, "bound": scope_limit + 1}
        approved = list(tx.run(_SCOPED, params))
        if len(approved) > scope_limit:
            raise RetrievalUnavailable("Approved text scope exceeds the current retrieval budget")
        scope = {row["id"]: row["hash"] for row in approved}
        lexical, dense, warnings, dense_strategy = [], [], [], None
        if scope and request.mode != "vector" and terms:
            results = list(tx.run(_LEXICAL, index=FULLTEXT, terms=terms, probe=MAX_POOL + 1))
            lexical = [row["id"] for row in results[:MAX_POOL] if row["release"] == release and row["id"] in scope]
            if len(results) > MAX_POOL:
                warnings.append("lexical_probe_limit")
        if scope and request.mode != "lexical":
            dense, dense_strategy, incomplete = _dense(tx, request, params, scope)
            if incomplete:
                warnings.append("ann_filtered_coverage")
        ranked = (fuse(lexical, dense) if request.mode == "hybrid" else dense if request.mode == "vector" else lexical)
        selected = ranked[:candidate_limit]
        found = {row["chunk_id"]: _citation(row.data(), core, release)
                 for row in tx.run(_CITATIONS, {**params, "ids": selected})} if selected else {}
        return {"status": "ok", "items": [found[identifier] for identifier in selected if identifier in found],
                "strategy": "graph-rrf" if request.mode == "hybrid" else "graph-" + request.mode,
                "backend": "neo4j", "text_retrieval_available": True,
                "read_context": pinned.dict(), "text_release_id": release,
                "scope_chunks": len(scope), "dense_strategy": dense_strategy, "coverage_warnings": warnings,
                **({"candidate_chunk_ids": ranked} if diagnostics else {})}

    with graph.session() as handle:
        result = handle.execute_read(read)
    if request.rerank and result["status"] == "ok":
        try:
            result["items"], result["rerank"] = reranker.rank(request.query, result["items"], request.limit)
        except RerankUnavailable as exc:
            raise RetrievalUnavailable(str(exc)) from None
        if result["rerank"]["status"] == "applied":
            result["strategy"] = "graph-rrf-rerank"
    if request.include_graph_context and result["status"] == "ok":
        result["graph_context"] = retrieval_graph_context.related_records(
            result["items"], request.entity_ids, result["read_context"],
        )
    return result


def lookup(ref: TextPointer) -> dict | None:
    @unit_of_work(timeout=5)
    def read(tx):
        resolve_text(tx, ref.core, ref.release)
        result = tx.run(_CITATIONS, core=ref.core, release=ref.release, ids=[ref.chunk]).single()
        return _citation(result.data(), ref.core, ref.release) if result else None

    with graph.session() as handle:
        return handle.execute_read(read)
