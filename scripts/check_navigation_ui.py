"""Check the multi-page UI with a local synthetic Neo4j server and Chromium."""

import argparse
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

PAGES = {
    "/": "/",
    "/herbs.html?q=H0000001": "/herbs.html",
    "/graph.html?q=H0000001": "/herbs.html",
    "/entity.html?type=target&id=T0000001": "/compare.html",
    "/compare.html": "/compare.html",
    "/reverse.html?tab=many": "/compare.html",
    "/ask.html": "/ask.html",
    "/reports.html": "/reports.html",
    "/report-review.html": "/reports.html",
    "/sources.html": "/sources.html",
    "/relation-review.html": "/sources.html",
}


def inventory(page, base, output, width):
    page.set_viewport_size({"width": width, "height": 900})
    for path, parent in PAGES.items():
        response = page.goto(base + path)
        assert response.ok, path
        page.wait_for_load_state("networkidle")
        page.evaluate("document.fonts.ready")
        current = page.locator(".site-nav .active")
        expect(current).to_have_attribute("href", parent)
        child = urlsplit(path).path != parent
        expect(current).to_have_attribute("aria-current", "location" if child else "page")
        expect(page.locator(".page-trail [aria-current=page]")).to_have_count(int(child))
        layout = page.evaluate("""() => {
            const nav = document.querySelector('.site-nav').getBoundingClientRect();
            const active = document.querySelector('.site-nav .active').getBoundingClientRect();
            return [document.documentElement.scrollWidth - innerWidth, nav.left - active.left, active.right - nav.right];
        }""")
        assert max(layout) <= 1, (path, width, layout)
        if width <= 390:
            assert page.locator(".site-nav").evaluate("""nav => {
                const {left, right} = nav.getBoundingClientRect();
                return [...nav.children].every(link => {
                    const box = link.getBoundingClientRect();
                    return box.right <= left + 1 || box.left >= right - 1 ||
                        (box.left >= left - 1 && box.right <= right + 1);
                });
            }"""), (path, width)
        assert page.locator("#main").count() == 1
        if path == "/":
            assert page.locator(".stat-card img").evaluate_all(
                "icons => icons.length === 6 && icons.every(img => img.complete && img.naturalWidth > 0)"
            )
        if width <= 390 and path == "/":
            page.locator(".nav-scroll.next").click()
            expect(page.locator(".site-nav a").last).to_be_in_viewport(ratio=0.99)
            page.locator(".nav-scroll.previous").click()
            expect(current).to_be_in_viewport(ratio=0.99)
        if output:
            name = urlsplit(path).path.split(".")[0].strip("/") or "home"
            page.screenshot(path=output / f"{name}-{width}.png", timeout=30000)


def views(page, base):
    page.goto(base + "/reverse.html?tab=compound&q=C0000001")
    expect(page.locator("#compound-result tbody tr")).to_have_count(2)
    page.locator("#mode-compound").press("ArrowLeft")
    expect(page.locator("#mode-many")).to_be_focused()
    expect(page.locator("#panel-many")).to_be_visible()
    page.locator("#mode-many").press("End")
    expect(page.locator("#panel-reverse")).to_be_visible()
    page.locator("#mode-reverse").press("Home")
    expect(page.locator("#panel-compare")).to_be_visible()
    page.go_back()
    expect(page.locator("#panel-reverse")).to_be_visible()
    page.go_forward()
    expect(page.locator("#panel-compare")).to_be_visible()
    page.goto(base + "/compare.html?tab=reverse&q=unknown&source=abc")
    expect(page.locator("#target-candidates")).to_contain_text("未找到")
    expect(page.locator("#error")).to_be_hidden()
    expect(page.locator("#status")).not_to_contain_text("异常")
    page.click("#mode-many")
    page.click("#mode-reverse")
    page.reload()
    expect(page.locator("#target-source")).to_have_value("abc")
    assert parse_qs(urlsplit(page.url).query)["q"] == ["unknown"]
    page.goto(base + "/graph.html?q=H0000001")
    expect(page.locator("#tab-graph")).to_have_attribute("aria-selected", "true")
    page.locator("#tab-graph").press("ArrowRight")
    expect(page.locator("#target-summary-options")).to_be_visible()
    page.get_by_label("精确值上限").fill("20")
    page.fill("#target-activity", "IC50")
    page.click("#target-summary-button")
    expect(page.locator("#target-summary")).to_contain_text("0 个靶点")
    page.locator("#tab-paths").press("Home")
    trigger = page.locator("#compounds a.source-trigger").first
    trigger.focus()
    trigger.press("Enter")
    drawer = page.get_by_role("dialog")
    expect(drawer).to_be_visible()
    for key in ("Tab", "Shift+Tab"):
        for _ in range(8):
            page.keyboard.press(key)
            assert drawer.evaluate("node => node.contains(document.activeElement)")
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    expect(trigger).to_be_focused()
    page.goto(base + "/entity.html?type=compound&id=C0000001")
    expect(page.locator("#rel-tab-primary")).to_be_visible()
    page.locator("#rel-tab-primary").press("End")
    expect(page.locator("#panel-rel-targets")).to_be_visible()
    expect(page.locator("#rel-tab-targets")).to_be_focused()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chrome)
        page = browser.new_page(reduced_motion="reduce")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(8000)
        assert page.request.get(base + "/api/stats").json()["data_mode"] == "synthetic"
        for width in (320, 390, 768, 1440):
            inventory(page, base, args.output, width)
        for width in (390, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            views(page, base)
        assert not errors, errors
        browser.close()
    print("Navigation, history, mobile widths, keyboard and drawer checks passed.")


if __name__ == "__main__":
    main()
