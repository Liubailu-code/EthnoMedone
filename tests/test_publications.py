import json

import httpx
import pytest

from app import publications
from app.corpus_bundle import build_bundle, verify_bundle
from app.publications import PublicationError, PubMed, collect


def _article(pmid, content=""):
    return f"""<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>
      <ArticleTitle>An <i>illustrative</i> title</ArticleTitle>
      <Journal><JournalIssue><PubDate><Year>2020</Year></PubDate></JournalIssue><Title>Fixture</Title></Journal>
      {content}</Article><MeshHeadingList><MeshHeading><DescriptorName>Plants</DescriptorName>
      </MeshHeading></MeshHeadingList></MedlineCitation><PubmedData><ArticleIdList>
      <ArticleId IdType="doi">10.0000/demo</ArticleId></ArticleIdList></PubmedData></PubmedArticle>"""


def _xml(*articles):
    return httpx.Response(200, content=("<?xml version='1.0'?><PubmedArticleSet>" +
                                      "".join(articles) + "</PubmedArticleSet>").encode())


def test_pubmed_checkpoints_retries_and_builds_corpus(monkeypatch, tmp_path):
    monkeypatch.setattr(publications, "BATCH_SIZE", 1)
    requests, times = [], []
    now = 0.0
    retry = True
    interrupted = True

    def sleep(seconds):
        nonlocal now
        now += seconds

    def handler(request):
        nonlocal retry
        endpoint = request.url.path.rsplit("/", 1)[-1]
        ids = request.url.params.get("id")
        requests.append((endpoint, ids))
        times.append(now)
        assert request.url.params["email"] == "test@example.invalid"
        assert request.url.params["tool"] == "EthnoMedOne"
        if endpoint == "esearch.fcgi":
            assert request.url.params["term"] == "Fixture[Title]"
            return httpx.Response(200, json={"esearchresult": {"count": "3", "idlist": ["101", "102"]}})
        if ids == "101":
            if retry:
                retry = False
                return httpx.Response(429, headers={"Retry-After": "2"})
            return _xml(_article(ids, """<Abstract>
                <AbstractText Label="BACKGROUND">Placeholder <i>research</i> text.</AbstractText>
                <AbstractText Label="DOSAGE">Restricted placeholder.</AbstractText>
                <CopyrightInformation>Fixture copyright notice.</CopyrightInformation></Abstract>"""))
        if interrupted:
            return httpx.Response(503)
        return _xml(_article(ids))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collector = PubMed(client, "test@example.invalid", sleep=sleep, clock=lambda: now)
        output = tmp_path / "pubmed.json"
        with pytest.raises(PublicationError, match="three attempts"):
            collect(collector, "Fixture[Title]", 2, output)
        assert not output.exists()
        partial = output.with_suffix(".checkpoint")
        assert [row["pmid"] for row in json.loads(partial.read_bytes())["records"]] == ["101"]
        assert times[2] - times[1] == pytest.approx(2)
        assert all(end - start >= 0.339 for start, end in zip(times, times[1:]))
        with pytest.raises(PublicationError, match="checkpoint does not match"):
            collect(collector, "Other[Title]", 2, output)
        interrupted = False
        assert collect(collector, "Fixture[Title]", 2, output) == {
            "selected": 2, "with_abstract": 1, "without_abstract": 1, "search_count": 3,
        }
    assert not partial.exists()
    assert requests.count(("esearch.fcgi", None)) == 1 and requests.count(("efetch.fcgi", "101")) == 2
    assert b"test@example.invalid" not in output.read_bytes()
    result = tmp_path / "corpus"
    build_bundle(output, result)
    manifest = verify_bundle(result)
    assert [manifest["files"][key]["count"] for key in ("documents", "chunks", "restricted_chunks")] == [1, 1, 1]
    doc = json.loads((result / "documents.jsonl").read_bytes())
    assert doc["doc_kind"] == "pubmed_abstract" and doc["license"] == "unverified"
    assert doc["source_url"] == "https://pubmed.ncbi.nlm.nih.gov/101/"
    assert doc["doi"] == "10.0000/demo" and doc["pub_year"] == 2020 and doc["mesh_terms"] == ["Plants"]
    assert doc["copyright_notice"] == "Fixture copyright notice."
    assert doc["parser_revision"] == publications.PARSER_REVISION
    assert doc["collected_at"] and doc["collection_query"] == "Fixture[Title]"
    assert doc["abstract_sha256"] == json.loads(output.read_bytes())["records"][0]["abstract_sha256"]
    chunk = json.loads((result / "chunks.jsonl").read_bytes())
    assert chunk["text"] == "Placeholder research text."
    assert chunk["locator"] == "/records/0/abstract_sections/0/text"


def test_retracted_pubmed_abstract_cannot_enter_a_text_release(tmp_path):
    from app.text_release import CorpusReview, prepare_release

    response = _xml(_article("101", """<Abstract><AbstractText>Research fixture.</AbstractText></Abstract>
        <PublicationTypeList><PublicationType>Retracted Publication</PublicationType></PublicationTypeList>"""))

    def handler(request):
        if request.url.path.endswith("esearch.fcgi"):
            return httpx.Response(200, json={"esearchresult": {"count": "1", "idlist": ["101"]}})
        return response

    output = tmp_path / "pubmed.json"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        collect(PubMed(client, "test@example.invalid", sleep=lambda _: None), "Fixture", 1, output)
    assert json.loads(output.read_bytes())["records"][0]["retraction_status"] == "retracted"
    folder = tmp_path / "bundle"
    manifest = build_bundle(output, folder)
    chunk = json.loads((folder / "chunks.jsonl").read_bytes())
    review = CorpusReview(bundle_id=manifest["bundle_id"], core_release_id="core-" + "1" * 24,
                          reviewer="fixture", approved_chunks=[{
                              "chunk_id": chunk["id"], "content_hash": chunk["content_hash"],
                              "use_basis": "fixture", "entity_ids": ["H0000001"],
                          }])
    with pytest.raises(ValueError, match="flagged by PubMed"):
        prepare_release(folder, review)


@pytest.mark.parametrize("returned", [(), ("201", "201"), ("301",)])
def test_pubmed_does_not_commit_missing_duplicate_or_unexpected_pmids(tmp_path, returned):
    def handler(request):
        if request.url.path.endswith("esearch.fcgi"):
            return httpx.Response(200, json={"esearchresult": {"count": "1", "idlist": ["201"]}})
        return _xml(*(_article(pmid) for pmid in returned))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        output = tmp_path / "pubmed.json"
        with pytest.raises(PublicationError, match="requested PMID set|duplicate PMID"):
            collect(PubMed(client, "test@example.invalid", sleep=lambda _: None), "Fixture", 1, output)
    assert not output.exists()
    assert json.loads(output.with_suffix(".checkpoint").read_bytes())["records"] == []


def test_pubmed_does_not_retry_non_transient_errors():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PublicationError, match="HTTP 400"):
            PubMed(client, "test@example.invalid", sleep=lambda _: None).search("Fixture", 1)
    assert len(calls) == 1
