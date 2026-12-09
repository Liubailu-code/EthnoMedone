"""Browser regression for the report pages against an isolated synthetic Neo4j API."""

import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


def layout(page):
    page.locator(".brand img").wait_for()
    page.evaluate("document.fonts.ready.then(() => true)")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), page.url
    assert page.locator(".brand img").evaluate("image => image.complete && image.naturalWidth > 0")


def new_report(page, base_url, question, subjects):
    page.goto(f"{base_url}/reports.html")
    page.locator("#report-question").fill(question)
    page.locator("#report-subjects").fill(subjects)
    page.locator("#start-form button").click()


def submit(page, decision, reason=""):
    page.locator("#reviewer").fill("Browser fixture")
    page.locator("#review-decision").select_option(decision)
    if reason:
        page.locator("#review-reason").fill(reason)
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("-" + decision)) as pending:
        page.locator("#review-form button").click()
    assert pending.value.ok, pending.value.text()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:18868")
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reviewed-text", action="store_true",
                        help="Also test the published synthetic report-text fixture")
    parser.add_argument("--text-mode", choices=("lexical", "hybrid", "hybrid-rerank"), default="lexical")
    parser.add_argument("--text-subject", default="H0000002")
    parser.add_argument("--llm-draft", action="store_true", help="Use the configured synthetic extractive draft provider")
    args = parser.parse_args()
    if (args.text_mode != "lexical" or args.llm_draft) and not args.reviewed_text:
        parser.error("--text-mode and --llm-draft require --reviewed-text")
    args.output.mkdir(parents=True, exist_ok=True)
    base = args.base_url.rstrip("/")
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chrome)
        desktop = browser.new_context(viewport={"width": 1440, "height": 1000}, accept_downloads=True)
        page = desktop.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        assert page.request.get(f"{base}/api/stats").json()["data_mode"] == "synthetic"
        new_report(page, base, "Review synthetic research evidence", "\u540c\u540d\u836f\nH0000002")
        expect(page.locator("#candidate-list button")).to_have_count(2)
        page.locator('#candidate-list button[data-entity="H0000001"]').click()
        expect(page.locator("#clarify-subjects")).to_have_value("H0000001\nH0000002")
        page.locator("#clarify-form button").click()
        expect(page.locator("#open-review")).to_be_visible(timeout=15000)
        expect(page.locator("#run-meta")).to_contain_text("\u5408\u6210\u6f14\u793a")
        workspace = page.url
        entity_url = page.locator(".report-entities a").first.get_attribute("href")
        assert set(parse_qs(urlsplit(entity_url).query)) >= {"core_release_id", "evidence_release_id", "identity_release_id"}
        layout(page)
        page.screenshot(path=args.output / "workspace-desktop.png", full_page=True)
        page.locator("#open-review").click()
        expect(page.locator("#review-form")).to_be_visible()
        stale = desktop.new_page()
        stale.goto(page.url)
        expect(stale.locator("#review-form")).to_be_visible()
        submit(page, "approval")
        expect(page.locator("#run-status")).to_have_text("\u5f85\u62a5\u544a\u7ec8\u5ba1", timeout=15000)
        expect(page.locator("#review-form")).to_be_hidden()
        stale.bring_to_front()
        expect(stale.locator("#run-status")).to_have_text("\u5f85\u62a5\u544a\u7ec8\u5ba1", timeout=15000)
        expect(stale.locator("#review-form")).to_be_hidden()
        stale.close()
        page.goto(workspace)
        page.locator("#open-review").click()
        expect(page.locator(".report-claims li")).to_have_count(2)
        page.locator(".report-claims a").first.click()
        page.locator(".report-evidence details[open] button").click()
        expect(page.locator(".report-evidence [role=status]").first).to_have_text("\u5df2\u6309\u5f15\u7528\u7248\u672c\u6838\u5bf9\u4e00\u81f4\u3002")
        layout(page)
        page.screenshot(path=args.output / "review-desktop.png", full_page=True)
        submit(page, "approval")
        expect(page.locator("#run-status")).to_have_text("\u5df2\u5b8c\u6210", timeout=15000)
        page.locator("#back-report").click()
        with page.expect_download() as pending:
            page.locator("#export-report").click()
        path = args.output / "synthetic-report.json"
        pending.value.save_as(path)
        artifact = json.loads(path.read_text(encoding="utf-8"))
        assert artifact["data_kind"] == "synthetic" and len(artifact["evidence"]) == 2
        assert all(artifact[f"{gate}_approval"]["decision"] == "approved" for gate in ("scope", "final"))
        assert {item["id"] for item in artifact["evidence"]} == set(artifact["report"]["citation_ids"])
        page.reload()
        expect(page.locator("#export-report")).to_be_visible()

        mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        page = mobile.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        new_report(page, base, "Review rejection fixture", "H0000002")
        page.locator("#open-review").click()
        expect(page.locator("#review-form")).to_be_visible()
        layout(page)
        page.screenshot(path=args.output / "review-mobile.png", full_page=True)
        submit(page, "rejection", "Outside the fixture scope")
        expect(page.locator("#run-message")).to_have_text("Outside the fixture scope")
        page.locator("#back-report").click()
        expect(page.locator("#export-report")).to_be_hidden()
        layout(page)
        page.screenshot(path=args.output / "workspace-mobile.png", full_page=True)
        with page.expect_response(lambda response: "/events/stream" in response.url and response.ok):
            new_report(page, base, "Review cancellation fixture", "H0000002")
        expect(page.locator("#open-review")).to_be_visible()
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.locator("#cancel-report").click()
        expect(page.locator("#cancel-report")).to_be_visible()
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#cancel-report").click()
        expect(page.locator("#run-status")).to_have_text("\u5df2\u53d6\u6d88")
        expect(page.locator("#run-events li").last).to_contain_text("\u5df2\u53d6\u6d88")
        expect(page.locator("#open-review")).to_be_hidden()
        expect(page.locator("#export-report")).to_be_hidden()
        layout(page)
        page.screenshot(path=args.output / "cancelled-mobile.png", full_page=True)
        if args.reviewed_text:
            page.goto(f"{base}/reports.html")
            page.locator("#report-question").fill("\u9752\u77f3")
            page.locator("#report-subjects").fill(args.text_subject)
            checkbox = page.locator("#report-reviewed-text")
            expect(checkbox).to_be_visible()
            expect(checkbox).not_to_be_checked()
            expect(page.locator("#report-text-mode")).to_be_hidden()
            checkbox.check()
            if args.text_mode != "lexical":
                selector = page.locator("#report-text-mode")
                expect(selector).to_have_value("lexical")
                expect(page.locator("#report-text-disclosure")).to_be_hidden()
                selector.select_option(args.text_mode)
                expect(page.locator("#report-text-disclosure")).to_be_visible()
                layout(page)
                page.screenshot(path=args.output / "report-ranking-mobile.png", full_page=True)
            if args.llm_draft:
                draft = page.locator("#report-llm-draft")
                expect(draft).to_be_visible()
                expect(draft).not_to_be_checked()
                draft.check()
                expect(page.locator("#report-draft-disclosure")).to_be_visible()
                layout(page)
                page.screenshot(path=args.output / "report-draft-opt-in.png", full_page=True)
            page.locator("#start-form button").click()
            page.locator("#open-review").click()
            text = page.locator(".report-reviewed-text details")
            expect(text).to_have_count(1)
            if args.llm_draft:
                expect(text.locator("summary")).to_contain_text("\u5f85\u53d1\u9001\u7ed9\u6a21\u578b")
            text.locator("summary").click()
            text.locator("button").click()
            expect(text.locator("[role=status]")).to_have_text("\u5df2\u6309\u5f15\u7528\u7248\u672c\u6838\u5bf9\u4e00\u81f4\u3002")
            layout(page)
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
            page.screenshot(path=args.output / "reviewed-text-mobile.png", full_page=True)
            submit(page, "approval")
            page.locator("#back-report").click()
            page.locator("#open-review").click()
            expect(text).to_have_count(1)
            if args.llm_draft:
                expect(page.locator(".report-claims q")).to_have_count(1)
                page.locator(".report-claims a").click()
                expect(text).to_have_attribute("open", "")
                expect(page.locator("#review-form")).to_be_visible()
                layout(page)
                page.screenshot(path=args.output / "report-draft-final-mobile.png", full_page=True)
            submit(page, "approval")
            page.locator("#back-report").click()
            with page.expect_download() as pending:
                page.locator("#export-report").click()
            path = args.output / "synthetic-report-with-text.json"
            pending.value.save_as(path)
            artifact = json.loads(path.read_text(encoding="utf-8"))
            appendix = artifact["report"]["reviewed_text"]
            source, = [item for item in artifact["evidence"] if item["id"] in appendix["citation_ids"]]
            assert source["source_version"] == appendix["text_release_id"]
            strategies = {"lexical": "graph-lexical", "hybrid": "graph-rrf", "hybrid-rerank": "graph-rrf-rerank"}
            assert appendix["strategy"] == strategies[args.text_mode]
            if args.text_mode != "lexical":
                assert appendix["ranking"]["mode"] == args.text_mode
            if args.llm_draft:
                assert artifact["report"]["draft_generation"]["mode"] == "extractive-v1"
                assert artifact["report"]["claims"] == [{"text": source["text"], "citation_ids": [source["id"]]}]
        assert not errors, errors
    print("Report browser checks passed (1440x1000 and 390x844).")


if __name__ == "__main__":
    main()
