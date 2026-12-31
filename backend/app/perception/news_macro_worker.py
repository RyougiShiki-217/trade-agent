"""Asynchronous fail-open macro calendar, RSS news & Fear/Greed hazard pipeline."""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from app.domain.enums import HazardLevel
from app.domain.models import MacroHazardState, utc_now_iso

logger = logging.getLogger(__name__)

DEFAULT_HTTP_HEADERS = {
    "User-Agent": "trade-agent/1.0 (private crypto macro monitor)",
}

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
    "trump",
    "white house",
    "treasury",
    "sanction",
    "interest rate",
    "rate cut",
    "rate hike",
    "recession",
    "inflation",
    "usdt",
    "tether",
    "usdc",
    "coinbase",
    "bybit",
    "okx",
    "reserve",
    "executive order",
    "outage",
    "halted",
)

OFFICIAL_POLICY_KEYWORDS = (
    "fomc",
    "federal reserve",
    "monetary policy",
    "digital asset",
    "bitcoin",
    "crypto",
    "enforcement",
    "etf",
)

CRITICAL_URGENT_PATTERN = re.compile(
    r"(?:"
    r"\bdepeg(?:ged|ging|s)?\b"
    r"|\bbankrupt(?:cy)?\b|\binsolven(?:t|cy)\b"
    r"|\b(?:withdrawals?|trading|deposits?)\s+(?:halted|suspended|paused|frozen)\b"
    r"|\b(?:halted|suspended|paused|frozen)\s+(?:withdrawals?|trading|deposits?)\b"
    r"|\b(?:binance|coinbase|bybit|okx|tether|usdt|usdc|ethereum|solana|bitcoin|exchange|mainnet|bridge|protocol|defi)\s+"
    r"(?:hacked|exploited|drained|outage|halted|insolvent|bankrupt|depegged|seized|indicted)\b"
    r"|\b(?:hack(?:ed)?|exploit(?:ed)?|drains?|drained)\s+(?:for\s+|of\s+)?\$\d"
    r"|\bemergency\s+(?:rate\s+cut|rate\s+hike|fomc|meeting|halt)\b"
    r"|\bflash\s+crash\b|\bblack\s+swan\b"
    r")",
    re.IGNORECASE,
)

OFFICIAL_CRITICAL_PATTERN = re.compile(
    r"\b(?:"
    r"fomc\s+statement|emergency|interest\s+rate|rate\s+cut|rate\s+hike|"
    r"spot\s+(?:bitcoin|ethereum|crypto)\s+etf|"
    r"binance|tether|coinbase|charges|sues|halts|suspends|enforcement"
    r")\b",
    re.IGNORECASE,
)


def is_critical_headline(headline: str) -> bool:
    """Return True only for truly systemic/critical breaking events warranting immediate Helper wake."""
    if headline.startswith(("[Fed]", "[SEC]")):
        return bool(OFFICIAL_CRITICAL_PATTERN.search(headline))
    return bool(CRITICAL_URGENT_PATTERN.search(headline))


# Compatibility alias
is_urgent_headline = is_critical_headline

DEFAULT_RSS_FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://www.theblock.co/rss.xml",
    "https://decrypt.co/feed",
    (
        "https://news.google.com/rss/search"
        "?q=(bitcoin+OR+crypto+OR+binance+OR+ethereum)+(trump+OR+fed+OR+powell+OR+sec+OR+tariff+OR+fomc+OR+cpi+OR+hack+OR+etf)+when:2h"
        "&hl=en-US&gl=US&ceid=US:en"
    ),
    "https://www.federalreserve.gov/feeds/press_all.xml",
    "https://www.sec.gov/news/pressreleases.rss",
]

SummarizeCallback = Callable[[list[str]], Awaitable[MacroHazardState | None]]
BlackSwanCallback = Callable[[MacroHazardState], Awaitable[None]]
BufferUpdateCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _split_headline(headline: str) -> tuple[str, str]:
    if headline.startswith("["):
        end = headline.find("]")
        if end > 1:
            source = headline[1:end].strip() or "RSS"
            title = headline[end + 1 :].strip()
            return source, title or headline
    return "RSS", headline


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _feed_source_label(url: str) -> str:
    low = url.lower()
    if "federalreserve.gov" in low:
        return "Fed"
    if "sec.gov" in low:
        return "SEC"
    if "theblock.co" in low:
        return "TheBlock"
    if "decrypt.co" in low:
        return "Decrypt"
    if "coindesk.com" in low:
        return "CoinDesk"
    if "cointelegraph.com" in low:
        return "Cointelegraph"
    if "news.google.com" in low:
        return "BreakingWire"
    host = urllib.parse.urlparse(url).hostname or "RSS"
    return host.replace("www.", "")


def _parse_item_timestamp(raw_ts: str | None) -> datetime | None:
    if not raw_ts or not raw_ts.strip():
        return None
    val = raw_ts.strip()
    try:
        dt = email.utils.parsedate_to_datetime(val)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        iso_val = val[:-1] + "+00:00" if val.endswith("Z") else val
        dt = datetime.fromisoformat(iso_val)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def extract_feed_entries(
    xml_text: str,
    *,
    limit: int = 15,
    max_age_hours: float | None = 6.0,
    now_utc: datetime | None = None,
) -> list[str]:
    """Parse RSS 2.0 (<item>) or Atom 1.0 (<entry>) headlines, filtering stale items fail-open."""
    root = ET.fromstring(xml_text)
    now = now_utc or datetime.now(timezone.utc)
    titles: list[str] = []

    for elem in root.iter():
        tag = _local_tag(elem.tag)
        if tag not in ("item", "entry"):
            continue
        title_text: str | None = None
        ts_text: str | None = None
        for child in elem:
            ctag = _local_tag(child.tag)
            if ctag == "title" and title_text is None and child.text:
                title_text = child.text.strip()
            elif ctag in ("pubdate", "updated", "published", "date") and ts_text is None and child.text:
                ts_text = child.text.strip()
        if not title_text:
            continue
        if max_age_hours is not None and ts_text:
            pub_dt = _parse_item_timestamp(ts_text)
            if pub_dt is not None:
                age_hours = (now - pub_dt.astimezone(timezone.utc)).total_seconds() / 3600.0
                if age_hours > max_age_hours:
                    continue
        titles.append(title_text)
        if len(titles) >= limit:
            break
    return titles


class NewsMacroWorker:
    """Fetches public crypto news & Fear/Greed Index asynchronously with strict fail-open design."""

    def __init__(
        self,
        summarize_fn: SummarizeCallback | None = None,
        on_black_swan: BlackSwanCallback | None = None,
        on_buffer_update: BufferUpdateCallback | None = None,
        poll_interval_sec: float = 300.0,
        active_recon_interval_sec: float = 3600.0,
        critical_cooldown_sec: float = 1800.0,
        buffer_maxlen: int = 30,
        offline: bool = False,
        rss_feeds: list[str] | None = None,
        max_item_age_hours: float = 6.0,
        is_active_fn: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self.summarize_fn = summarize_fn
        self.on_black_swan = on_black_swan
        self.on_buffer_update = on_buffer_update
        self.poll_interval_sec = poll_interval_sec
        self.active_recon_interval_sec = active_recon_interval_sec
        self.critical_cooldown_sec = critical_cooldown_sec
        self.buffer_maxlen = buffer_maxlen
        self.offline = offline
        self.rss_feeds = rss_feeds or DEFAULT_RSS_FEEDS
        self.max_item_age_hours = max_item_age_hours
        self.is_active_fn = is_active_fn
        self.state = MacroHazardState()
        self._seen_hashes: set[str] = set()
        self._news_buffer: deque[str] = deque(maxlen=buffer_maxlen)
        self._buffer_received_at: dict[str, str] = {}
        self._last_poll_at: str | None = None
        self._last_consumed_at: str | None = None
        self._last_consumed_count: int = 0
        self._last_consume_reason: str | None = None
        self._last_recon_mono: float = 0.0
        self._last_critical_mono: float = 0.0
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def drain_news_buffer(self, *, reason: str | None = None) -> list[str]:
        """Pop and return all buffered headlines from memory, clearing the container."""
        items = list(self._news_buffer)
        self._news_buffer.clear()
        self._buffer_received_at.clear()
        if items:
            self._last_consumed_at = utc_now_iso()
            self._last_consumed_count = len(items)
            self._last_consume_reason = reason or "CONSUMED"
        return items

    def get_buffer_snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the in-memory news buffer (newest first)."""
        items: list[dict[str, Any]] = []
        for headline in reversed(list(self._news_buffer)):
            source, title = _split_headline(headline)
            items.append(
                {
                    "headline": headline,
                    "source": source,
                    "title": title,
                    "is_critical": is_critical_headline(headline),
                    "buffered_at": self._buffer_received_at.get(headline),
                }
            )
        next_consume_in_sec: int | None
        if self._last_recon_mono <= 0.0:
            next_consume_in_sec = None
        else:
            remaining = self.active_recon_interval_sec - (time.monotonic() - self._last_recon_mono)
            next_consume_in_sec = max(0, int(round(remaining)))
        return {
            "count": len(items),
            "capacity": self.buffer_maxlen,
            "poll_interval_sec": int(self.poll_interval_sec),
            "consume_interval_sec": int(self.active_recon_interval_sec),
            "last_poll_at": self._last_poll_at,
            "last_consumed_at": self._last_consumed_at,
            "last_consumed_count": self._last_consumed_count,
            "last_consume_reason": self._last_consume_reason,
            "next_consume_in_sec": next_consume_in_sec,
            "items": items,
        }

    async def _emit_buffer_update(self) -> None:
        if self.on_buffer_update is None:
            return
        try:
            await self.on_buffer_update(self.get_buffer_snapshot())
        except Exception as exc:
            logger.debug("News buffer update callback failed (fail-open): %s", exc)

    def wake_poll(self) -> None:
        """Interrupt the idle sleep between polls so a newly started engine fetches immediately."""
        if not self.offline and self._task is not None and not self._task.done():
            self._wake_event.set()

    async def start(self) -> None:
        if self.offline or (self._task is not None and not self._task.done()):
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._loop(), name="news-macro-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            await self._task
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            await self.refresh_once()
            if self._stop_event.is_set():
                break
            stop_task = asyncio.create_task(self._stop_event.wait())
            wake_task = asyncio.create_task(self._wake_event.wait())
            try:
                _done, pending = await asyncio.wait(
                    {stop_task, wake_task},
                    timeout=self.poll_interval_sec,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                stop_task.cancel()
                wake_task.cancel()
                await asyncio.gather(stop_task, wake_task, return_exceptions=True)
                raise

    async def refresh_once(self) -> MacroHazardState:
        if self.offline:
            return self.state
        if self.is_active_fn is not None and not await self.is_active_fn():
            return self.state

        fng_val, fng_label = await self._fetch_fear_greed()
        if fng_val is not None:
            self.state.fear_greed_index = fng_val
            self.state.fear_greed_label = fng_label

        fresh_headlines = await self._fetch_filtered_headlines()
        now_iso = utc_now_iso()
        self._last_poll_at = now_iso
        if fresh_headlines:
            existing = set(self._news_buffer)
            for h in fresh_headlines:
                if h not in existing:
                    self._news_buffer.append(h)
                    self._buffer_received_at[h] = now_iso
                    existing.add(h)
            buffered_set = set(self._news_buffer)
            if len(self._buffer_received_at) > len(buffered_set):
                self._buffer_received_at = {
                    k: v for k, v in self._buffer_received_at.items() if k in buffered_set
                }

        # Empty-container guard: never wake Helper when there are no new buffered items
        if not self._news_buffer:
            self.state.updated_at = now_iso
            await self._emit_buffer_update()
            return self.state

        if self._stop_event.is_set():
            return self.state

        now_mono = time.monotonic()
        due_fixed = (self._last_recon_mono == 0.0) or (
            now_mono - self._last_recon_mono >= self.active_recon_interval_sec
        )
        has_critical = any(is_critical_headline(h) for h in self._news_buffer)
        critical_ready = has_critical and (
            self._last_critical_mono == 0.0
            or (now_mono - self._last_critical_mono >= self.critical_cooldown_sec)
        )
        if self.summarize_fn is not None and (due_fixed or critical_ready):
            reason = "CRITICAL_FALLBACK" if (critical_ready and not due_fixed) else "SCHEDULED_1H"
            batch = self.drain_news_buffer(reason=reason)
            # Advance timers unconditionally before calling Helper to avoid 5m failure retry loops
            self._last_recon_mono = now_mono
            if critical_ready and not due_fixed:
                self._last_critical_mono = now_mono
            await self._emit_buffer_update()
            try:
                new_state = await self.summarize_fn(batch)
                if new_state is not None:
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
            self.state.updated_at = now_iso
            await self._emit_buffer_update()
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
            async with httpx.AsyncClient(
                timeout=4.0, headers=DEFAULT_HTTP_HEADERS, follow_redirects=True
            ) as client:
                r = await client.get(url)
                if r.status_code != 200:
                    return []
                out = extract_feed_entries(
                    r.text, limit=limit, max_age_hours=self.max_item_age_hours
                )
        except Exception as exc:
            logger.debug("Quick symbol RSS search failed (fail-open): %s", exc)
        return out

    async def _fetch_fear_greed(self) -> tuple[int | None, str | None]:
        try:
            async with httpx.AsyncClient(
                timeout=8.0, headers=DEFAULT_HTTP_HEADERS, follow_redirects=True
            ) as client:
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
        async with httpx.AsyncClient(
            timeout=10.0, headers=DEFAULT_HTTP_HEADERS, follow_redirects=True
        ) as client:
            for url in self.rss_feeds:
                if self._stop_event.is_set():
                    break
                source = _feed_source_label(url)
                is_official_policy = source in ("Fed", "SEC")
                try:
                    r = await client.get(url)
                    if r.status_code != 200:
                        continue
                    titles = extract_feed_entries(
                        r.text, limit=15, max_age_hours=self.max_item_age_hours
                    )
                    for title in titles:
                        digest = hashlib.sha256(title.lower().encode("utf-8")).hexdigest()[:16]
                        if digest in self._seen_hashes:
                            continue
                        self._seen_hashes.add(digest)
                        lower = title.lower()
                        matched = any(k in lower for k in KEYWORDS) or (
                            is_official_policy
                            and any(k in lower for k in OFFICIAL_POLICY_KEYWORDS)
                        )
                        if matched:
                            fresh.append(f"[{source}] {title}")
                except Exception as exc:
                    logger.debug("RSS fetch failed for %s (fail-open): %s", url, exc)
        if len(self._seen_hashes) > 1000:
            self._seen_hashes = set(list(self._seen_hashes)[-500:])
        return fresh[:15]
