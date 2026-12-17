import json
import os

import pytest

from app import corpus_linking
from app.corpus import PUBMED_FORMAT, encode, sha256
from app.corpus_bundle import build_bundle, verify_bundle
from app.read_context import ReadContext
from scripts.audit_pubmed_pilot import audit


@pytest.fixture()
def pilot(tmp_path, monkeypatch):
    staging, bundle, links = tmp_path / "source.json", tmp_path / "bundle", tmp_path / "links.json"
    records = []
    for index in range(200):
        text = "Synthetic marker" if index == 0 else "Research"
        sections = [{"label": "Abstract", "text": text}]
        records.append({"pmid": str(index + 101), "title": "Fixture", "abstract_sections": sections,
                        "abstract_sha256": sha256(encode(sections)), "parser_revision": "fixture",
                        "collected_at": "2026-01-01"})
    staging.write_bytes(encode({"format": PUBMED_FORMAT, "status": "staging_only", "request": {"query": "Fixture"},
                                "selected_pmids": [row["pmid"] for row in records], "records": records}))
    build_bundle(staging, bundle)
    pinned = ReadContext("core-" + "1" * 24, None, "identity-" + "2" * 32)
    matcher = corpus_linking.AliasMatcher([{"alias": "marker", "entity_id": f"H{index:07d}"} for index in (1, 2)])
    monkeypatch.setattr(corpus_linking, "_load_matcher", lambda _: (pinned, matcher))
    links.write_bytes(encode(corpus_linking.suggest_bundle(bundle)))
    return staging, bundle, links


def test_audit_does_not_replace_inputs_or_existing_outputs(pilot, tmp_path):
    staging, bundle, links = pilot
    output = tmp_path / "audit.json"
    result = audit(*pilot, output)
    counts = result["entity_link_candidates"]
    assert counts["chunks"] == 200 and counts["with_candidates"] == counts["ambiguous"] == 1
    assert counts["truncated"] == 0 and not result["publishable"]
    before = {path: sha256(path.read_bytes()) for path in (staging, links, output, *bundle.iterdir())}
    for target in (bundle / "manifest.json", bundle / "nested" / "audit.json", staging, links, output):
        with pytest.raises((ValueError, FileExistsError)):
            audit(*pilot, target)
    assert not (bundle / "nested").exists()
    assert all(sha256(path.read_bytes()) == digest for path, digest in before.items())
    assert verify_bundle(bundle)["bundle_id"] == result["bundle"]["bundle_id"]


def test_audit_recomputes_counts_and_checks_provenance(pilot, tmp_path):
    _, _, links = pilot
    original = links.read_bytes()
    output = tmp_path / "audit.json"
    for change in (
        lambda c: c["counts"].update(with_candidates=999, ambiguous=-1),
        lambda c: c["counts"].update(truncated=1),
        lambda c: c["counts"].update(ambiguous=True),
        lambda c: c["suggestions"][0].update(locator="other"),
        lambda c: c["suggestions"][0]["matches"][0].update(candidate_count=1),
        lambda c: c["suggestions"][0].update(truncated=0),
        lambda c: c["read_context"].update(identity_release_id=None),
        lambda c: c.update(format="unknown"),
    ):
        candidate = json.loads(original)
        change(candidate)
        links.write_bytes(encode(candidate))
        with pytest.raises(ValueError):
            audit(*pilot, output)
        assert not output.exists()


def test_audit_respects_competing_writer_and_cleans_temp_files(pilot, tmp_path, monkeypatch):
    output = tmp_path / "audit.json"
    original = set(tmp_path.iterdir())
    link = os.link

    def concurrent_link(source, destination):
        output.write_bytes(b"winner")
        link(source, destination)

    monkeypatch.setattr(os, "link", concurrent_link)
    with pytest.raises(FileExistsError):
        audit(*pilot, output)
    assert output.read_bytes() == b"winner"
    assert set(tmp_path.iterdir()) == original | {output}
