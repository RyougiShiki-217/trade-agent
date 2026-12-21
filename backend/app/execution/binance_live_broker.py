"""Binance USDT-M Perpetual Futures live execution broker with atomic Bracket + SL rollback."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
import urllib.parse
import uuid
from decimal import Decimal
from typing import Any

import httpx

from app.config import SecretBox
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
from app.execution.broker import BracketRollbackError
from app.perception.binance_ws import BINANCE_FAPI_BASE
from app.risk.risk_engine import RiskEngine

logger = logging.getLogger(__name__)


def _client_id(tag: str = "o") -> str:
    return f"ta_{tag}_{uuid.uuid4().hex[:12]}"


class BinanceAPIError(RuntimeError):
    def __init__(self, code: int, msg: str) -> None:
        super().__init__(f"Binance API error {code}: {msg}")
        self.code = code
        self.msg = msg


class BinanceLiveBroker:
    """Production Binance USDT-M Perpetuals broker implementing IBroker.

    Key safety guarantees:
    - Enforces One-Way mode (dualSidePosition=false) and ISOLATED margin.
    - All clientOrderIds carry the `ta_` prefix to isolate bot orders from manual user orders.
    - Atomic bracket open: if STOP_MARKET fails after retries, executes reduceOnly MARKET rollback.
    - update_tpsl places the NEW stop order BEFORE cancelling the old stop order.
    """

    def __init__(
        self,
        repo: Repository,
        secret_box: SecretBox,
        base_url: str = BINANCE_FAPI_BASE,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.repo = repo
        self.secret_box = secret_box
        self.base_url = base_url.rstrip("/")
        self._http_transport = http_transport
        self._time_offset_ms = 0
        self.symbol_rules: dict[str, SymbolRules] = {}

    async def _credentials(self) -> tuple[str, str]:
        cfg = await self.repo.get_config()
        key = self.secret_box.decrypt(cfg.binance_api_key_enc) if cfg.binance_api_key_enc else None
        secret = (
            self.secret_box.decrypt(cfg.binance_api_secret_enc)
            if cfg.binance_api_secret_enc
            else None
        )
        if not key or not secret:
            raise RuntimeError("实盘模式未配置币安 API Key / Secret")
        return key, secret

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url, timeout=12.0, transport=self._http_transport
        )

    async def _signed_request(
        self, method: str, path: str, params: dict[str, Any] | None = None
    ) -> Any:
        api_key, api_secret = await self._credentials()
        p = {k: v for k, v in (params or {}).items() if v is not None}
        p["recvWindow"] = 5000
        p["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
        query = urllib.parse.urlencode(p)
        sig = hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
        full_url = f"{path}?{query}&signature={sig}"
        headers = {"X-MBX-APIKEY": api_key}

        async with self._client() as client:
            resp = await client.request(method, full_url, headers=headers)
        if resp.status_code >= 400:
            try:
                body = resp.json()
                raise BinanceAPIError(int(body.get("code", resp.status_code)), str(body.get("msg", resp.text)))
            except ValueError:
                raise BinanceAPIError(resp.status_code, resp.text)
        return resp.json()

    async def sync_server_time(self) -> None:
        async with self._client() as client:
            resp = await client.get("/fapi/v1/time")
            resp.raise_for_status()
            server_ms = int(resp.json()["serverTime"])
            self._time_offset_ms = server_ms - int(time.time() * 1000)

    async def load_exchange_info(self, symbols: list[str]) -> None:
        target = {s.upper() for s in symbols}
        async with self._client() as client:
            resp = await client.get("/fapi/v1/exchangeInfo")
            resp.raise_for_status()
            data = resp.json()
        for info in data.get("symbols", []):
            sym = str(info.get("symbol", "")).upper()
            if sym not in target:
                continue
            tick = Decimal("0.01")
            step = Decimal("0.001")
            min_qty = Decimal("0.001")
            min_notional = Decimal("5")
            for f in info.get("filters", []):
                ft = f.get("filterType")
                if ft == "PRICE_FILTER":
                    tick = D(f["tickSize"])
                elif ft == "LOT_SIZE":
                    step = D(f["stepSize"])
                    min_qty = D(f["minQty"])
                elif ft in ("MIN_NOTIONAL", "NOTIONAL"):
                    min_notional = D(f.get("notional", min_notional))
            self.symbol_rules[sym] = SymbolRules(
                symbol=sym,
                tick_size=tick,
                step_size=step,
                min_qty=min_qty,
                min_notional=min_notional,
                maint_margin_rate=D(info.get("maintMarginPercent", "0.4")) / Decimal("100"),
            )

    def _rules(self, symbol: str) -> SymbolRules:
        return get_symbol_rules(symbol, self.symbol_rules)

    async def initialize(self, symbols: list[str]) -> None:
        await self.sync_server_time()
        await self.load_exchange_info(symbols)

        # Enforce One-Way Position Mode (ignore -4059 "No need to change position side")
        try:
            await self._signed_request("POST", "/fapi/v1/positionSide/dual", {"dualSidePosition": "false"})
        except BinanceAPIError as exc:
            if exc.code != -4059:
                raise

        for sym in symbols:
            try:
                await self._signed_request(
                    "POST", "/fapi/v1/marginType", {"symbol": sym.upper(), "marginType": "ISOLATED"}
                )
            except BinanceAPIError as exc:
                if exc.code != -4046:  # "No need to change margin type"
                    raise

        # Reject startup if unmanaged cross-margin active positions exist on whitelist symbols
        raw_pos = await self._signed_request("GET", "/fapi/v2/positionRisk")
        for rp in raw_pos:
            amt = D(rp.get("positionAmt", "0"))
            sym = str(rp.get("symbol", "")).upper()
            if amt != 0 and sym in {s.upper() for s in symbols}:
                if str(rp.get("marginType", "")).lower() != "isolated":
                    raise RuntimeError(
                        f"检测到 {sym} 存在非逐仓 (CROSS) 持仓 {amt}，请先手动处理后再启动实盘"
                    )

    async def set_leverage_and_margin_mode(self, symbol: str, leverage: int) -> None:
        sym = symbol.upper()
        try:
            await self._signed_request(
                "POST", "/fapi/v1/marginType", {"symbol": sym, "marginType": "ISOLATED"}
            )
        except BinanceAPIError as exc:
            if exc.code != -4046:
                raise
        await self._signed_request(
            "POST", "/fapi/v1/leverage", {"symbol": sym, "leverage": int(leverage)}
        )

    async def get_account_balance(self) -> AccountBalance:
        cfg = await self.repo.get_config()
        realized, unrealized_db, fees, funding = await self.repo.get_aggregate_pnl(ExecutionMode.LIVE)
        balances = await self._signed_request("GET", "/fapi/v2/balance")
        usdt = next((b for b in balances if b.get("asset") == "USDT"), None)
        avail = D(usdt.get("availableBalance", "0")) if usdt else Decimal("0")
        open_positions = await self.repo.list_open_positions(ExecutionMode.LIVE)
        used_margin = sum((p.margin_used_usdt for p in open_positions), Decimal("0"))
        wallet = cfg.initial_principal_usdt + realized
        return AccountBalance(
            total_wallet_balance=wallet,
            available_balance=avail,
            used_margin=used_margin,
            unrealized_pnl=unrealized_db,
            realized_pnl=realized,
            fees_paid=fees,
            funding_paid=funding,
        )

    async def get_exchange_positions_raw(self) -> list[dict[str, Any]]:
        return await self._signed_request("GET", "/fapi/v2/positionRisk")

    async def get_positions(self) -> list[Position]:
        return await self.repo.list_open_positions(ExecutionMode.LIVE)

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        return await self.repo.list_open_orders(ExecutionMode.LIVE, symbol)

    async def get_exchange_open_orders_raw(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol.upper()} if symbol else {}
        return await self._signed_request("GET", "/fapi/v1/openOrders", params)

    async def _place_sl_with_retry(
        self,
        sym: str,
        exit_side: OrderSide,
        stop_price: Decimal,
        qty: Decimal,
        pos_id: str,
        thesis_id: str,
        *,
        persist: bool = True,
    ) -> Order:
        rules = self._rules(sym)
        sp = quantize_tick(stop_price, rules.tick_size)
        q = quantize_step(qty, rules.step_size)
        cid = _client_id("sl")
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._signed_request(
                    "POST",
                    "/fapi/v1/order",
                    {
                        "symbol": sym,
                        "side": exit_side.value,
                        "type": "STOP_MARKET",
                        "stopPrice": format(sp, "f"),
                        "quantity": format(q, "f"),
                        "workingType": "MARK_PRICE",
                        "reduceOnly": "true",
                        "newClientOrderId": cid,
                    },
                )
                now = utc_now_iso()
                order = Order(
                    id=str(uuid.uuid4()),
                    client_order_id=cid,
                    exchange_order_id=str(resp.get("orderId")),
                    position_id=pos_id,
                    thesis_id=thesis_id,
                    mode=ExecutionMode.LIVE,
                    symbol=sym,
                    order_purpose=OrderPurpose.STOP_LOSS,
                    order_type=OrderType.STOP_MARKET,
                    side=exit_side,
                    reduce_only=True,
                    requested_price=None,
                    stop_price=sp,
                    avg_fill_price=None,
                    qty=q,
                    status=OrderStatus.NEW,
                    created_at=now,
                    updated_at=now,
                )
                if persist:
                    await self.repo.upsert_order(order)
                return order
            except Exception as exc:
                last_exc = exc
                logger.warning("STOP_MARKET attempt %d failed for %s: %s", attempt + 1, sym, exc)
                if attempt < 2:
                    await asyncio.sleep(0.4)
        raise RuntimeError(f"STOP_MARKET placement failed after 3 attempts: {last_exc}")

    async def open_bracket_order(self, req: OpenBracketRequest) -> BracketResult:
        sym = req.symbol.upper()
        rules = self._rules(sym)
        qty = quantize_step(req.qty, rules.step_size)
        entry_side = OrderSide.BUY if req.side == Side.LONG else OrderSide.SELL
        exit_side = OrderSide.SELL if req.side == Side.LONG else OrderSide.BUY

        await self.set_leverage_and_margin_mode(sym, req.leverage)

        entry_cid = _client_id("en")
        entry_resp = await self._signed_request(
            "POST",
            "/fapi/v1/order",
            {
                "symbol": sym,
                "side": entry_side.value,
                "type": "MARKET",
                "quantity": format(qty, "f"),
                "newClientOrderId": entry_cid,
                "newOrderRespType": "RESULT",
            },
        )
        executed_qty = D(entry_resp.get("executedQty", qty))
        if executed_qty <= Decimal("0"):
            executed_qty = qty
        avg_price = D(entry_resp.get("avgPrice", req.entry_price_hint))
        if avg_price <= Decimal("0"):
            avg_price = req.entry_price_hint

        pos_id = str(uuid.uuid4())
        now = utc_now_iso()

        # Immediately mount exchange-side STOP_MARKET; rollback via MARKET close on failure!
        try:
            sl_order = await self._place_sl_with_retry(
                sym, exit_side, req.stop_loss, executed_qty, pos_id, req.thesis_id, persist=False
            )
        except Exception as sl_exc:
            logger.critical("SL FAILED for %s; executing EMERGENCY MARKET ROLLBACK!", sym)
            try:
                await self._signed_request(
                    "POST",
                    "/fapi/v1/order",
                    {
                        "symbol": sym,
                        "side": exit_side.value,
                        "type": "MARKET",
                        "quantity": format(executed_qty, "f"),
                        "reduceOnly": "true",
                        "newClientOrderId": _client_id("rb"),
                    },
                )
            except Exception as rb_exc:
                raise BracketRollbackError(
                    f"止损挂单失败 ({sl_exc}) 且紧急回滚平仓也失败 ({rb_exc})，请立即手工核查币安持仓!"
                ) from rb_exc
            raise BracketRollbackError(
                f"止损挂单失败 ({sl_exc})，已自动市价回滚平仓 {sym} {executed_qty}"
            ) from sl_exc

        # Record position first, then entry & SL orders (respecting SQLite foreign keys)
        cfg = await self.repo.get_config()
        est_fee = avg_price * executed_qty * D(cfg.risk_params.taker_fee)
        margin = (avg_price * executed_qty) / Decimal(req.leverage)
        liq_price = RiskEngine.estimate_liquidation_price(
            avg_price, req.side, req.leverage, rules.maint_margin_rate
        )
        entry_order = Order(
            id=str(uuid.uuid4()),
            client_order_id=entry_cid,
            exchange_order_id=str(entry_resp.get("orderId")),
            position_id=pos_id,
            thesis_id=req.thesis_id,
            mode=ExecutionMode.LIVE,
            symbol=sym,
            order_purpose=OrderPurpose.ENTRY,
            order_type=OrderType.MARKET,
            side=entry_side,
            reduce_only=False,
            requested_price=req.entry_price_hint,
            stop_price=None,
            avg_fill_price=avg_price,
            qty=qty,
            filled_qty=executed_qty,
            fee_usdt=est_fee,
            status=OrderStatus.FILLED,
            created_at=now,
            updated_at=now,
        )
        position = Position(
            id=pos_id,
            thesis_id=req.thesis_id,
            mode=ExecutionMode.LIVE,
            symbol=sym,
            side=req.side,
            status=PositionStatus.OPEN,
            leverage=req.leverage,
            margin_mode="ISOLATED",
            qty_open=executed_qty,
            qty_remaining=executed_qty,
            avg_entry_price=avg_price,
            avg_exit_price=None,
            initial_stop_loss=quantize_tick(req.stop_loss, rules.tick_size),
            current_stop_loss=quantize_tick(req.stop_loss, rules.tick_size),
            liquidation_price=quantize_tick(liq_price, rules.tick_size),
            margin_used_usdt=margin,
            initial_risk_usdt=req.initial_risk_usdt,
            realized_pnl_usdt=-est_fee,
            fees_paid_usdt=est_fee,
            mae_price=avg_price,
            mfe_price=avg_price,
            opened_at=now,
        )
        await self.repo.upsert_position(position)
        await self.repo.upsert_order(entry_order)
        await self.repo.upsert_order(sl_order)

        tp_orders = await self._place_tp_stages(position, req.take_profits)
        th = await self.repo.get_thesis(req.thesis_id)
        if th:
            th.status = ThesisStatus.ACTIVE
            th.updated_at = now
            await self.repo.upsert_thesis(th)

        return BracketResult(
            position=position,
            entry_order=entry_order,
            stop_order=sl_order,
            tp_orders=tp_orders,
        )

    async def _place_tp_stages(self, pos: Position, stages: list[TPStage]) -> list[Order]:
        rules = self._rules(pos.symbol)
        exit_side = OrderSide.SELL if pos.side == Side.LONG else OrderSide.BUY
        placed: list[Order] = []
        allocated = Decimal("0")
        total_pct = sum(s.close_pct for s in stages)
        for idx, tp in enumerate(stages):
            if tp.filled:
                continue
            if idx == len(stages) - 1 and total_pct >= Decimal("99.9"):
                tp_qty = pos.qty_remaining - allocated
            else:
                tp_qty = quantize_step(
                    pos.qty_remaining * (tp.close_pct / Decimal("100")), rules.step_size
                )
            if tp_qty < rules.min_qty:
                continue
            allocated += tp_qty
            sp = quantize_tick(tp.price, rules.tick_size)
            cid = _client_id("tp")
            try:
                resp = await self._signed_request(
                    "POST",
                    "/fapi/v1/order",
                    {
                        "symbol": pos.symbol,
                        "side": exit_side.value,
                        "type": "TAKE_PROFIT_MARKET",
                        "stopPrice": format(sp, "f"),
                        "quantity": format(tp_qty, "f"),
                        "workingType": "MARK_PRICE",
                        "reduceOnly": "true",
                        "newClientOrderId": cid,
                    },
                )
                now = utc_now_iso()
                order = Order(
                    id=str(uuid.uuid4()),
                    client_order_id=cid,
                    exchange_order_id=str(resp.get("orderId")),
                    position_id=pos.id,
                    thesis_id=pos.thesis_id,
                    mode=ExecutionMode.LIVE,
                    symbol=pos.symbol,
                    order_purpose=OrderPurpose.TAKE_PROFIT,
                    order_type=OrderType.TAKE_PROFIT_MARKET,
                    side=exit_side,
                    reduce_only=True,
                    requested_price=None,
                    stop_price=sp,
                    avg_fill_price=None,
                    qty=tp_qty,
                    status=OrderStatus.NEW,
                    created_at=now,
                    updated_at=now,
                )
                await self.repo.upsert_order(order)
                placed.append(order)
            except Exception as exc:
                logger.warning("TP placement failed for %s @ %s: %s", pos.symbol, sp, exc)
        return placed

    async def place_limit_bracket_order(self, req: LimitBracketRequest) -> Order:
        sym = req.symbol.upper()
        rules = self._rules(sym)
        qty = quantize_step(req.qty, rules.step_size)
        lp = quantize_tick(req.limit_price, rules.tick_size)
        order_side = OrderSide.BUY if req.side == Side.LONG else OrderSide.SELL
        await self.set_leverage_and_margin_mode(sym, req.leverage)
        cid = _client_id("lm")
        resp = await self._signed_request(
            "POST",
            "/fapi/v1/order",
            {
                "symbol": sym,
                "side": order_side.value,
                "type": "LIMIT",
                "timeInForce": "GTC",
                "price": format(lp, "f"),
                "quantity": format(qty, "f"),
                "newClientOrderId": cid,
            },
        )
        now = utc_now_iso()
        order = Order(
            id=str(uuid.uuid4()),
            client_order_id=cid,
            exchange_order_id=str(resp.get("orderId")),
            position_id=None,
            thesis_id=req.thesis_id,
            mode=ExecutionMode.LIVE,
            symbol=sym,
            order_purpose=OrderPurpose.ENTRY,
            order_type=OrderType.LIMIT,
            side=order_side,
            reduce_only=False,
            requested_price=lp,
            stop_price=None,
            avg_fill_price=None,
            qty=qty,
            status=OrderStatus.NEW,
            expire_at=req.expire_at,
            created_at=now,
            updated_at=now,
        )
        await self.repo.upsert_order(order)
        return order

    async def update_tpsl(
        self,
        symbol: str,
        new_sl: Decimal | None,
        new_tps: list[TPStage] | None,
    ) -> None:
        """Place new SL order BEFORE cancelling old SL order (no naked window)."""
        sym = symbol.upper()
        positions = await self.repo.list_open_positions(ExecutionMode.LIVE)
        pos = next((p for p in positions if p.symbol == sym), None)
        if pos is None:
            raise ValueError(f"No open LIVE position for {sym}")
        rules = self._rules(sym)
        exit_side = OrderSide.SELL if pos.side == Side.LONG else OrderSide.BUY
        pos_orders = await self.repo.list_orders_for_position(pos.id)

        if new_sl is not None:
            old_sls = [
                o for o in pos_orders
                if o.order_purpose == OrderPurpose.STOP_LOSS and o.status == OrderStatus.NEW
            ]
            # Place-before-cancel!
            await self._place_sl_with_retry(
                sym, exit_side, new_sl, pos.qty_remaining, pos.id, pos.thesis_id
            )
            for old_sl in old_sls:
                await self.cancel_order(sym, old_sl.id)
            pos.current_stop_loss = quantize_tick(new_sl, rules.tick_size)
            await self.repo.upsert_position(pos)

        if new_tps is not None:
            for o in pos_orders:
                if o.order_purpose == OrderPurpose.TAKE_PROFIT and o.status == OrderStatus.NEW:
                    await self.cancel_order(sym, o.id)
            await self._place_tp_stages(pos, new_tps)

    async def close_position(
        self,
        symbol: str,
        close_pct: Decimal = Decimal("100"),
        reason: str = "AI_CLOSE",
    ) -> Order:
        sym = symbol.upper()
        positions = await self.repo.list_open_positions(ExecutionMode.LIVE)
        pos = next((p for p in positions if p.symbol == sym), None)
        if pos is None:
            raise ValueError(f"No open LIVE position for {sym}")
        rules = self._rules(sym)
        exit_side = OrderSide.SELL if pos.side == Side.LONG else OrderSide.BUY
        is_full = close_pct >= Decimal("99.9")
        qty = (
            pos.qty_remaining
            if is_full
            else quantize_step(pos.qty_remaining * (close_pct / Decimal("100")), rules.step_size)
        )
        cid = _client_id("cl")
        resp = await self._signed_request(
            "POST",
            "/fapi/v1/order",
            {
                "symbol": sym,
                "side": exit_side.value,
                "type": "MARKET",
                "quantity": format(qty, "f"),
                "reduceOnly": "true",
                "newClientOrderId": cid,
                "newOrderRespType": "RESULT",
            },
        )
        avg_exit = D(resp.get("avgPrice", pos.avg_entry_price))
        filled = D(resp.get("executedQty", qty))
        if filled <= Decimal("0"):
            filled = qty
        cfg = await self.repo.get_config()
        fee = avg_exit * filled * D(cfg.risk_params.taker_fee)
        direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
        net_pnl = direction * (avg_exit - pos.avg_entry_price) * filled - fee
        now = utc_now_iso()

        order = Order(
            id=str(uuid.uuid4()),
            client_order_id=cid,
            exchange_order_id=str(resp.get("orderId")),
            position_id=pos.id,
            thesis_id=pos.thesis_id,
            mode=ExecutionMode.LIVE,
            symbol=sym,
            order_purpose=OrderPurpose.CLOSE if is_full else OrderPurpose.PARTIAL_CLOSE,
            order_type=OrderType.MARKET,
            side=exit_side,
            reduce_only=True,
            requested_price=avg_exit,
            stop_price=None,
            avg_fill_price=avg_exit,
            qty=qty,
            filled_qty=filled,
            fee_usdt=fee,
            status=OrderStatus.FILLED,
            created_at=now,
            updated_at=now,
        )
        await self.repo.upsert_order(order)

        pos.qty_remaining = max(Decimal("0"), pos.qty_remaining - filled)
        pos.realized_pnl_usdt += net_pnl
        pos.fees_paid_usdt += fee
        if pos.qty_remaining <= Decimal("0"):
            pos.status = PositionStatus.CLOSED
            pos.avg_exit_price = avg_exit
            pos.unrealized_pnl_usdt = Decimal("0")
            pos.close_reason = reason
            pos.closed_at = now
            if pos.initial_risk_usdt > 0:
                pos.r_multiple = pos.realized_pnl_usdt / pos.initial_risk_usdt
            await self.repo.upsert_position(pos)
            for o in await self.repo.list_orders_for_position(pos.id):
                if o.status == OrderStatus.NEW:
                    await self.cancel_order(sym, o.id)
            th = await self.repo.get_thesis(pos.thesis_id)
            if th:
                th.status = ThesisStatus.CLOSED
                th.updated_at = now
                await self.repo.upsert_thesis(th)
        else:
            await self.repo.upsert_position(pos)
        return order

    async def cancel_order(self, symbol: str, order_id: str) -> None:
        order = await self.repo.get_order(order_id)
        if order is None:
            return
        sym = symbol.upper() if symbol else order.symbol
        try:
            params: dict[str, Any] = {"symbol": sym}
            if order.exchange_order_id:
                params["orderId"] = order.exchange_order_id
            else:
                params["origClientOrderId"] = order.client_order_id
            await self._signed_request("DELETE", "/fapi/v1/order", params)
        except BinanceAPIError as exc:
            if exc.code not in (-2011,):  # Unknown order sent (already filled/cancelled)
                raise
        order.status = OrderStatus.CANCELLED
        order.updated_at = utc_now_iso()
        await self.repo.upsert_order(order)

    async def emergency_close_all(self, reason: str) -> list[Order]:
        closed: list[Order] = []
        for o in await self.repo.list_open_orders(ExecutionMode.LIVE):
            if o.client_order_id.startswith("ta_"):
                await self.cancel_order(o.symbol, o.id)
        for pos in await self.repo.list_open_positions(ExecutionMode.LIVE):
            closed.append(await self.close_position(pos.symbol, Decimal("100"), reason=reason))
        return closed
