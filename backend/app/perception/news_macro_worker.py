"""Asynchronous fail-open macro calendar, RSS news & Fear/Greed hazard pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Awaitable, Callable

import httpx

from app.domain.enums import HazardLevel
from app.domain.models import MacroHazardState, utc_now_iso

logger = logging.getLogger(__name__)

KEYWORDS = (
    "btc",
    "bitcoin",
    "eth",
    "ethereum",
    "sol",
    "solana",
    "binance",
    "sec",
    "etf",
    "hack",
    "exploit",
    "depeg",
    "cpi",
    "ppi",
    "fomc",
    "fed",
    "powell",
    "nfp",
    "tariff",
    "war",
    "crash",
    "bankrupt",
    "liquidation",
)

DEFAULT_RSS_FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
]

SummarizeCallback = Callable[[list[str]], Awaitable[MacroHazardState | None]]
BlackSwanCallback = Callable[[MacroHazardState], Awaitable[None]]


class NewsMacroWorker:
    """Fetches public crypto news & Fear/Greed Index asynchronously with strict fail-open design."""

    def __init__(
        self,
        summarize_fn: SummarizeCallback | None = None,
        on_black_swan: BlackSwanCallback | None = None,
        poll_interval_sec: float = 600.0,
        active_recon_interval_sec: float = 1800.0,
        offline: bool = False,
        rss_feeds: list[str] | None = None,
    ) -> None:
        self.summarize_fn = summarize_fn
        self.on_black_swan = on_black_swan
        self.poll_interval_sec = poll_interval_sec
        self.active_recon_interval_sec = active_recon_interval_sec
        self.offline = offline
        self.rss_feeds = rss_feeds or DEFAULT_RSS_FEEDS
        self.state = MacroHazardState()
        self._seen_hashes: set[str] = set()
        self._last_recon_mono: float = 0.0
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.offline or (self._task is not None and not self._task.done()):
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="news-macro-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            await self._task
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            await self.refresh_once()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_sec)
            except asyncio.TimeoutError:
                continue

    async def refresh_once(self) -> MacroHazardState:
        if self.offline:
            return self.state

        fng_val, fng_label = await self._fetch_fear_greed()
        if fng_val is not None:
            self.state.fear_greed_index = fng_val
            self.state.fear_greed_label = fng_label

        headlines = await self._fetch_filtered_headlines()
        due_active_recon = (self._last_recon_mono == 0.0) or (
            time.monotonic() - self._last_recon_mono >= self.active_recon_interval_sec
        )
        if self._stop_event.is_set():
            return self.state
        if self.summarize_fn is not None and (bool(headlines) or due_active_recon):
            try:
                new_state = await self.summarize_fn(headlines)
                if new_state is not None:
                    self._last_recon_mono = time.monotonic()
                    new_state.fear_greed_index = self.state.fear_greed_index
                    new_state.fear_greed_label = self.state.fear_greed_label
                    new_state.updated_at = utc_now_iso()
                    self.state = new_state
                    if (
                        new_state.hazard_level == HazardLevel.BLACK_SWAN_ALERT
                        and new_state.confidence >= 0.75
                        and self.on_black_swan is not None
                    ):
                        await self.on_black_swan(new_state)
            except Exception as exc:
                logger.warning("News summarization failed (fail-open): %s", exc)
        else:
            self.state.updated_at = utc_now_iso()
        return self.state

    async def fetch_symbol_search_headlines(self, query: str, limit: int = 5) -> list[str]:
        """Fail-open Google News RSS search for fast breaking catalyst hints."""
        if self.offline:
            return []
        url = (
            "https://news.google.com/rss/search"
            f"?q={urllib.parse.quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
        )
        out: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                r = await client.get(url)
                if r.status_code != 200:
                    return []
                root = ET.fromstring(r.text)
                for item in root.findall(".//item")[:limit]:
                    title_el = item.find("title")
                    if title_el is not None and title_el.text:
                        out.append(title_el.text.strip())
        except Exception as exc:
            logger.debug("Quick symbol RSS search failed (fail-open): %s", exc)
        return out

    async def _fetch_fear_greed(self) -> tuple[int | None, str | None]:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get("https://api.alternative.me/fng/?limit=1")
                r.raise_for_status()
                items = r.json().get("data", [])
                if items:
                    return int(items[0]["value"]), str(items[0]["value_classification"])
        except Exception as exc:
            logger.debug("Fear & Greed fetch failed (fail-open): %s", exc)
        return None, None

    async def _fetch_filtered_headlines(self) -> list[str]:
        fresh: list[str] = []
        async with httpx.AsyncClient(timeout=10.0) as client:
            for url in self.rss_feeds:
                if self._stop_event.is_set():
                    break
                try:
                    r = await client.get(url)
                    if r.status_code != 200:
                        continue
                    root = ET.fromstring(r.text)
                    for item in root.findall(".//item")[:15]:
                        title_el = item.find("title")
                        if title_el is None or not title_el.text:
                            continue
                        title = title_el.text.strip()
                        digest = hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
                        if digest in self._seen_hashes:
                            continue
                        self._seen_hashes.add(digest)
                        lower = title.lower()
                        if any(k in lower for k in KEYWORDS):
                            fresh.append(title)
                except Exception as exc:
                    logger.debug("RSS fetch failed for %s (fail-open): %s", url, exc)
        if len(self._seen_hashes) > 1000:
            self._seen_hashes = set(list(self._seen_hashes)[-500:])
        return fresh[:12]
