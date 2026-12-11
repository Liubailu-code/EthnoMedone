"""Check the real offline page and a simulated model response in Chromium."""

import argparse
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:18870")
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chrome)
        for width, height in [(1440, 1000), (390, 844)]:
            page = browser.new_page(viewport={"width": width, "height": height})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"{args.base_url}/ask.html")
            stats = page.request.get(f"{args.base_url}/api/stats").json()
            assert stats["data_mode"] == "synthetic"
            pinned = stats["read_context"]
            page.locator("#question-input").fill("H0000001\u6709\u54ea\u4e9b\u6210\u5206\uff1f")
            page.locator("#ask-button").click()
            expect(page.locator("#answer-badge")).to_have_text("\u68c0\u7d22\u5b8c\u6210")
            assert page.locator(".evidence-card").count() > 0

            fixture_stats = {**stats, "capabilities": {**stats["capabilities"], "research_llm": True}}
            page.route("**/api/stats", lambda route: route.fulfill(json=fixture_stats))
            requests = []

            def mock_research(route):
                requests.append(route.request)
                result = {"engine": "pydanticai", "read_context": pinned, "citations": []}
                if len(requests) == 1:
                    result.update(status="needs_clarification", answer="Choose an entity", clarification_query="fixture",
                                  candidates=[{"item": {"id": "H0000001", "name": "Synthetic alpha"}},
                                              {"item": {"id": "H0000002", "name": "Synthetic beta"}}])
                else:
                    result.update(status="completed", answer="Fixture evidence [1]",
                                  citations=[{"id": "fixture", "title": "Fixture citation", "text": "Synthetic only"}])
                route.fulfill(json=result)

            page.route("**/api/research*", mock_research)
            page.reload()
            expect(page.locator('#mode-select option[value="llm"]')).to_be_enabled()
            page.locator("#mode-select").select_option("llm")
            page.locator("#question-input").fill("Find fixture evidence")
            page.locator("#ask-button").click()
            expect(page.locator(".answer-candidates button")).to_have_count(2)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
            page.screenshot(path=args.output / f"research-candidates-{width}.png", full_page=True)
            page.get_by_role("button", name="Synthetic beta").click()
            expect(page.locator("#question-input")).to_have_value("Find H0000002 evidence")
            assert len(requests) == 1
            page.locator("#ask-button").click()
            expect(page.locator(".answer-text a")).to_have_attribute("href", "#citation-1")
            assert parse_qs(urlsplit(requests[1].url).query) == {key: [value] for key, value in pinned.items()}
            assert requests[1].post_data_json["question"] == "Find H0000002 evidence"
            assert not errors, errors
            page.close()
    print("Research browser checks passed (1440x1000 and 390x844).")


if __name__ == "__main__":
    main()
