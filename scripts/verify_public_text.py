"""Small source-backed retrieval benchmark on an isolated copy of the real graph."""

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph, hybrid_retrieval as retrieval, service
from app.config import ROOT
from app.corpus import _chunk, _document, encode, sha256
from app.corpus_bundle import write_bundle
from app.graph_bundle import file_hash
from app.guards import inspect_online_input
from app.text_indexes import EmbeddingBundle, ensure_indexes, import_embeddings
from app.text_release import CorpusReview, publish
from scripts.evaluate_retrieval import score

SOURCE_ROOT = "https://en.wikisource.org/wiki/1911_Encyclop%C3%A6dia_Britannica/"
BOTANICAL_ENTRIES = (
    ("Ginger", "H0004346", "Zingiber officinale", (
        ("opening paragraph, morphology", "Ginger has a rhizome and puts its leaves and blossoms on different stems. "
         "Its flowers are packed into short cone-shaped spikes, and its leaves form two ranks."),
        ("second paragraph, medieval commerce", "In the historical trade account, Italian merchants used three ginger "
         "names. One of them, Micchino, referred to a route by way of Mecca."))),
    ("Fennel", "H0001776", "Foeniculum vulgare", (
        ("opening paragraph, leaves and flowers", "The fennel entry describes fine divisions of the leaves and small "
         "yellow flowers grouped in compound umbels."),
        ("opening paragraph, fruit", "Fennel fruit is flattened from side to side, has five ridges, and carries a "
         "secretory canal beneath each groove."))),
    ("Ginseng", "H0002894", "Panax ginseng", (
        ("first paragraph, collection history", "The historical account of Asian ginseng says that scarcity in Manchuria "
         "led to an imperial ban on gathering it."),
        ("second paragraph, root form", "The same account describes ginseng roots as often forked and the dried material "
         "as rather brittle and translucent."))),
    ("Olive", "H0002806", "Olea europaea", (
        ("opening paragraph, wild leaves", "Wild olive leaves occur in opposite pairs. They are elongated and pointed, "
         "with pale scales on the underside of young leaves."),
        ("opening paragraph, flowers", "The wild olive has small white flowers in clusters arising from the leaf axils "
         "on the previous year's wood."))),
)
CASES = (
    ("ginger-1", "Do ginger flowers and leaves grow on one stem?", "Ginger", 0),
    ("ginger-2", "What formed the cones at the ends of the flowering shoots?", "Ginger", 0),
    ("ginger-3", "Which old Italian spice name refers to transit through Mecca?", "Ginger", 1),
    ("fennel-1", "How many ridges are on a fennel fruit?", "Fennel", 1),
    ("fennel-2", "What is beneath each furrow on the fruit?", "Fennel", 1),
    ("fennel-3", "Find the arrangement and colour of the blossoms.", "Fennel", 0),
    ("ginseng-1", "According to the historical source, why was collection outlawed in Manchuria?", "Ginseng", 0),
    ("ginseng-2", "Does the root sometimes divide into branches?", "Ginseng", 1),
    ("ginseng-3", "Does light pass through pieces of the dried root?", "Ginseng", 1),
    ("olive-1", "How are the leaves on a wild olive shoot positioned relative to each other?", "Olive", 0),
    ("olive-2", "Where do the light-coloured flowers emerge on a wild olive?", "Olive", 1),
    ("olive-3", "Do the flower clusters grow on last season's branches?", "Olive", 1),
)
EXTRA_ENTRIES = (
    ("Garlic", "H0000181", "Allium sativum", (
        ("opening paragraph, bulb", "The garlic bulb has thin papery layers. The spaces next to these layers contain "
         "smaller bulbs called cloves, about ten or twelve according to the entry."),
        ("opening paragraph, flowers", "Garlic bears a rounded flower cluster with pale flowers and small bulbils. "
         "The leaves are flat, narrow and long."))),
    ("Coriander", "H0001125", "Coriandrum sativum", (
        ("opening paragraph, fruit", "The entry distinguishes coriander fruit from seed. The fruit is round and smooth, "
         "and its two halves tend to stay joined."),
        ("opening paragraph, stem and flowers", "The coriander stem stands upright and is hollow. "
         "Its small flowers are pinkish or white and occur in umbels."))),
    ("Flax", "H0002416", "Linum usitatissimum", (
        ("opening paragraph, shoot and leaves", "The cultivated flax described here is an annual. Its stalk branches near "
         "the top, and each branch ends in a bright blue flower."),
        ("opening paragraph, fruit", "The flax boll has five cells. Each cell is split in two, and each of the "
         "ten resulting compartments contains a single seed."))),
)
EXTRA_CASES = (
    ("garlic-1", "Where are garlic's cloves positioned in the bulb?", "Garlic", 0),
    ("garlic-2", "What are the little bulbs inside a head called?", "Garlic", 0),
    ("garlic-3", "Describe the shape of the garlic flower cluster.", "Garlic", 1),
    ("garlic-4", "How narrow or broad are the leaves of Allium sativum?", "Garlic", 1),
    ("coriander-1", "Do both halves of a coriander fruit separate easily?", "Coriander", 0),
    ("coriander-2", "Is the round structure sold as coriander seed actually a seed?", "Coriander", 0),
    ("coriander-3", "Is the erect stem solid or empty inside?", "Coriander", 1),
    ("coriander-4", "Which colours are reported for Coriandrum sativum flowers?", "Coriander", 1),
    ("flax-1", "Where does the flax stalk start dividing into branches?", "Flax", 0),
    ("flax-2", "What colour is the blossom at the end of a cultivated flax shoot?", "Flax", 0),
    ("flax-3", "How many seeds could a complete Linum usitatissimum boll enclose?", "Flax", 1),
    ("flax-4", "How are the inner compartments of the flax fruit subdivided?", "Flax", 1),
)
_MODEL_HASHES = {
    "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    "model.onnx": "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
}
_REVISION = "minilm-l6-v2-1110a243-onnx-mean-normalized"


def embed(folder, texts):
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    if any(file_hash(folder / key) != digest for key, digest in _MODEL_HASHES.items()):
        raise ValueError("the local model or tokenizer does not match the pinned public download")
    tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
    batch = tokenizer.encode_batch(texts)
    mask = np.asarray([entry.attention_mask for entry in batch], dtype=np.int64)
    values = {
        "input_ids": np.asarray([entry.ids for entry in batch], dtype=np.int64),
        "token_type_ids": np.asarray([entry.type_ids for entry in batch], dtype=np.int64),
        "attention_mask": mask,
    }
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    model = ort.InferenceSession(str(folder / "model.onnx"), sess_options=options,
                                 providers=["CPUExecutionProvider"])
    hidden, = model.run(["last_hidden_state"], {x.name: values[x.name] for x in model.get_inputs()})
    pooled = (hidden * mask[..., None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
    norms = np.linalg.norm(pooled, axis=1, keepdims=True)
    if pooled.shape != (len(texts), 384) or not np.all(np.isfinite(norms) & (norms > 0)):
        raise ValueError("unexpected embedding shape or norm")
    return (pooled / norms).tolist()


def prepare(output, context, *, entries=BOTANICAL_ENTRIES):
    all_chunks, groups, entities = {}, [], {}
    for title, entity_id, latin, notes in entries:
        entity = graph.read("herb", context=context, herb_id=entity_id, limit=1)["items"]
        if len(entity) != 1 or not entity[0]["item"].get("latin_name", "").startswith(latin + " "):
            raise ValueError("a botanical entry no longer matches its pinned graph entity")
        entities[title] = entity_id
        doc = _document("book_markdown", f"britannica-1911/{title.lower()}-review-notes.md", sha256(encode(notes)),
                        "derived-annotations-v1", f"1911 Encyclopaedia Britannica: {title} (paraphrased)",
                        source_url=SOURCE_ROOT + title, license="1911 source listed as public domain by Wikisource")
        chunks = [_chunk(doc, "historical_botany_note", f"{latin}. {text}", locator) for locator, text in notes]
        if any(not inspect_online_input(chunk["text"]).allowed for chunk in chunks):
            raise ValueError("a botanical note is outside the local research guard")
        all_chunks.update({(title, i): row for i, row in enumerate(chunks)})
        groups.append([(doc, chunks)])
    manifest = write_bundle(output, groups)
    review = CorpusReview.model_validate({
        "bundle_id": manifest["bundle_id"], "core_release_id": context["core_release_id"],
        "reviewer": "local-development-curation-not-independent",
        "approved_chunks": [{"chunk_id": row["id"], "content_hash": row["content_hash"],
                             "entity_ids": [entities[key[0]]], "use_basis": "Local nonclinical paraphrase of public-domain 1911 source"}
                            for key, row in all_chunks.items()],
    })
    return all_chunks, entities, review


def _baseline_dense(tx, request, params, scope):
    params = {**params, "ids": list(scope), "model": request.model_revision, "vector": request.query_vector,
              "dimensions": len(request.query_vector)}
    valid = {row["id"]: row["hash"] for row in tx.run(
        retrieval._DENSE_ROWS + "RETURN e.chunk_id AS id,e.content_hash AS hash", params)}
    if valid != scope:
        raise retrieval.RetrievalUnavailable("Scoped embeddings are missing or incompatible")
    rows = tx.run(retrieval._DENSE_ROWS + """RETURN e.chunk_id AS id,
        vector.similarity.cosine(e.embedding,$vector) AS score ORDER BY score DESC,id LIMIT $budget""",
        {**params, "budget": request.limit * 4})
    return [row["id"] for row in rows], "exact", False


def _latency_ab(params, context, *, repeats=8):
    samples = {"before": [], "after": []}
    optimized = retrieval._dense
    for request in params:
        for index in range(repeats + 2):
            order = ("before", "after") if index % 2 else ("after", "before")
            compared = {}
            for arm in order:
                with patch.object(retrieval, "_dense", _baseline_dense if arm == "before" else optimized):
                    start = time.perf_counter()
                    compared[arm] = retrieval.search(request, context=context, diagnostics=True)
                    elapsed = (time.perf_counter() - start) * 1000
                if index >= 2:
                    samples[arm].append(elapsed)
            if compared["before"] != compared["after"] or compared["after"].get("dense_strategy") != "exact":
                raise ValueError("exact search A/B changed the result, candidate list or citations")
    timings = {arm: {"p50_ms": statistics.median(values),
                     "p95_ms": sorted(values)[(len(values) * 95 + 99) // 100 - 1]}
               for arm, values in samples.items()}
    return {"timings": timings, "samples_ms": samples, "queries": len(params),
            "samples_per_arm": len(samples["before"]), "equivalent_outputs": True}


def run(output, model_dir, *, extended=False, expected_current=None):
    with service.request_scope() as frozen:
        if service.snapshot_kind() != "private-research-core":
            raise ValueError("the benchmark requires a copy of the real research graph")
        cx = frozen.dict()
    core = cx["core_release_id"]
    if retrieval.pin_text_release(core) != expected_current:
        raise ValueError("current text release did not match the expected state of the disposable copy")
    entries = BOTANICAL_ENTRIES + EXTRA_ENTRIES if extended else BOTANICAL_ENTRIES
    cases = CASES + EXTRA_CASES if extended else CASES
    output.mkdir()
    chunks, entities, review = prepare(output / "bundle", cx, entries=entries)
    ordered = list(chunks.values())
    embeddings = embed(model_dir, [row["text"] for row in ordered] + [case[1] for case in cases])
    ensure_indexes()
    release = publish(output / "bundle", review, expected_current=expected_current)["release_id"]
    import_embeddings(core, EmbeddingBundle.model_validate({
        "text_release_id": release, "model_revision": _REVISION, "dimensions": 384,
        "rows": [{"chunk_id": row["id"], "content_hash": row["content_hash"], "vector": vector}
                 for row, vector in zip(ordered, embeddings[:len(ordered)])],
    }))
    results = {}
    arms = [("lexical", "lexical", False), ("vector", "vector", False), ("hybrid", "hybrid", False),
            ("hybrid_known_entity", "hybrid", True)]
    if extended:
        arms.append(("hybrid_wide_dense_window", "hybrid", False))
    ab = []
    for arm, mode, scoped in arms:
        measured = []
        for (case_id, query, title, index), vector in zip(cases, embeddings[len(ordered):]):
            args = retrieval.RetrievalRequest(
                query=query, text_release_id=release, limit=3, mode=mode,
                entity_ids=[entities[title]] if scoped else [],
                **({"model_revision": _REVISION, "query_vector": vector} if mode != "lexical" else {}),
            )
            if arm == "hybrid_wide_dense_window":
                exact = retrieval._dense
                with patch.object(retrieval, "_dense", lambda tx, request, params, scope:
                                  exact(tx, request.model_copy(update={"limit": 8}), params, scope)):
                    data = retrieval.search(args, context=cx)
            else:
                data = retrieval.search(args, context=cx)
            if arm == "hybrid":
                ab.append(args)
            if data["status"] != "ok" or data["text_release_id"] != release or data["read_context"] != cx:
                raise ValueError("retrieval did not return the pinned versions")
            ids = [item["chunk_id"] for item in data["items"]]
            gold = chunks[(title, index)]["id"]
            for item in data["items"]:
                if service.get_evidence(item["id"]) != item or not item["source_url"].startswith(SOURCE_ROOT):
                    raise ValueError("published citation round-trip or source URL check failed")
            marks = score(ids, {gold: 3}, 3, ndcg_k=3)
            measured.append({"case_id": case_id, "expected_chunk": gold, "retrieved_chunks": ids, **marks,
                             "hit_at_1": bool(ids and ids[0] == gold), "citations_verified": len(ids)})
        results[arm] = {
            "cases": len(measured), "hits_at_1": sum(row["hit_at_1"] for row in measured),
            "hits_at_3": sum(row["recall_at_k"] > 0 for row in measured),
            "citations_verified": sum(row["citations_verified"] for row in measured),
            **{key: statistics.mean(row[key] for row in measured) for key in ("ndcg_at_3", "mrr_at_k")},
            "rows": measured,
        }
    report = {"scope": "small English development set using public historical paraphrases, not independent",
              "documents": len(entries), "chunks": len(chunks), "cases": len(cases),
              "read_context": cx, "text_release": release, "model_revision": _REVISION, "model_files": _MODEL_HASHES,
              "k": 3, "case_sha256": sha256(encode(cases)), "query_or_corpus_sent_to_external_model": False,
              "generation_evaluated": False, "entity_scope_given_by_curator": True, "arms": results}
    if extended:
        report["exact_dense_ab"] = _latency_ab(ab, cx)
    (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--disposable-copy", required=True, action="store_true")
    parser.add_argument("--extended", action="store_true", help="run 24 questions and exact retrieval A/B")
    parser.add_argument("--expected-current", help="use only when replacing an earlier text run in this disposable copy")
    args = parser.parse_args()
    output = args.output.resolve()
    uri = urlsplit(os.getenv("NEO4J_URI", ""))
    if (uri.scheme != "bolt" or uri.hostname != "127.0.0.1" or not uri.port or uri.port in {7687, 17687}
            or uri.username or uri.path or uri.query or uri.fragment):
        parser.error("configure a disposable copy on a non-default loopback port")
    if not output.is_relative_to(ROOT / "runtime") or output.exists() or not output.parent.is_dir():
        parser.error("choose a new directory under runtime/")
    os.environ["ETHNOMED_TEXT_RETRIEVAL"] = "1"
    try:
        report = run(output, args.model, extended=args.extended, expected_current=args.expected_current)
    finally:
        graph.close()
    print(json.dumps({key: {k: v for k, v in value.items() if k != "rows"}
                      for key, value in report["arms"].items()}, indent=2))


if __name__ == "__main__":
    main()
