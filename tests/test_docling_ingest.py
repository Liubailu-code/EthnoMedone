import json
from types import SimpleNamespace

import pytest

from app import docling_ingest
from app.corpus_bundle import verify_bundle
from app.text_release import CorpusReview, prepare_release


def _rows(bundle, key):
    with (bundle / f"{key}.jsonl").open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def _item(label, text, *pages, level=1):
    return SimpleNamespace(label=SimpleNamespace(value=label), text=text, level=level,
                           prov=[SimpleNamespace(page_no=page) for page in pages],
                           export_to_markdown=lambda *, doc: text)


def _document(*items):
    return SimpleNamespace(iterate_items=lambda: ((item, 0) for item in items))


def _pdf(tmp_path):
    source = tmp_path / "test.pdf"
    source.write_bytes(b"%PDF-1.7\nsynthetic fixture consumed by a mocked converter")
    return source


def test_layout_metadata_and_namespace_idempotence(tmp_path, monkeypatch):
    source = _pdf(tmp_path)
    staging = tmp_path / "stage"
    document = _document(_item("section_header", "Observations", 1),
                         _item("table", "| Specimen | Count |\n|---|---|\n| Sample | 2 |", 1, 2),
                         _item("section_header", "Dosage", 3), _item("text", "Restricted paragraph", 4))
    converted = []
    assets = tmp_path / "models"
    assets.mkdir()

    def convert(raw, source_name, artifacts):
        converted.append((raw, artifacts))
        return document

    monkeypatch.setattr(docling_ingest, "_convert", convert)
    args = dict(namespace="research-a", source_key="source-01", artifacts=assets)
    first = docling_ingest.stage_pdf(source, staging, **args)
    again = docling_ingest.stage_pdf(source, staging, **args)
    assert not first["reused"] and again == {**first, "reused": True}
    assert len(converted) == 1 and converted[0] == (source.read_bytes(), assets.resolve())
    bundle = staging / first["directory"]
    public, = _rows(bundle, "chunks")
    restricted, = _rows(bundle, "restricted_chunks")
    assert public["section_type"] == "pdf_table" and public["locator"] == "p:1,2/item:2"
    assert public["heading_path"] == ["Observations"] and restricted["heading_path"] == ["Dosage"]
    assert restricted["locator"] == "p:4/item:4"
    manifest = verify_bundle(bundle)
    assert manifest["pdf_source"]["name"] == "research-a/source-01.pdf"
    other = docling_ingest.stage_pdf(source, staging, **{**args, "namespace": "research-b"})
    assert not other["reused"] and other["directory"] != first["directory"]
    assert _rows(staging / other["directory"], "chunks")[0]["id"] != public["id"]

    def review(chunk):
        return CorpusReview.model_validate({"bundle_id": first["bundle_id"], "core_release_id": "core-" + "1" * 24,
            "reviewer": "Local reviewer", "approved_chunks": [{"chunk_id": chunk["id"],
                "content_hash": chunk["content_hash"], "use_basis": "Fixture", "entity_ids": ["H0000001"]}]})

    release = prepare_release(bundle, review(public))
    assert release["documents"][0]["doc_kind"] == "pdf_article"
    with pytest.raises(ValueError, match="research partition"):
        prepare_release(bundle, review(restricted))


def test_invalid_pdf_projection_leaves_no_bundle_and_does_not_touch_previous(tmp_path, monkeypatch):
    source = _pdf(tmp_path)
    staging = tmp_path / "stage"
    monkeypatch.setattr(docling_ingest, "_convert", lambda *_: _document(_item("text", "Valid report text.", 1)))
    def try_stage():
        return docling_ingest.stage_pdf(source, staging, namespace="test", source_key="test-pdf")

    good = try_stage()
    source.write_bytes(b"%PDF-1.7\ncorrupt synthetic fixture")
    monkeypatch.setattr(docling_ingest, "_convert", lambda *_: _document(_item("text", "Missing page")))
    with pytest.raises(ValueError, match="locator"):
        try_stage()
    assert list(staging.iterdir()) == [staging / good["directory"]]
    assert verify_bundle(staging / good["directory"])["bundle_id"] == good["bundle_id"]


def test_real_docling_text_layer_and_damaged_pdf(tmp_path):
    pytest.importorskip("docling")
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    source = tmp_path / "two-pages.pdf"
    fixture = canvas.Canvas(str(source), invariant=True)
    fixture.drawString(72, 750, "Specimen inventory and reading notes.")
    fixture.showPage()
    fixture.drawString(72, 750, "Dosage")
    fixture.drawString(72, 725, "Restricted fixture paragraph.")
    fixture.save()
    staging = tmp_path / "stage"
    result = docling_ingest.stage_pdf(source, staging, namespace="demo", source_key="two-pages")
    bundle = staging / result["directory"]
    assert all(item["locator"].startswith("p:1/") for item in _rows(bundle, "chunks"))
    assert all(item["locator"].startswith("p:2/") for item in _rows(bundle, "restricted_chunks"))
    assert result["files"]["chunks"]["count"] >= 1 and result["files"]["restricted_chunks"]["count"] >= 1
    assert docling_ingest.stage_pdf(source, staging, namespace="demo", source_key="two-pages")["reused"]
    damaged = tmp_path / "damaged.pdf"
    damaged.write_bytes(b"%PDF-1.7\ninvalid")
    with pytest.raises(ValueError, match="conversion|convert"):
        docling_ingest.stage_pdf(damaged, staging, namespace="demo", source_key="damaged")
    assert list(staging.iterdir()) == [bundle]


def test_docling_table_object_keeps_header_and_page():
    types = pytest.importorskip("docling_core.types.doc")
    provenance = types.ProvenanceItem(page_no=2, bbox=types.BoundingBox(l=10, t=60, r=120, b=10), charspan=(0, 10))
    document = types.DoclingDocument(name="synthetic table")
    document.add_heading("Specimen inventory", prov=provenance)
    cells = [
        types.TableCell(text=text, row_span=1, col_span=1, start_row_offset_idx=row, end_row_offset_idx=row + 1,
                        start_col_offset_idx=column, end_col_offset_idx=column + 1, column_header=row == 0)
        for row, values in enumerate([("Sample", "Count"), ("Fixture", "2")])
        for column, text in enumerate(values)
    ]
    document.add_table(data=types.TableData(num_rows=2, num_cols=2, table_cells=cells), prov=provenance)
    _, chunks = docling_ingest._pdf_rows(document, {"name": "demo/sample.pdf", "sha256": "0" * 64, "mode": "layout"})
    chunk, = chunks
    assert chunk["section_type"] == "pdf_table" and chunk["locator"] == "p:2/item:2"
    assert chunk["heading_path"] == ["Specimen inventory"]
    assert all(value in chunk["text"] for value in ("Sample", "Count", "Fixture", "2"))
