"""Binance USDT-M Perpetual Futures live execution broker powered by CCXT (`binanceusdm`).

Preserves all safety guarantees:
- Enforces One-Way mode (`dualSidePosition=false`) and `ISOLATED` margin.
- All clientOrderIds / clientAlgoIds carry the `ta_` prefix to isolate bot orders from manual user orders.
- Atomic bracket open: if STOP_MARKET fails after retries, executes reduceOnly MARKET rollback.
- `update_tpsl` places the NEW stop order BEFORE cancelling the old stop order.
- Handles CCXT v4 conditional/algo order endpoints (`trigger=True`) for STOP_MARKET / TAKE_PROFIT_MARKET.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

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
from app.execution.ccxt_utils import (
    DEFAULT_BINANCE_FAPI_BASE,
    ccxt_errors,
    create_binanceusdm_client,
    extract_binance_error_code,
    to_ccxt_symbol,
    to_raw_symbol,
)
from app.risk.risk_engine import RiskEngine

logger = logging.getLogger(__name__)

TRADING_INCOME_TYPES: frozenset[str] = frozenset(
    {
        "REALIZED_PNL",
        "FUNDING_FEE",
        "COMMISSION",
        "COMMISSION_REBATE",
        "API_REBATE",
        "REFERRAL_KICKBACK",
        "INSURANCE_CLEAR",
        "DELIVERED_SETTELMENT",
        "DELIVERED_SETTLEMENT",
        "BFUSD_REWARD",
        "OPTIONS_PREMIUM_FEE",
        "OPTIONS_SETTLE_PROFIT",
    }
)

CAPITAL_TRANSFER_INCOME_TYPES: frozenset[str] = frozenset(
    {
        "TRANSFER",
        "INTERNAL_TRANSFER",
        "COIN_SWAP_DEPOSIT",
        "COIN_SWAP_WITHDRAW",
        "CROSS_COLLATERAL_TRANSFER",
        "AUTO_EXCHANGE",
        "WELCOME_BONUS",
        "CONTEST_REWARD",
    }
)


def is_capital_transfer_income_type(income_type: str | None) -> bool:
    """Return True for Binance income types representing external/capital transfers."""
    it = (income_type or "").upper().strip()
    if not it:
        return True
    if it in TRADING_INCOME_TYPES:
        return False
    if it in CAPITAL_TRANSFER_INCOME_TYPES:
        return True
    return any(tok in it for tok in ("TRANSFER", "DEPOSIT", "WITHDRAW"))


def _client_id(tag: str = "o") -> str:
    return f"ta_{tag}_{uuid.uuid4().hex[:12]}"


def _is_ignorable_mode_error(exc: BaseException, allowed_codes: set[int]) -> bool:
    if isinstance(exc, ccxt_errors.MarginModeAlreadySet):
        return True
    if -4059 in allowed_codes and isinstance(exc, ccxt_errors.NoChange):
        return True
    code = extract_binance_error_code(exc)
    return code in allowed_codes


def _extract_order_id(resp: dict[str, Any]) -> str:
    info = resp.get("info") if isinstance(resp.get("info"), dict) else {}
    val = info.get("orderId") or info.get("algoId") or resp.get("id")
    return str(val) if val is not None else ""


def _extract_filled_qty(resp: dict[str, Any], fallback: Decimal) -> Decimal:
    info = resp.get("info") if isinstance(resp.get("info"), dict) else {}
    raw = info.get("executedQty") or info.get("actualQty") or resp.get("filled")
    val = D(raw) if raw is not None else Decimal("0")
    return val if val > Decimal("0") else fallback


def _extract_avg_price(resp: dict[str, Any], fallback: Decimal) -> Decimal:
    info = resp.get("info") if isinstance(resp.get("info"), dict) else {}
    raw = info.get("avgPrice") or info.get("actualPrice") or resp.get("average") or resp.get("price")
    val = D(raw) if raw is not None else Decimal("0")
    return val if val > Decimal("0") else fallback


class BinanceAPIError(RuntimeError):
    def __init__(self, code: int | None, msg: str) -> None:
        super().__init__(f"Binance API error {code}: {msg}")
        self.code = code
        self.msg = msg


class BinanceLiveBroker:
    """Production Binance USDT-M Perpetuals broker implementing IBroker via CCXT."""

    def __init__(
        self,
        repo: Repository,
        secret_box: SecretBox,
        base_url: str = DEFAULT_BINANCE_FAPI_BASE,
        ccxt_client: Any | None = None,
    ) -> None:
        self.repo = repo
        self.secret_box = secret_box
        self.base_url = base_url.rstrip("/")
        self._exchange: Any | None = ccxt_client
        self._injected_client = ccxt_client is not None
        self._creds_key: tuple[str, str, str, str] | None = None
        self._balance_cache: tuple[float, Decimal, Decimal, Decimal | None] | None = None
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

    async def _get_exchange(self) -> Any:
        if self._injected_client and self._exchange is not None:
            return self._exchange
        cfg = await self.repo.get_config()
        key = self.secret_box.decrypt(cfg.binance_api_key_enc) if cfg.binance_api_key_enc else None
        secret = (
            self.secret_box.decrypt(cfg.binance_api_secret_enc)
            if cfg.binance_api_secret_enc
            else None
        )
        if not key or not secret:
            raise RuntimeError("实盘模式未配置币安 API Key / Secret")
        proxy_url = self.secret_box.decrypt(cfg.proxy_url_enc) if cfg.proxy_url_enc else None
        fp = (key, secret, cfg.binance_env.value, proxy_url or "")
        if self._exchange is None or self._creds_key != fp:
            if self._exchange is not None:
                try:
                    await self._exchange.close()
                except Exception:
                    pass
            self.symbol_rules.clear()
            self._balance_cache = None
            self._exchange = create_binanceusdm_client(
                api_key=key,
                api_secret=secret,
                base_url=self.base_url,
                binance_env=cfg.binance_env,
                proxy_url=proxy_url,
            )
            self._creds_key = fp
        return self._exchange

    async def close(self) -> None:
        if self._exchange is not None:
            ex = self._exchange
            if not self._injected_client:
                self._exchange = None
                self._creds_key = None
                self._balance_cache = None
            try:
                await ex.close()
            except Exception as exc:
                logger.debug("Error closing CCXT client: %s", exc)

    async def sync_server_time(self) -> None:
        ex = await self._get_exchange()
        await ex.load_time_difference()

    async def load_exchange_info(self, symbols: list[str]) -> None:
        target = {s.upper() for s in symbols}
        ex = await self._get_exchange()
        markets = await ex.load_markets(True)
        for m in markets.values():
            if not isinstance(m, dict):
                continue
            info = m.get("info") if isinstance(m.get("info"), dict) else {}
            sym = str(info.get("symbol") or m.get("id") or "").upper()
            if sym not in target or not m.get("linear"):
                continue
            tick = Decimal("0.01")
            step = Decimal("0.001")
            min_qty = Decimal("0.001")
            min_notional = Decimal("5")
            for f in info.get("filters", []):
                ft = f.get("filterType")
                if ft == "PRICE_FILTER" and f.get("tickSize") is not None:
                    tick = D(f["tickSize"])
                elif ft == "LOT_SIZE":
                    if f.get("stepSize") is not None:
                        step = D(f["stepSize"])
                    if f.get("minQty") is not None:
                        min_qty = D(f["minQty"])
                elif ft in ("MIN_NOTIONAL", "NOTIONAL"):
                    if f.get("notional") is not None:
                        min_notional = D(f["notional"])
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
        ex = await self._get_exchange()
        await self.sync_server_time()
        await self.load_exchange_info(symbols)

        # Enforce One-Way Position Mode (ignore -4059 "No need to change position side")
        try:
            await ex.set_position_mode(False)
        except Exception as exc:
            if not _is_ignorable_mode_error(exc, {-4059}):
                raise

        for sym in symbols:
            ccxt_sym = to_ccxt_symbol(sym, ex)
            try:
                await ex.set_margin_mode("isolated", ccxt_sym)
            except Exception as exc:
                if not _is_ignorable_mode_error(exc, {-4046}):
                    raise

        # Reject startup if unmanaged cross-margin active positions exist on whitelist symbols
        raw_pos = await self.get_exchange_positions_raw()
        target_syms = {s.upper() for s in symbols}
        for rp in raw_pos:
            amt = D(rp.get("positionAmt", "0"))
            sym = str(rp.get("symbol", "")).upper()
            if amt != 0 and sym in target_syms:
                if str(rp.get("marginType", "")).lower() != "isolated":
                    raise RuntimeError(
                        f"检测到 {sym} 存在非逐仓 (CROSS) 持仓 {amt}，请先手动处理后再启动实盘"
                    )

    async def set_leverage_and_margin_mode(self, symbol: str, leverage: int) -> None:
        sym = symbol.upper()
        ex = await self._get_exchange()
        ccxt_sym = to_ccxt_symbol(sym, ex)
        try:
            await ex.set_margin_mode("isolated", ccxt_sym)
        except Exception as exc:
            if not _is_ignorable_mode_error(exc, {-4046}):
                raise
        await ex.set_leverage(int(leverage), ccxt_sym)

    async def fetch_exchange_usdt_snapshot(
        self, *, force_refresh: bool = False
    ) -> tuple[Decimal, Decimal, Decimal | None]:
        """Fetch live Binance USDT (available_balance, wallet_balance, unrealized_pnl) via CCXT."""
        now_mono = time.monotonic()
        if (
            not force_refresh
            and self._balance_cache is not None
            and now_mono - self._balance_cache[0] < 5.0
        ):
            return self._balance_cache[1], self._balance_cache[2], self._balance_cache[3]

        ex = await self._get_exchange()
        bal = await ex.fetch_balance()
        info = bal.get("info") if isinstance(bal.get("info"), dict) else {}
        assets = info.get("assets") if isinstance(info.get("assets"), list) else []
        usdt_raw = next((a for a in assets if str(a.get("asset", "")).upper() == "USDT"), None)
        usdt_ccxt = bal.get("USDT") if isinstance(bal.get("USDT"), dict) else {}

        if usdt_raw is not None and usdt_raw.get("availableBalance") is not None:
            avail = D(usdt_raw["availableBalance"])
        else:
            avail = D(usdt_ccxt.get("free", 0))

        if usdt_raw is not None and usdt_raw.get("walletBalance") is not None:
            ex_wallet = D(usdt_raw["walletBalance"])
        elif info.get("totalWalletBalance") is not None:
            ex_wallet = D(info["totalWalletBalance"])
        elif usdt_ccxt.get("total") is not None:
            ex_wallet = D(usdt_ccxt["total"])
        else:
            ex_wallet = avail

        ex_unrealized: Decimal | None = None
        if usdt_raw is not None and usdt_raw.get("unrealizedProfit") is not None:
            ex_unrealized = D(usdt_raw["unrealizedProfit"])
        elif info.get("totalUnrealizedProfit") is not None:
            ex_unrealized = D(info["totalUnrealizedProfit"])

        self._balance_cache = (now_mono, avail, ex_wallet, ex_unrealized)
        return avail, ex_wallet, ex_unrealized

    async def fetch_exchange_usdt_balances(
        self, *, force_refresh: bool = False
    ) -> tuple[Decimal, Decimal]:
        """Fetch live Binance USDT (available_balance, wallet_balance) via CCXT."""
        avail, ex_wallet, _ = await self.fetch_exchange_usdt_snapshot(force_refresh=force_refresh)
        return avail, ex_wallet

    async def get_server_time_ms(self) -> int:
        """Return best-effort Binance server time in milliseconds."""
        local_ms = int(time.time() * 1000)
        try:
            ex = self._exchange or await self._get_exchange()
            diff = int(getattr(ex, "timeDifference", 0) or 0)
            return local_ms + diff
        except Exception:
            return local_ms

    async def fetch_transfer_incomes(
        self, since_ms: int | None = None, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """Fetch Binance USDT-M capital transfer income records (all non-trading types)."""
        ex = await self._get_exchange()
        fn = getattr(ex, "fapiprivate_get_income", None) or getattr(
            ex, "fapiPrivateGetIncome", None
        )
        if fn is None:
            logger.warning("CCXT client does not expose fapiprivate_get_income; skipping transfer sync")
            return []

        items_by_id: dict[str, dict[str, Any]] = {}
        cur_start = int(since_ms) if since_ms is not None else None
        max_pages = 10
        page_limit = int(limit)

        for _ in range(max_pages):
            params: dict[str, Any] = {"limit": page_limit}
            if cur_start is not None:
                params["startTime"] = cur_start
            rows = await fn(params)
            if not rows:
                break

            max_page_time = -1
            for r in rows:
                if not isinstance(r, dict):
                    continue
                time_ms = int(D(r.get("time", 0)))
                if time_ms > max_page_time:
                    max_page_time = time_ms
                if str(r.get("asset", "")).upper() != "USDT":
                    continue
                income_type = str(r.get("incomeType") or "TRANSFER").upper().strip()
                if not is_capital_transfer_income_type(income_type):
                    continue
                amount = D(r.get("income", "0"))
                if amount == Decimal("0"):
                    continue
                raw_tid = r.get("tranId")
                tran_id = (
                    str(raw_tid)
                    if raw_tid not in (None, "")
                    else f"{income_type}_{time_ms}_{format(amount, 'f')}"
                )
                items_by_id[tran_id] = {
                    "tran_id": tran_id,
                    "amount": amount,
                    "time_ms": time_ms,
                    "income_type": income_type,
                    "info": str(r.get("info") or income_type),
                }

            if len(rows) < page_limit or cur_start is None or max_page_time < cur_start:
                break
            cur_start = max_page_time + 1

        items = list(items_by_id.values())
        items.sort(key=lambda x: (x["time_ms"], x["tran_id"]))
        return items

    async def get_account_balance(self) -> AccountBalance:
        acc = await self.repo.get_capital_account(ExecutionMode.LIVE)
        realized_db, unrealized_db, fees, funding = await self.repo.get_aggregate_pnl(ExecutionMode.LIVE)
        open_positions = await self.repo.list_open_positions(ExecutionMode.LIVE)
        used_margin = sum((p.margin_used_usdt for p in open_positions), Decimal("0"))
        try:
            avail, ex_wallet, ex_unrealized = await self.fetch_exchange_usdt_snapshot(
                force_refresh=False
            )
            eff_unrealized = ex_unrealized if ex_unrealized is not None else unrealized_db
            if acc.last_transfer_sync_ms is not None:
                true_realized = ex_wallet - acc.principal_usdt + acc.withdrawn_profit_usdt
            elif ex_wallet == Decimal("0") and acc.principal_usdt == Decimal("0"):
                true_realized = Decimal("0")
            else:
                true_realized = realized_db
            return AccountBalance(
                total_wallet_balance=ex_wallet,
                available_balance=avail,
                used_margin=used_margin,
                unrealized_pnl=eff_unrealized,
                realized_pnl=true_realized,
                fees_paid=fees,
                funding_paid=funding,
                exchange_wallet_balance=ex_wallet,
            )
        except Exception as exc:
            logger.warning("Falling back to local DB balance for LIVE mode: %s", exc)
            wallet = acc.principal_usdt + (realized_db - acc.withdrawn_profit_usdt)
            return AccountBalance(
                total_wallet_balance=wallet,
                available_balance=max(Decimal("0"), wallet - used_margin),
                used_margin=used_margin,
                unrealized_pnl=unrealized_db,
                realized_pnl=realized_db,
                fees_paid=fees,
                funding_paid=funding,
                exchange_wallet_balance=None,
            )

    async def get_exchange_positions_raw(self) -> list[dict[str, Any]]:
        ex = await self._get_exchange()
        positions = await ex.fetch_positions()
        out: list[dict[str, Any]] = []
        for p in positions:
            info = dict(p.get("info") or {}) if isinstance(p.get("info"), dict) else {}
            raw_sym = str(info.get("symbol") or to_raw_symbol(str(p.get("symbol") or ""))).upper()
            info["symbol"] = raw_sym
            if "positionAmt" not in info:
                contracts = D(p.get("contracts", 0))
                if str(p.get("side", "")).lower() == "short" and contracts > 0:
                    contracts = -contracts
                info["positionAmt"] = format(contracts, "f")
            if "unRealizedProfit" not in info:
                info["unRealizedProfit"] = str(p.get("unrealizedPnl", "0"))
            if "markPrice" not in info:
                info["markPrice"] = str(p.get("markPrice", "0"))
            if "marginType" not in info:
                info["marginType"] = str(p.get("marginMode", ""))
            out.append(info)
        return out

    async def get_positions(self) -> list[Position]:
        return await self.repo.list_open_positions(ExecutionMode.LIVE)

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:
        return await self.repo.list_open_orders(ExecutionMode.LIVE, symbol)

    async def get_exchange_open_orders_raw(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Merge standard open orders and Binance conditional/algo trigger orders."""
        ex = await self._get_exchange()
        if symbol:
            symbols = [symbol.upper()]
        else:
            cfg = await self.repo.get_config()
            symbols = list(self.symbol_rules.keys()) or list(cfg.whitelist_symbols)

        merged: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def _append_normalized(orders: list[dict[str, Any]], fallback_sym: str) -> None:
            for o in orders:
                info = dict(o.get("info") or {}) if isinstance(o.get("info"), dict) else {}
                raw_sym = str(
                    info.get("symbol") or to_raw_symbol(str(o.get("symbol") or fallback_sym))
                ).upper()
                oid = str(info.get("orderId") or info.get("algoId") or o.get("id") or "")
                cid = str(
                    info.get("clientOrderId")
                    or info.get("clientAlgoId")
                    or o.get("clientOrderId")
                    or ""
                )
                otype = str(info.get("type") or info.get("orderType") or o.get("type") or "").upper()
                dedup_key = (oid, cid)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                info["symbol"] = raw_sym
                info["orderId"] = oid
                info["clientOrderId"] = cid
                info["type"] = otype
                merged.append(info)

        for sym in symbols:
            ccxt_sym = to_ccxt_symbol(sym, ex)
            std_orders = await ex.fetch_open_orders(ccxt_sym)
            _append_normalized(std_orders, sym)
            try:
                trig_orders = await ex.fetch_open_orders(ccxt_sym, params={"trigger": True})
                _append_normalized(trig_orders, sym)
            except Exception as exc:
                logger.warning("Trigger openOrders fetch failed for %s: %s", sym, exc)
        return merged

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
        ex = await self._get_exchange()
        ccxt_sym = to_ccxt_symbol(sym, ex)
        rules = self._rules(sym)
        sp = quantize_tick(stop_price, rules.tick_size)
        q = quantize_step(qty, rules.step_size)
        cid = _client_id("sl")
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await ex.create_order(
                    ccxt_sym,
                    "STOP_MARKET",
                    exit_side.value.lower(),
                    float(q),
                    None,
                    {
                        "triggerPrice": float(sp),
                        "workingType": "MARK_PRICE",
                        "reduceOnly": True,
                        "clientOrderId": cid,
                    },
                )
                now = utc_now_iso()
                order = Order(
                    id=str(uuid.uuid4()),
                    client_order_id=cid,
                    exchange_order_id=_extract_order_id(resp),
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
        ex = await self._get_exchange()
        ccxt_sym = to_ccxt_symbol(sym, ex)
        rules = self._rules(sym)
        qty = quantize_step(req.qty, rules.step_size)
        entry_side = OrderSide.BUY if req.side == Side.LONG else OrderSide.SELL
        exit_side = OrderSide.SELL if req.side == Side.LONG else OrderSide.BUY

        await self.set_leverage_and_margin_mode(sym, req.leverage)

        entry_cid = _client_id("en")
        entry_resp = await ex.create_order(
            ccxt_sym,
            "market",
            entry_side.value.lower(),
            float(qty),
            None,
            {
                "clientOrderId": entry_cid,
                "newOrderRespType": "RESULT",
            },
        )
        executed_qty = _extract_filled_qty(entry_resp, qty)
        avg_price = _extract_avg_price(entry_resp, req.entry_price_hint)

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
                await ex.create_order(
                    ccxt_sym,
                    "market",
                    exit_side.value.lower(),
                    float(executed_qty),
                    None,
                    {
                        "reduceOnly": True,
                        "clientOrderId": _client_id("rb"),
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
            exchange_order_id=_extract_order_id(entry_resp),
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
        self._balance_cache = None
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
        ex = await self._get_exchange()
        ccxt_sym = to_ccxt_symbol(pos.symbol, ex)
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
                resp = await ex.create_order(
                    ccxt_sym,
                    "TAKE_PROFIT_MARKET",
                    exit_side.value.lower(),
                    float(tp_qty),
                    None,
                    {
                        "triggerPrice": float(sp),
                        "workingType": "MARK_PRICE",
                        "reduceOnly": True,
                        "clientOrderId": cid,
                    },
                )
                now = utc_now_iso()
                order = Order(
                    id=str(uuid.uuid4()),
                    client_order_id=cid,
                    exchange_order_id=_extract_order_id(resp),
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
        ex = await self._get_exchange()
        ccxt_sym = to_ccxt_symbol(sym, ex)
        rules = self._rules(sym)
        qty = quantize_step(req.qty, rules.step_size)
        lp = quantize_tick(req.limit_price, rules.tick_size)
        order_side = OrderSide.BUY if req.side == Side.LONG else OrderSide.SELL
        await self.set_leverage_and_margin_mode(sym, req.leverage)
        cid = _client_id("lm")
        resp = await ex.create_order(
            ccxt_sym,
            "limit",
            order_side.value.lower(),
            float(qty),
            float(lp),
            {
                "timeInForce": "GTC",
                "clientOrderId": cid,
            },
        )
        now = utc_now_iso()
        order = Order(
            id=str(uuid.uuid4()),
            client_order_id=cid,
            exchange_order_id=_extract_order_id(resp),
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
            leverage=req.leverage,
            initial_risk_usdt=req.initial_risk_usdt,
            created_at=now,
            updated_at=now,
        )
        await self.repo.upsert_order(order)
        return order

    async def fetch_closed_trade_fills(
        self, symbol: str, pos_side: Side, since_iso: str
    ) -> tuple[Decimal | None, Decimal, Decimal]:
        """Fetch closing fills via CCXT `fetch_my_trades` (fail-open).

        Returns `(avg_exit_price, total_closed_qty, total_fee_usdt)` in `Decimal`.
        """
        sym = symbol.upper()
        try:
            ex = await self._get_exchange()
            ccxt_sym = to_ccxt_symbol(sym, ex)
            since_ms: int | None = None
            try:
                dt = datetime.fromisoformat(since_iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                since_ms = int(dt.timestamp() * 1000)
            except Exception:
                since_ms = None
            trades = await ex.fetch_my_trades(ccxt_sym, since=since_ms, limit=200)
        except Exception as exc:
            logger.warning("Failed to fetch closing trades for %s: %s", sym, exc)
            return None, Decimal("0"), Decimal("0")

        exit_side_str = "sell" if pos_side == Side.LONG else "buy"
        total_qty = Decimal("0")
        total_quote = Decimal("0")
        total_fee = Decimal("0")
        for t in trades or []:
            if not isinstance(t, dict):
                continue
            if str(t.get("side", "")).lower() != exit_side_str:
                continue
            qty = D(t.get("amount", 0))
            price = D(t.get("price", 0))
            if qty <= Decimal("0") or price <= Decimal("0"):
                continue
            total_qty += qty
            total_quote += qty * price
            fee_obj = t.get("fee") if isinstance(t.get("fee"), dict) else {}
            if fee_obj and str(fee_obj.get("currency", "USDT")).upper() in ("USDT", ""):
                total_fee += D(fee_obj.get("cost", 0))

        if total_qty <= Decimal("0"):
            return None, Decimal("0"), Decimal("0")
        return total_quote / total_qty, total_qty, total_fee

    async def mount_protection_for_reconciled_position(
        self, pos: Position, stop_loss: Decimal, take_profits: list[TPStage]
    ) -> Order:
        """Mount STOP_MARKET (with retry) and optional TP stages for a recovered LIVE position."""
        exit_side = OrderSide.SELL if pos.side == Side.LONG else OrderSide.BUY
        sl_order = await self._place_sl_with_retry(
            pos.symbol, exit_side, stop_loss, pos.qty_remaining, pos.id, pos.thesis_id, persist=True
        )
        if take_profits:
            await self._place_tp_stages(pos, take_profits)
        return sl_order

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
                o
                for o in pos_orders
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
        ex = await self._get_exchange()
        ccxt_sym = to_ccxt_symbol(sym, ex)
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
        resp = await ex.create_order(
            ccxt_sym,
            "market",
            exit_side.value.lower(),
            float(qty),
            None,
            {
                "reduceOnly": True,
                "clientOrderId": cid,
                "newOrderRespType": "RESULT",
            },
        )
        avg_exit = _extract_avg_price(resp, pos.avg_entry_price)
        filled = _extract_filled_qty(resp, qty)
        cfg = await self.repo.get_config()
        fee = avg_exit * filled * D(cfg.risk_params.taker_fee)
        direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
        net_pnl = direction * (avg_exit - pos.avg_entry_price) * filled - fee
        now = utc_now_iso()

        order = Order(
            id=str(uuid.uuid4()),
            client_order_id=cid,
            exchange_order_id=_extract_order_id(resp),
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
        self._balance_cache = None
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
        ex = await self._get_exchange()
        sym = symbol.upper() if symbol else order.symbol
        ccxt_sym = to_ccxt_symbol(sym, ex)
        is_trigger = order.order_type in (OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET)
        params: dict[str, Any] = {}
        if is_trigger:
            params["trigger"] = True
        if not order.exchange_order_id:
            if is_trigger:
                params["clientAlgoId"] = order.client_order_id
            else:
                params["origClientOrderId"] = order.client_order_id
        try:
            await ex.cancel_order(order.exchange_order_id or "", ccxt_sym, params)
        except Exception as exc:
            code = extract_binance_error_code(exc)
            if isinstance(exc, ccxt_errors.OrderNotFound) or code in (-2011, -2013):
                pass
            else:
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
