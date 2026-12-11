import time
from threading import Lock

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app import graph, service
from app.config import llm_configured
from app.interactive_agent import langgraph_available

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
        service.stats()
        return {
            "ready": True,
            "backend": "sqlite-baseline",
            "data_mode": "historical-subset",
            "capabilities": {"core_graph": False, "vector": False},
        }
    result = cached(request, "graph", graph.status)
    return JSONResponse(result, status_code=200 if result["ready"] else 503)


@router.get("/api/health")
def health():
    return {"status": "ok", "version": "0.1.0"}


@router.get("/api/stats")
def stats(request: Request):
    data = cached(request, "stats", service.stats) if service.backend() == "neo4j" else service.stats()
    model = llm_configured()
    return {
        **data,
        "capabilities": {**data["capabilities"], "llm": model, "research_llm": model and langgraph_available()},
    }
