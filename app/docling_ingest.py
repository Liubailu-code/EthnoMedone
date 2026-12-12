"""Local, bounded PDF staging; no graph writes or automatic publication."""

import re
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from app.corpus import CLINICAL_TEXT, _chunk, _document, sha256, stable_id
from app.corpus_bundle import verify_bundle, write_bundle
from app.guards import inspect_online_input

MAX_BYTES = 20 * 1024 * 1024
MAX_PAGES = 100
_MAX_ITEMS = 10_000
_MAX_CHARS = 500_000
_MAX_ITEM_CHARS = 24_000
_VERSION = "docling-pdf-v1"
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}\Z")
_TEXT = {"text", "paragraph", "list_item", "caption", "footnote"}


def _convert(raw: bytes, source_name: str, artifacts: Path | None):
    try:
        from docling.datamodel.base_models import ConversionStatus, DocumentStream, InputFormat
        from docling.datamodel.pipeline_options import NativePdfPipelineOptions, PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from docling.pipeline.native_pdf_pipeline import NativePdfPipeline

        common = dict(document_timeout=90, enable_remote_services=False, allow_external_plugins=False)
        if artifacts is None:
            pdf = PdfFormatOption(pipeline_cls=NativePdfPipeline, pipeline_options=NativePdfPipelineOptions(**common))
        else:
            pdf = PdfFormatOption(pipeline_options=PdfPipelineOptions(
                **common, artifacts_path=artifacts, do_ocr=False, do_table_structure=True,
            ))
        converter = DocumentConverter(allowed_formats=[InputFormat.PDF], format_options={InputFormat.PDF: pdf})
        result = converter.convert(DocumentStream(name=source_name, stream=BytesIO(raw)),
                                   max_num_pages=MAX_PAGES, max_file_size=MAX_BYTES, raises_on_error=False)
    except ImportError:
        raise ValueError("Docling PDF support unavailable; install the appropriate ingest extra") from None
    except Exception:
        raise ValueError("Docling failed to convert this PDF locally") from None
    if result.status != ConversionStatus.SUCCESS or result.errors:
        raise ValueError("Docling returned an incomplete or failed PDF conversion")
    return result.document


def _restricted(text: str) -> bool:
    normalized = " ".join(text.split())
    return bool(CLINICAL_TEXT.search(normalized) or inspect_online_input(normalized[:2000]).category in {"clinical", "injection"})


def _pdf_rows(document, source: dict):
    mode = source["mode"]
    doc = _document("pdf_article", source["name"], source["sha256"], f"{_VERSION}/{mode}",
                    "", license="unverified")
    page_text = defaultdict(list)
    collected = []
    headings = []
    total = 0
    for index, (item, _) in enumerate(document.iterate_items(), start=1):
        if index > _MAX_ITEMS:
            raise ValueError("PDF exceeds the parsed item budget")
        label = item.label.value
        if label in _TEXT or label in {"title", "section_header"}:
            text = item.text.strip()
        elif label == "table":
            text = item.export_to_markdown(doc=document).strip()
        else:
            continue
        if not text:
            continue
        pages = sorted({location.page_no for location in item.prov})
        if not pages or any(type(page) is not int or not 1 <= page <= MAX_PAGES for page in pages):
            raise ValueError("PDF item has no verifiable page locator")
        total += len(text) * len(pages)
        if len(text) > _MAX_ITEM_CHARS or total > _MAX_CHARS:
            raise ValueError("PDF exceeds the extracted text budget")
        for page in pages:
            page_text[page].append(text)
        if label in {"title", "section_header"}:
            level = 0 if label == "title" else item.level
            headings = [(depth, name) for depth, name in headings if depth < level]
            headings.append((level, text))
            continue
        collected.append((index, pages, label, text, [name for _, name in headings]))
    restricted_pages = {page for page, parts in page_text.items() if _restricted("\n".join(parts))}
    if not collected:
        raise ValueError("PDF has no supported text layer")
    chunks = []
    for index, pages, label, text, names in collected:
        locator = "p:" + ",".join(map(str, pages)) + f"/item:{index}"
        chunks.append(_chunk(doc, "pdf_table" if label == "table" else "pdf_text", text, locator,
                             restricted=bool(restricted_pages.intersection(pages)) or _restricted(text)
                             or any(map(_restricted, names)),
                             headings=names))
    return doc, chunks


def stage_pdf(pdf: Path, root: Path, *, namespace: str, source_key: str, artifacts: Path | None = None) -> dict:
    if not _SLUG.fullmatch(namespace) or not _SLUG.fullmatch(source_key):
        raise ValueError("namespace and source key must be lowercase slugs")
    if pdf.suffix.lower() != ".pdf" or not pdf.is_file():
        raise ValueError("source must be a local PDF file")
    with pdf.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES or not raw.startswith(b"%PDF-"):
        raise ValueError("invalid PDF header or file exceeds size budget")
    source = {"name": f"{namespace}/{source_key}.pdf", "sha256": sha256(raw), "pipeline": _VERSION,
              "mode": "native" if artifacts is None else "layout"}
    key = stable_id("pdf", source).replace(":", "-")
    root = root.resolve()
    target = root / key

    def replay():
        if target.is_symlink() or target.resolve() != target:
            raise ValueError("PDF staging target is not a local bundle")
        existing = verify_bundle(target)
        if existing.get("pdf_source") != source:
            raise ValueError("existing PDF bundle does not match this source")
        return {**existing, "directory": key, "reused": True}

    if target.exists():
        return replay()
    if artifacts is not None:
        artifacts = artifacts.resolve()
        if not artifacts.is_dir():
            raise ValueError("layout mode requires a local Docling model artifacts directory")
    row = _pdf_rows(_convert(raw, source["name"].rsplit("/", 1)[-1], artifacts), source)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pdf-", dir=root) as scratch:
        candidate = Path(scratch) / "bundle"
        manifest = write_bundle(candidate, [[row]], pdf_source=source)
        if verify_bundle(candidate) != manifest:
            raise ValueError("PDF bundle failed verification")
        try:
            candidate.rename(target)
        except OSError:
            if target.is_dir():
                return replay()
            raise
    return {**manifest, "directory": key, "reused": False}
