"""Live-feed local simulated USDT-M perpetual futures broker (PaperBroker)."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Awaitable, Callable

from app.db.repositories import Repository
from app.domain.enums import (
    ExecutionMode,
    OrderPurpose,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionStatus,
    Side,
    ThesisStatus,
)
from app.domain.models import (
    D,
    AccountBalance,
    BracketResult,
    LimitBracketRequest,
    OpenBracketRequest,
    Order,
    Position,
    SymbolRules,
    TPStage,
    get_symbol_rules,
    quantize_step,
    quantize_tick,
    utc_now_iso,
)
from app.perception.binance_ws import MarketDataCache
from app.risk.risk_engine import RiskEngine

logger = logging.getLogger(__name__)

FillOrCloseCallback = Callable[[str, str], Awaitable[None]]


def _short_id() -> str:
    return f"ta_{uuid.uuid4().hex[:12]}"


class PaperBroker:
    """Simulates isolated USDT-M perpetual execution against real Binance WS quotes."""

    def __init__(
        self,
        repo: Repository,
        cache: MarketDataCache,
        on_fill_or_close: FillOrCloseCallback | None = None,
        symbol_rules_overrides: dict[str, SymbolRules] | None = None,
    ) -> None:
        self.repo = repo
        self.cache = cache
        self.on_fill_or_close = on_fill_or_close
        self.symbol_rules_overrides = symbol_rules_overrides or {}
        self._last_funding_slot: str | None = None
        # Pending limit entry metadata persisted via trade_theses; keep SL/lev cache in memory + reconstruct
        self._pending_entry_meta: dict[str, tuple[int, Decimal, Decimal]] = {}

    async def initialize(self, symbols: list[str]) -> None:
        for sym in symbols:
            self.cache.ensure_symbol(sym)
        # Reconstruct persisted funding slot and pending entry metadata on restart
        theses = await self.repo.list_theses(ExecutionMode.PAPER, [ThesisStatus.PENDING])
        open_orders = await self.repo.list_open_orders(ExecutionMode.PAPER)
        cfg = await self.repo.get_config()
        self._last_funding_slot = cfg.last_funding_slot
        maker_fee = D(cfg.risk_params.maker_fee)
        taker_fee = D(cfg.risk_params.taker_fee)
        for o in open_orders:
            if o.order_purpose == OrderPurpose.ENTRY and o.thesis_id:
                th = next((t for t in theses if t.id == o.thesis_id), None)
                if th:
                    lev = (
                        int(o.leverage)
                        if o.leverage is not None and o.leverage > 0
                        else min(5, cfg.risk_params.max_leverage)
                    )
                    sl_price = th.invalidation_price
                    if o.initial_risk_usdt is not None and o.initial_risk_usdt > Decimal("0"):
                        risk_usdt = o.initial_risk_usdt
                    elif o.requested_price is not None and o.requested_price > Decimal("0"):
                        entry_p = o.requested_price
                        risk_usdt = (
                            abs(entry_p - sl_price) * o.qty
                            + entry_p * o.qty * maker_fee
                            + sl_price * o.qty * taker_fee
                        )
                    else:
                        risk_usdt = Decimal("0")
                    self._pending_entry_meta[o.id] = (lev, sl_price, risk_usdt)

    async def _fees_and_slippage(self) -> tuple[Decimal, Decimal, Decimal]:
        cfg = await self.repo.get_config()
        return (
            D(cfg.risk_params.maker_fee),
            D(cfg.risk_params.taker_fee),
            D(cfg.risk_params.slippage_bps) / Decimal("10000"),
        )

    def _entry_fill_price(self, symbol: str, order_side: OrderSide, slippage: Decimal) -> Decimal:
        q = self.cache.quotes.get(symbol.upper())
        if q is None or (q.best_bid <= 0 and q.best_ask <= 0 and q.mark_price <= 0):
            raise RuntimeError(f"No live quote available for {symbol}")
        rules = get_symbol_rules(symbol, self.symbol_rules_overrides)
        if order_side == OrderSide.BUY:
            ref = q.best_ask if q.best_ask > 0 else q.mark_price
            return quantize_tick(ref * (Decimal("1") + slippage), rules.tick_size)
        ref = q.best_bid if q.best_bid > 0 else q.mark_price
        return quantize_tick(ref * (Decimal("1") - slippage), rules.tick_size)

    def _exit_fill_price(self, symbol: str, pos_side: Side, slippage: Decimal) -> Decimal:
        close_side = OrderSide.SELL if pos_side == Side.LONG else OrderSide.BUY
        return self._entry_fill_price(symbol, close_side, slippage)

    async def get_account_balance(self) -> AccountBalance:
        acc = await self.repo.get_capital_account(ExecutionMode.PAPER)
        realized, unrealized, fees, funding = await self.repo.get_aggregate_pnl(ExecutionMode.PAPER)
        open_positions = await self.repo.list_open_positions(ExecutionMode.PAPER)
        used_margin = sum((p.margin_used_usdt for p in open_positions), Decimal("0"))
        wallet = acc.principal_usdt + (realized - acc.withdrawn_profit_usdt)
        available = max(Decimal("0"), wallet - used_margin)
        return AccountBalance(
            total_wallet_balance=wallet,
            available_balance=available,
            used_margin=used_margin,
            unrealized_pnl=unrealized,
            realized_pnl=realized,
            fees_paid=fees,
            funding_paid=funding,
        )

    async def get_positions(self) -> list[Position]:
        return await self.repo.list_open_positions(ExecutionMode.PAPER)

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        return await self.repo.list_open_orders(ExecutionMode.PAPER, symbol)

    async def set_leverage_and_margin_mode(self, symbol: str, leverage: int) -> None:
        return None

    async def open_bracket_order(self, req: OpenBracketRequest) -> BracketResult:
        _, taker_fee, slippage = await self._fees_and_slippage()
        rules = get_symbol_rules(req.symbol, self.symbol_rules_overrides)
        order_side = OrderSide.BUY if req.side == Side.LONG else OrderSide.SELL
        fill_price = self._entry_fill_price(req.symbol, order_side, slippage)
        qty = quantize_step(req.qty, rules.step_size)
        fee = fill_price * qty * taker_fee
        margin = (fill_price * qty) / Decimal(req.leverage)
        liq_price = RiskEngine.estimate_liquidation_price(
            fill_price, req.side, req.leverage, rules.maint_margin_rate
        )
        now = utc_now_iso()
        pos_id = str(uuid.uuid4())
        entry_id = str(uuid.uuid4())

        entry_order = Order(
            id=entry_id,
            client_order_id=_short_id(),
            exchange_order_id=f"paper_{uuid.uuid4().hex[:8]}",
            position_id=pos_id,
            thesis_id=req.thesis_id,
            mode=ExecutionMode.PAPER,
            symbol=req.symbol.upper(),
            order_purpose=OrderPurpose.ENTRY,
            order_type=OrderType.MARKET,
            side=order_side,
            reduce_only=False,
            requested_price=req.entry_price_hint,
            stop_price=None,
            avg_fill_price=fill_price,
            qty=qty,
            filled_qty=qty,
            fee_usdt=fee,
            status=OrderStatus.FILLED,
            created_at=now,
            updated_at=now,
        )

        position = Position(
            id=pos_id,
            thesis_id=req.thesis_id,
            mode=ExecutionMode.PAPER,
            symbol=req.symbol.upper(),
            side=req.side,
            status=PositionStatus.OPEN,
            leverage=req.leverage,
            margin_mode="ISOLATED",
            qty_open=qty,
            qty_remaining=qty,
            avg_entry_price=fill_price,
            avg_exit_price=None,
            initial_stop_loss=quantize_tick(req.stop_loss, rules.tick_size),
            current_stop_loss=quantize_tick(req.stop_loss, rules.tick_size),
            liquidation_price=quantize_tick(liq_price, rules.tick_size),
            margin_used_usdt=margin,
            initial_risk_usdt=req.initial_risk_usdt,
            realized_pnl_usdt=-fee,
            unrealized_pnl_usdt=Decimal("0"),
            fees_paid_usdt=fee,
            funding_paid_usdt=Decimal("0"),
            mae_price=fill_price,
            mfe_price=fill_price,
            opened_at=now,
        )

        await self.repo.upsert_position(position)
        await self.repo.upsert_order(entry_order)

        sl_order, tp_orders = await self._create_protection_orders(
            position, req.stop_loss, req.take_profits
        )

        th = await self.repo.get_thesis(req.thesis_id)
        if th:
            th.status = ThesisStatus.ACTIVE
            th.updated_at = now
            await self.repo.upsert_thesis(th)

        if self.on_fill_or_close is not None:
            await self.on_fill_or_close(position.symbol, f"Market entry filled: {position.symbol} {position.side.value} {qty} @ {fill_price}")
        return BracketResult(
            position=position,
            entry_order=entry_order,
            stop_order=sl_order,
            tp_orders=tp_orders,
        )

    async def _create_protection_orders(
        self, position: Position, stop_loss: Decimal, take_profits: list[TPStage]
    ) -> tuple[Order, list[Order]]:
        rules = get_symbol_rules(position.symbol, self.symbol_rules_overrides)
        exit_side = OrderSide.SELL if position.side == Side.LONG else OrderSide.BUY
        now = utc_now_iso()

        sl_order = Order(
            id=str(uuid.uuid4()),
            client_order_id=_short_id(),
            exchange_order_id=f"paper_{uuid.uuid4().hex[:8]}",
            position_id=position.id,
            thesis_id=position.thesis_id,
            mode=ExecutionMode.PAPER,
            symbol=position.symbol,
            order_purpose=OrderPurpose.STOP_LOSS,
            order_type=OrderType.STOP_MARKET,
            side=exit_side,
            reduce_only=True,
            requested_price=None,
            stop_price=quantize_tick(stop_loss, rules.tick_size),
            avg_fill_price=None,
            qty=position.qty_remaining,
            status=OrderStatus.NEW,
            created_at=now,
            updated_at=now,
        )
        await self.repo.upsert_order(sl_order)

        tp_orders: list[Order] = []
        allocated = Decimal("0")
        for idx, tp in enumerate(take_profits):
            if tp.filled:
                continue
            if idx == len(take_profits) - 1 and sum(t.close_pct for t in take_profits) >= Decimal("99.9"):
                tp_qty = position.qty_remaining - allocated
            else:
                tp_qty = quantize_step(position.qty_remaining * (tp.close_pct / Decimal("100")), rules.step_size)
            if tp_qty < rules.min_qty:
                continue
            allocated += tp_qty
            tp_order = Order(
                id=str(uuid.uuid4()),
                client_order_id=_short_id(),
                exchange_order_id=f"paper_{uuid.uuid4().hex[:8]}",
                position_id=position.id,
                thesis_id=position.thesis_id,
                mode=ExecutionMode.PAPER,
                symbol=position.symbol,
                order_purpose=OrderPurpose.TAKE_PROFIT,
                order_type=OrderType.TAKE_PROFIT_MARKET,
                side=exit_side,
                reduce_only=True,
                requested_price=None,
                stop_price=quantize_tick(tp.price, rules.tick_size),
                avg_fill_price=None,
                qty=tp_qty,
                status=OrderStatus.NEW,
                created_at=now,
                updated_at=now,
            )
            await self.repo.upsert_order(tp_order)
            tp_orders.append(tp_order)

        return sl_order, tp_orders

    async def place_limit_bracket_order(self, req: LimitBracketRequest) -> Order:
        rules = get_symbol_rules(req.symbol, self.symbol_rules_overrides)
        order_side = OrderSide.BUY if req.side == Side.LONG else OrderSide.SELL
        now = utc_now_iso()
        ord_id = str(uuid.uuid4())
        order = Order(
            id=ord_id,
            client_order_id=_short_id(),
            exchange_order_id=f"paper_{uuid.uuid4().hex[:8]}",
            position_id=None,
            thesis_id=req.thesis_id,
            mode=ExecutionMode.PAPER,
            symbol=req.symbol.upper(),
            order_purpose=OrderPurpose.ENTRY,
            order_type=OrderType.LIMIT,
            side=order_side,
            reduce_only=False,
            requested_price=quantize_tick(req.limit_price, rules.tick_size),
            stop_price=None,
            avg_fill_price=None,
            qty=quantize_step(req.qty, rules.step_size),
            status=OrderStatus.NEW,
            expire_at=req.expire_at,
            leverage=req.leverage,
            initial_risk_usdt=req.initial_risk_usdt,
            created_at=now,
            updated_at=now,
        )
        self._pending_entry_meta[ord_id] = (req.leverage, req.stop_loss, req.initial_risk_usdt)
        await self.repo.upsert_order(order)
        return order

    async def update_tpsl(
        self,
        symbol: str,
        new_sl: Decimal | None,
        new_tps: list[TPStage] | None,
    ) -> None:
        sym = symbol.upper()
        positions = await self.repo.list_open_positions(ExecutionMode.PAPER)
        pos = next((p for p in positions if p.symbol == sym), None)
        if pos is None:
            raise ValueError(f"No open PAPER position for {sym}")
        rules = get_symbol_rules(sym, self.symbol_rules_overrides)
        open_orders = await self.repo.list_orders_for_position(pos.id)
        now = utc_now_iso()

        if new_sl is not None:
            rounded_sl = quantize_tick(new_sl, rules.tick_size)
            pos.current_stop_loss = rounded_sl
            await self.repo.upsert_position(pos)
            # Cancel existing SL orders and create new one
            existing_sls = [
                o for o in open_orders
                if o.order_purpose == OrderPurpose.STOP_LOSS and o.status == OrderStatus.NEW
            ]
            new_sl_order = Order(
                id=str(uuid.uuid4()),
                client_order_id=_short_id(),
                exchange_order_id=f"paper_{uuid.uuid4().hex[:8]}",
                position_id=pos.id,
                thesis_id=pos.thesis_id,
                mode=ExecutionMode.PAPER,
                symbol=sym,
                order_purpose=OrderPurpose.STOP_LOSS,
                order_type=OrderType.STOP_MARKET,
                side=OrderSide.SELL if pos.side == Side.LONG else OrderSide.BUY,
                reduce_only=True,
                stop_price=rounded_sl,
                requested_price=None,
                avg_fill_price=None,
                qty=pos.qty_remaining,
                status=OrderStatus.NEW,
                created_at=now,
                updated_at=now,
            )
            await self.repo.upsert_order(new_sl_order)
            for old_sl in existing_sls:
                old_sl.status = OrderStatus.CANCELLED
                old_sl.updated_at = now
                await self.repo.upsert_order(old_sl)

        if new_tps is not None:
            for o in open_orders:
                if o.order_purpose == OrderPurpose.TAKE_PROFIT and o.status == OrderStatus.NEW:
                    o.status = OrderStatus.CANCELLED
                    o.updated_at = now
                    await self.repo.upsert_order(o)
            exit_side = OrderSide.SELL if pos.side == Side.LONG else OrderSide.BUY
            allocated = Decimal("0")
            for idx, tp in enumerate(new_tps):
                if idx == len(new_tps) - 1 and sum(t.close_pct for t in new_tps) >= Decimal("99.9"):
                    tp_qty = pos.qty_remaining - allocated
                else:
                    tp_qty = quantize_step(
                        pos.qty_remaining * (tp.close_pct / Decimal("100")), rules.step_size
                    )
                if tp_qty < rules.min_qty:
                    continue
                allocated += tp_qty
                await self.repo.upsert_order(
                    Order(
                        id=str(uuid.uuid4()),
                        client_order_id=_short_id(),
                        exchange_order_id=f"paper_{uuid.uuid4().hex[:8]}",
                        position_id=pos.id,
                        thesis_id=pos.thesis_id,
                        mode=ExecutionMode.PAPER,
                        symbol=sym,
                        order_purpose=OrderPurpose.TAKE_PROFIT,
                        order_type=OrderType.TAKE_PROFIT_MARKET,
                        side=exit_side,
                        reduce_only=True,
                        requested_price=None,
                        stop_price=quantize_tick(tp.price, rules.tick_size),
                        avg_fill_price=None,
                        qty=tp_qty,
                        status=OrderStatus.NEW,
                        created_at=now,
                        updated_at=now,
                    )
                )

    async def close_position(
        self,
        symbol: str,
        close_pct: Decimal = Decimal("100"),
        reason: str = "AI_CLOSE",
    ) -> Order:
        sym = symbol.upper()
        positions = await self.repo.list_open_positions(ExecutionMode.PAPER)
        pos = next((p for p in positions if p.symbol == sym), None)
        if pos is None:
            raise ValueError(f"No open PAPER position for {sym}")
        _, taker_fee, slippage = await self._fees_and_slippage()
        rules = get_symbol_rules(sym, self.symbol_rules_overrides)
        fill_price = self._exit_fill_price(sym, pos.side, slippage)

        if close_pct >= Decimal("99.9"):
            close_qty = pos.qty_remaining
            purpose = OrderPurpose.CLOSE
        else:
            close_qty = quantize_step(pos.qty_remaining * (close_pct / Decimal("100")), rules.step_size)
            close_qty = min(close_qty, pos.qty_remaining)
            purpose = OrderPurpose.PARTIAL_CLOSE

        return await self._apply_exit_fill(
            pos, close_qty, fill_price, taker_fee, purpose, reason, status_on_full=PositionStatus.CLOSED
        )

    async def _apply_exit_fill(
        self,
        pos: Position,
        close_qty: Decimal,
        fill_price: Decimal,
        fee_rate: Decimal,
        purpose: OrderPurpose,
        reason: str,
        status_on_full: PositionStatus = PositionStatus.CLOSED,
        existing_order: Order | None = None,
    ) -> Order:
        direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
        gross_pnl = direction * (fill_price - pos.avg_entry_price) * close_qty
        fee = fill_price * close_qty * fee_rate
        net_pnl = gross_pnl - fee
        now = utc_now_iso()

        if existing_order is not None:
            existing_order.avg_fill_price = fill_price
            existing_order.filled_qty = close_qty
            existing_order.fee_usdt = fee
            existing_order.status = OrderStatus.FILLED
            existing_order.updated_at = now
            exit_order = existing_order
        else:
            exit_order = Order(
                id=str(uuid.uuid4()),
                client_order_id=_short_id(),
                exchange_order_id=f"paper_{uuid.uuid4().hex[:8]}",
                position_id=pos.id,
                thesis_id=pos.thesis_id,
                mode=ExecutionMode.PAPER,
                symbol=pos.symbol,
                order_purpose=purpose,
                order_type=OrderType.MARKET,
                side=OrderSide.SELL if pos.side == Side.LONG else OrderSide.BUY,
                reduce_only=True,
                requested_price=fill_price,
                stop_price=None,
                avg_fill_price=fill_price,
                qty=close_qty,
                filled_qty=close_qty,
                fee_usdt=fee,
                status=OrderStatus.FILLED,
                created_at=now,
                updated_at=now,
            )
        await self.repo.upsert_order(exit_order)

        pos.qty_remaining = max(Decimal("0"), pos.qty_remaining - close_qty)
        pos.realized_pnl_usdt += net_pnl
        pos.fees_paid_usdt += fee
        pos.margin_used_usdt = (pos.avg_entry_price * pos.qty_remaining) / Decimal(max(1, pos.leverage))

        if pos.qty_remaining <= Decimal("0"):
            pos.status = status_on_full
            pos.unrealized_pnl_usdt = Decimal("0")
            pos.avg_exit_price = fill_price
            pos.close_reason = reason
            pos.closed_at = now
            if pos.initial_risk_usdt > Decimal("0"):
                pos.r_multiple = pos.realized_pnl_usdt / pos.initial_risk_usdt
            await self.repo.upsert_position(pos)

            # Cancel remaining protection orders
            for o in await self.repo.list_orders_for_position(pos.id):
                if o.status == OrderStatus.NEW:
                    o.status = OrderStatus.CANCELLED
                    o.updated_at = now
                    await self.repo.upsert_order(o)

            th = await self.repo.get_thesis(pos.thesis_id)
            if th:
                th.status = ThesisStatus.CLOSED
                th.updated_at = now
                await self.repo.upsert_thesis(th)
        else:
            # Resize remaining SL order qty proportionally
            await self.repo.upsert_position(pos)
            for o in await self.repo.list_orders_for_position(pos.id):
                if o.order_purpose == OrderPurpose.STOP_LOSS and o.status == OrderStatus.NEW:
                    o.qty = pos.qty_remaining
                    o.updated_at = now
                    await self.repo.upsert_order(o)

        if self.on_fill_or_close is not None:
            await self.on_fill_or_close(
                pos.symbol,
                f"{reason}: {pos.symbol} closed {close_qty} @ {fill_price}, net PnL {net_pnl:.2f} USDT",
            )
        return exit_order

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        order = await self.repo.get_order(order_id)
        if order is None:
            return
        if order.status in {OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED}:
            order.status = OrderStatus.CANCELLED
            order.updated_at = utc_now_iso()
            await self.repo.upsert_order(order)
            self._pending_entry_meta.pop(order.id, None)
            if order.order_purpose == OrderPurpose.ENTRY and order.thesis_id:
                th = await self.repo.get_thesis(order.thesis_id)
                if th and th.status == ThesisStatus.PENDING:
                    th.status = ThesisStatus.CANCELLED
                    th.updated_at = utc_now_iso()
                    await self.repo.upsert_thesis(th)

    async def emergency_close_all(self, reason: str) -> list[Order]:
        closed: list[Order] = []
        for o in await self.repo.list_open_orders(ExecutionMode.PAPER):
            await self.cancel_order(o.symbol, o.id)
        for pos in await self.repo.list_open_positions(ExecutionMode.PAPER):
            closed.append(await self.close_position(pos.symbol, Decimal("100"), reason=reason))
        return closed

    async def on_mark_price_tick(
        self, symbol: str, mark_price: Decimal, best_bid: Decimal, best_ask: Decimal
    ) -> list[Position]:
        """Process live tick: pending limit entries, unrealized PnL, MAE/MFE, SL/TP/Liquidation.

        Returns list of positions that were fully closed on this tick (for reflection trigger).
        """
        sym = symbol.upper()
        closed_positions: list[Position] = []
        maker_fee, taker_fee, slippage = await self._fees_and_slippage()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()

        # 1. Check pending limit entry orders & expiry
        for order in await self.repo.list_open_orders(ExecutionMode.PAPER, sym):
            if order.order_purpose != OrderPurpose.ENTRY or order.order_type != OrderType.LIMIT:
                continue
            if order.expire_at and order.expire_at <= now_iso:
                order.status = OrderStatus.EXPIRED
                order.updated_at = now_iso
                await self.repo.upsert_order(order)
                self._pending_entry_meta.pop(order.id, None)
                if order.thesis_id:
                    th = await self.repo.get_thesis(order.thesis_id)
                    if th and th.status == ThesisStatus.PENDING:
                        th.status = ThesisStatus.CANCELLED
                        th.updated_at = now_iso
                        await self.repo.upsert_thesis(th)
                continue
            if order.requested_price is None:
                continue
            ask_ref = best_ask if best_ask > 0 else mark_price
            bid_ref = best_bid if best_bid > 0 else mark_price
            filled = (order.side == OrderSide.BUY and ask_ref <= order.requested_price) or (
                order.side == OrderSide.SELL and bid_ref >= order.requested_price
            )
            if filled:
                await self._fill_limit_entry(order, maker_fee)

        # 2. Update active positions & check conditional triggers
        for pos in await self.repo.list_open_positions(ExecutionMode.PAPER):
            if pos.symbol != sym:
                continue
            direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
            pos.unrealized_pnl_usdt = direction * (mark_price - pos.avg_entry_price) * pos.qty_remaining

            # Update MAE / MFE prices
            if pos.side == Side.LONG:
                pos.mae_price = min(pos.mae_price or mark_price, mark_price)
                pos.mfe_price = max(pos.mfe_price or mark_price, mark_price)
            else:
                pos.mae_price = max(pos.mae_price or mark_price, mark_price)
                pos.mfe_price = min(pos.mfe_price or mark_price, mark_price)

            # Check liquidation first
            liq_hit = (pos.side == Side.LONG and mark_price <= pos.liquidation_price) or (
                pos.side == Side.SHORT and mark_price >= pos.liquidation_price
            )
            if liq_hit:
                await self._apply_exit_fill(
                    pos,
                    pos.qty_remaining,
                    mark_price,
                    taker_fee,
                    OrderPurpose.CLOSE,
                    "LIQUIDATION",
                    status_on_full=PositionStatus.LIQUIDATED,
                )
                closed_positions.append(pos)
                continue

            # Check SL & TP conditional orders
            triggered_exit = False
            pos_orders = await self.repo.list_orders_for_position(pos.id)
            for o in pos_orders:
                if o.status != OrderStatus.NEW or o.stop_price is None:
                    continue
                if o.order_purpose == OrderPurpose.STOP_LOSS:
                    hit = (pos.side == Side.LONG and mark_price <= o.stop_price) or (
                        pos.side == Side.SHORT and mark_price >= o.stop_price
                    )
                    if hit:
                        exit_p = self._exit_fill_price(sym, pos.side, slippage)
                        await self._apply_exit_fill(
                            pos,
                            pos.qty_remaining,
                            exit_p,
                            taker_fee,
                            OrderPurpose.STOP_LOSS,
                            "STOP_LOSS_HIT",
                            existing_order=o,
                        )
                        closed_positions.append(pos)
                        triggered_exit = True
                        break
                elif o.order_purpose == OrderPurpose.TAKE_PROFIT:
                    hit = (pos.side == Side.LONG and mark_price >= o.stop_price) or (
                        pos.side == Side.SHORT and mark_price <= o.stop_price
                    )
                    if hit:
                        exit_p = self._exit_fill_price(sym, pos.side, slippage)
                        fill_qty = min(o.qty, pos.qty_remaining)
                        await self._apply_exit_fill(
                            pos,
                            fill_qty,
                            exit_p,
                            taker_fee,
                            OrderPurpose.TAKE_PROFIT,
                            "TAKE_PROFIT_HIT",
                            existing_order=o,
                        )
                        if pos.status != PositionStatus.OPEN:
                            closed_positions.append(pos)
                        triggered_exit = True
                        break

            if not triggered_exit:
                await self.repo.upsert_position(pos)

        return closed_positions

    async def _fill_limit_entry(self, order: Order, maker_fee: Decimal) -> None:
        meta = self._pending_entry_meta.pop(order.id, None)
        th = await self.repo.get_thesis(order.thesis_id) if order.thesis_id else None
        leverage = meta[0] if meta else 5
        sl_price = meta[1] if meta else (th.invalidation_price if th else order.requested_price)
        initial_risk = meta[2] if meta else D("0")

        fill_price = order.requested_price or Decimal("0")
        rules = get_symbol_rules(order.symbol, self.symbol_rules_overrides)
        side = Side.LONG if order.side == OrderSide.BUY else Side.SHORT
        fee = fill_price * order.qty * maker_fee
        margin = (fill_price * order.qty) / Decimal(leverage)
        liq_price = RiskEngine.estimate_liquidation_price(
            fill_price, side, leverage, rules.maint_margin_rate
        )
        now = utc_now_iso()
        pos_id = str(uuid.uuid4())

        pos = Position(
            id=pos_id,
            thesis_id=order.thesis_id or "",
            mode=ExecutionMode.PAPER,
            symbol=order.symbol,
            side=side,
            status=PositionStatus.OPEN,
            leverage=leverage,
            margin_mode="ISOLATED",
            qty_open=order.qty,
            qty_remaining=order.qty,
            avg_entry_price=fill_price,
            avg_exit_price=None,
            initial_stop_loss=quantize_tick(sl_price, rules.tick_size),
            current_stop_loss=quantize_tick(sl_price, rules.tick_size),
            liquidation_price=quantize_tick(liq_price, rules.tick_size),
            margin_used_usdt=margin,
            initial_risk_usdt=initial_risk,
            realized_pnl_usdt=-fee,
            fees_paid_usdt=fee,
            mae_price=fill_price,
            mfe_price=fill_price,
            opened_at=now,
        )
        await self.repo.upsert_position(pos)

        order.position_id = pos_id
        order.avg_fill_price = fill_price
        order.filled_qty = order.qty
        order.fee_usdt = fee
        order.status = OrderStatus.FILLED
        order.updated_at = now
        await self.repo.upsert_order(order)
        await self._create_protection_orders(pos, sl_price, th.tp_stages if th else [])

        if th:
            th.status = ThesisStatus.ACTIVE
            th.updated_at = now
            await self.repo.upsert_thesis(th)

        if self.on_fill_or_close is not None:
            await self.on_fill_or_close(
                pos.symbol,
                f"Limit entry filled: {pos.symbol} {pos.side.value} {order.qty} @ {fill_price}",
            )

    async def settle_funding_if_due(self, utc_now: datetime | None = None) -> Decimal:
        """Settle funding at 00:00 / 08:00 / 16:00 UTC idempotently per slot."""
        now = utc_now or datetime.now(timezone.utc)
        if now.hour not in (0, 8, 16) or now.minute > 5:
            return Decimal("0")
        slot = f"{now.strftime('%Y-%m-%d')}_{now.hour:02d}"
        cfg = await self.repo.get_config()
        if slot == self._last_funding_slot or slot == cfg.last_funding_slot:
            self._last_funding_slot = slot
            return Decimal("0")
        self._last_funding_slot = slot
        await self.repo.update_config(last_funding_slot=slot)
        total_settled = Decimal("0")
        for pos in await self.repo.list_open_positions(ExecutionMode.PAPER):
            q = self.cache.quotes.get(pos.symbol)
            if q is None or q.mark_price <= 0:
                continue
            notional = q.mark_price * pos.qty_remaining
            # Positive funding rate: LONG pays SHORT
            signed_payment = notional * q.funding_rate * (
                Decimal("1") if pos.side == Side.LONG else Decimal("-1")
            )
            pos.funding_paid_usdt += signed_payment
            pos.realized_pnl_usdt -= signed_payment
            await self.repo.upsert_position(pos)
            total_settled += signed_payment
        return total_settled
