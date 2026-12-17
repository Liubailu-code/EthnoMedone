"""Exercise relation-review drafts in Chromium with two synthetic API candidates."""
import argparse
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

WEB = Path(__file__).resolve().parents[1] / "web"


def check(page):
    revision, submissions = 0, []

    def candidate(key):
        return {"candidate_id": key, "status": "pending", "candidate_sha256": key * 64, "revision": revision,
                "evidence": {"subject_id": "subject-" + key, "object_id": "target", "predicate": "contains"}}

    def fixture(route):
        nonlocal revision
        req = route.request
        path = urlsplit(req.url).path
        if path in ("/relation-review.html", "/relation-review.js", "/api.js", "/ui.js", "/examples.js"):
            route.fulfill(path=WEB / path[1:])
        elif not path.startswith("/api/relation-review/"):
            route.fulfill(body="", content_type="application/javascript" if path.endswith(".js") else "text/css")
        elif req.method == "POST":
            submissions.append((path, req.post_data_json))
            revision += 1
            route.fulfill(status=409, json={"detail": "Revision changed"})
        elif "?" in req.url:
            route.fulfill(json={"items": [candidate("a"), candidate("b")], "next_after": None})
        else:
            route.fulfill(json={"candidate": candidate(path.rsplit("/", 1)[1]), "events": []})

    page.route("**/*", fixture)
    page.goto("http://localhost/relation-review.html")
    page.set_default_timeout(3000)
    namespace = page.locator("#relation-namespace")
    namespace.fill("first")
    page.click("#relation-search button")
    buttons = page.locator("#relation-queue button")
    buttons.first.click()
    reason = page.locator("#relation-reason")
    action = page.locator("#relation-action")
    reason.fill("Draft for A")
    action.select_option("accept")
    page.fill("#relation-reviewer", "fixture")
    buttons.last.click()
    expect(page.locator("#relation-metadata")).to_contain_text("subject-b")
    expect(reason).to_have_value("")
    expect(action).to_have_value("")
    reason.fill("Decision for B")
    page.click("#relation-decision button")
    assert not submissions
    action.select_option("reject")
    page.click("#relation-decision button")
    expect(page.locator("#relation-message")).to_contain_text("Revision changed")
    assert len(submissions) == 1
    path, body = submissions[0]
    assert path.endswith("/first/b") and body["reason"] == "Decision for B" and body["revision"] == 0
    expect(reason).to_have_value("")
    expect(action).to_have_value("")
    reason.fill("Updated draft")
    action.select_option("accept")
    namespace.fill("second")
    expect(page.locator("#relation-detail")).to_be_hidden()
    page.click("#relation-search button")
    buttons.first.click()
    expect(page.locator("#relation-metadata")).to_contain_text("subject-a")
    expect(reason).to_have_value("")
    expect(action).to_have_value("")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=parser.parse_args().chrome)
        try:
            check(browser.new_page())
            print("Relation review draft isolation passed")
        finally:
            browser.close()
