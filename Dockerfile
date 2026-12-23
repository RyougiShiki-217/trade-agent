# Stage 1: Build static React SPA with Bun
FROM oven/bun:1-alpine AS frontend-builder
WORKDIR /src/frontend
COPY frontend/package.json ./
RUN bun install
COPY frontend/ ./
RUN bun run build

# Stage 2: Lightweight Python runtime tuned for 2C4G VPS
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRADE_AGENT_DATA_DIR=/data \
    TRADE_AGENT_FRONTEND_DIST=/app/frontend/dist

WORKDIR /app
COPY backend/pyproject.toml ./backend/
RUN pip install --no-cache-dir \
    fastapi uvicorn pydantic httpx websockets aiosqlite numpy \
    cryptography PyJWT argon2-cffi python-multipart "ccxt>=4.4.0" "aiohttp-socks>=0.9.0" "socksio>=1.0.0"

COPY backend/app ./backend/app
COPY --from=frontend-builder /src/frontend/dist ./frontend/dist

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8000

# IMPORTANT: python3 -m app.main enforces workers=1 and auto-increments port if occupied!
WORKDIR /app/backend
CMD ["python3", "-m", "app.main"]
