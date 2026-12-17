"""Offline Playwright smoke checks for source cards and local graph interactions."""
import argparse
import csv
import io
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

WEB = Path(__file__).resolve().parents[1] / "web"


def sources(page):
    record = {"id": "r", "source_path": "sample.pdf", "source_locator": "p:1/item:1",
              "record_kind": "reviewed_pdf_candidate", "import_status": "accepted_candidate"}
    sample = {"record": record, "assertion": {"scientific_review_status": "not_reviewed"},
              "subject_id": "H0000001", "object_id": "C0000001", "observation": None}
    for kind, label in (("query_csv", "数据库导入记录"), ("source_aggregate", "活性聚合记录"),
                        ("unknown", "待识别"), ("reviewed_pdf_candidate", "PDF")):
        page.evaluate("""async item => {
            const { evidenceCard } = await import('/evidence-ui.js');
            document.body.replaceChildren(evidenceCard(item, 'ev1'));
        }""", {**sample, "record": {**record, "record_kind": kind}})
        expect(page.locator(".source-card-label")).to_contain_text(label)
    page.locator("summary").click()
    for text in ("p:1/item:1", "ev1", "accepted_candidate", "not_reviewed"):
        expect(page.locator(".source-card")).to_contain_text(text)
    data = {"release_id": "ev1", **sample}
    page.route("**/api/graph/evidence/r?*", lambda route: route.fulfill(json=data))
    button, status = page.locator(".source-verify-btn"), page.locator(".source-verify-status")
    button.click()
    expect(button).to_have_class("source-verify-btn is-verified")
    for change in ({"record": {**record, "source_path": "other.pdf"}}, {"observation": {"activity_value": 99}},
                   {"release_id": "ev2"}):
        data.update({**sample, "release_id": "ev1", **change})
        button.click()
        expect(status).to_contain_text("不一致")
        expect(button).to_have_class("source-verify-btn")
    page.unroute("**/api/graph/evidence/r?*")


def graph(page):
    page.evaluate("""async () => {
        const { drawGraph } = await import('/local-graph.js');
        window.clicked = [];
        drawGraph(document.body, {
            seed:'H', release_id:'core', read_context:{evidence_release_id:'ev1'},
            nodes:[{id:'H',kind:'Herb'}, {id:'C',kind:'Compound'}, {id:'T',kind:'Target'}],
            edges:[{id:'hc',kind:'CONTAINS',source:'H',target:'C'},
                   {id:'ct',kind:'HAS_TARGET_ASSOCIATION',source:'C',target:'T'},
                   {id:'unknown',kind:'unknown',source:'C',target:'T'}]
        }, edge => window.clicked.push(edge.id));
    }""")
    edges = page.locator(".graph-edge")
    expect(edges).to_have_count(3)
    colors = set()
    for index, label in enumerate(("药材—成分", "成分—靶点", "待识别")):
        edge = edges.nth(index)
        assert label in edge.locator("title").text_content() and label in edge.get_attribute("aria-label")
        colors.add(edge.get_attribute("stroke"))
        edge.focus()
        assert "is-active" in edge.get_attribute("class")
        edge.press("Enter" if index % 2 else "Space")
    assert len(colors) == 3
    assert page.evaluate("clicked") == ["hc", "ct", "unknown"]
    hit = page.locator(".graph-edge-hit").first
    assert int(hit.get_attribute("stroke-width")) >= 12
    middle = hit.evaluate("""el => {
        const p = el.getPointAtLength(el.getTotalLength() / 2).matrixTransform(el.getScreenCTM());
        return [p.x, p.y + 5];
    }""")
    page.mouse.click(*middle)
    assert page.evaluate("clicked.at(-1)") == "hc"
    page.locator(".graph-edge-list summary").click()
    page.locator(".graph-edge-list button").nth(1).click()
    assert page.evaluate("clicked.at(-1)") == "ct"
    with page.expect_download() as download:
        page.get_by_text("导出 CSV").click()
    rows = csv.DictReader(io.StringIO(download.value.path().read_text(encoding="utf-8-sig")))
    assert {row["id"] for row in rows if row["record_kind"] == "edge"} == {"hc", "ct", "unknown"}
    with page.expect_download() as download:
        page.get_by_text("保存图片").click()
    assert download.value.path().read_bytes().startswith(b"\x89PNG")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", type=Path)
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chrome)
        page = browser.new_page(reduced_motion="reduce")
        page.set_default_timeout(2500)
        page.route("**/*", lambda route: route.abort())
        page.route("http://fixture.invalid/", lambda route: route.fulfill(
            content_type="text/html", body='<meta charset="UTF-8"><link rel="stylesheet" href="/graph.css"><body>'))
        for file in ("examples.js", "ui.js", "evidence-ui.js", "local-graph.js", "graph.css"):
            page.route(f"http://fixture.invalid/{file}", lambda route: route.fulfill(path=WEB / route.request.url.split('/')[-1]))
        page.goto("http://fixture.invalid/")
        sources(page)
        graph(page)
        browser.close()
        print("Source cards, evidence verification, graph controls and exports passed.")


if __name__ == "__main__":
    main()
