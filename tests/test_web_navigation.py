"""No database required for server-rendered navigation and workspace contracts."""

import re
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.web_files import PAGES, href

WEB = Path(__file__).resolve().parents[1] / "web"


def test_pages_have_one_section_and_only_local_resources():
    assert set(PAGES) == {p.name for p in WEB.glob("*.html")}
    sections = [href(key) for key, page in PAGES.items() if not page.parent]
    assert len(sections) == 6
    with TestClient(app) as client:
        for key, page in PAGES.items():
            response = client.get(href(key))
            assert response.status_code == 200
            html = response.text
            assert "{{" not in html and "<!-- workspace -->" not in html
            assert 'class="skip-link" href="#main"' in html
            assert 'href="/openapi.json"' in html
            assert not re.search(r'(src|href)="https?:', html)
            nav = html.split('class="site-nav"', 1)[1].split("</nav>", 1)[0]
            footer = html.split('class="footer-links"', 1)[1].split("</div>", 1)[0]
            assert re.findall(r'href="([^"]+)"', nav) == sections
            assert re.findall(r'href="([^"]+)"', footer) == sections + ["/openapi.json"]
            current = "location" if page.parent else "page"
            assert nav.count("aria-current=") == 1
            assert f'href="{href(page.parent or key)}" class="active" aria-current="{current}"' in nav
            assert ('class="page-trail shell"' in html) == bool(page.parent)
            ids = re.findall(r'\bid="([^"]+)"', html)
            assert len(set(ids)) == len(ids)
            for target in re.findall(r'aria-controls="([^"]+)"', html):
                assert target in ids
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/_fragments/analysis.html").status_code == 404
        target = client.get("/entity.html?type=target&id=T0000001").text
        assert 'href="/compare.html" class="active" aria-current="location"' in target


@pytest.mark.parametrize(
    ("primary", "direct", "default", "expected"),
    [
        ("herbs", "graph", 'data-default-tab="graph"', "target-summary-options"),
        ("compare", "reverse", 'data-default-mode="reverse"', "mode-many"),
    ],
)
def test_direct_routes_share_controls(primary, direct, default, expected):
    with TestClient(app) as client:
        normal, linked = [client.get(f"/{name}.html").text for name in (primary, direct)]
        assert default in linked and expected in linked

        def controls(html):
            return set(re.findall(r' id="([^"]+)"', html)) - {"direct-page"}

        assert controls(normal) == controls(linked)


def test_metrics_have_distinct_local_decorative_icons():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    files = re.findall(r'<img src="/(assets/metrics/[\w-]+\.svg)" alt=""', html)
    assert len(set(files)) == 6
    for file in files:
        svg = ElementTree.parse(WEB / file).getroot()
        assert svg.get("viewBox") == "0 0 24 24"
