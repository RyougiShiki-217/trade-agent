"""Startup and 60s periodic bidirectional StateReconciler for crash recovery & safety."""

from __future__ import annotations

import logging
import uuid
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
from app.domain.models import D, Order, Position, get_symbol_rules, quantize_tick, utc_now_iso
from app.execution.binance_live_broker import BinanceLiveBroker
from app.perception.binance_ws import MarketDataCache
from app.risk.risk_engine import RiskEngine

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

    def _current_mark(self, symbol: str, rp: dict[str, Any] | None = None) -> Decimal:
        q = self.cache.quotes.get(symbol.upper())
        if q and q.mark_price > Decimal("0"):
            return q.mark_price
        if rp and rp.get("markPrice") is not None:
            mp = D(rp.get("markPrice", "0"))
            if mp > Decimal("0"):
                return mp
        return Decimal("0")

    async def _fetch_exit_fill_fallback(
        self, broker: Any, symbol: str, pos_side: Side, since_iso: str
    ) -> tuple[Decimal | None, Decimal, Decimal]:
        fn = getattr(broker, "fetch_closed_trade_fills", None)
        if fn is None:
            return None, Decimal("0"), Decimal("0")
        try:
            return await fn(symbol, pos_side, since_iso)
        except Exception as exc:
            logger.warning("Reconciler trade fill lookup failed for %s: %s", symbol, exc)
            return None, Decimal("0"), Decimal("0")

    async def _mount_protection_fallback(
        self, broker: Any, pos: Position, sl_price: Decimal, tp_stages: list[Any]
    ) -> None:
        fn = getattr(broker, "mount_protection_for_reconciled_position", None)
        if fn is not None:
            await fn(pos, sl_price, tp_stages)
        else:
            await broker.update_tpsl(pos.symbol, sl_price, tp_stages or None)

    async def _adopt_exchange_position(
        self,
        broker: Any,
        *,
        sym: str,
        rp: dict[str, Any],
        thesis: Any | None,
        entry_order: Order | None,
        ta_sl_symbols: set[str],
        taker_fee: Decimal,
        maker_fee: Decimal,
        max_leverage: int,
        now: str,
        source_label: str,
    ) -> tuple[Position, list[str]]:
        notes: list[str] = []
        amt = D(rp.get("positionAmt", "0"))
        ex_qty = abs(amt)
        side = Side.LONG if amt > Decimal("0") else Side.SHORT
        entry_price = D(rp.get("entryPrice", "0"))
        if entry_price <= Decimal("0") and entry_order and entry_order.requested_price:
            entry_price = entry_order.requested_price
        if entry_price <= Decimal("0"):
            entry_price = self._current_mark(sym, rp)

        lev_raw = rp.get("leverage")
        if lev_raw is not None and int(D(lev_raw)) > 0:
            leverage = int(D(lev_raw))
        elif entry_order and entry_order.leverage and entry_order.leverage > 0:
            leverage = int(entry_order.leverage)
        else:
            leverage = min(5, max_leverage)

        rules = get_symbol_rules(sym, getattr(broker, "symbol_rules", None))
        sl_price = (
            thesis.invalidation_price
            if thesis is not None and thesis.invalidation_price > Decimal("0")
            else quantize_tick(
                entry_price * (Decimal("0.98") if side == Side.LONG else Decimal("1.02")),
                rules.tick_size,
            )
        )
        liq_raw = D(rp.get("liquidationPrice", "0"))
        liq_price = (
            liq_raw
            if liq_raw > Decimal("0")
            else RiskEngine.estimate_liquidation_price(
                entry_price, side, leverage, rules.maint_margin_rate
            )
        )
        if entry_order and entry_order.initial_risk_usdt and entry_order.initial_risk_usdt > Decimal("0"):
            initial_risk = entry_order.initial_risk_usdt
        else:
            initial_risk = (
                abs(entry_price - sl_price) * ex_qty
                + entry_price * ex_qty * maker_fee
                + sl_price * ex_qty * taker_fee
            )
        est_entry_fee = entry_price * ex_qty * maker_fee
        margin_used = (entry_price * ex_qty) / Decimal(max(1, leverage))

        # Ensure thesis exists and is ACTIVE (SQLite FK constraint: thesis -> position -> order)
        if thesis is not None:
            thesis.status = ThesisStatus.ACTIVE
            thesis.updated_at = now
            await self.repo.upsert_thesis(thesis)
            thesis_id = thesis.id
            tp_stages = thesis.tp_stages
        else:
            from app.domain.models import TradeThesis

            thesis_id = str(uuid.uuid4())
            thesis = TradeThesis(
                id=thesis_id,
                mode=ExecutionMode.LIVE,
                symbol=sym,
                side=side,
                status=ThesisStatus.ACTIVE,
                market_regime="RECONCILED",
                htf_bias=side.value,
                entry_logic=f"Recovered exchange position ({source_label})",
                invalidation_price=quantize_tick(sl_price, rules.tick_size),
                tp_stages=[],
                expected_horizon="4h-24h",
                confidence=0.5,
                latest_management_note="Recovered by StateReconciler after restart/crash",
                created_at=now,
                updated_at=now,
            )
            await self.repo.upsert_thesis(thesis)
            tp_stages = []

        pos = Position(
            id=str(uuid.uuid4()),
            thesis_id=thesis_id,
            mode=ExecutionMode.LIVE,
            symbol=sym,
            side=side,
            status=PositionStatus.OPEN,
            leverage=leverage,
            margin_mode="ISOLATED",
            qty_open=ex_qty,
            qty_remaining=ex_qty,
            avg_entry_price=entry_price,
            avg_exit_price=None,
            initial_stop_loss=quantize_tick(sl_price, rules.tick_size),
            current_stop_loss=quantize_tick(sl_price, rules.tick_size),
            liquidation_price=quantize_tick(liq_price, rules.tick_size),
            margin_used_usdt=margin_used,
            initial_risk_usdt=initial_risk,
            realized_pnl_usdt=-est_entry_fee,
            unrealized_pnl_usdt=D(rp.get("unRealizedProfit", "0")),
            fees_paid_usdt=est_entry_fee,
            funding_paid_usdt=Decimal("0"),
            mae_price=entry_price,
            mfe_price=entry_price,
            opened_at=now,
        )
        await self.repo.upsert_position(pos)

        if entry_order is not None:
            entry_order.position_id = pos.id
            entry_order.avg_fill_price = entry_price
            entry_order.filled_qty = ex_qty
            entry_order.fee_usdt = est_entry_fee
            entry_order.status = OrderStatus.FILLED
            entry_order.updated_at = now
            await self.repo.upsert_order(entry_order)

        notes.append(f"对账接管 {sym} ({source_label}) 持仓 {ex_qty} @ {entry_price}。")

        if sym not in ta_sl_symbols:
            cur_mark = self._current_mark(sym, rp)
            breached = cur_mark > Decimal("0") and (
                (pos.side == Side.LONG and cur_mark <= sl_price)
                or (pos.side == Side.SHORT and cur_mark >= sl_price)
            )
            if breached:
                notes.append(
                    f"高危告警: 接管的 {sym} 缺失止损且已跌破失效位 {sl_price}，立即市价保护平仓！"
                )
                await broker.close_position(sym, Decimal("100"), reason="RECONCILE_BREACHED_SL")
            else:
                notes.append(
                    f"高危告警: 接管的 {sym} 缺失止损单，已自动补挂 STOP_MARKET @ {sl_price}。"
                )
                await self._mount_protection_fallback(broker, pos, sl_price, tp_stages)

        if self.on_event is not None:
            await self.on_event(sym, f"Reconciled filled entry ({source_label}): {sym} {ex_qty}")
        return pos, notes

    async def reconcile_live(self, broker: BinanceLiveBroker) -> list[str]:
        """Run full bidirectional reconciliation pass and return human-readable audit notes."""
        notes: list[str] = []
        cfg = await self.repo.get_config()
        maker_fee = D(cfg.risk_params.maker_fee)
        taker_fee = D(cfg.risk_params.taker_fee)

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
        ta_open_symbols = {
            str(o.get("symbol", "")).upper()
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
        local_pos_by_sym = {p.symbol.upper(): p for p in local_positions}
        now = utc_now_iso()

        # ── Phase 0: Reconcile pending LIVE limit entry orders ───────────────
        local_open_orders = await self.repo.list_open_orders(ExecutionMode.LIVE)
        for ord_item in local_open_orders:
            if ord_item.order_purpose != OrderPurpose.ENTRY:
                continue
            still_open = ord_item.client_order_id in ta_open_order_ids
            if still_open:
                if ord_item.expire_at and ord_item.expire_at <= now:
                    notes.append(f"实盘限价埋伏单 {ord_item.symbol} 已过期，自动撤单。")
                    await broker.cancel_order(ord_item.symbol, ord_item.id)
                    ord_item.status = OrderStatus.EXPIRED
                    ord_item.updated_at = now
                    await self.repo.upsert_order(ord_item)
                    if ord_item.thesis_id:
                        th = await self.repo.get_thesis(ord_item.thesis_id)
                        if th and th.status == ThesisStatus.PENDING:
                            th.status = ThesisStatus.CANCELLED
                            th.updated_at = now
                            await self.repo.upsert_thesis(th)
                continue

            # Order is no longer open on exchange: either filled or cancelled externally
            sym = ord_item.symbol.upper()
            rp = ex_pos_map.get(sym)
            if rp is not None and sym not in local_pos_by_sym:
                th = await self.repo.get_thesis(ord_item.thesis_id) if ord_item.thesis_id else None
                adopted_pos, adopt_notes = await self._adopt_exchange_position(
                    broker,
                    sym=sym,
                    rp=rp,
                    thesis=th,
                    entry_order=ord_item,
                    ta_sl_symbols=ta_sl_symbols,
                    taker_fee=taker_fee,
                    maker_fee=maker_fee,
                    max_leverage=cfg.risk_params.max_leverage,
                    now=now,
                    source_label="LIMIT_ENTRY_FILLED",
                )
                local_pos_by_sym[sym] = adopted_pos
                notes.extend(adopt_notes)
            else:
                notes.append(f"检测到实盘限价单 {sym} ({ord_item.client_order_id}) 已在交易所撤销/失效。")
                ord_item.status = OrderStatus.CANCELLED
                ord_item.updated_at = now
                await self.repo.upsert_order(ord_item)
                if ord_item.thesis_id:
                    th = await self.repo.get_thesis(ord_item.thesis_id)
                    if th and th.status == ThesisStatus.PENDING:
                        th.status = ThesisStatus.CANCELLED
                        th.updated_at = now
                        await self.repo.upsert_thesis(th)

        # ── Phase 1: Reconcile existing local OPEN positions ─────────────────
        for pos in local_positions:
            rp = ex_pos_map.get(pos.symbol)
            if rp is None:
                # Scenario B: Position closed externally or via SL/TP while offline
                notes.append(f"检测到 {pos.symbol} 已被外部/交易所平仓，自动对账结转。")
                avg_exit, closed_qty, exit_fee = await self._fetch_exit_fill_fallback(
                    broker, pos.symbol, pos.side, pos.opened_at
                )
                if avg_exit is None or avg_exit <= Decimal("0"):
                    cur_mark = self._current_mark(pos.symbol, None)
                    avg_exit = cur_mark if cur_mark > Decimal("0") else pos.avg_entry_price
                    closed_qty = pos.qty_remaining
                    exit_fee = avg_exit * closed_qty * taker_fee
                else:
                    closed_qty = min(pos.qty_remaining, closed_qty) if closed_qty > Decimal("0") else pos.qty_remaining
                    if exit_fee <= Decimal("0"):
                        exit_fee = avg_exit * closed_qty * taker_fee

                direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
                gross_pnl = direction * (avg_exit - pos.avg_entry_price) * closed_qty
                net_pnl = gross_pnl - exit_fee

                pos.status = PositionStatus.CLOSED_EXTERNAL
                pos.qty_remaining = Decimal("0")
                pos.unrealized_pnl_usdt = Decimal("0")
                pos.avg_exit_price = avg_exit
                pos.realized_pnl_usdt += net_pnl
                pos.fees_paid_usdt += exit_fee
                if pos.initial_risk_usdt > Decimal("0"):
                    pos.r_multiple = pos.realized_pnl_usdt / pos.initial_risk_usdt
                pos.close_reason = "CLOSED_EXTERNAL_RECONCILED"
                pos.closed_at = now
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

            # Position still open: check for partial close (e.g. TP1 filled during downtime)
            ex_qty = abs(D(rp.get("positionAmt", "0")))
            prev_qty = pos.qty_remaining
            pos.unrealized_pnl_usdt = D(rp.get("unRealizedProfit", "0"))
            if ex_qty < prev_qty:
                closed_delta = prev_qty - ex_qty
                avg_exit, _, fetched_fee = await self._fetch_exit_fill_fallback(
                    broker, pos.symbol, pos.side, pos.opened_at
                )
                if avg_exit is None or avg_exit <= Decimal("0"):
                    cur_mark = self._current_mark(pos.symbol, rp)
                    avg_exit = cur_mark if cur_mark > Decimal("0") else pos.avg_entry_price
                delta_fee = (
                    avg_exit * closed_delta * taker_fee
                    if fetched_fee <= Decimal("0")
                    else fetched_fee
                )
                direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
                delta_net_pnl = direction * (avg_exit - pos.avg_entry_price) * closed_delta - delta_fee
                pos.realized_pnl_usdt += delta_net_pnl
                pos.fees_paid_usdt += delta_fee
                pos.qty_remaining = ex_qty
                pos.margin_used_usdt = (pos.avg_entry_price * ex_qty) / Decimal(max(1, pos.leverage))
                await self.repo.upsert_position(pos)
                notes.append(
                    f"检测到 {pos.symbol} 停机/外部部分平仓 {closed_delta}，已结算净盈亏 {delta_net_pnl:.2f} USDT 并同步止损量。"
                )

                # Mark any disappeared TP orders as FILLED
                for o in await self.repo.list_orders_for_position(pos.id):
                    if (
                        o.order_purpose == OrderPurpose.TAKE_PROFIT
                        and o.status == OrderStatus.NEW
                        and o.client_order_id not in ta_open_order_ids
                    ):
                        o.status = OrderStatus.FILLED
                        o.avg_fill_price = avg_exit
                        o.filled_qty = o.qty
                        o.updated_at = now
                        await self.repo.upsert_order(o)

                # Resize active STOP_MARKET to match remaining position quantity
                if pos.symbol in ta_sl_symbols and pos.current_stop_loss > Decimal("0"):
                    try:
                        await broker.update_tpsl(pos.symbol, pos.current_stop_loss, None)
                    except Exception as exc:
                        logger.warning("Failed to resize SL after partial close on %s: %s", pos.symbol, exc)
            else:
                pos.qty_remaining = ex_qty
                await self.repo.upsert_position(pos)

            # Scenario C: Open position missing protective STOP_MARKET order!
            if pos.symbol not in ta_sl_symbols:
                th = await self.repo.get_thesis(pos.thesis_id)
                fallback_sl = th.invalidation_price if th else pos.current_stop_loss
                cur_mark = self._current_mark(pos.symbol, rp)

                breached = cur_mark > Decimal("0") and (
                    (pos.side == Side.LONG and cur_mark <= fallback_sl)
                    or (pos.side == Side.SHORT and cur_mark >= fallback_sl)
                )
                if breached:
                    notes.append(
                        f"高危告警: {pos.symbol} 缺失止损且已跌破失效位 {fallback_sl}，立即市价保护平仓！"
                    )
                    await broker.close_position(pos.symbol, Decimal("100"), reason="RECONCILE_BREACHED_SL")
                else:
                    notes.append(
                        f"高危告警: {pos.symbol} 缺失止损单，已自动按失效位 {fallback_sl} 补挂 STOP_MARKET。"
                    )
                    await broker.update_tpsl(pos.symbol, fallback_sl, None)

        # ── Phase 2: Adopt unrecorded ta_ / thesis-backed exchange positions ─
        local_theses = await self.repo.list_theses(
            ExecutionMode.LIVE, [ThesisStatus.PENDING, ThesisStatus.ACTIVE]
        )
        thesis_by_sym = {t.symbol.upper(): t for t in local_theses}
        for sym, rp in ex_pos_map.items():
            if sym in local_pos_by_sym:
                continue
            matched_thesis = thesis_by_sym.get(sym)
            if sym not in ta_open_symbols and matched_thesis is None:
                continue  # Ignore purely manual positions unrelated to trade-agent
            adopted_pos, adopt_notes = await self._adopt_exchange_position(
                broker,
                sym=sym,
                rp=rp,
                thesis=matched_thesis,
                entry_order=None,
                ta_sl_symbols=ta_sl_symbols,
                taker_fee=taker_fee,
                maker_fee=maker_fee,
                max_leverage=cfg.risk_params.max_leverage,
                now=now,
                source_label="ORPHAN_TA_POSITION",
            )
            local_pos_by_sym[sym] = adopted_pos
            notes.extend(adopt_notes)

        return notes
