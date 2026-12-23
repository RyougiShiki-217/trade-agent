"""FastAPI application entrypoint hosting API routes, WebSocket hub, and compiled static SPA."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import IO, AsyncIterator

import uvicorn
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

logger = logging.getLogger(__name__)


def _is_port_actively_listening(port: int) -> bool:
    """Return True if a service is actively accepting connections on IPv4 or IPv6 loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.08)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return True
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe6:
            probe6.settimeout(0.08)
            if probe6.connect_ex(("::1", port, 0, 0)) == 0:
                return True
    except OSError:
        # IPv6 disabled on host; ignore.
        pass
    return False


def bind_available_socket(
    host: str = "0.0.0.0",
    start_port: int = 8000,
    max_tries: int = 100,
) -> tuple[socket.socket, int]:
    """Bind the first free TCP port starting at `start_port` (race-free pre-bound socket)."""
    if start_port < 1 or start_port > 65535:
        raise ValueError(f"Invalid start_port: {start_port}")
    end_port = min(65535, start_port + max(1, max_tries) - 1)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET

    for port in range(start_port, end_port + 1):
        if _is_port_actively_listening(port):
            continue
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            sock.set_inheritable(True)
            return sock, port
        except OSError:
            sock.close()
            continue

    raise RuntimeError(f"在端口范围 {start_port}..{end_port} 内未找到可用端口")


def acquire_instance_lock(data_dir: Path) -> IO[str]:
    """Acquire a non-blocking exclusive flock guarding against dual-process DB/exchange access."""
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".server.lock"
    fp = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fp.close()
        raise RuntimeError(
            f"检测到同一数据目录 ({data_dir}) 已有 trade-agent 实例在运行，已阻止重复启动！"
        ) from exc
    fp.seek(0)
    fp.truncate()
    fp.write(str(os.getpid()))
    fp.flush()
    return fp


def run_server(
    host: str = "0.0.0.0",
    start_port: int = 8000,
    max_tries: int = 100,
) -> None:
    """Launch Uvicorn (--workers 1) on the first available port starting from `start_port`."""
    data_dir = get_data_dir()
    lock_fp = acquire_instance_lock(data_dir)
    sock: socket.socket | None = None
    active_port_file = data_dir / ".active_port"
    pid_file = data_dir / ".server.pid"
    try:
        sock, actual_port = bind_available_socket(
            host=host, start_port=start_port, max_tries=max_tries
        )
        active_port_file.write_text(str(actual_port), encoding="utf-8")
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        if actual_port != start_port:
            logger.warning(
                "端口 %d 已被占用，已自动递增切换至可用端口 %d", start_port, actual_port
            )
        logger.info("trade-agent 启动监听: http://%s:%d (workers=1)", host, actual_port)
        config = uvicorn.Config(
            app,
            host=host,
            port=actual_port,
            workers=1,
            timeout_graceful_shutdown=None,
        )
        server = uvicorn.Server(config)
        server.run(sockets=[sock])
    finally:
        if sock is not None:
            sock.close()
        active_port_file.unlink(missing_ok=True)
        pid_file.unlink(missing_ok=True)
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fp.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="trade-agent server with auto-incrementing port")
    parser.add_argument("--host", default=os.environ.get("TRADE_AGENT_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("TRADE_AGENT_PORT", "8000")),
        help="起始监听端口（被占用时自动向后递增）",
    )
    parser.add_argument(
        "--max-port-tries",
        type=int,
        default=int(os.environ.get("TRADE_AGENT_MAX_PORT_TRIES", "100")),
        help="最大递增尝试次数",
    )
    args = parser.parse_args()
    run_server(host=args.host, start_port=args.port, max_tries=args.max_port_tries)


if __name__ == "__main__":
    main()
