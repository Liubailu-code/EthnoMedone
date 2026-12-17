import time
from threading import Lock
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app import graph, service
from app.config import llm_configured
from app.settings import env_text
from app.interactive_agent import online_enabled

router = APIRouter()


class StatusCache:
    def __init__(self):
        self._lock = Lock()
        self._entries = {}

    def get(self, name, loader):
        with self._lock:
            expires, result = self._entries.get(name, (0, None))
            if time.monotonic() >= expires:
                result = loader()
                self._entries[name] = (time.monotonic() + 3, result)
            return result


def cached(request: Request, name, loader):
    cache = getattr(request.app.state, "status_cache", None)
    return cache.get(name, loader) if cache is not None else loader()


@router.get("/api/ready")
def readiness(request: Request):
    if service.backend() == "sqlite-baseline":
        data = service.stats()
        return {
            "ready": True,
            "backend": "sqlite-baseline",
            "data_mode": data["data_mode"],
            "capabilities": {"core_graph": False, "vector": False},
        }
    result = cached(request, "graph", graph.status)
    return JSONResponse(result, status_code=200 if result["ready"] else 503)


@router.get("/api/health")
def health():
    return {"status": "ok", "version": "0.1.0"}


@router.get("/api/stats")
def stats(request: Request):
    if service.backend() == "neo4j":
        data = service.stats(graph_status=cached(request, "graph", graph.status))
    else:
        data = service.stats()
    model = llm_configured()
    root = env_text("ETHNOMED_INGEST_ROOT")
    try:
        staging = bool(root and Path(root).expanduser().is_dir())
    except (OSError, RuntimeError, ValueError):
        staging = False
    return {
        **data,
        "capabilities": {**data["capabilities"], "llm": model, "research_llm": model and online_enabled(),
                         "ingest_staging": staging},
    }
