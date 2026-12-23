"""Periodic REST poller for Binance USDT-M OI, Funding Rate, Long/Short Ratio, and Orderbook Depth via CCXT."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.domain.enums import BinanceEnv
from app.execution.ccxt_utils import create_binanceusdm_client, normalize_proxy_url
from app.perception.binance_ws import MarketDataCache

logger = logging.getLogger(__name__)


class DerivativesPoller:
    """Polls derivatives sentiment & positioning endpoints every 5 minutes (fail-open)."""

    def __init__(
        self,
        cache: MarketDataCache,
        interval_sec: float = 300.0,
        offline: bool = False,
        ccxt_client: Any | None = None,
    ) -> None:
        self.cache = cache
        self.interval_sec = interval_sec
        self.offline = offline
        self._client: Any | None = ccxt_client
        self._injected_client = ccxt_client is not None
        self.binance_env: BinanceEnv = BinanceEnv.MAINNET
        self.proxy_url: str | None = None
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._active_requests = 0
        self._idle_event = asyncio.Event()
        self._idle_event.set()

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = create_binanceusdm_client(
                timeout_ms=10000,
                binance_env=self.binance_env,
                proxy_url=self.proxy_url,
            )
        return self._client

    async def reconfigure(self, binance_env: BinanceEnv, proxy_url: str | None) -> None:
        norm_proxy = normalize_proxy_url(proxy_url) if proxy_url else None
        if binance_env == self.binance_env and norm_proxy == self.proxy_url:
            return
        was_running = self._task is not None and not self._task.done()
        if was_running:
            await self.stop()
        elif self._client is not None and not self._injected_client:
            client = self._client
            self._client = None
            try:
                await client.close()
            except Exception as exc:
                logger.debug("Error closing derivatives CCXT client: %s", exc)
        self.binance_env = binance_env
        self.proxy_url = norm_proxy
        if was_running and not self.offline:
            await self.start()

    async def start(self) -> None:
        if self.offline or (self._task is not None and not self._task.done()):
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="derivatives-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            await self._task
            self._task = None
        await self._idle_event.wait()
        if self._client is not None and not self._injected_client:
            client = self._client
            self._client = None
            try:
                await client.close()
            except Exception as exc:
                logger.debug("Error closing derivatives CCXT client: %s", exc)

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            await self.poll_once()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_sec)
            except asyncio.TimeoutError:
                continue

    async def poll_once(self) -> None:
        if self.offline:
            return
        client = self._get_client()
        for sym in self.cache.symbols:
            if self._stop_event.is_set():
                break
            await self._poll_symbol(client, sym)
            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=0.25)
                break
            except asyncio.TimeoutError:
                continue

    async def _poll_symbol(self, client: Any, symbol: str) -> None:
        q = self.cache.quotes.get(symbol)
        if q is None:
            return
        snap = q.derivatives
        try:
            fr_items = await client.fapiPublicGetFundingRate({"symbol": symbol, "limit": 1})
            if fr_items:
                snap.funding_rate = float(fr_items[-1]["fundingRate"])
        except Exception as exc:
            logger.debug("Funding poll failed for %s: %s", symbol, exc)

        try:
            items = await client.fapiDataGetOpenInterestHist(
                {"symbol": symbol, "period": "15m", "limit": 17}
            )
            if items:
                cur_oi = float(items[-1]["sumOpenInterestValue"])
                snap.oi_usdt = cur_oi
                if len(items) >= 2 and float(items[-2]["sumOpenInterestValue"]) > 0:
                    prev = float(items[-2]["sumOpenInterestValue"])
                    snap.oi_change_15m_pct = (cur_oi - prev) / prev * 100.0
                if len(items) >= 5 and float(items[-5]["sumOpenInterestValue"]) > 0:
                    prev = float(items[-5]["sumOpenInterestValue"])
                    snap.oi_change_1h_pct = (cur_oi - prev) / prev * 100.0
                if len(items) >= 17 and float(items[0]["sumOpenInterestValue"]) > 0:
                    prev = float(items[0]["sumOpenInterestValue"])
                    snap.oi_change_4h_pct = (cur_oi - prev) / prev * 100.0
        except Exception as exc:
            logger.debug("OI poll failed for %s: %s", symbol, exc)

        try:
            ls_items = await client.fapiDataGetTopLongShortPositionRatio(
                {"symbol": symbol, "period": "15m", "limit": 2}
            )
            if ls_items:
                snap.top_long_short_ratio = float(ls_items[-1]["longShortRatio"])
        except Exception as exc:
            logger.debug("L/S poll failed for %s: %s", symbol, exc)

        snap.updated_at_monotonic = time.monotonic()

    async def fetch_orderbook_imbalance(self, symbol: str) -> None:
        if self.offline:
            return
        q = self.cache.quotes.get(symbol.upper())
        if q is None:
            return
        self._active_requests += 1
        self._idle_event.clear()
        try:
            client = self._get_client()
            data = await client.fapiPublicGetDepth({"symbol": symbol.upper(), "limit": 20})
            bids = [(float(p), float(sz)) for p, sz in data.get("bids", [])]
            asks = [(float(p), float(sz)) for p, sz in data.get("asks", [])]
            bid_vol = sum(p * sz for p, sz in bids)
            ask_vol = sum(p * sz for p, sz in asks)
            q.derivatives.book_imbalance_ratio = (
                round(bid_vol / ask_vol, 3) if ask_vol > 0 else 1.0
            )
            if bids:
                q.derivatives.top_bid_wall = max(bids, key=lambda x: x[0] * x[1])[0]
            if asks:
                q.derivatives.top_ask_wall = max(asks, key=lambda x: x[0] * x[1])[0]
        except Exception as exc:
            logger.debug("Depth fetch failed for %s: %s", symbol, exc)
        finally:
            self._active_requests = max(0, self._active_requests - 1)
            if self._active_requests == 0:
                self._idle_event.set()
