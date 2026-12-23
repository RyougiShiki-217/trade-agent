"""Lightweight single-exchange CCXT helpers for Binance USDT-M Perpetual Futures.

IMPORTANT: Always import ONLY `ccxt.async_support.binanceusdm` (never `import ccxt`)
to avoid loading 100+ exchange definitions and wasting ~80 MB RSS on 2C4G VPS hosts.
"""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any

from ccxt.async_support.binanceusdm import binanceusdm
from ccxt.base import errors as ccxt_errors

from app.domain.enums import BinanceEnv

DEFAULT_BINANCE_FAPI_BASE = "https://fapi.binance.com"
DEFAULT_BINANCE_WS_BASE = "wss://fstream.binance.com/stream"
VALID_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h", "socks4", "socks4a"}
_CODE_RE = re.compile(r'"code"\s*:\s*(-?\d+)')

__all__ = [
    "DEFAULT_BINANCE_FAPI_BASE",
    "DEFAULT_BINANCE_WS_BASE",
    "ccxt_errors",
    "create_binanceusdm_client",
    "extract_binance_error_code",
    "format_ws_proxy_url",
    "get_binance_proxy",
    "get_binance_ws_base",
    "mask_proxy_url",
    "normalize_proxy_url",
    "resolve_binance_proxy",
    "to_ccxt_symbol",
    "to_raw_symbol",
]


def get_binance_proxy() -> str | None:
    val = os.environ.get("BINANCE_PROXY", "").strip()
    return val if val else None


def normalize_proxy_url(raw: str | None) -> str | None:
    """Validate and normalize HTTP/HTTPS/SOCKS proxy URLs for CCXT and Binance WebSocket."""
    if raw is None:
        return None
    val = raw.strip()
    if not val:
        return None
    if "://" not in val:
        val = f"http://{val}"
    parsed = urllib.parse.urlparse(val)
    scheme = parsed.scheme.lower()
    if scheme not in VALID_PROXY_SCHEMES or not parsed.hostname:
        raise ValueError("代理地址格式无效，请使用 http://host:port 或 socks5://host:port")
    if parsed.query or parsed.fragment:
        raise ValueError("代理地址不应包含查询参数或锚点，请使用 http://host:port 或 socks5://host:port")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("代理地址需包含有效端口号，例如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080")
    if port is None:
        raise ValueError("代理地址需包含有效端口号，例如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080")
    if parsed.username is not None and parsed.password is None:
        raise ValueError("代理认证必须同时提供用户名和密码（如 http://user:pass@host:port）")
    if parsed.path not in ("", "/"):
        raise ValueError("代理地址不应包含路径，请使用 http://host:port 或 socks5://host:port")
    return urllib.parse.urlunparse(parsed._replace(scheme=scheme, path=""))


def resolve_binance_proxy(
    proxy_url: str | None, *, allow_env_fallback: bool = True
) -> str | None:
    """Resolve effective Binance/CCXT proxy URL with optional BINANCE_PROXY env fallback."""
    if proxy_url and proxy_url.strip():
        return normalize_proxy_url(proxy_url)
    if allow_env_fallback:
        return normalize_proxy_url(get_binance_proxy())
    return None


def format_ws_proxy_url(proxy_url: str | None) -> str | None:
    """Format proxy URL for websockets so SOCKS proxies use remote DNS matching CCXT."""
    norm = normalize_proxy_url(proxy_url) if proxy_url else None
    if not norm:
        return None
    if norm.startswith("socks5://"):
        return "socks5h://" + norm[len("socks5://") :]
    if norm.startswith("socks4://"):
        return "socks4a://" + norm[len("socks4://") :]
    return norm


def mask_proxy_url(proxy_url: str | None) -> tuple[str, bool]:
    """Return (masked_url, has_auth) hiding embedded proxy credentials."""
    if not proxy_url:
        return "", False
    parsed = urllib.parse.urlparse(proxy_url)
    if parsed.password:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port_part = f":{parsed.port}" if parsed.port else ""
        user_part = parsed.username or ""
        netloc = f"{user_part}:****@{host}{port_part}"
        return urllib.parse.urlunparse(parsed._replace(netloc=netloc)), True
    return proxy_url, False


def get_binance_ws_base(binance_env: BinanceEnv | str) -> str:
    return DEFAULT_BINANCE_WS_BASE


def create_binanceusdm_client(
    api_key: str | None = None,
    api_secret: str | None = None,
    base_url: str | None = None,
    timeout_ms: int = 12000,
    binance_env: BinanceEnv | str = BinanceEnv.MAINNET,
    proxy_url: str | None = None,
    allow_env_fallback: bool = True,
) -> binanceusdm:
    """Create a configured async Binance USDT-M futures CCXT client."""
    cfg: dict[str, Any] = {
        "enableRateLimit": True,
        "timeout": timeout_ms,
        "aiohttp_trust_env": False,
        "options": {
            "defaultType": "future",
            "adjustForTimeDifference": True,
            "recvWindow": 5000,
            "warnOnFetchOpenOrdersWithoutSymbol": False,
        },
    }
    if api_key:
        cfg["apiKey"] = api_key
    if api_secret:
        cfg["secret"] = api_secret

    effective_proxy = resolve_binance_proxy(
        proxy_url, allow_env_fallback=allow_env_fallback
    )
    if effective_proxy:
        if effective_proxy.startswith("socks4a://"):
            cfg["socksProxy"] = "socks4://" + effective_proxy[len("socks4a://") :]
        elif effective_proxy.startswith("socks"):
            cfg["socksProxy"] = effective_proxy
        elif effective_proxy.startswith("https://"):
            cfg["httpsProxy"] = effective_proxy
        else:
            cfg["httpProxy"] = effective_proxy

    client = binanceusdm(cfg)
    fapi_data_url = (
        client.urls.get("api", {}).get("fapiData", f"{DEFAULT_BINANCE_FAPI_BASE}/futures/data")
    )

    env_str = binance_env.value if isinstance(binance_env, BinanceEnv) else str(binance_env).upper()
    if env_str == "DEMO":
        client.enable_demo_trading(True)
    elif base_url:
        target = base_url.rstrip("/")
        if target != DEFAULT_BINANCE_FAPI_BASE:
            api_urls = client.urls.get("api")
            if isinstance(api_urls, dict):
                for key, url in list(api_urls.items()):
                    if isinstance(url, str) and url.startswith(DEFAULT_BINANCE_FAPI_BASE):
                        api_urls[key] = target + url[len(DEFAULT_BINANCE_FAPI_BASE) :]

    # Preserve mainnet futures sentiment data URL on sandbox/demo environments.
    if isinstance(client.urls.get("api"), dict) and "fapiData" not in client.urls["api"]:
        client.urls["api"]["fapiData"] = fapi_data_url

    return client


def to_ccxt_symbol(symbol: str, client: Any | None = None) -> str:
    """Convert raw Binance symbol (e.g. `BTCUSDT`) to CCXT unified perpetual symbol (`BTC/USDT:USDT`)."""
    raw = symbol.strip().upper()
    if "/" in raw:
        return raw if ":" in raw else f"{raw}:USDT"
    if client is not None:
        by_id = getattr(client, "markets_by_id", None) or {}
        entries = by_id.get(raw)
        if entries:
            if isinstance(entries, list):
                for m in entries:
                    if isinstance(m, dict) and m.get("swap") and m.get("linear"):
                        return str(m["symbol"])
                if isinstance(entries[0], dict) and entries[0].get("symbol"):
                    return str(entries[0]["symbol"])
            elif isinstance(entries, dict) and entries.get("symbol"):
                return str(entries["symbol"])
    if raw.endswith("USDT") and len(raw) > 4:
        return f"{raw[:-4]}/USDT:USDT"
    return raw


def to_raw_symbol(symbol: str) -> str:
    """Convert CCXT unified symbol (`BTC/USDT:USDT` or `BTC/USDT`) to raw Binance ID (`BTCUSDT`)."""
    s = symbol.strip().upper()
    if ":" in s:
        s = s.split(":", 1)[0]
    return s.replace("/", "")


def extract_binance_error_code(exc: BaseException) -> int | None:
    """Extract Binance numeric error code (e.g. -4046, -4059, -2011) from a CCXT exception."""
    m = _CODE_RE.search(str(exc))
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None
