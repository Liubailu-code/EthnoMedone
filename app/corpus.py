"""Deterministic extraction of unverified, local-only corpus records."""

import hashlib
import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

VERSION = "local-corpus-v1"
REVIEW_STATUS = "extracted_unverified"
PUBMED_FORMAT = "ethnomedone-pubmed-staging-v1"
PUBMED_ID = re.compile(r"[1-9][0-9]{0,11}\Z")
SOURCE_SUFFIXES = {".json", ".md", ".markdown", ".txt"}

# The book exports contain nested objects with both research and clinical fields.
# Keep leaf paths explicit; a whole parent object must never become research text.
JSON_FIELDS = {
    ("source_and_research", "textual_research"): "textual_research",
    ("ethnic_medical_theory", "nature_and_flavor"): "ethnic_medical_theory",
    ("ethnic_medical_theory", "theory_classification"): "ethnic_medical_theory",
    ("application_and_modern_research", "chemical_composition"): "chemical_and_pharmacology",
    ("application_and_modern_research", "pharmacological_effects"): "chemical_and_pharmacology",
    ("standards_and_extension", "literature_tracing"): "literature_tracing",
}
RESEARCH_FIELDS = {"textual_research", "ethnic_medical_theory", "chemical_and_pharmacology", "literature_tracing"}
RESTRICTED_FIELDS = {
    "dosage_and_administration", "traditional_formulas", "toxicology_and_contraindications",
    "clinical_application", "contraindications_and_side_effects", "modern_formulations",
    "modern_toxicology", "efficacy_and_indications", "compatibility_rules", "toxicity",
}
CLINICAL_TEXT = re.compile(
    r"用量|剂量|用法|服用|内服|外用|附方|处方|配伍|禁忌|主治|毒性|不良反应|"
    r"\b(?:dosage|dosing|administration|contraindications?|prescriptions?|toxicity|side effects)\b",
    re.IGNORECASE,
)
FRONT_MATTER = re.compile(r"目录|编委|封面|\bCIP\b|\btable of contents\b|\beditorial board\b", re.I)
HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+|$)(.*)$")
FENCE = re.compile(r"^ {0,3}(~{3,}|\x60{3,})(.*)$")


def encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def stable_id(prefix: str, *fields) -> str:
    return prefix + ":" + sha256(encode(fields))[:32]


def portable_source(value: str) -> bool:
    return bool(value and "\\" not in value and ":" not in value
                and not PureWindowsPath(value).drive
                and all(part not in {"", ".", ".."} for part in value.split("/")))


def _document(kind, source, source_hash, pointer, title, **metadata):
    return {
        "id": stable_id("document", source, source_hash, pointer),
        "doc_kind": kind, "title": title.strip() or PurePosixPath(source).stem,
        "source_name": source, "source_sha256": source_hash, "locator": pointer,
        "review_status": REVIEW_STATUS, **metadata,
    }


def _chunk(doc, field, value, locator, *, restricted=False, headings=None):
    return {
        "id": stable_id("chunk", VERSION, doc["id"], locator),
        "document_id": doc["id"], "section_type": field, "text": value, "locator": locator,
        "safety_class": "clinical_restricted" if restricted else "research",
        "source_name": doc["source_name"], "source_sha256": doc["source_sha256"],
        "content_hash": sha256(value.encode("utf-8")), "chunker_version": VERSION,
        "review_status": REVIEW_STATUS, "heading_path": headings or [],
    }


def _pointer(parts) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def _declared_value(value):
    if isinstance(value, str):
        return value.strip()
    if value is None or value == {} or value == []:
        return ""
    return encode(value).decode("utf-8")


def _has_restricted_keys(value):
    if isinstance(value, dict):
        return bool(RESTRICTED_FIELDS.intersection(value)) or any(map(_has_restricted_keys, value.values()))
    return isinstance(value, list) and any(map(_has_restricted_keys, value))


def _record_chunks(record, doc, pointer):
    for section, value in sorted(record.items()):
        if section in RESTRICTED_FIELDS or (section in RESEARCH_FIELDS and not isinstance(value, dict)):
            text = _declared_value(value)
            if text:
                yield _chunk(doc, section, text, _pointer((*pointer, section)),
                             restricted=(section in RESTRICTED_FIELDS or _has_restricted_keys(value)
                                         or bool(CLINICAL_TEXT.search(text))))
        elif isinstance(value, dict):
            for field, contents in sorted(value.items()):
                section_type = JSON_FIELDS.get((section, field))
                if section_type is None and field not in RESTRICTED_FIELDS:
                    continue
                text = _declared_value(contents)
                if text:
                    yield _chunk(doc, section_type or field, text, _pointer((*pointer, section, field)),
                                 restricted=(field in RESTRICTED_FIELDS or _has_restricted_keys(contents)
                                             or bool(CLINICAL_TEXT.search(text))))


def _json_documents(payload, source, source_hash):
    metadata = {}
    if isinstance(payload, dict) and "drugs" in payload:
        if not isinstance(payload["drugs"], (dict, list)):
            raise ValueError("JSON drugs must be an object or array")
        metadata = payload.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        values, prefix = payload["drugs"], ("drugs",)
    elif isinstance(payload, list):
        values, prefix = payload, ()
    elif isinstance(payload, dict):
        values, prefix = [payload], ()
    else:
        raise ValueError("JSON corpus must be an object or array")
    single = isinstance(payload, dict) and not prefix
    items = sorted(values.items()) if isinstance(values, dict) else enumerate(values)
    for key, record in items:
        if not isinstance(record, dict):
            raise ValueError("JSON corpus records must be objects")
        pointer = () if single else (*prefix, key)
        title = record.get("chinese_common_name")
        ethnic_system = record.get("ethnic_system") or metadata.get("ethnic_system")
        doc = _document("book_json", source, source_hash, _pointer(pointer), title if isinstance(title, str) else "",
                        book_name=PurePosixPath(source).stem, drug_key=str(key) if not single else "",
                        ethnic_system=ethnic_system if isinstance(ethnic_system, str) else "")
        chunks = list(_record_chunks(record, doc, pointer))
        if chunks:
            yield doc, chunks


def _pubmed_documents(payload, source, source_hash):
    records = payload.get("records")
    ids = payload.get("selected_pmids")
    if (payload.get("status") != "staging_only" or not isinstance(records, list) or not isinstance(ids, list)
            or any(not isinstance(pmid, str) or not PUBMED_ID.fullmatch(pmid) for pmid in ids)
            or len(ids) != len(set(ids)) or any(not isinstance(record, dict) for record in records)
            or [record.get("pmid") for record in records] != ids):
        raise ValueError("invalid or incomplete PubMed collection")
    for index, record in enumerate(records):
        pmid = record["pmid"]
        title = record.get("title")
        sections = record.get("abstract_sections")
        if not isinstance(title, str) or not isinstance(sections, list):
            raise ValueError("invalid PubMed article text")
        if not sections:
            continue
        abstract_hash = sha256(encode(sections))
        if record.get("abstract_sha256", abstract_hash) != abstract_hash:
            raise ValueError("PubMed abstract checksum mismatch")
        pointer = ("records", index)
        request = payload.get("request") or {}
        doc = _document("pubmed_abstract", source, source_hash, _pointer(pointer), title,
                        external_id=pmid, source_url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                        license="unverified", collected_at=record.get("collected_at", payload.get("search_at")),
                        collection_query=request.get("query"), abstract_sha256=abstract_hash,
                        parser_revision=record.get("parser_revision", "pubmed-efetch-v1"),
                        retraction_status=record.get("retraction_status", "unknown"),
                        **{key: record.get(key) for key in
                        ("doi", "journal", "pub_year", "mesh_terms", "copyright_notice")})
        chunks = []
        for section_index, section in enumerate(sections):
            if (not isinstance(section, dict) or not isinstance(section.get("label"), str)
                    or not isinstance(section.get("text"), str) or not section["text"].strip()):
                raise ValueError("invalid PubMed abstract section")
            label, text = section["label"], section["text"]
            chunks.append(_chunk(doc, "pubmed_abstract", text,
                                 _pointer((*pointer, "abstract_sections", section_index, "text")),
                                 restricted=bool(CLINICAL_TEXT.search("\n".join((title, label, text)))),
                                 headings=[label] if label else []))
        yield doc, chunks


def _markdown_chunks(text, doc):
    lines = text.splitlines()
    headings, fence, start = [], None, 0

    def flush(stop):
        first, last = start, stop
        while first < last and not lines[first].strip():
            first += 1
        while first < last and not lines[last - 1].strip():
            last -= 1
        names = [name for _, name in headings]
        if first == last or any(FRONT_MATTER.search(name) for name in names):
            return None
        body = "\n".join(lines[first:last])
        if not names and FRONT_MATTER.search(body[:100]):
            return None
        return _chunk(doc, "markdown_section", body, f"L{first + 1}-L{last}", headings=names,
                      restricted=bool(CLINICAL_TEXT.search("\n".join([*names, body]))))

    for index, line in enumerate(lines):
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
        elif match := HEADING.match(line):
            if chunk := flush(index):
                yield chunk
            level, title = len(match[1]), re.sub(r"\s+#+\s*$", "", match[2]).strip()
            headings = [(depth, name) for depth, name in headings if depth < level] + [(level, title)]
            start = index + 1
    if chunk := flush(len(lines)):
        yield chunk


def extract(raw: bytes, source: str):
    """Yield source documents and their chunks, without assigning entity links."""
    if not portable_source(source):
        raise ValueError("source must be a relative corpus path")
    source_hash = sha256(raw)
    suffix = Path(source).suffix.lower()
    if suffix not in SOURCE_SUFFIXES:
        raise ValueError("unsupported corpus source format")
    text = raw.decode("utf-8-sig")
    if suffix == ".json":
        payload = json.loads(text)
        if isinstance(payload, dict) and payload.get("format") == PUBMED_FORMAT:
            yield from _pubmed_documents(payload, source, source_hash)
        else:
            yield from _json_documents(payload, source, source_hash)
    else:
        doc = _document("book_markdown", source, source_hash, "", "")
        chunks = list(_markdown_chunks(text, doc))
        if chunks:
            yield doc, chunks
