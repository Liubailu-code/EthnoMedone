"""Render the shared HTML layout and revalidate versioned static assets."""

import hashlib
import re
from functools import lru_cache
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse
from starlette.staticfiles import StaticFiles

_NAV_LINK = re.compile(r'(<a href=")([^"#]+)(")')
_ASSET = re.compile(r'((?:href|src)="/)([a-zA-Z0-9._-]+\.(?:css|js))(")')


@lru_cache(maxsize=64)
def version(path: Path, modified_ns: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


class WebFiles(StaticFiles):
    def __init__(self, root: Path):
        super().__init__(directory=root, html=True)
        self.root = root
        self.pages = {page.name for page in root.glob("*.html")}

    async def get_response(self, path, scope):
        if path.split("/")[0].split("\\")[0] == "_fragments":
            raise HTTPException(404)
        page = "index.html" if path in {".", ""} else path
        if scope["method"] in {"GET", "HEAD"} and page in self.pages:
            return HTMLResponse(await run_in_threadpool(self.render, page), headers={"Cache-Control": "no-cache"})
        response = await super().get_response(path, scope)
        if Path(path).suffix in {".js", ".css"}:
            response.headers["Cache-Control"] = "no-cache"
        return response

    def render(self, page: str) -> str:
        template = (self.root / page).read_text(encoding="utf-8")
        actual = "/" if page == "index.html" else "/" + page
        selected = {
            "entity.html": "/herbs.html",
            "graph.html": "/compare.html",
            "reverse.html": "/compare.html",
            "report-review.html": "/reports.html",
            "relation-review.html": "/sources.html",
        }.get(page, actual)

        def mark(match):
            link = match[0]
            if match[2] == selected:
                link += ' class="active"'
                if selected == actual:
                    link += ' aria-current="page"'
            return link

        def asset(match):
            file = self.root / match[2]
            return f"{match[1]}{match[2]}?v={version(file, file.stat().st_mtime_ns)}{match[3]}"

        fragments = self.root / "_fragments"
        header = _NAV_LINK.sub(mark, (fragments / "header.html").read_text(encoding="utf-8"))
        footer = (fragments / "footer.html").read_text(encoding="utf-8")
        return _ASSET.sub(
            asset, template.replace("  <!-- site-header -->", header).replace("  <!-- site-footer -->", footer)
        )
