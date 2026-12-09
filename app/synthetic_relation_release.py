"""Build audited, immutable relation releases over a verified synthetic baseline."""

import json
import shutil
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from app.corpus import encode, sha256, stable_id as candidate_id
from app.evidence_bundle import Writer, load as load_evidence, rows, stable_id
from app.graph_bundle import canonical, file_hash, load_manifest, relation_id

_POLICY = "synthetic fixture only; accepted PDF candidates are not scientific review"


def _write_rows(folder, kind, values):
    writer = Writer(folder, kind)
    try:
        for row in sorted(values, key=lambda row: row["id"]):
            writer.write(row)
        return writer.finish()
    finally:
        writer.stream.close()


def _manifest(folder, manifest):
    (folder / "manifest.json").write_bytes(canonical(manifest))


def build(base: Path, output: Path, accepted: list[dict]) -> dict:
    """Project only accepted supports. Neither the baseline nor the live graph is changed."""
    core = load_manifest(base / "core")
    evidence = load_evidence(base / "evidence")
    identity = json.loads((base / "identity/manifest.json").read_bytes())
    if (any(m.get("data_kind") != "synthetic" or m["source_sha256"] != core["source_sha256"]
            for m in (core, evidence, identity))
            or any(m["core_release_id"] != core["release_id"] for m in (evidence, identity))):
        raise ValueError("matching synthetic baseline bundles are required")
    if len(accepted) > 1000:
        raise ValueError("accepted candidate snapshot exceeds the release budget")
    if identity.get("format") != "ethnomedone-identity-v1" or identity["files"].keys() != {"aliases", "identifiers"}:
        raise ValueError("invalid baseline identity bundle")
    for kind, info in identity["files"].items():
        if info["name"] != f"{kind}.jsonl" or file_hash(base / "identity" / info["name"]) != info["sha256"]:
            raise ValueError("baseline identity bundle hash mismatch")
    herbs = {row["id"] for row in rows(base / "core", "herbs")}
    compounds = {row["id"] for row in rows(base / "core", "compounds")}
    pairs = {row["id"]: row for row in rows(base / "core", "herb_compound")}
    assertions = {row["id"]: row for row in rows(base / "evidence", "hc_assertions")}
    source_releases, source_records = {}, []
    additions = defaultdict(set)
    seen = set()
    for row in sorted(accepted, key=lambda item: item["candidate_id"]):
        ev = row["evidence"]
        herb, compound = ev["subject_id"], ev["object_id"]
        ident = row["candidate_id"]
        namespace, _, _ = ev["source_name"].partition("/")
        if (row["core_release_id"] != core["release_id"] or row["source_namespace"] != namespace
                or ev["predicate"] != "CONTAINS" or herb not in herbs or compound not in compounds
                or ident != candidate_id("relation-candidate", ev["bundle_id"], core["release_id"], ev["chunk_id"],
                                          herb, ev["predicate"], compound)
                or ident in seen or sha256(encode([core["release_id"], ev])) != row["candidate_sha256"]):
            raise ValueError("candidate does not match its fingerprint or synthetic baseline endpoints")
        seen.add(ident)
        source = f"pdf:{namespace}"
        release = stable_id("pdf-source", ev["source_name"], ev["source_sha256"])
        source_releases[release] = dict(id=release, namespace=source, name=ev["source_name"],
                                       version=ev["source_sha256"], catalog_present=False)
        rid = relation_id("herb_compound", {"herb_id": herb, "compound_id": compound})
        record = dict(id=stable_id("pdf-record", ident), assertion_id=rid, source_release_id=release, source=source,
                      record_kind="reviewed_pdf_candidate", source_path=ev["source_name"],
                      source_sha256=ev["source_sha256"], source_locator=ev["source_locator"],
                      bundle_id=ev["bundle_id"], chunk_id=ev["chunk_id"], content_hash=ev["content_hash"],
                      quote_sha256=ev["quote_sha256"], quote_start=ev["quote_start"], quote_end=ev["quote_end"],
                      review_candidate_id=ident, review_candidate_sha256=row["candidate_sha256"],
                      import_status="accepted_candidate", source_record_count=1, selection_policy=_POLICY)
        source_records.append(record)
        additions[rid].add(source)
        if rid not in pairs:
            pairs[rid] = dict(id=rid, herb_id=herb, compound_id=compound, via_synonym=0)
            assertions[rid] = dict(id=rid, relation_id=rid, subject_id=herb, object_id=compound,
                                   predicate="CONTAINS", review_status="candidate_accepted",
                                   scientific_review_status="not_reviewed")
    for rid, extra in additions.items():
        codes = sorted(set(filter(None, pairs[rid].get("sources", "").split("|"))) | extra)
        pairs[rid].update(sources="|".join(codes), n_sources=len(codes))

    lineage = dict(format="synthetic-reviewed-pdf-projection-v1", base_core=core["release_id"],
                   base_evidence=evidence["release_id"], base_identity=identity["release_id"],
                   accepted_candidates={row["candidate_id"]: row["candidate_sha256"] for row in accepted})
    digest = sha256(canonical(lineage))
    core_id = "core-" + digest[:24]
    evidence_id = stable_id("evidence-v1", evidence["release_id"], digest)
    identity_id = "identity-" + sha256(canonical({"identity": identity["release_id"], "core": core_id}))[:32]
    if output.exists() or output.resolve().is_relative_to(base.resolve()):
        raise ValueError("a new output directory outside the synthetic baseline is required")
    with TemporaryDirectory(dir=output.parent, prefix=".relation-release-") as scratch:
        target = Path(scratch) / "release"
        for key in ("core", "evidence", "identity"):
            shutil.copytree(base / key, target / key)
        changed = {"source_sha256": digest, "core_release_id": core_id}
        core.update(source_sha256=digest, release_id=core_id, comparison_cases=[],
                    limitations=[*core["limitations"], _POLICY])
        core["files"]["herb_compound"] = _write_rows(target / "core", "herb_compound", pairs.values())
        evidence.update(changed, release_id=evidence_id, policy=_POLICY,
                        limitations=[*evidence["limitations"], _POLICY])
        evidence["files"]["hc_assertions"] = _write_rows(target / "evidence", "hc_assertions", assertions.values())
        for kind, extra in (("source_releases", source_releases.values()), ("source_records", source_records)):
            evidence["files"][kind] = _write_rows(target / "evidence", kind, [*rows(base / "evidence", kind), *extra])
        identity.update(changed, release_id=identity_id)
        for key, manifest in (("core", core), ("evidence", evidence), ("identity", identity)):
            _manifest(target / key, manifest)
        (target / "projection.json").write_bytes(canonical(lineage))
        target.rename(output)
    return dict(core_release_id=core_id, evidence_release_id=evidence_id, identity_release_id=identity_id)
