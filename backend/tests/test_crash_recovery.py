"""Crash, stop, and restart recovery tests across PAPER, LIVE, and process locking."""

from __future__ import annotations

import asyncio
import fcntl
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.config import SecretBox
from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import (
    EngineState,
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
    LimitBracketRequest,
    OpenBracketRequest,
    Order,
    Position,
    TPStage,
    TradeThesis,
    utc_now_iso,
)
from app.execution.binance_live_broker import BinanceLiveBroker
from app.execution.ccxt_utils import ccxt_errors, create_binanceusdm_client
from app.execution.paper_broker import PaperBroker
from app.main import acquire_instance_lock
from app.orchestrator import TradingOrchestrator
from app.perception.binance_ws import MarketDataCache


def _make_thesis(
    thesis_id: str,
    mode: ExecutionMode,
    symbol: str,
    side: Side,
    sl: str,
    tps: list[TPStage] | None = None,
    status: ThesisStatus = ThesisStatus.PENDING,
) -> TradeThesis:
    now = utc_now_iso()
    return TradeThesis(
        id=thesis_id,
        mode=mode,
        symbol=symbol,
        side=side,
        status=status,
        market_regime="TRENDING_UP",
        htf_bias="BULLISH",
        entry_logic="Crash recovery test thesis",
        invalidation_price=D(sl),
        tp_stages=tps or [],
        expected_horizon="4h",
        confidence=0.8,
        latest_management_note=None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_paper_restart_recovery_metadata_funding_expiry_and_reflection(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "paper_crash.db"
    db = Database(db_path)
    await db.connect()
    try:
        repo = Repository(db)
        cache = MarketDataCache(["BTCUSDT", "ETHUSDT"])
        cache.update_mark_price("BTCUSDT", D("95000"), D("0.0001"), 0)
        cache.update_book_ticker("BTCUSDT", D("94995"), D("95005"), D("1"), D("1"))
        cache.update_mark_price("ETHUSDT", D("3200"), D("0.0001"), 0)
        cache.update_book_ticker("ETHUSDT", D("3199"), D("3201"), D("5"), D("5"))

        broker1 = PaperBroker(repo, cache)
        await broker1.initialize(["BTCUSDT", "ETHUSDT"])

        # 1. Place a 10x limit entry order with explicit initial_risk_usdt = 25 USDT
        await repo.upsert_thesis(_make_thesis("th-lim-10x", ExecutionMode.PAPER, "BTCUSDT", Side.LONG, "92000"))
        lim_order = await broker1.place_limit_bracket_order(
            LimitBracketRequest(
                symbol="BTCUSDT",
                side=Side.LONG,
                qty=D("0.01"),
                leverage=10,
                limit_price=D("94000"),
                stop_loss=D("92000"),
                take_profits=[TPStage(D("98000"), D("100"))],
                thesis_id="th-lim-10x",
                expire_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                initial_risk_usdt=D("25"),
            )
        )

        # 2. Place a limit order that will expire while process is stopped
        await repo.upsert_thesis(_make_thesis("th-lim-exp", ExecutionMode.PAPER, "ETHUSDT", Side.LONG, "2900"))
        exp_order = await broker1.place_limit_bracket_order(
            LimitBracketRequest(
                symbol="ETHUSDT",
                side=Side.LONG,
                qty=D("0.1"),
                leverage=5,
                limit_price=D("3000"),
                stop_loss=D("2900"),
                take_profits=[],
                thesis_id="th-lim-exp",
                expire_at=(datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
                initial_risk_usdt=D("12"),
            )
        )

        # 3. Open a market position and settle funding inside the 08:00..08:05 UTC window
        await repo.upsert_thesis(_make_thesis("th-fund", ExecutionMode.PAPER, "ETHUSDT", Side.LONG, "3000"))
        open_res = await broker1.open_bracket_order(
            OpenBracketRequest(
                symbol="ETHUSDT",
                side=Side.LONG,
                qty=D("0.5"),
                leverage=5,
                stop_loss=D("3000"),
                take_profits=[],
                thesis_id="th-fund",
                entry_price_hint=D("3200"),
                initial_risk_usdt=D("100"),
                liquidation_price_hint=D("2600"),
            )
        )
        utc_slot = datetime(2026, 12, 23, 8, 2, tzinfo=timezone.utc)
        paid1 = await broker1.settle_funding_if_due(utc_now=utc_slot)
        assert paid1 > Decimal("0")

        # 4. Simulate a closed position whose async reflection was interrupted before shutdown
        closed_pos = open_res.position
        closed_pos.status = PositionStatus.CLOSED
        closed_pos.qty_remaining = Decimal("0")
        closed_pos.avg_exit_price = D("3300")
        closed_pos.realized_pnl_usdt = D("48.5")
        closed_pos.r_multiple = D("0.485")
        closed_pos.close_reason = "CRASH_BEFORE_REFLECT"
        closed_pos.closed_at = utc_now_iso()
        await repo.upsert_position(closed_pos)
    finally:
        await db.close()

    # ── Simulated process restart with fresh DB connection & fresh Orchestrator ──
    db2 = Database(db_path)
    await db2.connect()
    try:
        repo2 = Repository(db2)
        box2 = SecretBox(data_dir=tmp_path)
        orch2 = TradingOrchestrator(db2, box2, offline=True)
        await orch2.startup()
        try:
            # Wait briefly for startup reflection backfill task
            await asyncio.sleep(0.05)

            # Assert 1: 8h funding slot MUST NOT double-charge after restart inside same 5m window
            paid2 = await orch2.paper_broker.settle_funding_if_due(utc_now=utc_slot)
            assert paid2 == Decimal("0")

            # Assert 2: Unreflected closed position was backfilled on startup
            refs = await repo2.list_reflections(ExecutionMode.PAPER)
            assert any(r.position_id == closed_pos.id for r in refs)

            # Assert 3: Expired limit order marks BOTH order EXPIRED and thesis CANCELLED
            await orch2.paper_broker.on_mark_price_tick(
                "ETHUSDT", D("3200"), D("3199"), D("3201")
            )
            reloaded_exp = await repo2.get_order(exp_order.id)
            reloaded_exp_th = await repo2.get_thesis("th-lim-exp")
            assert reloaded_exp is not None and reloaded_exp.status == OrderStatus.EXPIRED
            assert reloaded_exp_th is not None and reloaded_exp_th.status == ThesisStatus.CANCELLED

            # Assert 4: Pending 10x limit order retains 10x leverage and 25 USDT initial_risk_usdt
            await orch2.paper_broker.on_mark_price_tick(
                "BTCUSDT", D("93950"), D("93940"), D("93950")
            )
            positions = await repo2.list_open_positions(ExecutionMode.PAPER)
            btc_pos = next(p for p in positions if p.symbol == "BTCUSDT")
            assert btc_pos.leverage == 10
            assert btc_pos.initial_risk_usdt == D("25")
            reloaded_lim = await repo2.get_order(lim_order.id)
            assert reloaded_lim is not None and reloaded_lim.status == OrderStatus.FILLED
        finally:
            await orch2.shutdown()
    finally:
        await db2.close()


@pytest.mark.asyncio
async def test_live_crash_recovery_limit_fill_external_close_partial_tp_and_reconciling(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "live_crash.db"
    db = Database(db_path)
    await db.connect()
    ex = create_binanceusdm_client(api_key="k", api_secret="s")
    try:
        repo = Repository(db)
        box = SecretBox(data_dir=tmp_path)
        await repo.update_config(
            execution_mode=ExecutionMode.LIVE,
            engine_state=EngineState.RECONCILING,  # Simulate crash mid start_engine()
            whitelist_symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
            binance_api_key_enc=box.encrypt("k"),
            binance_api_secret_enc=box.encrypt("s"),
        )
        now = utc_now_iso()

        # 1. BTC: local OPEN long (0.02 @ 96000), closed via SL while offline @ 94000
        await repo.upsert_thesis(_make_thesis("th-btc", ExecutionMode.LIVE, "BTCUSDT", Side.LONG, "94000", status=ThesisStatus.ACTIVE))
        await repo.upsert_position(
            Position(
                id="pos-btc",
                thesis_id="th-btc",
                mode=ExecutionMode.LIVE,
                symbol="BTCUSDT",
                side=Side.LONG,
                status=PositionStatus.OPEN,
                leverage=5,
                margin_mode="ISOLATED",
                qty_open=D("0.02"),
                qty_remaining=D("0.02"),
                avg_entry_price=D("96000"),
                avg_exit_price=None,
                initial_stop_loss=D("94000"),
                current_stop_loss=D("94000"),
                liquidation_price=D("77000"),
                margin_used_usdt=D("384"),
                initial_risk_usdt=D("40"),
                realized_pnl_usdt=D("-0.96"),
                fees_paid_usdt=D("0.96"),
                opened_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            )
        )

        # 2. ETH: pending LIMIT entry order filled on exchange while offline (no local position yet!)
        await repo.upsert_thesis(
            _make_thesis(
                "th-eth-lim",
                ExecutionMode.LIVE,
                "ETHUSDT",
                Side.LONG,
                "3000",
                tps=[TPStage(D("3400"), D("100"))],
                status=ThesisStatus.PENDING,
            )
        )
        await repo.upsert_order(
            Order(
                id="ord-eth-lim",
                client_order_id="ta_lm_ethfilled",
                exchange_order_id="5001",
                position_id=None,
                thesis_id="th-eth-lim",
                mode=ExecutionMode.LIVE,
                symbol="ETHUSDT",
                order_purpose=OrderPurpose.ENTRY,
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                reduce_only=False,
                requested_price=D("3100"),
                stop_price=None,
                avg_fill_price=None,
                qty=D("0.5"),
                status=OrderStatus.NEW,
                expire_at=(datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
                leverage=8,
                initial_risk_usdt=D("55"),
                created_at=now,
                updated_at=now,
            )
        )

        # 3. SOL: local OPEN long (2.0 @ 150), TP1 filled 1.0 @ 160 while offline -> remaining 1.0
        await repo.upsert_thesis(
            _make_thesis(
                "th-sol",
                ExecutionMode.LIVE,
                "SOLUSDT",
                Side.LONG,
                "140",
                tps=[TPStage(D("160"), D("50"))],
                status=ThesisStatus.ACTIVE,
            )
        )
        await repo.upsert_position(
            Position(
                id="pos-sol",
                thesis_id="th-sol",
                mode=ExecutionMode.LIVE,
                symbol="SOLUSDT",
                side=Side.LONG,
                status=PositionStatus.OPEN,
                leverage=5,
                margin_mode="ISOLATED",
                qty_open=D("2.0"),
                qty_remaining=D("2.0"),
                avg_entry_price=D("150"),
                avg_exit_price=None,
                initial_stop_loss=D("140"),
                current_stop_loss=D("140"),
                liquidation_price=D("120"),
                margin_used_usdt=D("60"),
                initial_risk_usdt=D("20"),
                realized_pnl_usdt=D("-0.15"),
                fees_paid_usdt=D("0.15"),
                opened_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
            )
        )
        await repo.upsert_order(
            Order(
                id="ord-sol-sl",
                client_order_id="ta_sl_sol_old",
                exchange_order_id="7001",
                position_id="pos-sol",
                thesis_id="th-sol",
                mode=ExecutionMode.LIVE,
                symbol="SOLUSDT",
                order_purpose=OrderPurpose.STOP_LOSS,
                order_type=OrderType.STOP_MARKET,
                side=OrderSide.SELL,
                reduce_only=True,
                requested_price=None,
                stop_price=D("140"),
                avg_fill_price=None,
                qty=D("2.0"),
                status=OrderStatus.NEW,
                created_at=now,
                updated_at=now,
            )
        )
        await repo.upsert_order(
            Order(
                id="ord-sol-tp1",
                client_order_id="ta_tp_sol_1",
                exchange_order_id="7002",
                position_id="pos-sol",
                thesis_id="th-sol",
                mode=ExecutionMode.LIVE,
                symbol="SOLUSDT",
                order_purpose=OrderPurpose.TAKE_PROFIT,
                order_type=OrderType.TAKE_PROFIT_MARKET,
                side=OrderSide.SELL,
                reduce_only=True,
                requested_price=None,
                stop_price=D("160"),
                avg_fill_price=None,
                qty=D("1.0"),
                status=OrderStatus.NEW,
                created_at=now,
                updated_at=now,
            )
        )

        # 4. Expired LIVE limit order still open on exchange -> must be cancelled
        await repo.upsert_thesis(_make_thesis("th-btc-exp", ExecutionMode.LIVE, "BTCUSDT", Side.LONG, "90000"))
        await repo.upsert_order(
            Order(
                id="ord-btc-exp",
                client_order_id="ta_lm_btcexp",
                exchange_order_id="8001",
                position_id=None,
                thesis_id="th-btc-exp",
                mode=ExecutionMode.LIVE,
                symbol="BTCUSDT",
                order_purpose=OrderPurpose.ENTRY,
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                reduce_only=False,
                requested_price=D("91000"),
                stop_price=None,
                avg_fill_price=None,
                qty=D("0.01"),
                status=OrderStatus.NEW,
                expire_at=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
                leverage=5,
                initial_risk_usdt=D("15"),
                created_at=now,
                updated_at=now,
            )
        )

        api_calls: list[tuple[str, str, dict[str, str]]] = []
        base_symbol_template = {
            "contractType": "PERPETUAL",
            "status": "TRADING",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "pricePrecision": 2,
            "quantityPrecision": 3,
            "baseAssetPrecision": 8,
            "quotePrecision": 8,
            "maintMarginPercent": "0.4",
            "requiredMarginPercent": "5.0",
            "orderTypes": [
                "LIMIT",
                "MARKET",
                "STOP",
                "STOP_MARKET",
                "TAKE_PROFIT",
                "TAKE_PROFIT_MARKET",
            ],
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.1", "minPrice": "0.1", "maxPrice": "1000000"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "1000"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        }

        async def mock_fetch(url: str, method: str = "GET", headers: Any = None, body: Any = None) -> Any:
            parsed = urllib.parse.urlparse(url)
            path = parsed.path
            params: dict[str, str] = {
                k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()
            }
            if isinstance(body, str) and body:
                for k, v in urllib.parse.parse_qs(body).items():
                    params[k] = v[0]
            api_calls.append((method.upper(), path, params))

            if path == "/fapi/v1/time":
                return {"serverTime": 1700000000000}
            if path == "/fapi/v1/exchangeInfo":
                return {
                    "symbols": [
                        {**base_symbol_template, "symbol": s, "pair": s, "baseAsset": s[:-4]}
                        for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
                    ]
                }
            if path == "/fapi/v1/positionSide/dual":
                raise ccxt_errors.BadRequest('binanceusdm {"code":-4059,"msg":"No need to change position side."}')
            if path == "/fapi/v1/marginType":
                raise ccxt_errors.MarginModeAlreadySet('binanceusdm {"code":-4046,"msg":"No need to change margin type."}')
            if path in ("/fapi/v2/positionRisk", "/fapi/v3/positionRisk"):
                return [
                    {
                        "symbol": "ETHUSDT",
                        "positionAmt": "0.5",
                        "entryPrice": "3100.0",
                        "markPrice": "3150.0",
                        "unRealizedProfit": "25.0",
                        "liquidationPrice": "2750.0",
                        "marginType": "isolated",
                        "leverage": "8",
                    },
                    {
                        "symbol": "SOLUSDT",
                        "positionAmt": "1.0",
                        "entryPrice": "150.0",
                        "markPrice": "162.0",
                        "unRealizedProfit": "12.0",
                        "liquidationPrice": "120.0",
                        "marginType": "isolated",
                        "leverage": "5",
                    },
                ]
            if path == "/fapi/v1/openOrders":
                sym = params.get("symbol", "")
                if sym == "BTCUSDT":
                    return [
                        {
                            "orderId": 8001,
                            "clientOrderId": "ta_lm_btcexp",
                            "symbol": "BTCUSDT",
                            "type": "LIMIT",
                            "status": "NEW",
                            "origQty": "0.01",
                            "price": "91000.0",
                        }
                    ]
                return []
            if path == "/fapi/v1/openAlgoOrders":
                sym = params.get("symbol", "")
                if sym == "SOLUSDT":
                    return [
                        {
                            "algoId": 7001,
                            "clientAlgoId": "ta_sl_sol_old",
                            "symbol": "SOLUSDT",
                            "orderType": "STOP_MARKET",
                            "algoStatus": "NEW",
                            "quantity": "2.0",
                            "triggerPrice": "140.0",
                        }
                    ]
                return []
            if path == "/fapi/v1/userTrades":
                sym = params.get("symbol", "")
                ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                if sym == "BTCUSDT":
                    return [
                        {
                            "id": 901,
                            "orderId": 9001,
                            "symbol": "BTCUSDT",
                            "side": "SELL",
                            "price": "94000.0",
                            "qty": "0.02",
                            "commission": "0.94",
                            "commissionAsset": "USDT",
                            "time": ts_ms,
                        }
                    ]
                if sym == "SOLUSDT":
                    return [
                        {
                            "id": 902,
                            "orderId": 7002,
                            "symbol": "SOLUSDT",
                            "side": "SELL",
                            "price": "160.0",
                            "qty": "1.0",
                            "commission": "0.08",
                            "commissionAsset": "USDT",
                            "time": ts_ms,
                        }
                    ]
                return []
            if path == "/fapi/v1/algoOrder" and method.upper() == "POST":
                return {
                    "algoId": len(api_calls) + 3000,
                    "clientAlgoId": params.get("clientAlgoId", ""),
                    "symbol": params.get("symbol", ""),
                    "orderType": params.get("type", "STOP_MARKET"),
                    "algoStatus": "NEW",
                    "quantity": params.get("quantity", "0"),
                    "triggerPrice": params.get("triggerPrice", "0"),
                }
            if path in ("/fapi/v1/algoOrder", "/fapi/v1/order") and method.upper() == "DELETE":
                return {"code": 200, "msg": "success"}
            return []

        ex.fetch = mock_fetch  # type: ignore[method-assign]
        live_broker = BinanceLiveBroker(repo, box, ccxt_client=ex)
        orch = TradingOrchestrator(db, box, offline=True, live_broker_override=live_broker)
        await orch.startup()
        try:
            # 1. Stuck RECONCILING recovered cleanly to RUNNING & symbol rules loaded
            cfg_after = await repo.get_config()
            assert cfg_after.engine_state == EngineState.RUNNING
            assert "BTCUSDT" in live_broker.symbol_rules

            # 2. BTC external SL close settled real PnL from userTrades (-0.96 + (94000-96000)*0.02 - 0.94 = -41.90)
            btc = await repo.get_position("pos-btc")
            assert btc is not None and btc.status == PositionStatus.CLOSED_EXTERNAL
            assert btc.avg_exit_price == D("94000")
            assert btc.realized_pnl_usdt == D("-41.90")
            assert btc.r_multiple == D("-41.90") / D("40")
            btc_refs = await repo.list_reflections(ExecutionMode.LIVE)
            assert any(r.position_id == "pos-btc" for r in btc_refs)

            # 3. ETH filled limit order adopted into SQLite with 8x lev, 55 risk, and SL + TP mounted
            live_positions = await repo.list_open_positions(ExecutionMode.LIVE)
            eth = next(p for p in live_positions if p.symbol == "ETHUSDT")
            assert eth.leverage == 8
            assert eth.initial_risk_usdt == D("55")
            eth_ord = await repo.get_order("ord-eth-lim")
            assert eth_ord is not None and eth_ord.status == OrderStatus.FILLED and eth_ord.position_id == eth.id
            eth_sl_posts = [
                c for c in api_calls
                if c[0] == "POST" and c[1] == "/fapi/v1/algoOrder"
                and c[2].get("symbol") == "ETHUSDT" and c[2].get("type") == "STOP_MARKET"
            ]
            assert len(eth_sl_posts) == 1
            assert D(eth_sl_posts[0][2]["triggerPrice"]) == D("3000")

            # 4. SOL partial TP fill settled delta PnL (-0.15 + (160-150)*1 - 0.08 = 9.77) and resized SL to 1.0
            sol = await repo.get_position("pos-sol")
            assert sol is not None and sol.qty_remaining == D("1.0")
            assert sol.realized_pnl_usdt == D("9.77")
            sol_tp1 = await repo.get_order("ord-sol-tp1")
            assert sol_tp1 is not None and sol_tp1.status == OrderStatus.FILLED
            sol_sl_posts = [
                c for c in api_calls
                if c[0] == "POST" and c[1] == "/fapi/v1/algoOrder"
                and c[2].get("symbol") == "SOLUSDT" and c[2].get("type") == "STOP_MARKET"
            ]
            assert len(sol_sl_posts) == 1 and D(sol_sl_posts[0][2]["quantity"]) == D("1")

            # 5. Expired BTC limit entry order cancelled on exchange and thesis cancelled locally
            exp_ord = await repo.get_order("ord-btc-exp")
            assert exp_ord is not None and exp_ord.status == OrderStatus.EXPIRED
            exp_th = await repo.get_thesis("th-btc-exp")
            assert exp_th is not None and exp_th.status == ThesisStatus.CANCELLED
        finally:
            await orch.shutdown()
    finally:
        await ex.close()
        await db.close()


def test_single_instance_flock_blocks_dual_start(tmp_path: Path) -> None:
    lock1 = acquire_instance_lock(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="重复启动"):
            acquire_instance_lock(tmp_path)
    finally:
        fcntl.flock(lock1.fileno(), fcntl.LOCK_UN)
        lock1.close()

    # After release (or process crash), acquiring again succeeds immediately
    lock2 = acquire_instance_lock(tmp_path)
    try:
        assert not lock2.closed
    finally:
        fcntl.flock(lock2.fileno(), fcntl.LOCK_UN)
        lock2.close()


@pytest.mark.asyncio
async def test_stop_blocks_until_inflight_ai_and_network_tasks_finish(tmp_path: Path) -> None:
    from app.domain.enums import TriggerType
    from app.domain.models import MacroHazardState

    db = Database(tmp_path / "drain.db")
    await db.connect()
    try:
        repo = Repository(db)
        box = SecretBox(data_dir=tmp_path)
        orch = TradingOrchestrator(db, box, offline=False)

        # Track completion and ensure NO CancelledError is ever raised
        completed: list[str] = []
        cancelled: list[str] = []
        started = {
            "decision": asyncio.Event(),
            "news": asyncio.Event(),
            "deriv": asyncio.Event(),
            "reflect": asyncio.Event(),
            "depth": asyncio.Event(),
        }

        async def slow_decision(_event: Any) -> dict[str, Any]:
            started["decision"].set()
            try:
                await asyncio.sleep(0.25)
                completed.append("decision")
                return {"ok": True}
            except asyncio.CancelledError:
                cancelled.append("decision")
                raise

        async def slow_news(_headlines: list[str]) -> MacroHazardState:
            started["news"].set()
            try:
                await asyncio.sleep(0.28)
                completed.append("news")
                return MacroHazardState(summary="done")
            except asyncio.CancelledError:
                cancelled.append("news")
                raise

        async def slow_poll_once() -> None:
            started["deriv"].set()
            try:
                await asyncio.sleep(0.26)
                completed.append("deriv")
            except asyncio.CancelledError:
                cancelled.append("deriv")
                raise

        async def slow_reflect(_pos: Any) -> Any:
            started["reflect"].set()
            try:
                await asyncio.sleep(0.30)
                completed.append("reflect")
                return None
            except asyncio.CancelledError:
                cancelled.append("reflect")
                raise

        class SlowDepthClient:
            async def fapiPublicGetDepth(self, _params: dict[str, Any]) -> dict[str, Any]:
                started["depth"].set()
                try:
                    await asyncio.sleep(0.24)
                    completed.append("depth")
                    return {"bids": [["100", "1"]], "asks": [["101", "1"]]}
                except asyncio.CancelledError:
                    cancelled.append("depth")
                    raise

            async def close(self) -> None:
                pass

        orch.trader_agent.run_decision_cycle = slow_decision  # type: ignore[method-assign]
        orch.news_worker.summarize_fn = slow_news
        orch.news_worker._fetch_fear_greed = lambda: asyncio.sleep(0, result=(50, "Neutral"))  # type: ignore[method-assign]
        orch.news_worker._fetch_filtered_headlines = lambda: asyncio.sleep(0, result=["BTC ETF news"])  # type: ignore[method-assign]
        orch.deriv_poller._client = SlowDepthClient()
        orch.deriv_poller._injected_client = True
        orch.deriv_poller.poll_once = slow_poll_once  # type: ignore[method-assign]
        orch.reflection_worker.reflect_closed_position = slow_reflect  # type: ignore[method-assign]

        # Start workers directly (avoid real Binance WS network)
        await repo.update_config(engine_state=EngineState.RUNNING)
        orch.scheduler.start()
        await orch.news_worker.start()
        await orch.deriv_poller.start()
        orch.scheduler.enqueue(TriggerType.MANUAL_WAKE, "slow AI decision")
        depth_task = asyncio.create_task(orch.deriv_poller.fetch_orderbook_imbalance("BTCUSDT"))
        orch._spawn_reflection(type("DummyPos", (), {"id": "p-drain-1"})())

        # Wait until EVERY task is actively in flight
        await asyncio.wait_for(
            asyncio.gather(*(ev.wait() for ev in started.values())), timeout=3.0
        )

        # Call shutdown() — MUST block until all 5 in-flight tasks finish cleanly
        await orch.shutdown()
        await depth_task

        assert cancelled == []
        assert set(completed) == {"decision", "news", "deriv", "reflect", "depth"}

        # Also test WebUI stop_engine() blocks for an active AI decision + reflection
        completed.clear()
        cancelled.clear()
        started["decision"].clear()
        started["reflect"].clear()
        await repo.update_config(engine_state=EngineState.RUNNING)
        orch.scheduler._stop_event.clear()
        orch.scheduler.start()
        orch.scheduler.enqueue(TriggerType.MANUAL_WAKE, "slow AI decision 2")
        orch._spawn_reflection(type("DummyPos", (), {"id": "p-drain-2"})())
        await asyncio.wait_for(
            asyncio.gather(started["decision"].wait(), started["reflect"].wait()), timeout=3.0
        )

        res = await orch.stop_engine()
        assert res["state"] == EngineState.STOPPED.value
        assert cancelled == []
        assert "decision" in completed and "reflect" in completed
        await orch.scheduler.stop()
    finally:
        await db.close()
