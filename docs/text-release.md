# Reviewed text releases

The local publisher installs a reviewed subset of a verified staging bundle into Neo4j. It does not modify the core relation projection, infer entity links, or make text available to the web client or agent.

1. Start from a verified bundle. Review the source location, rights to use the selected content, safety classification, and entity IDs for each selected chunk. Use the current published core ID, not an old ID from a different dataset. Never include entries from `restricted_chunks.jsonl`.
2. Put the decision file in the ignored staging directory. Its JSON shape is:

```json
{
  "bundle_id": "corpus:<32 hex characters from the staging manifest>",
  "core_release_id": "core-<24 hex characters from the published core>",
  "reviewer": "Local reviewer identifier",
  "approved_chunks": [
    {
      "chunk_id": "chunk:<32 hex characters from chunks.jsonl>",
      "content_hash": "<64 hex characters from the same row>",
      "use_basis": "Documented rights or approved local-use basis",
      "entity_ids": ["H0000001"]
    }
  ]
}
```

3. Run local verification. It does not connect to Neo4j and does not check whether entity IDs exist.

```bash
python scripts/publish_text_corpus.py data/ingest-staging/corpus-v1 data/ingest-staging/review.json
```

4. From a trusted administrator shell with the intended Neo4j connection configured, append `--publish`. To replace an existing release, also pass `--expected-current text-...` with the observed text release ID. The selected chunks are the **entire** new release for that core, not an append. Historical published versions remain available by explicit ID; re-running an old manifest will not reactivate it.

Publication requires between 1 and 500 chunk approvals, each linked to 1 to 8 distinct structured entities. Each release is limited to an 8 MiB serialized projection. A failed graph write or reconciliation rolls back text data and the current pointer together. Review decisions, hashes, and counts are stored in the release snapshot. This is a trusted operator workflow, not a license-verification service, authentication layer, or approval UI.

## Text indexes

From the same administrator environment, initialize the optional indexes and await `ONLINE`:

```bash
python scripts/index_text_corpus.py initialize
```

New publications are eligible for the synchronous CJK full-text index immediately after commit. For a release published before index support, run `python scripts/index_text_corpus.py backfill-fulltext <core-release-id> <text-release-id>`. The command tags only approved research chunks from that published release.

Import explicitly generated vectors with `python scripts/index_text_corpus.py import-embeddings <core-release-id> <embedding-bundle.json>`. The file must live in local ignored storage and carry the following fields:

```json
{
  "text_release_id": "text-<published release hash>",
  "model_revision": "fixture-v1",
  "dimensions": 3,
  "rows": [
    {
      "chunk_id": "chunk:<printed approved chunk ID>",
      "content_hash": "<hash of the exact indexed text>",
      "vector": [1.0, 0.0, 0.0]
    }
  ]
}
```

Use an explicit provider/model/revision identifier. One import must cover every approved chunk in a release for that model revision; retries are idempotent and changed vectors require a new revision. The shared cosine index supports different dimensions. The command does not generate embeddings, transmit text, or enable retrieval. The two optional indexes do not gate core graph readiness. See the Neo4j 5 [full-text](https://neo4j.com/docs/cypher-manual/5/indexes/search-indexes/full-text-indexes/) and [vector](https://neo4j.com/docs/cypher-manual/5/indexes/search-indexes/vector-indexes/) documentation.

## Local retrieval

Set `ETHNOMED_TEXT_RETRIEVAL=1` only on a trusted local server with a reviewed, indexed release. This enables the retrieval API only; it does not authorize sharing excerpts with a chat provider.

- `GET /api/retrieve?q=...` uses CJK full-text search. Optional repeated `entity_ids` and `doc_kinds` restrict the approved scope; entity IDs refer to reviewed links, with any-of semantics.
- `POST /api/retrieve` accepts a JSON object with `query`, `mode` (`lexical`, `vector`, or `hybrid`), optional `entity_ids`, `doc_kinds`, and `limit`. For `vector` or `hybrid`, supply `query_vector` and the same `model_revision` used for the approved release. The server never calls an embedding provider.
- Pass the `core_release_id`, `evidence_release_id`, and `identity_release_id` query parameters and `text_release_id` (query parameter for GET, body field for POST) to reproduce the same release selection. Old citations can be read back by their returned ID under `/api/evidence/`.

Hybrid mode merges lexical and vector ranks using RRF. Up to 200 eligible chunks are scored exactly by cosine; larger scopes use bounded ANN overfetch followed by release, model, and scope filtering. `coverage_warnings` reports an exhausted lexical probe or incomplete filtered ANN coverage. Missing or mismatched embeddings fail explicitly. Only reviewed source excerpts are returned, capped at 640 characters each. Link results describe textual mentions, not medicinal efficacy or causal mechanisms.

Set `include_graph_context=true` (GET query parameter or POST boolean field) to add separately labeled, one-hop graph context after final ranking. Seeds come only from reviewed entities linked to returned text chunks. When entity filters are provided, unrelated co-mentions are not expanded. At most eight seeds, three incident candidates per seed and twelve unique returned relations are used. Relations must have a matching source record in the same pinned evidence release. Read the representative record at `/api/evidence/{evidence_id}`. An empty result reports `no_seeds`, `no_records`, or `evidence_release_unavailable`; `truncated` marks a reached budget. This ledger context is not proof of what an excerpt claims, and is not sent to the reranker or the Agent.

## Research Agent

Set `ETHNOMED_AGENT_TEXT_SHARING=1` in addition to `ETHNOMED_TEXT_RETRIEVAL=1` only when permitted to send the selected release's excerpts to the configured chat provider. This makes `search_evidence_hybrid` available to `POST /api/research` in `llm` or `auto` mode for questions up to 300 characters. The legacy `/api/ask`, offline research, and MCP tool list are unchanged.

The tool searches the original question against the text release pinned at the start of the run. The model may narrow entity IDs, document types and result count, but cannot provide the query vector or override the release. Up to four excerpts of 400 characters are sent as labeled untrusted data per tool call. Retrieval strategy and coverage warnings are visible in the tool trace.

Without a vector the tool uses lexical search. To use RRF hybrid search, add `"query_embedding": {"model_revision": "...", "query_vector": [...]}` to the `/api/research` request. The vector must represent the original question using the release's embedding model and dimension. The server neither generates that vector nor sends it to the chat provider. Hybrid failure does not switch the text tool to lexical search.

## Reranking and evaluation

For a trusted deployment authorized to share the selected excerpts, configure `ETHNOMED_RERANK_ENABLED=1`, `RERANK_BASE_URL`, `RERANK_MODEL`, and `RERANK_API_KEY`. A hybrid POST to `/api/retrieve` must also specify `"rerank": true`. Requests send the original query and up to 20 approved excerpts, each at most 640 characters. They do not send query vectors, source locations or evidence IDs. Reordering uses validated indices from a [compatible rerank endpoint](https://docs.cohere.com/reference/rerank); provider or contract failures return 503. The Agent and GET retrieval do not request this feature. An optional `RERANK_COST_PER_SEARCH_UNIT_USD` yields an estimate only when the provider reports search units; it is not a spending cap.

Run the frozen-judgment evaluator against a reviewed release:

```bash
python scripts/evaluate_retrieval.py data/ingest-staging/retrieval-plan.json --check-only
python scripts/evaluate_retrieval.py data/ingest-staging/retrieval-plan.json --output reports/retrieval-ablation.json --k 10
```

The plan supplies `dataset_id`, `dataset_kind` (`synthetic-smoke` or `human-reviewed`), the three core/evidence/identity release fields, `text_release_id`, and `cases`. Each case supplies `id`, `query`, reviewed `entity_ids`, `query_embedding` (revision and vector), and a `judgments` mapping from published chunk IDs to relevance grades 0–3. The preflight checks the published releases, approved chunk IDs, core entity IDs, index states, and matching embeddings. It makes no external model calls and prints no excerpts. It checks the core's declared data kind, not whether judgments were truly independent.

For an independent run, set aside the held-out questions before tuning and freeze them with the judgments, release IDs and embedding revision. Have reviewers judge approved excerpts without seeing the arm or rank. Use grade 0 for nonrelevant, 1 for related context only, 2 for directly relevant partial evidence, and 3 for directly relevant evidence sufficient for the retrieval question. Relevance is not clinical evidence strength. Keep the same judgments for every arm. With `--development-plan`, the evaluator rejects exact query overlap after Unicode, case and whitespace normalization; paraphrases still need human review.

The default four local arms are lexical, vector, hybrid RRF, and hybrid RRF with graph constraints. `--allow-external-rerank` adds a separate hybrid-plus-rerank arm and requires the same server-side permission and configuration. Reports include Recall@K, nDCG@10, MRR@K, the fraction of returned top-K items that were judged, p50/p95 evaluation latency, and rerank cost estimates when available. Unjudged chunks count as nonrelevant for ranking metrics; treat recall as recall against the judged set and report judgment coverage. Caller-side embedding cost and infrastructure cost are excluded. A synthetic run verifies the pipeline, not real-corpus retrieval quality or answer accuracy.
