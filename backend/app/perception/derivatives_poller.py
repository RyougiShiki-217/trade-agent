"""Periodic REST poller for Binance USDT-M OI, Funding Rate, Long/Short Ratio, and Orderbook Depth."""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from app.perception.binance_ws import BINANCE_FAPI_BASE, MarketDataCache

logger = logging.getLogger(__name__)


class DerivativesPoller:
    """Polls derivatives sentiment & positioning endpoints every 5 minutes (fail-open)."""

    def __init__(
        self,
        cache: MarketDataCache,
        interval_sec: float = 300.0,
        offline: bool = False,
    ) -> None:
        self.cache = cache
        self.interval_sec = interval_sec
        self.offline = offline
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.offline or (self._task is not None and not self._task.done()):
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="derivatives-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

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
        async with httpx.AsyncClient(base_url=BINANCE_FAPI_BASE, timeout=10.0) as client:
            for sym in self.cache.symbols:
                await self._poll_symbol(client, sym)
                await asyncio.sleep(0.25)

    async def _poll_symbol(self, client: httpx.AsyncClient, symbol: str) -> None:
        q = self.cache.quotes.get(symbol)
        if q is None:
            return
        snap = q.derivatives
        try:
            r_fr = await client.get("/fapi/v1/fundingRate", params={"symbol": symbol, "limit": 1})
            if r_fr.status_code == 200 and r_fr.json():
                snap.funding_rate = float(r_fr.json()[-1]["fundingRate"])
        except Exception as exc:
            logger.debug("Funding poll failed for %s: %s", symbol, exc)

        try:
            r_oi = await client.get(
                "/futures/data/openInterestHist",
                params={"symbol": symbol, "period": "15m", "limit": 17},
            )
            if r_oi.status_code == 200:
                items = r_oi.json()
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
            r_ls = await client.get(
                "/futures/data/topLongShortPositionRatio",
                params={"symbol": symbol, "period": "15m", "limit": 2},
            )
            if r_ls.status_code == 200 and r_ls.json():
                snap.top_long_short_ratio = float(r_ls.json()[-1]["longShortRatio"])
        except Exception as exc:
            logger.debug("L/S poll failed for %s: %s", symbol, exc)

        snap.updated_at_monotonic = time.monotonic()

    async def fetch_orderbook_imbalance(self, symbol: str) -> None:
        if self.offline:
            return
        q = self.cache.quotes.get(symbol.upper())
        if q is None:
            return
        try:
            async with httpx.AsyncClient(base_url=BINANCE_FAPI_BASE, timeout=5.0) as client:
                resp = await client.get(
                    "/fapi/v1/depth", params={"symbol": symbol.upper(), "limit": 20}
                )
                resp.raise_for_status()
                data = resp.json()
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
