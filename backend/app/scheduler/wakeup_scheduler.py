"""5-level priority wakeup scheduler with debounce, cooldown, and Single-Flight mutex."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from app.domain.enums import TriggerType

logger = logging.getLogger(__name__)

PRIORITY_MAP: dict[TriggerType, int] = {
    TriggerType.MANUAL_WAKE: 0,
    TriggerType.ORDER_FILL_OR_CLOSE: 0,
    TriggerType.MACRO_BLACK_SWAN: 1,
    TriggerType.PRICE_WATCH_HIT: 2,
    TriggerType.VOLATILITY_OI_ANOMALY: 3,
    TriggerType.ADAPTIVE_HEARTBEAT: 4,
}


@dataclass(order=True)
class WakeupEvent:
    priority: int
    seq: int
    trigger_type: TriggerType = field(compare=False)
    summary: str = field(compare=False)
    symbol: str | None = field(compare=False, default=None)
    dedup_key: str | None = field(compare=False, default=None)


WakeupHandler = Callable[[WakeupEvent], Awaitable[None]]


class WakeupScheduler:
    """Guarantees at most one concurrent Chief Trader call (Single-Flight)."""

    def __init__(self, handler: WakeupHandler) -> None:
        self.handler = handler
        self._seq = 0
        self._pending: list[WakeupEvent] = []
        self._lock = asyncio.Lock()
        self._wakeup_signal = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None

        self._last_run_at: float = 0.0
        self._last_anomaly_global_at: float = 0.0
        self._last_anomaly_by_sym: dict[str, float] = {}
        self._last_alert_at: dict[str, float] = {}
        self._last_black_swan_at: float = 0.0
        self._seen_black_swan_keys: set[str] = set()
        self.is_thinking = False

    def start(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stop_event.clear()
        self._worker_task = asyncio.create_task(self._worker_loop(), name="wakeup-scheduler")

    def execution_lock(self) -> asyncio.Lock:
        """Expose Single-Flight mutex to serialize capital transfers with AI decisions."""
        return self._lock

    async def wait_current_in_flight(self) -> None:
        """Clear unstarted events and block until any currently executing decision completes."""
        self._pending.clear()
        async with self._lock:
            pass

    async def stop(self) -> None:
        self._stop_event.set()
        self._pending.clear()
        self._wakeup_signal.set()
        if self._worker_task is not None:
            await self._worker_task
            self._worker_task = None

    def enqueue(
        self,
        trigger_type: TriggerType,
        summary: str,
        *,
        symbol: str | None = None,
        dedup_key: str | None = None,
        now_monotonic: float | None = None,
    ) -> bool:
        """Accept an event subject to cooldown/dedup rules. Returns True if queued."""
        now = now_monotonic if now_monotonic is not None else time.monotonic()

        if trigger_type == TriggerType.MACRO_BLACK_SWAN:
            if dedup_key and dedup_key in self._seen_black_swan_keys:
                return False
            if self._last_black_swan_at > 0 and now - self._last_black_swan_at < 600.0:
                return False
            self._last_black_swan_at = now
            if dedup_key:
                self._seen_black_swan_keys.add(dedup_key)

        elif trigger_type == TriggerType.PRICE_WATCH_HIT:
            key = dedup_key or symbol or "alert"
            last = self._last_alert_at.get(key, 0.0)
            if last > 0 and now - last < 180.0:
                return False
            self._last_alert_at[key] = now

        elif trigger_type == TriggerType.VOLATILITY_OI_ANOMALY:
            if self._last_anomaly_global_at > 0 and now - self._last_anomaly_global_at < 120.0:
                return False
            sym_key = (symbol or "GLOBAL").upper()
            last_sym = self._last_anomaly_by_sym.get(sym_key, 0.0)
            if last_sym > 0 and now - last_sym < 900.0:
                return False
            self._last_anomaly_global_at = now
            self._last_anomaly_by_sym[sym_key] = now

        elif trigger_type == TriggerType.ADAPTIVE_HEARTBEAT:
            # Skip routine heartbeat if woken by a higher priority trigger within last 3m
            if self._last_run_at > 0 and now - self._last_run_at < 180.0:
                return False

        self._seq += 1
        ev = WakeupEvent(
            priority=PRIORITY_MAP[trigger_type],
            seq=self._seq,
            trigger_type=trigger_type,
            summary=summary,
            symbol=symbol,
            dedup_key=dedup_key,
        )
        # Coalesce duplicate trigger types waiting in queue, keeping latest summary
        existing_idx = next(
            (i for i, e in enumerate(self._pending) if e.trigger_type == trigger_type and e.symbol == symbol),
            None,
        )
        if existing_idx is not None:
            merged_summary = f"{self._pending[existing_idx].summary} | {summary}"
            self._pending[existing_idx] = WakeupEvent(
                priority=ev.priority,
                seq=ev.seq,
                trigger_type=trigger_type,
                summary=merged_summary[:600],
                symbol=symbol,
                dedup_key=dedup_key,
            )
        else:
            self._pending.append(ev)
        self._pending.sort()
        self._wakeup_signal.set()
        return True

    async def process_next_now(self) -> bool:
        """Process one pending event immediately under Single-Flight lock (useful in tests)."""
        async with self._lock:
            if not self._pending:
                return False
            ev = self._pending.pop(0)
            # If multiple lower-priority events queued simultaneously, drain stale heartbeats
            if ev.priority <= 2:
                self._pending = [e for e in self._pending if e.trigger_type != TriggerType.ADAPTIVE_HEARTBEAT]
            self.is_thinking = True
            try:
                await self.handler(ev)
            except Exception as exc:
                logger.exception("Wakeup handler error for %s: %s", ev.trigger_type, exc)
            finally:
                self.is_thinking = False
                self._last_run_at = time.monotonic()
            return True

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self._pending:
                self._wakeup_signal.clear()
                if self._stop_event.is_set():
                    break
                await self._wakeup_signal.wait()
                continue
            # Brief 0.5s coalesce window on ORDER_FILL_OR_CLOSE
            if self._pending[0].trigger_type == TriggerType.ORDER_FILL_OR_CLOSE:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
                if self._stop_event.is_set():
                    break
            await self.process_next_now()
