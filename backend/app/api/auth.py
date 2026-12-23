"""JWT cookie auth with Argon2/bcrypt verification and IP rate-limiting."""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request, WebSocket, status

from app.config import get_jwt_secret, verify_password
from app.db.repositories import Repository

COOKIE_NAME = "ta_session"
JWT_ALG = "HS256"
TOKEN_EXPIRE_HOURS = 24


class LoginRateLimiter:
    """Limits login attempts to 5/minute per IP with exponential lockout."""

    def __init__(self, max_attempts: int = 5, window_sec: float = 60.0) -> None:
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self._attempts: dict[str, list[float]] = defaultdict(list)
        self._lock_until: dict[str, float] = {}
        self._strikes: dict[str, int] = defaultdict(int)

    def check_allowed(self, ip: str) -> None:
        now = time.monotonic()
        locked = self._lock_until.get(ip, 0.0)
        if now < locked:
            wait = int(locked - now) + 1
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"登录尝试过于频繁，请 {wait} 秒后重试",
            )
        recent = [t for t in self._attempts[ip] if now - t < self.window_sec]
        self._attempts[ip] = recent
        if len(recent) >= self.max_attempts:
            self._strikes[ip] += 1
            backoff = min(900.0, 30.0 * (2 ** (self._strikes[ip] - 1)))
            self._lock_until[ip] = now + backoff
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"连续失败次数过多，已锁定 {int(backoff)} 秒",
            )

    def record_failure(self, ip: str) -> None:
        self._attempts[ip].append(time.monotonic())

    def record_success(self, ip: str) -> None:
        self._attempts.pop(ip, None)
        self._lock_until.pop(ip, None)
        self._strikes.pop(ip, None)


def create_access_token(secret: str, subject: str = "admin") -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": subject,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=TOKEN_EXPIRE_HOURS)).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALG)


def decode_access_token(token: str, secret: str) -> dict | None:
    try:
        return jwt.decode(token, secret, algorithms=[JWT_ALG])
    except Exception:
        return None


def extract_token_from_request(request: Request) -> str | None:
    cookie_tok = request.cookies.get(COOKIE_NAME)
    if cookie_tok:
        return cookie_tok
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def extract_token_from_ws(ws: WebSocket) -> str | None:
    cookie_tok = ws.cookies.get(COOKIE_NAME)
    if cookie_tok:
        return cookie_tok
    q_tok = ws.query_params.get("token")
    if q_tok:
        return q_tok
    return None


def get_jwt_secret_from_app(request: Request) -> str:
    return getattr(request.app.state, "jwt_secret", None) or get_jwt_secret()


async def require_auth(request: Request) -> str:
    token = extract_token_from_request(request)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或会话已过期")
    payload = decode_access_token(token, get_jwt_secret_from_app(request))
    if payload is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效或过期的令牌")
    orch = getattr(request.app.state, "orchestrator", None)
    if orch is not None:
        cfg = await orch.repo.get_config()
        if not cfg.admin_password_hash:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="系统尚未设置管理员密码")
    return str(payload.get("sub", "admin"))


async def authenticate_admin(repo: Repository, password: str) -> bool:
    cfg = await repo.get_config()
    return verify_password(password, cfg.admin_password_hash)
