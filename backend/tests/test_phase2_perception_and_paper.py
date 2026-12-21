"""Phase 2 unit tests: Indicators, ContextBuilder token budget, and PaperBroker lifecycle."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import ExecutionMode, OrderPurpose, OrderStatus, PositionStatus, Side, ThesisStatus
from app.domain.models import D, LimitBracketRequest, OpenBracketRequest, TPStage, TradeThesis, utc_now_iso
from app.execution.paper_broker import PaperBroker
from app.perception.binance_ws import MarketDataCache
from app.perception.context_builder import ContextBuilder
from app.perception.indicators import Candle, summarize_timeframe


def _gen_candles(count: int, base: float, step_ms: int = 900_000) -> list[Candle]:
    out: list[Candle] = []
    t0 = 1_700_000_000_000
    price = base
    for i in range(count):
        delta = (i % 7 - 3) * (base * 0.001) + base * 0.0002
        o = price
        c = price + delta
        h = max(o, c) + base * 0.0015
        l = min(o, c) - base * 0.0012
        vol = 100.0 + (i % 5) * 20.0
        out.append(
            Candle(
                open_time_ms=t0 + i * step_ms,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=vol,
                close_time_ms=t0 + (i + 1) * step_ms - 1,
                quote_volume=vol * c,
                taker_buy_quote=vol * c * (0.55 if delta >= 0 else 0.45),
                is_closed=True,
            )
        )
        price = c
    return out


def test_indicators_and_context_token_budget() -> None:
    cache = MarketDataCache(["BTCUSDT", "ETHUSDT", "SOLUSDT"])
    for sym, base in [("BTCUSDT", 96000.0), ("ETHUSDT", 3400.0), ("SOLUSDT", 210.0)]:
        cache.set_candles(sym, "5m", _gen_candles(150, base, 300_000))
        cache.set_candles(sym, "15m", _gen_candles(150, base, 900_000))
        cache.set_candles(sym, "1h", _gen_candles(150, base, 3_600_000))
        cache.set_candles(sym, "4h", _gen_candles(150, base, 14_400_000))
        cache.update_mark_price(sym, D(base * 1.02), D("0.0001"), 0)
        cache.update_book_ticker(sym, D(base * 1.0199), D(base * 1.0201), D("5"), D("4"))

    summary = summarize_timeframe(cache.get_candles("BTCUSDT", "15m"), decimals=1)
    assert summary["ema20"] is not None
    assert summary["atr14"] > 0
    assert 0 <= summary["rsi14"] <= 100
    assert summary["vah"] >= summary["poc"] >= summary["val"]

    builder = ContextBuilder(cache)
    snap = builder.build_portfolio_snapshot(["BTCUSDT", "ETHUSDT", "SOLUSDT"])
    est_tokens = builder.estimate_tokens(snap)
    assert set(snap["assets"].keys()) == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
    # Keep snapshots compact (under 3500 tokens even with 24x15m + 12x1h bars across 3 coins)
    assert est_tokens < 3500


@pytest.mark.asyncio
async def test_paper_broker_market_tp_sl_and_funding(tmp_path: Path) -> None:
    db = Database(tmp_path / "paper.db")
    await db.connect()
    try:
        repo = Repository(db)
        cache = MarketDataCache(["BTCUSDT", "ETHUSDT"])
        cache.update_mark_price("BTCUSDT", D("100000"), D("0.0001"), 0)
        cache.update_book_ticker("BTCUSDT", D("99990"), D("100010"), D("10"), D("10"))
        cache.update_mark_price("ETHUSDT", D("3000"), D("0.0001"), 0)
        cache.update_book_ticker("ETHUSDT", D("2999"), D("3001"), D("50"), D("50"))

        events: list[str] = []

        async def _cb(sym: str, msg: str) -> None:
            events.append(f"{sym}:{msg}")

        broker = PaperBroker(repo, cache, on_fill_or_close=_cb)
        await broker.initialize(["BTCUSDT", "ETHUSDT"])

        now = utc_now_iso()
        thesis = TradeThesis(
            id="th-btc",
            mode=ExecutionMode.PAPER,
            symbol="BTCUSDT",
            side=Side.LONG,
            status=ThesisStatus.PENDING,
            market_regime="TRENDING_UP",
            htf_bias="BULLISH",
            entry_logic="Test",
            invalidation_price=D("98000"),
            tp_stages=[TPStage(D("102000"), D("50")), TPStage(D("104000"), D("50"))],
            expected_horizon="4h",
            confidence=0.8,
            latest_management_note=None,
            created_at=now,
            updated_at=now,
        )
        await repo.upsert_thesis(thesis)

        # Open bracket market order (slippage 2 bps on ask 100010 => 100030.0)
        result = await broker.open_bracket_order(
            OpenBracketRequest(
                symbol="BTCUSDT",
                side=Side.LONG,
                qty=D("0.02"),
                leverage=5,
                stop_loss=D("98000"),
                take_profits=[TPStage(D("102000"), D("50")), TPStage(D("104000"), D("50"))],
                thesis_id="th-btc",
                entry_price_hint=D("100000"),
                initial_risk_usdt=D("42"),
                liquidation_price_hint=D("80400"),
            )
        )
        assert result.position.qty_remaining == D("0.02")
        assert len(result.tp_orders) == 2

        # Funding fee settlement idempotency at 08:00 UTC
        slot_dt = datetime(2026, 12, 21, 8, 1, tzinfo=timezone.utc)
        paid1 = await broker.settle_funding_if_due(slot_dt)
        paid2 = await broker.settle_funding_if_due(slot_dt)
        assert paid1 > Decimal("0")  # LONG pays positive funding rate
        assert paid2 == Decimal("0")  # idempotent within same slot

        # Hit TP1 at 102000 -> closes 50% (0.01 BTC), resizes SL qty to 0.01 BTC
        cache.update_mark_price("BTCUSDT", D("102050"), D("0.0001"), 0)
        cache.update_book_ticker("BTCUSDT", D("102040"), D("102060"), D("10"), D("10"))
        closed1 = await broker.on_mark_price_tick("BTCUSDT", D("102050"), D("102040"), D("102060"))
        assert closed1 == []
        open_pos = await broker.get_positions()
        assert len(open_pos) == 1
        assert open_pos[0].qty_remaining == D("0.01")
        sl_orders = [
            o
            for o in await repo.list_orders_for_position(open_pos[0].id)
            if o.order_purpose == OrderPurpose.STOP_LOSS and o.status == OrderStatus.NEW
        ]
        assert len(sl_orders) == 1 and sl_orders[0].qty == D("0.01")

        # Move SL to breakeven (100150)
        await broker.update_tpsl("BTCUSDT", D("100150"), None)
        pos_after = (await broker.get_positions())[0]
        assert pos_after.current_stop_loss == D("100150")

        # Hit moved SL at 100100 -> closes remaining position cleanly
        cache.update_mark_price("BTCUSDT", D("100100"), D("0.0001"), 0)
        cache.update_book_ticker("BTCUSDT", D("100090"), D("100110"), D("10"), D("10"))
        closed2 = await broker.on_mark_price_tick("BTCUSDT", D("100100"), D("100090"), D("100110"))
        assert len(closed2) == 1
        assert closed2[0].status == PositionStatus.CLOSED
        assert await broker.get_positions() == []
        bal = await broker.get_account_balance()
        assert bal.total_wallet_balance > D("1000")  # TP1 profit + BE stop

        # Verify no duplicate FILLED orders for SL/TP
        all_orders = await repo.list_orders_for_position(result.position.id)
        filled_sl = [o for o in all_orders if o.order_purpose == OrderPurpose.STOP_LOSS and o.status == OrderStatus.FILLED]
        assert len(filled_sl) == 1

        # Limit entry order flow on ETHUSDT
        th_eth = TradeThesis(
            id="th-eth",
            mode=ExecutionMode.PAPER,
            symbol="ETHUSDT",
            side=Side.LONG,
            status=ThesisStatus.PENDING,
            market_regime="RANGING",
            htf_bias="BULLISH",
            entry_logic="Bid ambush",
            invalidation_price=D("2850"),
            tp_stages=[TPStage(D("3100"), D("100"))],
            expected_horizon="4h",
            confidence=0.7,
            latest_management_note=None,
            created_at=now,
            updated_at=now,
        )
        await repo.upsert_thesis(th_eth)
        await broker.place_limit_bracket_order(
            LimitBracketRequest(
                symbol="ETHUSDT",
                side=Side.LONG,
                qty=D("0.1"),
                leverage=5,
                limit_price=D("2950"),
                stop_loss=D("2850"),
                take_profits=[TPStage(D("3100"), D("100"))],
                thesis_id="th-eth",
                expire_at="2099-01-01T00:00:00+00:00",
                initial_risk_usdt=D("10"),
            )
        )
        # Price above limit -> not filled
        await broker.on_mark_price_tick("ETHUSDT", D("2960"), D("2958"), D("2960"))
        assert await broker.get_positions() == []
        # Ask crosses limit -> filled at maker fee
        await broker.on_mark_price_tick("ETHUSDT", D("2948"), D("2947"), D("2949"))
        eth_pos = await broker.get_positions()
        assert len(eth_pos) == 1 and eth_pos[0].symbol == "ETHUSDT"
        assert eth_pos[0].avg_entry_price == D("2950")
    finally:
        await db.close()
