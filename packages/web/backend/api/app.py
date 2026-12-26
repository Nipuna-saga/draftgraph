"""FastAPI application factory.

Run locally:
    uvicorn backend.api.app:app --reload
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.api.config import Settings, get_settings
from backend.api.routers import admin, auth, gates, jobs, meta, publish, slack, ws
from backend.db import is_postgres, open_registry


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    registry = open_registry(settings)
    # Idempotent (CREATE TABLE IF NOT EXISTS) — safe against the CLI's live DB.
    await registry.initialize()
    app.state.registry = registry

    if is_postgres(settings):
        # The procrastinate App needs an open connection pool to defer a task
        # (runner.start_new/start_resume -> run_pipeline_job.defer_async), not
        # just to consume them — that half only ever ran in backend/worker.py's
        # own lifetime, so POST /jobs 500'd with AppNotOpen the first time
        # anyone actually created a job through this API process.
        from backend.queue_app import app as queue_app

        async with queue_app.open_async():
            yield
    else:
        yield


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    app = FastAPI(
        title="draftgraph API",
        version="0.1.0",
        summary="Job dashboard API with durable human gates.",
        lifespan=lifespan,
    )
    app.state.settings = settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(auth.router, prefix="/api")
    app.include_router(admin.router, prefix="/api")
    app.include_router(jobs.router, prefix="/api")
    app.include_router(gates.router, prefix="/api")
    app.include_router(meta.router, prefix="/api")
    app.include_router(publish.router, prefix="/api")
    app.include_router(slack.router, prefix="/api")
    app.include_router(ws.router)

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
