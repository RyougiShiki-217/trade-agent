"""FastAPI application entrypoint hosting API routes, WebSocket hub, and compiled static SPA."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as api_router
from app.api.ws_hub import WebSocketHub
from app.config import SecretBox, get_data_dir, get_db_path, get_frontend_dist_dir, get_jwt_secret
from app.db.database import Database
from app.orchestrator import TradingOrchestrator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def create_app(
    *,
    db_path: Path | str | None = None,
    data_dir: Path | None = None,
    frontend_dist: Path | None = None,
    offline: bool | None = None,
) -> FastAPI:
    resolved_data = data_dir or get_data_dir()
    resolved_db = Path(db_path) if db_path is not None else get_db_path()
    resolved_dist = frontend_dist or get_frontend_dist_dir()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        secret_box = SecretBox(data_dir=resolved_data)
        db = Database(resolved_db)
        await db.connect()
        ws_hub = WebSocketHub()
        orchestrator = TradingOrchestrator(
            db, secret_box, broadcast=ws_hub.broadcast, offline=offline
        )
        app.state.secret_box = secret_box
        app.state.jwt_secret = get_jwt_secret(resolved_data)
        app.state.db = db
        app.state.ws_hub = ws_hub
        app.state.orchestrator = orchestrator
        await orchestrator.startup()
        try:
            yield
        finally:
            await orchestrator.shutdown()
            await db.close()

    app = FastAPI(title="trade-agent", version="0.1.0", lifespan=lifespan)
    app.include_router(api_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    if resolved_dist.exists() and (resolved_dist / "index.html").exists():
        assets_dir = resolved_dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str) -> FileResponse:
            if full_path.startswith("api/") or full_path.startswith("ws/"):
                raise HTTPException(status_code=404, detail="Not found")
            candidate = resolved_dist / full_path
            if full_path and candidate.is_file():
                return FileResponse(str(candidate))
            return FileResponse(str(resolved_dist / "index.html"))

    return app


app = create_app()
