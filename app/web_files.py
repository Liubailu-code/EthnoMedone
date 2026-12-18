"""Render the shared HTML layout and revalidate versioned static assets."""

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse
from starlette.staticfiles import StaticFiles


@dataclass(frozen=True)
class Page:
    title: str
    parent: str = ""
    workspace: str = ""
    default: str = ""


# Insertion order is the order of the six primary sections in both menus.
PAGES = {
    "index.html": Page("首页"),
    "herbs.html": Page("本草探索", workspace="explore", default="compounds"),
    "compare.html": Page("关联分析", workspace="analysis", default="compare"),
    "ask.html": Page("证据问答"),
    "reports.html": Page("科研报告"),
    "sources.html": Page("数据溯源"),
    "graph.html": Page("关联图谱", "herbs.html", "explore", "graph"),
    "reverse.html": Page("靶点反查", "compare.html", "analysis", "reverse"),
    "entity.html": Page("实体档案", "herbs.html"),
    "report-review.html": Page("报告审阅", "reports.html"),
    "relation-review.html": Page("PDF 关系审核", "sources.html"),
}


def href(page: str) -> str:
    return "/" if page == "index.html" else "/" + page


def navigation(page: str, section: str) -> str:
    links = []
    for name, item in PAGES.items():
        if item.parent:
            continue
        current = 'page' if page == name else 'location'
        attrs = f' class="active" aria-current="{current}"' if name == section else ''
        links.append(f'<a href="{href(name)}"{attrs}>{item.title}</a>')
    return "\n        ".join(links)


_ASSET = re.compile(r'((?:href|src)="/)([a-zA-Z0-9._-]+\.(?:css|js))(")')


@lru_cache(maxsize=64)
def version(path: Path, modified_ns: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


class WebFiles(StaticFiles):
    def __init__(self, root: Path):
        super().__init__(directory=root, html=True)
        self.root = root
        self.pages = frozenset(PAGES)

    async def get_response(self, path, scope):
        if path.split("/")[0].split("\\")[0] == "_fragments":
            raise HTTPException(404)
        page = "index.html" if path in {".", ""} else path
        if scope["method"] in {"GET", "HEAD"} and page in self.pages:
            query = parse_qs(scope["query_string"].decode("latin1")) if page == "entity.html" else {}
            target = query.get("type", [""])[0] == "target"
            html = await run_in_threadpool(self.render, page, target)
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
        response = await super().get_response(path, scope)
        if Path(path).suffix in {".js", ".css"}:
            response.headers["Cache-Control"] = "no-cache"
        return response

    def render(self, page: str, target: bool = False) -> str:
        meta = PAGES[page]
        parent = "compare.html" if page == "entity.html" and target else meta.parent
        fragments = self.root / "_fragments"
        template = (self.root / page).read_text(encoding="utf-8")
        if meta.workspace:
            workspace = (fragments / f"{meta.workspace}.html").read_text(encoding="utf-8")
            template = template.replace("  <!-- workspace -->", workspace).replace("{{default}}", meta.default)

        def menu(file):
            return (fragments / file).read_text(encoding="utf-8").replace(
                "<!-- sections -->", navigation(page, parent or page)
            )

        header = menu("header.html")
        if parent:
            header += (
                '\n  <nav class="page-trail shell" aria-label="当前位置">'
                '<a href="/">首页</a><span aria-hidden="true">/</span>'
                f'<a class="trail-parent" href="{href(parent)}">{PAGES[parent].title}</a>'
                f'<span aria-hidden="true">/</span><span aria-current="page">{meta.title}</span></nav>'
            )

        def asset(match):
            file = self.root / match[2]
            return f"{match[1]}{match[2]}?v={version(file, file.stat().st_mtime_ns)}{match[3]}"

        footer = menu("footer.html")
        return _ASSET.sub(
            asset, template.replace("  <!-- site-header -->", header).replace("  <!-- site-footer -->", footer)
        )
