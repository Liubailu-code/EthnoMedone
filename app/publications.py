"""Bounded PubMed E-utilities collection into unpublished JSON staging."""
import json
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree as ET

import httpx

from app.corpus import PUBMED_FORMAT, PUBMED_ID, encode, sha256

BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
BATCH_SIZE = 100
MAX_BYTES = 16 * 1024 * 1024
PARSER_REVISION = "pubmed-efetch-v2"


class PublicationError(ValueError):
    pass


def _delay(header: str, attempt: int) -> float:
    if header.isdecimal():
        delay = float(header)
    else:
        try:
            date = parsedate_to_datetime(header)
            delay = (date - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            delay = 0
    if delay > 60:
        raise PublicationError("PubMed requested a retry delay over 60 seconds; resume later")
    return max(0.5 * 2**attempt, delay)


class PubMed:
    def __init__(self, client: httpx.Client, email: str, *, min_interval: float = 0.34, sleep=time.sleep, clock=time.monotonic):
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise PublicationError("Set NCBI_EMAIL to an appropriate contact address")
        self.client = client
        self.params = {"db": "pubmed", "tool": "EthnoMedOne", "email": email}
        self.interval = max(0.34, min_interval)
        self.sleep, self.clock = sleep, clock
        self.next_request = 0.0

    def _get(self, endpoint, **params) -> bytes:
        for attempt in range(3):
            self.sleep(max(0.0, self.next_request - self.clock()))
            self.next_request = self.clock() + self.interval
            retry_after = ""
            try:
                with self.client.stream("GET", BASE_URL + endpoint, params={**self.params, **params}) as response:
                    if response.status_code == 200:
                        body = bytearray()
                        for block in response.iter_bytes(chunk_size=65536):
                            body.extend(block)
                            if len(body) > MAX_BYTES:
                                raise PublicationError("PubMed response exceeded the size limit")
                        return bytes(body)
                    if response.status_code not in (408, 429, 500, 502, 503, 504):
                        raise PublicationError(f"PubMed {endpoint} returned HTTP {response.status_code}")
                    retry_after = response.headers.get("Retry-After", "")
            except httpx.TransportError:
                # Transport exceptions include the request URL and contact email.
                pass
            if attempt < 2:
                self.next_request = max(self.next_request, self.clock() + _delay(retry_after, attempt))
        raise PublicationError(f"PubMed {endpoint} unavailable after three attempts") from None

    def search(self, query: str, limit: int) -> tuple[int, list[str]]:
        raw = self._get("esearch.fcgi", term=query, retmode="json", retmax=limit, sort="relevance")
        try:
            data = json.loads(raw)
            result = data["esearchresult"]
        except (KeyError, TypeError, ValueError):
            raise PublicationError("invalid PubMed search response") from None
        if not isinstance(result, dict) or data.get("error") or result.get("errorlist"):
            raise PublicationError("PubMed rejected the search")
        try:
            count, ids = int(result["count"]), result["idlist"]
        except (KeyError, TypeError, ValueError):
            raise PublicationError("invalid PubMed search response") from None
        if not _valid_ids(ids) or count < 0 or len(ids) != min(count, limit):
            raise PublicationError("PubMed search count or PMID list did not reconcile")
        return count, ids

    def fetch(self, ids: list[str]) -> list[dict]:
        raw = self._get("efetch.fcgi", id=",".join(ids), retmode="xml")
        try:
            body = raw.decode("utf-8")
            if "<!ENTITY" in body:
                raise PublicationError("unexpected XML entity declaration")
            root = ET.fromstring(body)
        except (UnicodeError, ET.ParseError):
            raise PublicationError("invalid PubMed XML") from None
        if root.tag != "PubmedArticleSet" or root.find("ERROR") is not None:
            raise PublicationError("invalid PubMed article set")
        records = {}
        for node in root:
            if node.tag == "PubmedArticle":
                citation = node.find("MedlineCitation")
                article = node.find("MedlineCitation/Article")
                info = node.find("PubmedData")
            elif node.tag == "PubmedBookArticle":
                citation = article = node.find("BookDocument")
                info = node.find("PubmedBookData")
            else:
                raise PublicationError("unsupported record in PubMed article set")
            record = _record(citation, article, info)
            pmid = record["pmid"]
            if not PUBMED_ID.fullmatch(pmid) or pmid in records:
                raise PublicationError("EFetch returned a missing or duplicate PMID")
            records[pmid] = record
        if set(records) != set(ids):
            raise PublicationError("EFetch did not return the requested PMID set; batch not committed")
        return [records[pmid] for pmid in ids]


def _text(node) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def _record(citation, article, info) -> dict:
    if citation is None or article is None:
        raise PublicationError("article missing its bibliographic payload")
    abstract = article.findall("Abstract/AbstractText")
    identifiers = (info.findall("ArticleIdList/ArticleId") if info is not None else [])
    identifiers += article.findall("ArticleIdList/ArticleId")
    year = _text(article.find("Journal/JournalIssue/PubDate/Year")) or _text(article.find("Book/PubDate/Year"))
    sections = [{"label": node.get("Label", ""), "text": content} for node in abstract if (content := _text(node))]
    types = {_text(node) for node in article.findall("PublicationTypeList/PublicationType")}
    related = {node.get("RefType") for node in citation.findall("CommentsCorrectionsList/CommentsCorrections")}
    if "Retracted Publication" in types or related & {"RetractionIn", "PartialRetractionIn", "RetractedandRepublishedIn"}:
        retraction_status = "retracted"
    elif types & {"Retraction Notice", "Retraction of Publication"} or "RetractionOf" in related:
        retraction_status = "retraction_notice"
    elif "Expression of Concern" in types or related & {"ExpressionOfConcernIn", "ExpressionOfConcernFor"}:
        retraction_status = "expression_of_concern"
    else:
        retraction_status = "no_notice_in_record"
    return {
        "pmid": _text(citation.find("PMID")),
        "doi": next((_text(node) for node in identifiers if node.get("IdType", "").lower() == "doi"), None),
        "title": _text(article.find("ArticleTitle")),
        "journal": _text(article.find("Journal/Title")) or _text(article.find("Book/BookTitle")),
        "pub_year": int(year) if re.fullmatch(r"[0-9]{4}", year) else None,
        "mesh_terms": sorted({_text(term) for term in citation.findall("MeshHeadingList/MeshHeading/DescriptorName")} - {""}),
        "abstract_sections": sections,
        "abstract_sha256": sha256(encode(sections)),
        "parser_revision": PARSER_REVISION,
        "retraction_status": retraction_status,
        "copyright_notice": _text(article.find("Abstract/CopyrightInformation")),
    }


def _valid_ids(ids) -> bool:
    return (isinstance(ids, list) and all(isinstance(item, str) and PUBMED_ID.fullmatch(item) for item in ids)
            and len(ids) == len(set(ids)))


def _atomic_json(path: Path, value: dict) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".pubmed-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encode(value) + b"\n")
            stream.close()
            temporary.replace(path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def collect(pubmed: PubMed, query: str, limit: int, output: Path) -> dict:
    query = query.strip()
    if not query or len(query) > 2000 or not 1 <= limit <= 5000:
        raise PublicationError("Use a nonempty query of at most 2,000 characters and a limit between 1 and 5,000")
    if output.suffix.lower() != ".json" or output.exists():
        raise PublicationError("Select a new staging output ending in .json")
    output.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = output.with_suffix(".checkpoint")
    request = {"query": query, "limit": limit, "sort": "relevance"}
    if checkpoint.exists():
        state = json.loads(checkpoint.read_bytes())
        if not isinstance(state, dict):
            raise PublicationError("invalid PubMed checkpoint")
        ids, records, count = state.get("selected_pmids"), state.get("records"), state.get("search_count")
        if (state.get("format") != PUBMED_FORMAT or state.get("request") != request or not isinstance(count, int)
                or not _valid_ids(ids) or len(ids) != min(count, limit) or not isinstance(records, list)
                or any(not isinstance(record, dict) or not isinstance(record.get("abstract_sections"), list) for record in records)
                or [record.get("pmid") for record in records] != ids[:len(records)]):
            raise PublicationError("checkpoint does not match the request or captured PMID list")
    else:
        count, ids = pubmed.search(query, limit)
        state = {"format": PUBMED_FORMAT, "request": request, "search_count": count, "selected_pmids": ids,
                 "search_at": datetime.now(timezone.utc).isoformat(), "records": []}
        _atomic_json(checkpoint, state)
    ids, records = state["selected_pmids"], state["records"]
    for start in range(len(records), len(ids), BATCH_SIZE):
        retrieved_at = datetime.now(timezone.utc).isoformat()
        records.extend({**row, "collected_at": retrieved_at} for row in pubmed.fetch(ids[start:start + BATCH_SIZE]))
        _atomic_json(checkpoint, state)
    summary = {"selected": len(ids), "with_abstract": sum(bool(row["abstract_sections"]) for row in records)}
    summary["without_abstract"] = len(ids) - summary["with_abstract"]
    _atomic_json(output, {**state, "status": "staging_only", "parser_revision": PARSER_REVISION, "summary": summary})
    checkpoint.unlink()
    return {**summary, "search_count": state["search_count"]}
