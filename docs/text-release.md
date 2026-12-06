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

Publication requires between 1 and 500 chunk approvals, each linked to 1 to 8 distinct structured entities. Each release is limited to an 8 MiB serialized projection. A failed graph write or reconciliation rolls back text data and the current pointer together. Review decisions, hashes, and counts are stored in the release snapshot. This is a trusted operator workflow, not a license-verification service, authentication layer, or approval UI. Full-text/vector indexing and source-withdrawal workflows are separate.
