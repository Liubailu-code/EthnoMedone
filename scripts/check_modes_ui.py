"""Playwright checks for local graph/SQLite modes. No staging request leaves the browser."""

import argparse
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


def identifiers(page, base):
    page.goto(base + "/compare.html?tab=reverse&q=PTGS2")
    candidates = page.locator("#target-candidates .candidate-chip")
    expect(candidates).to_have_count(2)
    ids = candidates.locator("span").all_text_contents()
    assert len(set(ids)) == 2
    expect(page.locator("#reverse-result")).to_be_empty()
    candidates.last.click()
    expect(page.locator("#target-query")).to_have_value(ids[-1])
    expect(page.locator("#reverse-result .result-summary-bar")).to_be_visible()

    page.click("#mode-compound")
    for value in ("631-71-0", "AGUBCDYYAKENKG-YVNJGZBMSA-N"):
        page.fill("#compound-query", value)
        with page.expect_response(lambda r: urlsplit(r.url).path == "/api/graph/resolve"
                                  and parse_qs(urlsplit(r.url).query).get("q") == [value]) as resolved:
            page.click("#compound-form button")
        result = resolved.value.json()
        assert result["resolution"] == "unique_exact" and result["items"][0]["item"]["id"] == "C0002526"
        expect(page.locator("#compound-result .result-summary-bar")).to_be_visible()
        assert parse_qs(urlsplit(page.url).query)["q"] == ["C0002526"]
    print("UI-13: PTGS2 disambiguation and both compound identifiers passed")


def staging(page, base):
    stats = page.request.get(base + "/api/stats").json()
    requests, prompts = [], []
    token = "local-browser-fixture"
    run_id = "a" * 32
    digest = "b" * 64

    def prompt(dialog):
        prompts.append(len(requests))
        dialog.accept(token)

    def intercept(route):
        request = route.request
        if request.method == "GET":
            if urlsplit(request.url).path == "/api/stats":
                return route.fulfill(json=stats)
            return route.continue_()
        if urlsplit(request.url).path != "/api/workflows/ingest/stage":
            return route.abort()
        requests.append((request.post_data_json, request.headers.get("authorization")))
        if requires_token and len(requests) == 1:
            return route.fulfill(status=401, json={"detail": "Authentication required"})
        route.fulfill(json={"run_id": run_id, "status": "waiting_review", "version": 3,
                            "content_hash": digest, "chunk_count": 2})

    page.on("dialog", prompt)
    page.route("**/*", intercept)
    try:
        for enabled, requires_token in ((True, False), (True, True), (False, False)):
            requests.clear()
            prompts.clear()
            stats["capabilities"]["ingest_staging"] = enabled
            page.goto(base + "/sources.html")
            result = page.locator("#stage-result")
            if not enabled:
                expect(result).to_contain_text("暂存已关闭")
                expect(page.locator("#stage-form")).to_be_hidden()
                assert not requests and not prompts
                continue
            page.fill("#stage-path", "fixture/demo.txt")
            page.click("#stage-form button")
            expect(result).to_contain_text("待审核")
            expect(result).to_contain_text(run_id)
            expect(result).to_contain_text(digest)
            expect(result).not_to_contain_text(token)
            body = {"source_path": "fixture/demo.txt"}
            assert prompts == ([1] if requires_token else [])
            assert requests == [(body, None)] + ([(body, "Bearer " + token)] if requires_token else [])
    finally:
        page.unroute("**/*", intercept)
        page.remove_listener("dialog", prompt)
    print("UI-15: intercepted staging without auth, 401 retry, and disabled form passed")


def questions(page, base, *, sqlite):
    page.goto(base + "/ask.html")
    expect(page.locator("#demo-scope-note")).to_have_attribute("data-mode", "synthetic")
    buttons = page.locator("[data-question]")
    expect(buttons).to_have_count(3)
    names = ("黄芩", "黄连") if sqlite else ("合成甲药", "合成乙药")
    for name in names:
        expect(buttons.nth(1)).to_contain_text(name)
    for button in buttons.all():
        question = button.get_attribute("data-question")
        with page.expect_response("**/api/research*") as pending:
            button.click()
        data = pending.value.json()
        assert data["status"] == "completed" and data["citations"], (question, data.get("status"))
        expect(page.locator("#answer-question")).to_have_text(question)
        expect(page.locator("#answer-badge")).to_have_text("检索完成")
    print("QA-06: three cited answers passed for", "SQLite" if sqlite else "synthetic graph")


def sqlite_scope(page, base):
    page.goto(base + "/")
    expect(page.locator("#snapshot-note")).to_contain_text("SQLite")
    for scope in ("compound", "target"):
        expect(page.locator(f'#global-scope option[value="{scope}"]')).to_be_disabled()
    expect(page.locator(".feature-graph")).to_have_attribute("aria-disabled", "true")
    page.goto(base + "/herbs.html?q=H0003668")
    expect(page.locator("#detail-title")).to_contain_text("黄芩")
    expect(page.locator("#compounds tbody tr")).to_have_count(2)
    for tab in ("paths", "graph"):
        expect(page.locator("#tab-" + tab)).to_be_hidden()
    for path in ("compare", "sources"):
        page.goto(f"{base}/{path}.html")
        expect(page.locator("#status")).to_contain_text("SQLite")
        expect(page.locator("#status")).not_to_contain_text("连接异常")
        if path == "compare":
            expect(page.locator(".graph-main")).to_contain_text("需要 Neo4j")
        else:
            expect(page.locator("#count-version")).to_contain_text("Neo4j")
            expect(page.locator("#source-form")).to_be_hidden()
    print("UI-22: SQLite search, compound table, and graph-only notices passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Audited local active-v2 graph")
    parser.add_argument("--demo-url", help="Isolated synthetic_demo graph")
    parser.add_argument("--sqlite-url", help="Isolated create_demo.py SQLite snapshot")
    parser.add_argument("--chrome", type=Path)
    args = parser.parse_args()
    if not (args.base_url or args.demo_url or args.sqlite_url):
        parser.error("provide at least one local service URL")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chrome)
        page = browser.new_page(reduced_motion="reduce", service_workers="block")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(15000)
        staging(page, (args.demo_url or args.base_url or args.sqlite_url).rstrip("/"))
        if args.base_url:
            identifiers(page, args.base_url.rstrip("/"))
        if args.demo_url:
            questions(page, args.demo_url.rstrip("/"), sqlite=False)
        if args.sqlite_url:
            base = args.sqlite_url.rstrip("/")
            sqlite_scope(page, base)
            questions(page, base, sqlite=True)
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
