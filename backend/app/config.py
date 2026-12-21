"""Runtime configuration, Fernet secret box, and password hashing utilities."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

try:
    from argon2 import PasswordHasher
    from argon2.exceptions import VerifyMismatchError, InvalidHashError

    _ARGON2_HASHER = PasswordHasher()
    _HAS_ARGON2 = True
except Exception:
    _ARGON2_HASHER = None
    _HAS_ARGON2 = False

try:
    import bcrypt

    _HAS_BCRYPT = True
except Exception:
    _HAS_BCRYPT = False


def get_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def get_data_dir() -> Path:
    env_dir = os.environ.get("TRADE_AGENT_DATA_DIR")
    if env_dir:
        path = Path(env_dir)
    else:
        path = get_project_root() / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_db_path() -> Path:
    env_path = os.environ.get("TRADE_AGENT_DB_PATH")
    if env_path:
        path = Path(env_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return get_data_dir() / "trade_agent.db"


def get_frontend_dist_dir() -> Path:
    env_dir = os.environ.get("TRADE_AGENT_FRONTEND_DIST")
    if env_dir:
        return Path(env_dir)
    return get_project_root() / "frontend" / "dist"


def get_jwt_secret(data_dir: Path | None = None) -> str:
    env_secret = os.environ.get("JWT_SECRET_KEY")
    if env_secret:
        return env_secret
    base = data_dir or get_data_dir()
    key_file = base / ".jwt.key"
    if key_file.exists():
        val = key_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    generated = secrets.token_urlsafe(48)
    key_file.write_text(generated, encoding="utf-8")
    os.chmod(key_file, 0o600)
    return generated


def get_admin_initial_password() -> str:
    return os.environ.get("ADMIN_INITIAL_PASSWORD", "admin123")


def is_offline_mode() -> bool:
    return os.environ.get("TRADE_AGENT_OFFLINE", "").lower() in {"1", "true", "yes"}


class SecretBox:
    """Encrypts and decrypts exchange and LLM API secrets at rest using Fernet."""

    def __init__(self, key: str | bytes | None = None, data_dir: Path | None = None) -> None:
        if key is None:
            env_key = os.environ.get("MASTER_ENCRYPTION_KEY")
            if env_key:
                key_bytes = env_key.encode("utf-8")
            else:
                base = data_dir or get_data_dir()
                key_file = base / ".master.key"
                if key_file.exists():
                    key_bytes = key_file.read_bytes().strip()
                else:
                    key_bytes = Fernet.generate_key()
                    key_file.write_bytes(key_bytes)
                    os.chmod(key_file, 0o600)
        elif isinstance(key, str):
            key_bytes = key.encode("utf-8")
        else:
            key_bytes = key
        self._fernet = Fernet(key_bytes)
        self._key_bytes = key_bytes

    @property
    def key(self) -> bytes:
        return self._key_bytes

    def encrypt(self, plaintext: str | None) -> str | None:
        if plaintext is None or plaintext == "":
            return None
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str | None) -> str | None:
        if not ciphertext:
            return None
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            raise ValueError("Failed to decrypt secret: invalid MASTER_ENCRYPTION_KEY or corrupted token")

    @staticmethod
    def mask_secret(secret: str | None) -> str:
        if not secret:
            return ""
        if len(secret) <= 6:
            return "***"
        prefix = secret[:3]
        suffix = secret[-4:]
        return f"{prefix}...{suffix}"


def hash_password(password: str) -> str:
    if _HAS_ARGON2 and _ARGON2_HASHER is not None:
        return _ARGON2_HASHER.hash(password)
    if _HAS_BCRYPT:
        return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    raise RuntimeError("Neither argon2 nor bcrypt is available for password hashing")


def verify_password(password: str, password_hash: str) -> bool:
    if not password or not password_hash:
        return False
    if password_hash.startswith("$argon2") and _HAS_ARGON2 and _ARGON2_HASHER is not None:
        try:
            return _ARGON2_HASHER.verify(password_hash, password)
        except (VerifyMismatchError, InvalidHashError):
            return False
    if password_hash.startswith("$2") and _HAS_BCRYPT:
        try:
            return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
        except ValueError:
            return False
    return False
