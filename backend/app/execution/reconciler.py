"""Startup and 60s periodic bidirectional StateReconciler for crash recovery & safety."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Awaitable, Callable

from app.cognitive.reflection_worker import ReflectionWorker
from app.db.repositories import Repository
from app.domain.enums import (
    ExecutionMode,
    OrderPurpose,
    OrderStatus,
    PositionStatus,
    Side,
    ThesisStatus,
)
from app.domain.models import D, Position, utc_now_iso
from app.execution.binance_live_broker import BinanceLiveBroker
from app.perception.binance_ws import MarketDataCache

logger = logging.getLogger(__name__)

FillEventCallback = Callable[[str, str], Awaitable[None]]


class StateReconciler:
    """Reconciles local SQLite ledger against live Binance exchange state."""

    def __init__(
        self,
        repo: Repository,
        cache: MarketDataCache,
        reflection_worker: ReflectionWorker,
        on_event: FillEventCallback | None = None,
    ) -> None:
        self.repo = repo
        self.cache = cache
        self.reflection_worker = reflection_worker
        self.on_event = on_event

    async def reconcile_live(self, broker: BinanceLiveBroker) -> list[str]:
        """Run full reconciliation pass and return human-readable audit notes."""
        notes: list[str] = []
        raw_positions = await broker.get_exchange_positions_raw()
        raw_open_orders = await broker.get_exchange_open_orders_raw()

        ex_pos_map: dict[str, dict[str, Any]] = {}
        for rp in raw_positions:
            amt = D(rp.get("positionAmt", "0"))
            if amt != Decimal("0"):
                ex_pos_map[str(rp["symbol"]).upper()] = rp

        ta_open_order_ids = {
            str(o.get("clientOrderId", ""))
            for o in raw_open_orders
            if str(o.get("clientOrderId", "")).startswith("ta_")
        }
        ta_sl_symbols = {
            str(o.get("symbol", "")).upper()
            for o in raw_open_orders
            if str(o.get("clientOrderId", "")).startswith("ta_")
            and o.get("type") in ("STOP_MARKET", "STOP")
        }

        local_positions = await self.repo.list_open_positions(ExecutionMode.LIVE)
        now = utc_now_iso()

        for pos in local_positions:
            rp = ex_pos_map.get(pos.symbol)
            if rp is None:
                # Scenario B: Position closed externally (e.g., manual close in Binance App or SL/TP fill)
                notes.append(f"检测到 {pos.symbol} 已被外部/交易所平仓，自动对账结转。")
                pos.status = PositionStatus.CLOSED_EXTERNAL
                pos.qty_remaining = Decimal("0")
                pos.unrealized_pnl_usdt = Decimal("0")
                pos.close_reason = "CLOSED_EXTERNAL_RECONCILED"
                pos.closed_at = now
                mark = self.cache.quotes.get(pos.symbol)
                if mark and mark.mark_price > 0:
                    pos.avg_exit_price = mark.mark_price
                await self.repo.upsert_position(pos)

                # Cancel any orphaned ta_ orders linked to this position
                for o in await self.repo.list_orders_for_position(pos.id):
                    if o.status == OrderStatus.NEW:
                        if o.client_order_id in ta_open_order_ids:
                            await broker.cancel_order(pos.symbol, o.id)
                        else:
                            o.status = OrderStatus.CANCELLED
                            o.updated_at = now
                            await self.repo.upsert_order(o)

                th = await self.repo.get_thesis(pos.thesis_id)
                if th:
                    th.status = ThesisStatus.CLOSED
                    th.updated_at = now
                    await self.repo.upsert_thesis(th)

                await self.reflection_worker.reflect_closed_position(pos)
                if self.on_event is not None:
                    await self.on_event(pos.symbol, f"External close reconciled: {pos.symbol}")
                continue

            # Update unrealized PnL & qty from exchange
            ex_qty = abs(D(rp.get("positionAmt", "0")))
            pos.qty_remaining = ex_qty
            pos.unrealized_pnl_usdt = D(rp.get("unRealizedProfit", "0"))
            await self.repo.upsert_position(pos)

            # Scenario C: Open position missing protective STOP_MARKET order!
            if pos.symbol not in ta_sl_symbols:
                th = await self.repo.get_thesis(pos.thesis_id)
                fallback_sl = th.invalidation_price if th else pos.current_stop_loss
                mark_q = self.cache.quotes.get(pos.symbol)
                cur_mark = mark_q.mark_price if mark_q and mark_q.mark_price > 0 else D(rp.get("markPrice", "0"))

                breached = cur_mark > 0 and (
                    (pos.side == Side.LONG and cur_mark <= fallback_sl)
                    or (pos.side == Side.SHORT and cur_mark >= fallback_sl)
                )
                if breached:
                    notes.append(f"高危告警: {pos.symbol} 缺失止损且已跌破失效位 {fallback_sl}，立即市价保护平仓！")
                    await broker.close_position(pos.symbol, Decimal("100"), reason="RECONCILE_BREACHED_SL")
                else:
                    notes.append(f"高危告警: {pos.symbol} 缺失止损单，已自动按失效位 {fallback_sl} 补挂 STOP_MARKET。")
                    await broker.update_tpsl(pos.symbol, fallback_sl, None)

        return notes
