"""Binance USDT-M multi-stream WebSocket hub and rolling in-memory market cache."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Awaitable, Callable

import websockets

from app.domain.enums import BinanceEnv
from app.domain.models import D
from app.execution.ccxt_utils import (
    create_binanceusdm_client,
    format_ws_proxy_url,
    get_binance_ws_base,
    normalize_proxy_url,
    resolve_binance_proxy,
)
from app.perception.indicators import Candle

logger = logging.getLogger(__name__)

BINANCE_FAPI_BASE = "https://fapi.binance.com"
BINANCE_WS_BASE = "wss://fstream.binance.com/stream"
INTERVALS = ("5m", "15m", "1h", "4h")


@dataclass
class DerivativesSnapshot:
    funding_rate: float = 0.0
    next_funding_time_ms: int = 0
    oi_usdt: float = 0.0
    oi_change_15m_pct: float = 0.0
    oi_change_1h_pct: float = 0.0
    oi_change_4h_pct: float = 0.0
    top_long_short_ratio: float = 1.0
    book_imbalance_ratio: float = 1.0
    top_bid_wall: float | None = None
    top_ask_wall: float | None = None
    updated_at_monotonic: float = 0.0


@dataclass
class SymbolQuote:
    mark_price: Decimal = Decimal("0")
    best_bid: Decimal = Decimal("0")
    best_ask: Decimal = Decimal("0")
    bid_qty: Decimal = Decimal("0")
    ask_qty: Decimal = Decimal("0")
    funding_rate: Decimal = Decimal("0")
    next_funding_time_ms: int = 0
    cvd_5m_buy: float = 0.0
    cvd_5m_sell: float = 0.0
    cvd_15m_buy: float = 0.0
    cvd_15m_sell: float = 0.0
    cvd_5m_bucket: int = 0
    cvd_15m_bucket: int = 0
    last_update_monotonic: float = 0.0
    derivatives: DerivativesSnapshot = field(default_factory=DerivativesSnapshot)
    recent_marks: deque[tuple[float, float]] = field(
        default_factory=lambda: deque(maxlen=360)
    )

    def book_imbalance(self) -> float:
        total = float(self.bid_qty + self.ask_qty)
        if total <= 0:
            return 0.5
        return float(self.bid_qty) / total


class MarketDataCache:
    """In-memory bounded market cache (~60MB max for whitelist symbols)."""

    def __init__(self, symbols: list[str], maxlen: int = 300) -> None:
        self.symbols = [s.upper() for s in symbols]
        self.maxlen = maxlen
        self.candles: dict[tuple[str, str], deque[Candle]] = {}
        self.quotes: dict[str, SymbolQuote] = {}
        for sym in self.symbols:
            self.quotes[sym] = SymbolQuote()
            for iv in INTERVALS:
                self.candles[(sym, iv)] = deque(maxlen=maxlen)

    def ensure_symbol(self, symbol: str) -> str:
        sym = symbol.upper()
        if sym not in self.quotes:
            self.symbols.append(sym)
            self.quotes[sym] = SymbolQuote()
            for iv in INTERVALS:
                self.candles[(sym, iv)] = deque(maxlen=self.maxlen)
        return sym

    def set_candles(self, symbol: str, interval: str, candles: list[Candle]) -> None:
        sym = self.ensure_symbol(symbol)
        dq = self.candles[(sym, interval)]
        dq.clear()
        for c in candles[-self.maxlen :]:
            dq.append(c)

    def upsert_candle(self, symbol: str, interval: str, candle: Candle) -> None:
        sym = self.ensure_symbol(symbol)
        dq = self.candles[(sym, interval)]
        if dq and dq[-1].open_time_ms == candle.open_time_ms:
            dq[-1] = candle
        else:
            dq.append(candle)

    def get_candles(self, symbol: str, interval: str) -> list[Candle]:
        sym = symbol.upper()
        dq = self.candles.get((sym, interval))
        return list(dq) if dq else []

    def update_mark_price(
        self,
        symbol: str,
        mark_price: Decimal,
        funding_rate: Decimal,
        next_funding_ms: int,
        *,
        now_monotonic: float | None = None,
    ) -> None:
        sym = self.ensure_symbol(symbol)
        q = self.quotes[sym]
        now_mono = now_monotonic if now_monotonic is not None else time.monotonic()
        q.mark_price = mark_price
        q.funding_rate = funding_rate
        q.next_funding_time_ms = next_funding_ms
        q.derivatives.funding_rate = float(funding_rate)
        q.derivatives.next_funding_time_ms = next_funding_ms
        q.last_update_monotonic = now_mono
        if mark_price > Decimal("0"):
            q.recent_marks.append((now_mono, float(mark_price)))
        if q.best_bid <= 0:
            q.best_bid = mark_price
        if q.best_ask <= 0:
            q.best_ask = mark_price

    def get_rapid_price_move_pct(
        self,
        symbol: str,
        window_sec: float = 300.0,
        *,
        now_monotonic: float | None = None,
    ) -> tuple[float, float] | None:
        """Return (signed_move_pct, elapsed_sec) for the largest move ending at latest mark."""
        q = self.quotes.get(symbol.upper())
        if q is None or not q.recent_marks:
            return None
        now_mono = now_monotonic if now_monotonic is not None else time.monotonic()
        samples = [
            (ts, p) for ts, p in q.recent_marks if p > 0.0 and 0.0 <= now_mono - ts <= window_sec
        ]
        if len(samples) < 2:
            return None
        cur_ts, cur_p = samples[-1]
        hi_ts, hi_p = max(samples, key=lambda x: x[1])
        lo_ts, lo_p = min(samples, key=lambda x: x[1])
        drop_pct = (cur_p - hi_p) / hi_p * 100.0
        rally_pct = (cur_p - lo_p) / lo_p * 100.0
        if abs(drop_pct) >= abs(rally_pct):
            return drop_pct, max(0.0, cur_ts - hi_ts)
        return rally_pct, max(0.0, cur_ts - lo_ts)

    def update_book_ticker(
        self, symbol: str, bid: Decimal, ask: Decimal, bid_qty: Decimal, ask_qty: Decimal
    ) -> None:
        sym = self.ensure_symbol(symbol)
        q = self.quotes[sym]
        q.best_bid = bid
        q.best_ask = ask
        q.bid_qty = bid_qty
        q.ask_qty = ask_qty
        if q.mark_price <= 0 and bid > 0 and ask > 0:
            q.mark_price = (bid + ask) / Decimal("2")
        q.last_update_monotonic = time.monotonic()

    def record_agg_trade(
        self, symbol: str, trade_time_ms: int, quote_qty: float, is_buyer_maker: bool
    ) -> None:
        sym = self.ensure_symbol(symbol)
        q = self.quotes[sym]
        b5 = trade_time_ms // 300_000
        b15 = trade_time_ms // 900_000
        if b5 != q.cvd_5m_bucket:
            q.cvd_5m_bucket = b5
            q.cvd_5m_buy = 0.0
            q.cvd_5m_sell = 0.0
        if b15 != q.cvd_15m_bucket:
            q.cvd_15m_bucket = b15
            q.cvd_15m_buy = 0.0
            q.cvd_15m_sell = 0.0
        if is_buyer_maker:
            # Taker sold
            q.cvd_5m_sell += quote_qty
            q.cvd_15m_sell += quote_qty
        else:
            # Taker bought
            q.cvd_5m_buy += quote_qty
            q.cvd_15m_buy += quote_qty

    def get_mark_prices(self) -> dict[str, Decimal]:
        return {
            sym: q.mark_price
            for sym, q in self.quotes.items()
            if q.mark_price > Decimal("0")
        }

    def is_stale(self, symbol: str | None = None, max_age_sec: float = 60.0) -> bool:
        now = time.monotonic()
        targets = [symbol.upper()] if symbol else self.symbols
        for sym in targets:
            q = self.quotes.get(sym)
            if q is None or q.last_update_monotonic == 0.0:
                return True
            if now - q.last_update_monotonic > max_age_sec:
                return True
        return False


MarkPriceCallback = Callable[[str, Decimal, Decimal, Decimal], Awaitable[None]]
CandleCloseCallback = Callable[[str, str, Candle], Awaitable[None]]


class BinanceWebSocketHub:
    """Connects to Binance USDT-M combined WS stream with REST backfill and auto-reconnect."""

    def __init__(
        self,
        cache: MarketDataCache,
        on_mark_price: MarkPriceCallback | None = None,
        on_candle_close: CandleCloseCallback | None = None,
        offline: bool = False,
        binance_env: BinanceEnv = BinanceEnv.MAINNET,
        proxy_url: str | None = None,
    ) -> None:
        self.cache = cache
        self.on_mark_price = on_mark_price
        self.on_candle_close = on_candle_close
        self.offline = offline
        self.binance_env = binance_env
        self.proxy_url = normalize_proxy_url(proxy_url) if proxy_url else None
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._ws: Any | None = None
        self.connected = False
        self._initial_backfill_done = False

    def build_stream_url(self) -> str:
        streams: list[str] = []
        for sym in self.cache.symbols:
            s = sym.lower()
            streams.append(f"{s}@markPrice@1s")
            streams.append(f"{s}@bookTicker")
            streams.append(f"{s}@aggTrade")
            for iv in INTERVALS:
                streams.append(f"{s}@kline_{iv}")
        return f"{get_binance_ws_base(self.binance_env)}?streams={'/'.join(streams)}"

    async def reconfigure(self, binance_env: BinanceEnv, proxy_url: str | None) -> None:
        norm_proxy = normalize_proxy_url(proxy_url) if proxy_url else None
        if binance_env == self.binance_env and norm_proxy == self.proxy_url:
            return
        was_running = self._task is not None and not self._task.done()
        if was_running:
            await self.stop()
        self.binance_env = binance_env
        self.proxy_url = norm_proxy
        self._initial_backfill_done = False
        if was_running and not self.offline:
            await self.start()

    async def backfill_klines(self, limit: int = 250) -> None:
        if self.offline:
            return
        client = create_binanceusdm_client(
            timeout_ms=15000,
            binance_env=self.binance_env,
            proxy_url=self.proxy_url,
        )
        backfilled_any = False
        try:
            for sym in self.cache.symbols:
                if self._stop_event.is_set():
                    break
                for iv in INTERVALS:
                    if self._stop_event.is_set():
                        break
                    try:
                        raw = await client.fapiPublicGetKlines(
                            {"symbol": sym, "interval": iv, "limit": limit}
                        )
                        candles = [
                            Candle(
                                open_time_ms=int(k[0]),
                                open=float(k[1]),
                                high=float(k[2]),
                                low=float(k[3]),
                                close=float(k[4]),
                                volume=float(k[5]),
                                close_time_ms=int(k[6]),
                                quote_volume=float(k[7]),
                                taker_buy_quote=float(k[10]),
                                is_closed=True,
                            )
                            for k in raw
                        ]
                        self.cache.set_candles(sym, iv, candles)
                        if iv == "5m" and candles:
                            self.cache.quotes[sym].mark_price = D(candles[-1].close)
                            self.cache.quotes[sym].last_update_monotonic = time.monotonic()
                        backfilled_any = True
                    except Exception as exc:
                        logger.warning("Failed to backfill %s %s klines: %s", sym, iv, exc)
        finally:
            if backfilled_any:
                self._initial_backfill_done = True
            await client.close()

    async def start(self) -> None:
        if self.offline or (self._task is not None and not self._task.done()):
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="binance-ws-hub")

    async def stop(self) -> None:
        self._stop_event.set()
        self.connected = False
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._task is not None:
            await self._task
            self._task = None

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                if self._initial_backfill_done:
                    self._initial_backfill_done = False
                else:
                    await self.backfill_klines()
                if self._stop_event.is_set():
                    break
                url = self.build_stream_url()
                logger.info("Connecting Binance WS (%d symbols)...", len(self.cache.symbols))
                ws_proxy = format_ws_proxy_url(resolve_binance_proxy(self.proxy_url))
                async with websockets.connect(
                    url,
                    proxy=ws_proxy,
                    ping_interval=20,
                    ping_timeout=15,
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    backoff = 1.0
                    logger.info("Binance WS connected.")
                    try:
                        while not self._stop_event.is_set():
                            raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
                            msg = json.loads(raw)
                            await self._handle_message(msg)
                    finally:
                        self._ws = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                if self._stop_event.is_set():
                    break
                logger.warning("Binance WS disconnected: %s; retrying in %.1fs", exc, backoff)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                    break
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 2.0)

    async def _handle_message(self, msg: dict) -> None:
        stream = str(msg.get("stream", ""))
        data = msg.get("data", {})
        if not data:
            return
        if "@markPrice" in stream:
            sym = str(data["s"]).upper()
            mp = D(data["p"])
            fr = D(data.get("r", "0"))
            nft = int(data.get("T", 0))
            self.cache.update_mark_price(sym, mp, fr, nft)
            if self.on_mark_price is not None:
                q = self.cache.quotes[sym]
                await self.on_mark_price(sym, mp, q.best_bid, q.best_ask)
        elif "@bookTicker" in stream:
            sym = str(data["s"]).upper()
            self.cache.update_book_ticker(
                sym, D(data["b"]), D(data["a"]), D(data["B"]), D(data["A"])
            )
        elif "@aggTrade" in stream:
            sym = str(data["s"]).upper()
            qty_quote = float(data["p"]) * float(data["q"])
            self.cache.record_agg_trade(sym, int(data["T"]), qty_quote, bool(data["m"]))
        elif "@kline_" in stream:
            k = data["k"]
            sym = str(k["s"]).upper()
            iv = str(k["i"])
            candle = Candle(
                open_time_ms=int(k["t"]),
                open=float(k["o"]),
                high=float(k["h"]),
                low=float(k["l"]),
                close=float(k["c"]),
                volume=float(k["v"]),
                close_time_ms=int(k["T"]),
                quote_volume=float(k.get("q", 0)),
                taker_buy_quote=float(k.get("Q", 0)),
                is_closed=bool(k.get("x", False)),
            )
            self.cache.upsert_candle(sym, iv, candle)
            if candle.is_closed and self.on_candle_close is not None:
                await self.on_candle_close(sym, iv, candle)
