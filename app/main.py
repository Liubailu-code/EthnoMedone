from contextlib import ExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app import graph, observability
from app.access import ResearchLimiter
from app.audit import AuditStore, AuditUnavailable
from app.config import ROOT
from app.interactive_agent import InteractiveResearchAgent
from app.logging_setup import configure_logging
from app.middleware import LocalHeadersMiddleware
from app.model_adapter import close_shared_model_adapters
from app.read_context import InvalidContext
from app.routers import graph as graph_routes
from app.routers import ingestion, reports, research, system
from app.settings import Settings
from app.web_files import WebFiles
from app.workflows import IngestionWorkflow, ResearchReportWorkflow


@asynccontextmanager
async def lifespan(app: FastAPI):
    Settings.from_env().validate()
    configure_logging()
    with ExitStack() as cleanup:
        cleanup.callback(observability.shutdown)
        cleanup.callback(graph.close)
        cleanup.callback(close_shared_model_adapters)
        store = AuditStore.from_env()
        cleanup.callback(store.close)
        # Source staging and its approval ledger must share the configured
        # audit backend. Creating an implicit SQLite store here split the
        # ingestion chain from PostgreSQL in production.
        ingestion = IngestionWorkflow(store)
        app.state.audit_store = store
        app.state.report_workflow = ResearchReportWorkflow(store)
        app.state.ingestion_workflow = ingestion
        app.state.research_agent = InteractiveResearchAgent()
        app.state.research_limiter = ResearchLimiter()
        app.state.status_cache = system.StatusCache()
        wakeups = reports.ReportWakeups(store) if store.backend == "postgresql" else None
        if wakeups is not None:
            cleanup.callback(wakeups.close)
        app.state.report_wakeups = wakeups
        try:
            yield
        finally:
            for name in (
                "audit_store",
                "report_workflow",
                "ingestion_workflow",
                "research_agent",
                "research_limiter",
                "status_cache",
                "report_wakeups",
            ):
                delattr(app.state, name)


app = FastAPI(title="EthnoMedOne", version="0.1.0", lifespan=lifespan)
app.add_middleware(LocalHeadersMiddleware)


@app.exception_handler(FileNotFoundError)
async def missing_snapshot(request, exc):
    return JSONResponse(
        {"detail": "数据快照未构建，请运行 scripts/extract_snapshot.py 或 scripts/create_demo.py。"}, status_code=503
    )


@app.exception_handler(graph.GraphUnavailable)
async def graph_unavailable(request, exc):
    return JSONResponse(
        {"detail": str(exc), "ready": False, "status": "unavailable", "backend": "neo4j"}, status_code=503
    )


@app.exception_handler(AuditUnavailable)
async def audit_unavailable(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.exception_handler(InvalidContext)
async def invalid_context(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


for module in (system, graph_routes, research, reports, ingestion):
    app.include_router(module.router)
app.mount("/", WebFiles(ROOT / "web"), name="web")
