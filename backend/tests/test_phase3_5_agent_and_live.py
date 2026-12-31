"""Phase 3 & 5 tests: WakeupScheduler, TraderAgent closed loop, BinanceLiveBroker rollback & place-before-cancel, StateReconciler."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.cognitive.llm_router import LLMCallResult, LLMRouter
from app.cognitive.reflection_worker import ReflectionWorker
from app.cognitive.trader_agent import TraderAgent
from app.config import SecretBox
from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import (
    EngineState,
    ExecutionMode,
    OrderPurpose,
    OrderStatus,
    PositionStatus,
    Side,
    ThesisStatus,
    TriggerType,
)
from app.domain.models import (
    D,
    MacroHazardState,
    OpenBracketRequest,
    Position,
    TPStage,
    TradeThesis,
    utc_now_iso,
)
from app.domain.schemas import TraderDecisionOutput
from app.execution.binance_live_broker import BinanceLiveBroker
from app.execution.broker import BracketRollbackError
from app.execution.paper_broker import PaperBroker
from app.execution.reconciler import StateReconciler
from app.perception.binance_ws import MarketDataCache
from app.perception.context_builder import ContextBuilder
from app.risk.risk_engine import RiskEngine
from app.scheduler.wakeup_scheduler import WakeupEvent, WakeupScheduler


@pytest.mark.asyncio
async def test_wakeup_scheduler_priority_and_single_flight() -> None:
    seen: list[str] = []
    concurrency = 0
    max_concurrency = 0

    async def handler(ev: WakeupEvent) -> None:
        nonlocal concurrency, max_concurrency
        concurrency += 1
        max_concurrency = max(max_concurrency, concurrency)
        await asyncio.sleep(0.02)
        seen.append(f"{ev.trigger_type.value}:{ev.symbol}")
        concurrency -= 1

    sched = WakeupScheduler(handler)
    assert sched.enqueue(TriggerType.ADAPTIVE_HEARTBEAT, "1h", now_monotonic=100.0)
    assert sched.enqueue(TriggerType.PRICE_WATCH_HIT, "alert", symbol="ETHUSDT", dedup_key="a1", now_monotonic=101.0)
    assert sched.enqueue(TriggerType.ORDER_FILL_OR_CLOSE, "fill", symbol="BTCUSDT", now_monotonic=102.0)
    # Duplicate alert within 3m cooldown blocked
    assert not sched.enqueue(TriggerType.PRICE_WATCH_HIT, "alert2", symbol="ETHUSDT", dedup_key="a1", now_monotonic=120.0)
    # Anomaly global cooldown
    assert sched.enqueue(TriggerType.VOLATILITY_OI_ANOMALY, "anom1", symbol="SOLUSDT", now_monotonic=200.0)
    assert not sched.enqueue(TriggerType.VOLATILITY_OI_ANOMALY, "anom2", symbol="BTCUSDT", now_monotonic=250.0)

    # First processed is highest priority P0 ORDER_FILL_OR_CLOSE; stale heartbeat drained
    await sched.process_next_now()
    assert seen[0] == "ORDER_FILL_OR_CLOSE:BTCUSDT"
    await asyncio.gather(sched.process_next_now(), sched.process_next_now())
    assert max_concurrency == 1


@pytest.mark.asyncio
async def test_trader_agent_closed_loop_with_mock_llm(tmp_path: Path) -> None:
    db = Database(tmp_path / "agent.db")
    await db.connect()
    try:
        repo = Repository(db)
        box = SecretBox(data_dir=tmp_path)
        await repo.update_config(engine_state=EngineState.RUNNING)

        cache = MarketDataCache(["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        cache.update_mark_price("BTCUSDT", D("96000"), D("0.0001"), 0)
        cache.update_book_ticker("BTCUSDT", D("95995"), D("96005"), D("10"), D("10"))
        cache.update_mark_price("ETHUSDT", D("3200"), D("0.0001"), 0)
        cache.update_book_ticker("ETHUSDT", D("3199"), D("3201"), D("20"), D("20"))
        cache.update_mark_price("SOLUSDT", D("210"), D("0.0001"), 0)
        cache.update_book_ticker("SOLUSDT", D("209.9"), D("210.1"), D("50"), D("50"))

        class MockLLMRouter(LLMRouter):
            def __init__(self) -> None:
                super().__init__(box)
                self.calls = 0

            async def invoke_structured(
                self,
                slot,
                system_prompt,
                user_prompt,
                schema,
                temperature=0.2,
                enable_web_search=False,
                timeout_sec=None,
            ):
                self.calls += 1
                if self.calls == 1:
                    decision = TraderDecisionOutput.model_validate(
                        {
                            "market_assessment": "BTC strong trend",
                            "inner_monologue": "Open BTC long with SL at 94500, alert SOL",
                            "actions": [
                                {
                                    "action": "OPEN_MARKET",
                                    "symbol": "BTCUSDT",
                                    "side": "LONG",
                                    "leverage": 5,
                                    "risk_pct": 1.5,
                                    "stop_loss": 94500,
                                    "take_profits": [{"price": 99000, "close_pct": 100}],
                                    "thesis": {
                                        "market_regime": "TRENDING_UP",
                                        "htf_bias": "BULLISH",
                                        "entry_logic": "Structure breakout",
                                        "invalidation_price": 94500,
                                        "expected_horizon": "4h-24h",
                                        "confidence": 0.78,
                                    },
                                },
                                {
                                    "action": "UPSERT_PRICE_ALERT",
                                    "symbol": "SOLUSDT",
                                    "direction": "ENTER_ZONE",
                                    "price_low": 200,
                                    "price_high": 203,
                                    "intent_note": "Watch SOL pullback",
                                    "expire_minutes": 720,
                                },
                            ],
                        }
                    )
                else:
                    # Try widening SL (must be REJECTED by RiskEngine) and then close cleanly
                    decision = TraderDecisionOutput.model_validate(
                        {
                            "market_assessment": "Testing risk firewall + close",
                            "inner_monologue": "Attempt widen then exit",
                            "actions": [
                                {"action": "MODIFY_TPSL", "symbol": "BTCUSDT", "new_stop_loss": 93000, "reason": "bad widen"},
                                {"action": "CLOSE_POSITION", "symbol": "BTCUSDT", "reason": "take exit"},
                            ],
                        }
                    )
                return LLMCallResult(
                    parsed=decision,
                    raw_text=decision.model_dump_json(),
                    model_name="mock-chief",
                    prompt_tokens=1000,
                    completion_tokens=200,
                    cached_tokens=0,
                    latency_ms=120,
                    status="SUCCESS",
                )

        broker = PaperBroker(repo, cache)
        await broker.initialize(["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        router = MockLLMRouter()
        reflection = ReflectionWorker(repo, router)
        agent = TraderAgent(
            repo=repo,
            cache=cache,
            context_builder=ContextBuilder(cache),
            llm_router=router,
            risk_engine=RiskEngine(),
            reflection_worker=reflection,
            get_broker=lambda: broker,
            get_macro_state=lambda: MacroHazardState(),
        )

        # Turn 1: Open position + set alert
        r1 = await agent.run_decision_cycle(WakeupEvent(0, 1, TriggerType.MANUAL_WAKE, "test1"))
        assert r1["status"] == "SUCCESS"
        assert len(await broker.get_positions()) == 1
        assert len(await repo.list_alerts(ExecutionMode.PAPER)) == 1

        # Turn 2: Widening SL rejected, close succeeds and generates reflection
        r2 = await agent.run_decision_cycle(WakeupEvent(0, 2, TriggerType.MANUAL_WAKE, "test2"))
        assert r2["risk_audit"][0]["verdict"] == "REJECTED"
        assert await broker.get_positions() == []
        refs = await repo.list_reflections(ExecutionMode.PAPER)
        assert len(refs) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_binance_live_broker_rollback_and_place_before_cancel(tmp_path: Path) -> None:
    import urllib.parse
    from app.execution.ccxt_utils import ccxt_errors, create_binanceusdm_client

    db = Database(tmp_path / "live.db")
    await db.connect()
    ex = create_binanceusdm_client(api_key="test_key", api_secret="test_secret")
    try:
        repo = Repository(db)
        box = SecretBox(data_dir=tmp_path)
        await repo.update_config(
            execution_mode=ExecutionMode.LIVE,
            binance_api_key_enc=box.encrypt("test_key"),
            binance_api_secret_enc=box.encrypt("test_secret"),
        )

        calls: list[tuple[str, str, dict[str, str]]] = []
        fail_sl = {"active": True}

        async def mock_fetch(url: str, method: str = "GET", headers: Any = None, body: Any = None) -> Any:
            parsed = urllib.parse.urlparse(url)
            path = parsed.path
            params: dict[str, str] = {
                k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()
            }
            if isinstance(body, str) and body:
                for k, v in urllib.parse.parse_qs(body).items():
                    params[k] = v[0]
            elif isinstance(body, dict):
                for k, v in body.items():
                    params[k] = str(v)
            calls.append((method.upper(), path, params))

            if path == "/fapi/v1/time":
                return {"serverTime": 1700000000000}
            if path == "/fapi/v1/exchangeInfo":
                return {
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "pair": "BTCUSDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                            "baseAsset": "BTC",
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
                                "TRAILING_STOP_MARKET",
                            ],
                            "filters": [
                                {"filterType": "PRICE_FILTER", "tickSize": "0.1", "minPrice": "0.1", "maxPrice": "1000000"},
                                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "1000"},
                                {"filterType": "MIN_NOTIONAL", "notional": "100"},
                            ],
                        }
                    ]
                }
            if path == "/fapi/v1/positionSide/dual":
                raise ccxt_errors.BadRequest('binanceusdm {"code":-4059,"msg":"No need to change position side."}')
            if path == "/fapi/v1/marginType":
                raise ccxt_errors.MarginModeAlreadySet('binanceusdm {"code":-4046,"msg":"No need to change margin type."}')
            if path == "/fapi/v1/leverage":
                return {"leverage": int(params.get("leverage", "5")), "symbol": "BTCUSDT"}
            if path in ("/fapi/v2/positionRisk", "/fapi/v3/positionRisk"):
                return []
            if path in ("/fapi/v1/algoOrder", "/fapi/v1/order") and method.upper() == "POST":
                otype = str(params.get("type", "")).upper()
                if otype == "STOP_MARKET" and fail_sl["active"]:
                    raise ccxt_errors.InvalidOrder('binanceusdm {"code":-2021,"msg":"Order would immediately trigger."}')
                if path == "/fapi/v1/algoOrder":
                    return {
                        "algoId": len(calls) + 2000,
                        "clientAlgoId": params.get("clientAlgoId", ""),
                        "symbol": "BTCUSDT",
                        "orderType": otype or "STOP_MARKET",
                        "algoStatus": "NEW",
                        "quantity": params.get("quantity", "0.01"),
                        "triggerPrice": params.get("triggerPrice", "94000"),
                    }
                return {
                    "orderId": len(calls) + 1000,
                    "clientOrderId": params.get("newClientOrderId", ""),
                    "symbol": "BTCUSDT",
                    "type": otype or "MARKET",
                    "status": "FILLED",
                    "executedQty": params.get("quantity", "0.01"),
                    "avgPrice": "96000.0",
                }
            if path == "/fapi/v1/openOrders":
                return []
            if path == "/fapi/v1/openAlgoOrders":
                return [
                    {
                        "algoId": 2099,
                        "clientAlgoId": "ta_sl_existing",
                        "symbol": "BTCUSDT",
                        "orderType": "STOP_MARKET",
                        "algoStatus": "NEW",
                        "quantity": "0.01",
                        "triggerPrice": "94000",
                    }
                ]
            if path in ("/fapi/v1/algoOrder", "/fapi/v1/order") and method.upper() == "DELETE":
                return {"code": 200, "msg": "success"}
            return []

        ex.fetch = mock_fetch  # type: ignore[method-assign]
        broker = BinanceLiveBroker(repo, box, ccxt_client=ex)
        await broker.initialize(["BTCUSDT"])  # -4059 and -4046 treated as OK
        assert broker.symbol_rules["BTCUSDT"].tick_size == Decimal("0.1")
        assert broker.symbol_rules["BTCUSDT"].step_size == Decimal("0.001")

        now = utc_now_iso()
        await repo.upsert_thesis(
            TradeThesis(
                id="th-live",
                mode=ExecutionMode.LIVE,
                symbol="BTCUSDT",
                side=Side.LONG,
                status=ThesisStatus.PENDING,
                market_regime="TRENDING_UP",
                htf_bias="BULLISH",
                entry_logic="Test",
                invalidation_price=D("94000"),
                tp_stages=[TPStage(D("99000"), D("100"))],
                expected_horizon="4h",
                confidence=0.8,
                latest_management_note=None,
                created_at=now,
                updated_at=now,
            )
        )

        # Case 1: SL fails 3x -> must execute emergency reduceOnly MARKET rollback
        with pytest.raises(BracketRollbackError):
            await broker.open_bracket_order(
                OpenBracketRequest(
                    symbol="BTCUSDT",
                    side=Side.LONG,
                    qty=D("0.01"),
                    leverage=5,
                    stop_loss=D("94000"),
                    take_profits=[TPStage(D("99000"), D("100"))],
                    thesis_id="th-live",
                    entry_price_hint=D("96000"),
                    initial_risk_usdt=D("20"),
                    liquidation_price_hint=D("77000"),
                )
            )
        rollback_calls = [
            c for c in calls
            if c[1] == "/fapi/v1/order"
            and c[0] == "POST"
            and c[2].get("newClientOrderId", "").startswith("ta_rb_")
        ]
        assert len(rollback_calls) == 1
        assert rollback_calls[0][2]["reduceOnly"] == "true"

        # Case 2: SL succeeds via CCXT algoOrder, open_orders merges trigger orders,
        # and update_tpsl places NEW SL POST before cancelling OLD SL DELETE
        fail_sl["active"] = False
        calls.clear()
        res = await broker.open_bracket_order(
            OpenBracketRequest(
                symbol="BTCUSDT",
                side=Side.LONG,
                qty=D("0.01"),
                leverage=5,
                stop_loss=D("94000"),
                take_profits=[TPStage(D("99000"), D("100"))],
                thesis_id="th-live",
                entry_price_hint=D("96000"),
                initial_risk_usdt=D("20"),
                liquidation_price_hint=D("77000"),
            )
        )
        assert res.stop_order.client_order_id.startswith("ta_sl_")

        merged_open = await broker.get_exchange_open_orders_raw("BTCUSDT")
        assert any(o["clientOrderId"] == "ta_sl_existing" and o["type"] == "STOP_MARKET" for o in merged_open)

        calls.clear()
        await broker.update_tpsl("BTCUSDT", D("95500"), None)
        sl_ops = [(m, p) for m, p, _ in calls if p in ("/fapi/v1/algoOrder", "/fapi/v1/order")]
        assert sl_ops[0][0] == "POST"  # New SL placed FIRST
        assert sl_ops[1][0] == "DELETE"  # Old SL cancelled AFTER
    finally:
        await ex.close()
        await db.close()


@pytest.mark.asyncio
async def test_state_reconciler_external_close_and_missing_sl(tmp_path: Path) -> None:
    db = Database(tmp_path / "rec.db")
    await db.connect()
    try:
        repo = Repository(db)
        box = SecretBox(data_dir=tmp_path)
        cache = MarketDataCache(["BTCUSDT", "ETHUSDT"])
        cache.update_mark_price("BTCUSDT", D("97000"), D("0.0001"), 0)
        cache.update_mark_price("ETHUSDT", D("3200"), D("0.0001"), 0)
        now = utc_now_iso()

        # Seed BTC (externally closed) and ETH (open on exchange but missing SL!)
        for sym, entry, sl in [("BTCUSDT", "96000", "94000"), ("ETHUSDT", "3100", "3000")]:
            await repo.upsert_thesis(
                TradeThesis(
                    id=f"th-{sym}",
                    mode=ExecutionMode.LIVE,
                    symbol=sym,
                    side=Side.LONG,
                    status=ThesisStatus.ACTIVE,
                    market_regime="TRENDING_UP",
                    htf_bias="BULLISH",
                    entry_logic="Test",
                    invalidation_price=D(sl),
                    tp_stages=[],
                    expected_horizon="4h",
                    confidence=0.7,
                    latest_management_note=None,
                    created_at=now,
                    updated_at=now,
                )
            )
            await repo.upsert_position(
                Position(
                    id=f"pos-{sym}",
                    thesis_id=f"th-{sym}",
                    mode=ExecutionMode.LIVE,
                    symbol=sym,
                    side=Side.LONG,
                    status=PositionStatus.OPEN,
                    leverage=5,
                    margin_mode="ISOLATED",
                    qty_open=D("0.01"),
                    qty_remaining=D("0.01"),
                    avg_entry_price=D(entry),
                    avg_exit_price=None,
                    initial_stop_loss=D(sl),
                    current_stop_loss=D(sl),
                    liquidation_price=D("1000"),
                    margin_used_usdt=D("100"),
                    initial_risk_usdt=D("20"),
                    opened_at=now,
                )
            )

        restored_sls: list[tuple[str, Decimal | None]] = []

        class FakeLiveBroker:
            async def get_exchange_positions_raw(self):
                return [{"symbol": "ETHUSDT", "positionAmt": "0.01", "unRealizedProfit": "1.0", "markPrice": "3200"}]

            async def get_exchange_open_orders_raw(self):
                return []  # Missing ETH SL!

            async def cancel_order(self, sym, oid):
                pass

            async def update_tpsl(self, sym, new_sl, new_tps):
                restored_sls.append((sym, new_sl))

            async def close_position(self, sym, pct, reason):
                raise AssertionError("Should restore SL, not close")

        router = LLMRouter(box)
        reconciler = StateReconciler(repo, cache, ReflectionWorker(repo, router))
        notes = await reconciler.reconcile_live(FakeLiveBroker())  # type: ignore[arg-type]

        assert any("BTCUSDT" in n and "外部" in n for n in notes)
        assert any("ETHUSDT" in n and "补挂" in n for n in notes)
        btc = await repo.get_position("pos-BTCUSDT")
        assert btc is not None and btc.status == PositionStatus.CLOSED_EXTERNAL
        assert restored_sls == [("ETHUSDT", D("3000"))]
    finally:
        await db.close()


def test_all_llm_prompts_are_pure_english() -> None:
    import re

    from app.cognitive.prompts import (
        CHIEF_TRADER_SYSTEM_PROMPT,
        HELPER_ANOMALY_RECON_SYSTEM_PROMPT,
        HELPER_NEWS_SYSTEM_PROMPT,
        HELPER_REFLECTION_SYSTEM_PROMPT,
        build_chief_trader_system_prompt,
    )
    from app.domain.enums import StrategyStyle

    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    prompt_items = [
        ("CHIEF_TRADER_SYSTEM_PROMPT", CHIEF_TRADER_SYSTEM_PROMPT),
        ("HELPER_NEWS_SYSTEM_PROMPT", HELPER_NEWS_SYSTEM_PROMPT),
        ("HELPER_ANOMALY_RECON_SYSTEM_PROMPT", HELPER_ANOMALY_RECON_SYSTEM_PROMPT),
        ("HELPER_REFLECTION_SYSTEM_PROMPT", HELPER_REFLECTION_SYSTEM_PROMPT),
        ("MacroHazardState.summary", MacroHazardState().summary),
    ]
    for st in StrategyStyle:
        prompt_items.append((f"chief_{st.value}", build_chief_trader_system_prompt(st)))
    for name, text in prompt_items:
        assert not cjk_re.search(text), f"{name} must not contain CJK characters"

    assert "CONSERVATIVE" in build_chief_trader_system_prompt(StrategyStyle.CONSERVATIVE)
    assert "BALANCED" in build_chief_trader_system_prompt(StrategyStyle.BALANCED)
    assert "AGGRESSIVE" in build_chief_trader_system_prompt(StrategyStyle.AGGRESSIVE)
    assert "CUSTOM" in build_chief_trader_system_prompt(StrategyStyle.CUSTOM)
    custom_note = "Favor 4H breakout retests and avoid low-volume chop."
    assert custom_note in build_chief_trader_system_prompt(StrategyStyle.CUSTOM, custom_note)
    assert custom_note not in build_chief_trader_system_prompt(StrategyStyle.BALANCED, custom_note)


@pytest.mark.asyncio
async def test_anomaly_flash_web_recon_enriches_chief_and_fails_open(tmp_path: Path) -> None:
    from app.domain.enums import HazardLevel
    from app.domain.models import LLMConfig, LLMProviderSlot
    from app.domain.schemas import NewsHazardOutput
    from app.orchestrator import TradingOrchestrator

    db = Database(tmp_path / "recon.db")
    await db.connect()
    try:
        box = SecretBox(data_dir=tmp_path)
        orch = TradingOrchestrator(db, box, offline=False)
        await orch.repo.update_config(
            engine_state=EngineState.RUNNING,
            llm_config=LLMConfig(
                chief=LLMProviderSlot(provider="agy_cli", model="default", base_url="agy", api_key_enc=None),
                helper=LLMProviderSlot(provider="agy_cli", model="default", base_url="agy", api_key_enc=None),
            ),
        )
        orch.cache.update_mark_price("SOLUSDT", D("210"), D("0.0001"), 0)
        orch.cache.update_book_ticker("SOLUSDT", D("209.9"), D("210.1"), D("10"), D("10"))

        async def noop_imbal(_sym: str) -> None:
            return None

        async def fake_rss(_query: str, limit: int = 5) -> list[str]:
            return ["SOL network congestion reported on mainnet"]

        orch.deriv_poller.fetch_orderbook_imbalance = noop_imbal  # type: ignore[method-assign]
        orch.news_worker.fetch_symbol_search_headlines = fake_rss  # type: ignore[method-assign]

        calls: list[dict[str, Any]] = []
        helper_should_timeout = {"flag": False}

        async def spy_invoke(
            slot,
            system_prompt,
            user_prompt,
            schema,
            temperature=0.2,
            enable_web_search=False,
            timeout_sec=None,
        ):
            calls.append(
                {
                    "schema": schema.__name__,
                    "web": enable_web_search,
                    "user_prompt": user_prompt,
                }
            )
            if schema is NewsHazardOutput:
                if helper_should_timeout["flag"]:
                    raise asyncio.TimeoutError("simulated recon timeout")
                parsed = NewsHazardOutput(
                    hazard_level="BLACK_SWAN_ALERT",
                    summary="Major validator outage reported across Solana RPC nodes.",
                    confidence=0.88,
                )
                return LLMCallResult(
                    parsed=parsed,
                    raw_text="{}",
                    model_name="mock-helper",
                    prompt_tokens=200,
                    completion_tokens=60,
                    cached_tokens=0,
                    latency_ms=300,
                    status="SUCCESS",
                )
            decision = TraderDecisionOutput(
                market_assessment="ok",
                inner_monologue="stay flat",
                actions=[{"action": "WAIT_NO_ACTION", "reason": "catalyst check"}],  # type: ignore[list-item]
            )
            return LLMCallResult(
                parsed=decision,
                raw_text="{}",
                model_name="mock-chief",
                prompt_tokens=500,
                completion_tokens=80,
                cached_tokens=0,
                latency_ms=150,
                status="SUCCESS",
            )

        orch.llm_router.invoke_structured = spy_invoke  # type: ignore[method-assign]

        # Scenario 1: Helper runs first with enable_web_search=True, enriches Chief's trigger.summary
        ev = WakeupEvent(3, 1, TriggerType.VOLATILITY_OI_ANOMALY, "SOLUSDT anomaly: 15m volume > 3x MA20", symbol="SOLUSDT")
        await orch._handle_wakeup(ev)
        assert len(calls) == 2
        assert calls[0]["schema"] == "NewsHazardOutput" and calls[0]["web"] is True
        assert "SOL network congestion reported on mainnet" in calls[0]["user_prompt"]
        assert calls[1]["schema"] == "TraderDecisionOutput" and calls[1]["web"] is False
        assert "Helper Web Recon [BLACK_SWAN_ALERT]" in calls[1]["user_prompt"]
        assert orch.news_worker.state.hazard_level == HazardLevel.BLACK_SWAN_ALERT

        # Scenario 1b: Immediate second anomaly within 30m global cooldown skips Helper recon
        calls.clear()
        ev_cd = WakeupEvent(3, 2, TriggerType.VOLATILITY_OI_ANOMALY, "ETHUSDT anomaly: 5m shock", symbol="ETHUSDT")
        await orch._handle_wakeup(ev_cd)
        assert len(calls) == 1
        assert calls[0]["schema"] == "TraderDecisionOutput" and calls[0]["web"] is False

        # Scenario 2: After cooldown resets, Helper times out -> fail-open, Chief still executes and logs SUCCESS
        calls.clear()
        orch._last_anomaly_recon_mono = 0.0
        helper_should_timeout["flag"] = True
        ev2 = WakeupEvent(3, 3, TriggerType.VOLATILITY_OI_ANOMALY, "SOLUSDT anomaly: 15m OI change 4.5%", symbol="SOLUSDT")
        await orch._handle_wakeup(ev2)
        assert len(calls) == 2
        assert calls[0]["web"] is True
        assert calls[1]["schema"] == "TraderDecisionOutput" and calls[1]["web"] is False
        logs, total = await orch.repo.list_decision_logs(ExecutionMode.PAPER)
        assert total == 4  # 1 ANOMALY_WEB_RECON + 3 CHIEF_TRADER
        chief_logs = [l for l in logs if l["role"] == "CHIEF_TRADER"]
        assert len(chief_logs) == 3 and all(l["status"] == "SUCCESS" for l in chief_logs)
        recon_logs = [l for l in logs if l["trigger_type"] == "ANOMALY_WEB_RECON"]
        assert len(recon_logs) == 1
        assert "[QuickSearch] SOL network congestion reported on mainnet" in recon_logs[0]["consumed_news"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_news_worker_parses_rss_atom_filters_stale_and_matches_policy_feeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    from app.perception.news_macro_worker import (
        DEFAULT_RSS_FEEDS,
        NewsMacroWorker,
        extract_feed_entries,
    )

    assert len(DEFAULT_RSS_FEEDS) >= 7
    assert any("theblock.co" in u for u in DEFAULT_RSS_FEEDS)
    assert any("decrypt.co" in u for u in DEFAULT_RSS_FEEDS)
    assert any("federalreserve.gov" in u for u in DEFAULT_RSS_FEEDS)
    assert any("sec.gov" in u for u in DEFAULT_RSS_FEEDS)

    now = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)
    fresh_rfc = (now - timedelta(minutes=25)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    stale_rfc = (now - timedelta(hours=12)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    fresh_iso = (now - timedelta(minutes=40)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - timedelta(hours=18)).isoformat().replace("+00:00", "Z")

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item><title>Federal Reserve issues FOMC statement on interest rates</title><pubDate>{fresh_rfc}</pubDate></item>
      <item><title>Old Bitcoin headline from yesterday</title><pubDate>{stale_rfc}</pubDate></item>
    </channel></rss>"""
    atom_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry><title>White House unveils new executive order on crypto reserve</title><updated>{fresh_iso}</updated></entry>
      <entry><title>Stale SEC notice</title><updated>{stale_iso}</updated></entry>
    </feed>"""

    assert extract_feed_entries(rss_xml, max_age_hours=6.0, now_utc=now) == [
        "Federal Reserve issues FOMC statement on interest rates"
    ]
    assert extract_feed_entries(atom_xml, max_age_hours=6.0, now_utc=now) == [
        "White House unveils new executive order on crypto reserve"
    ]

    # Verify _fetch_filtered_headlines prefixes [Fed] / [SEC] / [TheBlock] and filters stale items
    now_real = datetime.now(timezone.utc)
    real_fresh = (now_real - timedelta(minutes=10)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    feed_bodies = {
        "https://www.federalreserve.gov/feeds/press_all.xml": (
            f"<rss><channel><item><title>Federal Reserve releases monetary policy update</title>"
            f"<pubDate>{real_fresh}</pubDate></item></channel></rss>"
        ),
        "https://www.sec.gov/news/pressreleases.rss": (
            f"<rss><channel><item><title>SEC announces digital asset enforcement action</title>"
            f"<pubDate>{real_fresh}</pubDate></item></channel></rss>"
        ),
        "https://www.theblock.co/rss.xml": (
            f"<rss><channel><item><title>Trump signals sudden tariff hike ahead of market open</title>"
            f"<pubDate>{real_fresh}</pubDate></item>"
            f"<item><title>Top meme coin fashion collab</title>"
            f"<pubDate>{real_fresh}</pubDate></item></channel></rss>"
        ),
    }

    class FakeResp:
        def __init__(self, text: str) -> None:
            self.status_code = 200
            self.text = text

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str) -> FakeResp:
            return FakeResp(feed_bodies[url])

    monkeypatch.setattr("app.perception.news_macro_worker.httpx.AsyncClient", FakeAsyncClient)
    worker = NewsMacroWorker(rss_feeds=list(feed_bodies.keys()))
    assert worker.poll_interval_sec == 300.0
    headlines = await worker._fetch_filtered_headlines()
    assert "[Fed] Federal Reserve releases monetary policy update" in headlines
    assert "[SEC] SEC announces digital asset enforcement action" in headlines
    assert "[TheBlock] Trump signals sudden tariff hike ahead of market open" in headlines
    assert not any("meme coin fashion" in h for h in headlines)


@pytest.mark.asyncio
async def test_rapid_price_shock_and_5m_shock_trigger_anomaly_with_cooldown(
    tmp_path: Path,
) -> None:
    from app.orchestrator import TradingOrchestrator
    from app.perception.indicators import Candle

    db = Database(tmp_path / "shock.db")
    await db.connect()
    try:
        box = SecretBox(data_dir=tmp_path)
        orch = TradingOrchestrator(db, box, offline=True)
        await orch.repo.update_config(engine_state=EngineState.RUNNING)

        # 1. Normal 0.4% wiggle must NOT trigger anomaly
        t0 = 1000.0
        orch.cache.update_mark_price("BTCUSDT", D("100000"), D("0.0001"), 0, now_monotonic=t0)
        orch.cache.update_mark_price("BTCUSDT", D("99600"), D("0.0001"), 0, now_monotonic=t0 + 45.0)
        assert not orch._detect_rapid_price_shock("BTCUSDT", D("99600"), now_monotonic=t0 + 45.0)
        assert len(orch.scheduler._pending) == 0

        # 2. Sudden -2.5% drop within 90s MUST immediately trigger VOLATILITY_OI_ANOMALY
        orch.cache.update_mark_price("BTCUSDT", D("97500"), D("0.0001"), 0, now_monotonic=t0 + 90.0)
        assert orch._detect_rapid_price_shock("BTCUSDT", D("97500"), now_monotonic=t0 + 90.0)
        assert len(orch.scheduler._pending) == 1
        ev = orch.scheduler._pending[0]
        assert ev.trigger_type == TriggerType.VOLATILITY_OI_ANOMALY
        assert ev.symbol == "BTCUSDT"
        assert "rapid price shock" in ev.summary

        # 3. Follow-up tick right after on same symbol MUST be suppressed by cooldown
        orch.cache.update_mark_price("BTCUSDT", D("97000"), D("0.0001"), 0, now_monotonic=t0 + 100.0)
        assert not orch._detect_rapid_price_shock("BTCUSDT", D("97000"), now_monotonic=t0 + 100.0)
        assert len(orch.scheduler._pending) == 1

        # 4. Sharp 5m candle shock on ETHUSDT (after global 2m cooldown) triggers immediately
        orch.scheduler._last_anomaly_global_at = 0.0
        shock_5m = Candle(
            open_time_ms=1700000000000,
            open=3000.0,
            high=3010.0,
            low=2925.0,
            close=2930.0,  # -2.33% body, 2.83% range
            volume=5000.0,
            close_time_ms=1700000299999,
            quote_volume=15_000_000.0,
            taker_buy_quote=4_000_000.0,
            is_closed=True,
        )
        assert await orch._detect_5m_shock("ETHUSDT", shock_5m)
        assert any(
            e.symbol == "ETHUSDT" and "5m shock" in e.summary for e in orch.scheduler._pending
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_news_worker_throttles_routine_headlines_and_skips_when_stopped() -> None:
    import time as _time
    from app.domain.models import MacroHazardState
    from app.perception.news_macro_worker import NewsMacroWorker, is_critical_headline

    # Non-critical media noise (even containing fed/sec/tariff/crash/cpi/rate cut) must NOT wake immediately
    assert not is_critical_headline("[CoinDesk] Bitcoin staking reward program expands in second sector")
    assert not is_critical_headline("[TheBlock] Looking forward to Ethereum L2 adoption")
    assert not is_critical_headline("[BreakingWire] Powell signals rate cut ahead of CPI")
    assert not is_critical_headline("[CoinDesk] Crypto market crash triggers $200M liquidations")
    assert not is_critical_headline("[Cointelegraph] Analysts debate new Trump tariff impact on Bitcoin")
    assert not is_critical_headline("[Fed] Minutes of the Federal Reserve Board discount rate meeting")
    assert not is_critical_headline("[SEC] SEC announces conference schedule for fintech week")

    # Truly critical systemic crises MUST trigger immediate fallback
    assert is_critical_headline("[CoinDesk] Major bridge exploit drains $50M")
    assert is_critical_headline("[TheBlock] Binance withdrawals halted after outage")
    assert is_critical_headline("[Decrypt] USDT depegged briefly across major exchanges")
    assert is_critical_headline("[CoinDesk] Crypto lender files for bankruptcy")
    assert is_critical_headline("[Fed] Federal Reserve issues FOMC statement on emergency rate cut")
    assert is_critical_headline("[SEC] SEC charges Binance with securities violations")

    active_flag = {"on": True}
    headline_queue: list[list[str]] = []
    seen_batches: list[list[str]] = []
    should_fail = {"flag": False}

    async def fake_is_active() -> bool:
        return active_flag["on"]

    async def fake_fng() -> tuple[int | None, str | None]:
        return 55, "Greed"

    async def fake_fetch() -> list[str]:
        return headline_queue.pop(0) if headline_queue else []

    async def fake_summarize(batch: list[str]) -> MacroHazardState:
        if should_fail["flag"]:
            raise RuntimeError("simulated helper failure")
        seen_batches.append(batch)
        return MacroHazardState()

    buffer_snapshots: list[dict[str, Any]] = []

    async def capture_snapshot(snap: dict[str, Any]) -> None:
        buffer_snapshots.append(snap)

    worker = NewsMacroWorker(
        summarize_fn=fake_summarize,
        on_buffer_update=capture_snapshot,
        poll_interval_sec=300.0,
        active_recon_interval_sec=3600.0,
        critical_cooldown_sec=1800.0,
        buffer_maxlen=4,
        is_active_fn=fake_is_active,
    )
    worker._fetch_fear_greed = fake_fng  # type: ignore[method-assign]
    worker._fetch_filtered_headlines = fake_fetch  # type: ignore[method-assign]

    # 1. Empty container NEVER wakes Helper even on initial startup (_last_recon_mono == 0)
    await worker.refresh_once()
    assert len(seen_batches) == 0
    assert len(worker._news_buffer) == 0
    assert len(buffer_snapshots) == 1
    assert buffer_snapshots[-1]["count"] == 0
    assert buffer_snapshots[-1]["last_poll_at"] is not None

    # 2. Routine & media-clickbait headlines stay buffered in memory (0 LLM calls before 1h)
    worker._last_recon_mono = _time.monotonic()
    headline_queue.append(
        [
            "[CoinDesk] Bitcoin staking reward program expands",
            "[BreakingWire] Powell signals rate cut ahead of CPI",
            "[Cointelegraph] Crypto market crash sparks liquidation fears",
        ]
    )
    await worker.refresh_once()
    assert len(seen_batches) == 0
    assert len(worker._news_buffer) == 3
    snap2 = worker.get_buffer_snapshot()
    assert snap2["count"] == 3 and snap2["capacity"] == 4
    # Newest item first with parsed source/title/buffered_at
    assert snap2["items"][0]["source"] == "Cointelegraph"
    assert snap2["items"][0]["title"] == "Crypto market crash sparks liquidation fears"
    assert snap2["items"][0]["is_critical"] is False
    assert snap2["items"][0]["buffered_at"] is not None
    assert snap2["next_consume_in_sec"] is not None
    assert len(buffer_snapshots) == 2

    # 3. Bounded deque drops oldest when exceeding maxlen (4) and prunes metadata dict
    headline_queue.append(
        [
            "[TheBlock] Solana DEX volume hits weekly high",
            "[Decrypt] Ethereum layer-2 fees decline steadily",
        ]
    )
    await worker.refresh_once()
    assert len(seen_batches) == 0
    assert len(worker._news_buffer) == 4
    assert "[CoinDesk] Bitcoin staking reward program expands" not in worker._news_buffer
    assert "[CoinDesk] Bitcoin staking reward program expands" not in worker._buffer_received_at
    assert len(worker._buffer_received_at) == 4

    # 4. Truly critical headline wakes Helper immediately and drains buffered items together
    headline_queue.append(["[Decrypt] USDT depegged on major venues"])
    await worker.refresh_once()
    assert len(seen_batches) == 1
    assert "[Decrypt] USDT depegged on major venues" in seen_batches[0]
    assert len(worker._news_buffer) == 0
    assert len(worker._buffer_received_at) == 0
    snap4 = worker.get_buffer_snapshot()
    assert snap4["count"] == 0
    assert snap4["last_consumed_count"] == 4
    assert snap4["last_consume_reason"] == "CRITICAL_FALLBACK"
    assert snap4["last_consumed_at"] is not None

    # 5. Second critical headline within 30m cooldown stays buffered (no spam)
    headline_queue.append(["[CoinDesk] Major bridge exploit drains $50M"])
    await worker.refresh_once()
    assert len(seen_batches) == 1
    assert len(worker._news_buffer) == 1
    snap5 = worker.get_buffer_snapshot()
    assert snap5["items"][0]["is_critical"] is True
    assert snap5["items"][0]["source"] == "CoinDesk"

    # 6. After 1h (3600s) fixed interval arrives, Helper consumes buffered headlines
    worker._last_recon_mono = _time.monotonic() - 3605.0
    await worker.refresh_once()
    assert len(seen_batches) == 2
    assert seen_batches[1] == ["[CoinDesk] Major bridge exploit drains $50M"]
    assert len(worker._news_buffer) == 0
    snap6 = worker.get_buffer_snapshot()
    assert snap6["last_consumed_count"] == 1
    assert snap6["last_consume_reason"] == "SCHEDULED_1H"
    prev_consumed_at = snap6["last_consumed_at"]

    # Empty drain must NOT overwrite previous consumption stats
    assert worker.drain_news_buffer(reason="ANOMALY_RECON") == []
    snap_after_empty = worker.get_buffer_snapshot()
    assert snap_after_empty["last_consumed_count"] == 1
    assert snap_after_empty["last_consume_reason"] == "SCHEDULED_1H"
    assert snap_after_empty["last_consumed_at"] == prev_consumed_at

    # 7. Even when 1h timer is overdue again, EMPTY container skips Helper
    worker._last_recon_mono = _time.monotonic() - 3605.0
    await worker.refresh_once()
    assert len(seen_batches) == 2

    # 8. Failed Helper call drains buffer and advances timer (no 5m retry loop)
    should_fail["flag"] = True
    headline_queue.append(["[CoinDesk] Ethereum ETF marketing update"])
    await worker.refresh_once()
    assert len(seen_batches) == 2
    assert len(worker._news_buffer) == 0
    assert worker._last_recon_mono > _time.monotonic() - 10.0

    # 9. STOPPED / HALTED engine completely skips Helper even for critical headlines
    should_fail["flag"] = False
    active_flag["on"] = False
    headline_queue.append(["[Fed] Federal Reserve issues FOMC statement on emergency rate cut"])
    await worker.refresh_once()
    assert len(seen_batches) == 2
    assert len(buffer_snapshots) == 8
