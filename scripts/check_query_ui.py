"""Browser regression for the audited local snapshot and an optional two-release demo."""

import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright


def compare(page, base):
    for path in ("compare", "reverse"):
        page.goto(f"{base}/{path}.html")
        page.locator("#mode-compare").click()
        for index, pair in enumerate((("黄芩", "黄连", 17), ("甘草", "苦参", 33), ("金银花", "连翘", 42))):
            first, second, count = pair
            chip = page.locator("[data-pair]").nth(index)
            expect(chip).to_have_text(f"{first} × {second}")
            ids = chip.get_attribute("data-pair").split("|")
            with page.expect_response("**/api/graph/compare?*") as comparison:
                chip.click()
            context = parse_qs(urlsplit(comparison.value.url).query)
            assert [context["first_id"][0], context["second_id"][0]] == ids
            expect(page.locator("#comparison tbody tr")).to_have_count(count)
            expected_ids = {row["id"] for row in comparison.value.json()["items"]}
            assert set(page.locator("#comparison tbody td:nth-child(2)").all_text_contents()) == expected_ids
            expect(page.locator("#comparison .result-summary-bar")).to_contain_text(first)
            expect(page.locator("#comparison .result-summary-bar")).to_contain_text(second)
            expect(page.locator("#first")).to_have_value(first)
            expect(page.locator("#second")).to_have_value(second)
    page.goto(f"{base}/compare.html?first=H0002463")
    page.locator("#swap-herbs").click()
    expect(page.locator("#second")).to_have_value("金银花")
    page.locator("#mode-many").click()
    page.fill("#many-herbs", "H0003668\nH0001115\nH0001882")
    page.click("#many-form button")
    expect(page.locator("#many-result tbody tr")).to_have_count(5)
    page.fill("#many-herbs", "H0003668\nH0003668")
    page.click("#many-form button")
    expect(page.locator("#error")).to_contain_text("重复")
    expect(page.locator("#many-result")).to_be_empty()
    page.locator("#mode-compound").click()
    page.fill("#compound-query", "C0047764")
    page.click("#compound-form button")
    rows = page.locator("#compound-result tbody tr")
    for n in range(100, 1300, 100):
        expect(rows).to_have_count(n)
        page.click("#compound-result .table-more-row button")
    expect(rows).to_have_count(1245)
    assert len(set(page.locator("#compound-result tbody td:nth-child(2)").all_text_contents())) == 1245


def herb(page, base):
    page.goto(f"{base}/herbs.html?q=黄芩")
    first, second = (page.locator(f"[data-herb-id={key}]") for key in ("H0003668", "H0003667"))
    first.click()
    held = []
    pattern = "**/H0003668/compounds?*after=*"
    page.route(pattern, lambda route: held.append(route))
    with page.expect_request(pattern):
        page.click("#compounds .table-more-row button")
    second.click()
    expect(page.locator("#compounds-badge")).to_have_text("616")
    # The older response must never append to the newer herb's table.
    with page.expect_response(pattern):
        held[0].continue_()
    page.wait_for_load_state("networkidle")
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    expect(page.locator("#compounds tbody tr")).to_have_count(20)
    page.unroute(pattern)
    first.click()
    page.click("#tab-paths")
    page.click("#target-summary-button")
    expect(page.locator("#target-summary")).to_contain_text("4929")
    second.click()
    expect(page.locator("#detail-title")).to_have_text("滇黄芩")
    expect(page.locator("#target-summary")).to_be_empty()
    page.fill("#paths-source", "NPASS")
    page.click("#paths-filter-button")
    expect(page.locator("#related .result-summary-bar")).to_contain_text("3,427")
    page.click("#target-summary-button")
    expect(page.locator("#target-summary")).to_contain_text("751")
    expect(page.locator("#target-summary")).to_contain_text("前 20")


def pinned_question(page, base, versions):
    current = page.request.get(base + "/api/stats").json()
    assert current["data_mode"] == "synthetic"
    (old,) = [c for c in versions if c != current["read_context"]]
    page.goto(f"{base}/entity.html?type=herb&id=H0000002&{urlencode(old)}")
    page.click('#actions a[href^="/ask"]')
    expect(page.locator("#question-input")).to_have_value("H0000002有哪些成分？")
    with page.expect_response("**/api/research*") as pending:
        page.click("#ask-button")
    answer = pending.value.json()
    assert answer["read_context"] == old
    assert answer["status"] == "completed"
    assert f"{versions.index(old) + 1} 条" in answer["answer"]
    assert parse_qs(urlsplit(pending.value.url).query) == {k: [v] for k, v in old.items()}
    expect(page.locator("#answer-signals button")).to_be_visible()
    page.fill("#question-input", "甲")
    page.click("#ask-button")
    expect(page.locator("#answer-signals button")).to_have_count(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Local audited active-v2 API")
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--demo-url")
    parser.add_argument("--versions", type=Path)
    args = parser.parse_args()
    if not (args.base_url or args.demo_url) or bool(args.versions) != bool(args.demo_url):
        parser.error("provide --base-url or both --demo-url and --versions")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chrome)
        page = browser.new_page(reduced_motion="reduce")
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        if args.base_url:
            compare(page, args.base_url)
            herb(page, args.base_url)
        if args.demo_url:
            pinned_question(page, args.demo_url, json.loads(args.versions.read_text(encoding="utf-8")))
        assert not errors, errors
        browser.close()
    print("Query UI checks passed.")


if __name__ == "__main__":
    main()
