"""Phase 1 unit tests: SecretBox, SQLite WAL repository, and RiskEngine Rule 0~6."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from app.config import SecretBox, hash_password, verify_password
from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import (
    AlertDirection,
    AlertStatus,
    AuditVerdict,
    CapitalMode,
    DrawdownStatus,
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
    Order,
    Position,
    PriceWatchAlert,
    RiskParams,
    TPStage,
    TradeReflection,
    TradeThesis,
    utc_now_iso,
)
from app.domain.schemas import TraderActionSpec
from app.risk.risk_engine import RiskEngine


def _make_position(
    *,
    symbol: str = "BTCUSDT",
    side: Side = Side.LONG,
    qty: str = "0.02",
    entry: str = "100000",
    sl: str = "99000",
    leverage: int = 5,
    margin: str = "400",
    unrealized: str = "0",
) -> Position:
    return Position(
        id=f"pos-{symbol}",
        thesis_id=f"th-{symbol}",
        mode=ExecutionMode.PAPER,
        symbol=symbol,
        side=side,
        status=PositionStatus.OPEN,
        leverage=leverage,
        margin_mode="ISOLATED",
        qty_open=D(qty),
        qty_remaining=D(qty),
        avg_entry_price=D(entry),
        avg_exit_price=None,
        initial_stop_loss=D(sl),
        current_stop_loss=D(sl),
        liquidation_price=D("80400"),
        margin_used_usdt=D(margin),
        initial_risk_usdt=D("20"),
        unrealized_pnl_usdt=D(unrealized),
    )


def test_secret_box_and_password_hashing(tmp_path: Path) -> None:
    box = SecretBox(data_dir=tmp_path)
    secret = "sk-live-secret-abcdef123456"
    enc = box.encrypt(secret)
    assert enc is not None and enc != secret
    assert box.decrypt(enc) == secret
    assert SecretBox.mask_secret(secret) == "sk-...3456"

    # Re-loading uses persisted .master.key
    box2 = SecretBox(data_dir=tmp_path)
    assert box2.decrypt(enc) == secret

    # Argon2 / bcrypt password hashing
    pw_hash = hash_password("StrongPass!99")
    assert verify_password("StrongPass!99", pw_hash) is True
    assert verify_password("WrongPass", pw_hash) is False


@pytest.mark.asyncio
async def test_sqlite_wal_and_repositories(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        assert await db.get_journal_mode() == "wal"
        repo = Repository(db)

        cfg = await repo.get_config()
        assert cfg.execution_mode == ExecutionMode.PAPER
        assert cfg.capital_mode == CapitalMode.COMPOUND
        assert cfg.initial_principal_usdt == Decimal("1000.0")
        assert cfg.whitelist_symbols == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]

        cfg2 = await repo.update_config(capital_mode=CapitalMode.SIMPLE, initial_principal_usdt=2500)
        assert cfg2.capital_mode == CapitalMode.SIMPLE
        assert cfg2.initial_principal_usdt == Decimal("2500")

        now = utc_now_iso()
        thesis = TradeThesis(
            id="th-1",
            mode=ExecutionMode.PAPER,
            symbol="BTCUSDT",
            side=Side.LONG,
            status=ThesisStatus.ACTIVE,
            market_regime="TRENDING_UP",
            htf_bias="BULLISH",
            entry_logic="4H breakout retest",
            invalidation_price=D("98000"),
            tp_stages=[TPStage(D("103000"), D("50")), TPStage(D("105000"), D("50"))],
            expected_horizon="4h-24h",
            confidence=0.75,
            latest_management_note=None,
            created_at=now,
            updated_at=now,
        )
        await repo.upsert_thesis(thesis)
        pos = Position(
            id="pos-1",
            thesis_id="th-1",
            mode=ExecutionMode.PAPER,
            symbol="BTCUSDT",
            side=Side.LONG,
            status=PositionStatus.OPEN,
            leverage=5,
            margin_mode="ISOLATED",
            qty_open=D("0.01"),
            qty_remaining=D("0.01"),
            avg_entry_price=D("100000"),
            avg_exit_price=None,
            initial_stop_loss=D("98000"),
            current_stop_loss=D("98000"),
            liquidation_price=D("80400"),
            margin_used_usdt=D("200"),
            initial_risk_usdt=D("21"),
            opened_at=now,
        )
        await repo.upsert_position(pos)
        assert len(await repo.list_open_positions(ExecutionMode.PAPER)) == 1

        alert = PriceWatchAlert(
            id="al-1",
            mode=ExecutionMode.PAPER,
            symbol="ETHUSDT",
            direction=AlertDirection.ENTER_ZONE,
            price_low=D("3000"),
            price_high=D("3050"),
            intent_note="Wait pullback",
            status=AlertStatus.ACTIVE,
            last_triggered_at=None,
            expires_at=now,
            created_at=now,
        )
        await repo.upsert_alert(alert)
        assert len(await repo.list_alerts(ExecutionMode.PAPER)) == 1

        log_id = await repo.insert_decision_log(
            mode=ExecutionMode.PAPER,
            role="CHIEF_TRADER",
            trigger_type="ADAPTIVE_HEARTBEAT",
            trigger_summary="1h close",
            model_name="gpt-4o",
            market_assessment="neutral",
            inner_monologue="wait",
            prompt_tokens=1500,
            completion_tokens=200,
        )
        assert log_id > 0
        logs, total = await repo.list_decision_logs(ExecutionMode.PAPER)
        assert total == 1
        assert logs[0]["prompt_tokens"] == 1500
        assert logs[0]["completion_tokens"] == 200
        assert "cost_usd" not in logs[0]

        # Reflection retrieval (latest 3 + up to 2 regime-matched)
        pos.status = PositionStatus.CLOSED
        pos.closed_at = now
        await repo.upsert_position(pos)
        await repo.upsert_reflection(
            TradeReflection(
                position_id="pos-1",
                mode=ExecutionMode.PAPER,
                symbol="BTCUSDT",
                regime_tag="TRENDING_UP",
                outcome_tag="WIN_EXECUTED_WELL",
                realized_pnl_usdt=D("40"),
                r_multiple=D("1.9"),
                mae_pct=D("-0.5"),
                mfe_pct=D("2.8"),
                holding_minutes=180,
                what_worked="Patience on retest",
                what_failed="None",
                actionable_rule="Keep respecting 4H structure",
                created_at=now,
            )
        )
        lessons = await repo.retrieve_relevant_reflections(ExecutionMode.PAPER, ["TRENDING_UP"])
        assert len(lessons) == 1
        assert lessons[0].outcome_tag == "WIN_EXECUTED_WELL"
    finally:
        await db.close()


def test_rule0_compound_vs_simple_equity() -> None:
    engine = RiskEngine()
    # Compound with floating profit: sizing_base ignores unrealized profit
    eq_c = engine.compute_equity_state(D("1000"), D("200"), D("150"), CapitalMode.COMPOUND)
    assert eq_c.equity_total_usdt == D("1350")
    assert eq_c.locked_profit_usdt == D("0")
    assert eq_c.sizing_base_usdt == D("1200")

    # Compound with floating loss: sizing_base shrinks immediately
    eq_c_loss = engine.compute_equity_state(D("1000"), D("200"), D("-100"), CapitalMode.COMPOUND)
    assert eq_c_loss.sizing_base_usdt == D("1100")

    # Simple locks realized profit out of sizing_base and active_equity
    eq_s = engine.compute_equity_state(D("1000"), D("300"), D("50"), CapitalMode.SIMPLE)
    assert eq_s.locked_profit_usdt == D("300")
    assert eq_s.equity_total_usdt == D("1350")
    assert eq_s.active_equity_usdt == D("1050")
    assert eq_s.sizing_base_usdt == D("1000")

    # Simple with realized loss reduces sizing_base
    eq_s_loss = engine.compute_equity_state(D("1000"), D("-150"), D("-50"), CapitalMode.SIMPLE)
    assert eq_s_loss.locked_profit_usdt == D("0")
    assert eq_s_loss.sizing_base_usdt == D("800")


def test_rule1_sl_mandatory_min_distance_and_liq_buffer() -> None:
    engine = RiskEngine()
    params = RiskParams(max_leverage=15, min_sl_pct=0.30, liq_safety_ratio=0.70)
    eq = engine.compute_equity_state(D("1000"), D("0"), D("0"), CapitalMode.COMPOUND)

    # Missing stop_loss -> REJECTED
    res = engine.evaluate_action(
        TraderActionSpec(action="OPEN_MARKET", symbol="BTCUSDT", side="LONG", leverage=5),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("100000")},
    )
    assert res.verdict == AuditVerdict.REJECTED
    assert "stop_loss" in res.reasons[0]

    # Too tight stop_loss (< 0.30%) -> REJECTED
    res_tight = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET",
            symbol="BTCUSDT",
            side="LONG",
            leverage=5,
            stop_loss=99850.0,  # 0.15%
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("100000")},
    )
    assert res_tight.verdict == AuditVerdict.REJECTED
    assert "最小阈值" in res_tight.reasons[0]

    # Wide SL with high leverage -> clamps leverage DOWN to keep 70% liq buffer
    res_buf = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET",
            symbol="BTCUSDT",
            side="LONG",
            leverage=15,  # liq ~ 6.27% away; 70% is ~4.39%
            stop_loss=92000.0,  # 8% away -> requires leverage <= 8x
            risk_pct=2.0,
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("100000")},
    )
    assert res_buf.verdict == AuditVerdict.CLAMPED
    assert res_buf.approved_leverage is not None and res_buf.approved_leverage <= 8
    assert res_buf.approved_qty is not None and res_buf.approved_qty > 0


def test_rule2_and_rule3_sizing_rr_margin_and_live_balance() -> None:
    engine = RiskEngine()
    params = RiskParams(
        max_leverage=10,
        single_risk_pct=2.0,
        portfolio_risk_pct=5.0,
        min_rr_ratio=1.5,
        taker_fee=0.0005,
    )
    eq = engine.compute_equity_state(D("1000"), D("0"), D("0"), CapitalMode.COMPOUND)

    # Low R:R rejected
    res_rr = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET",
            symbol="BTCUSDT",
            side="LONG",
            leverage=5,
            stop_loss=98000.0,
            take_profits=[{"price": 101500.0, "close_pct": 100}],
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("100000")},
    )
    assert res_rr.verdict == AuditVerdict.REJECTED
    assert "盈亏比" in res_rr.reasons[0]

    # Over-leveraged + huge requested qty -> CLAMPED down accurately
    # E_base=1000, r=2% => R_max=20 USDT; unit_risk = 2000 + 2*100000*0.0005 = 2100 => Q_max=0.009523 -> 0.009 BTC
    res_ok = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET",
            symbol="BTCUSDT",
            side="LONG",
            leverage=25,  # exceeds 10x
            qty=1.0,  # huge
            stop_loss=98000.0,
            take_profits=[{"price": 104000.0, "close_pct": 100}],
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("100000")},
    )
    assert res_ok.verdict == AuditVerdict.CLAMPED
    assert res_ok.approved_leverage == 10
    assert res_ok.approved_qty == D("0.009")

    # LIVE balance < margin * 1.05 -> REJECTED
    res_live = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET",
            symbol="BTCUSDT",
            side="LONG",
            leverage=10,
            stop_loss=98000.0,
            take_profits=[{"price": 104000.0, "close_pct": 100}],
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.LIVE,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("100000")},
        live_available_usdt=D("50"),  # needs 90 * 1.05 = 94.5
    )
    assert res_live.verdict == AuditVerdict.REJECTED
    assert "可用余额" in res_live.reasons[0]


def test_rule4_portfolio_budget_and_breakeven_free_roll() -> None:
    engine = RiskEngine()
    params = RiskParams(
        single_risk_pct=2.0,
        portfolio_risk_pct=4.0,
        max_concurrent_positions=2,
        taker_fee=0.0005,
    )
    eq = engine.compute_equity_state(D("1000"), D("0"), D("0"), CapitalMode.COMPOUND)

    # Two positions at risk consuming full 4% portfolio cap (20 + 20 = 40)
    pos_btc = _make_position(symbol="BTCUSDT", entry="100000", sl="99000", qty="0.02", margin="200")
    # Fee on 100k*0.02*2*0.0005 = 2, so risk = 22
    assert engine.compute_open_risk_for_position(pos_btc, D("0.0005")) == D("22")

    # Move BTC stop to breakeven covering fees: 100000 * 1.001 = 100100 => open risk = 0!
    pos_btc.current_stop_loss = D("100100")
    assert engine.compute_open_risk_for_position(pos_btc, D("0.0005")) == D("0")

    # Now ETH entry should succeed using freed risk budget
    res_eth = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET",
            symbol="ETHUSDT",
            side="LONG",
            leverage=5,
            stop_loss=2940.0,
            risk_pct=2.0,
            take_profits=[{"price": 3150.0, "close_pct": 100}],
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[pos_btc],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("101500"), "ETHUSDT": D("3000")},
    )
    assert res_eth.verdict in {AuditVerdict.APPROVED, AuditVerdict.CLAMPED}

    # Third distinct symbol blocked by max_concurrent_positions = 2
    pending_eth = Order(
        id="ord-eth",
        client_order_id="ta_eth",
        exchange_order_id=None,
        position_id=None,
        thesis_id="th-eth",
        mode=ExecutionMode.PAPER,
        symbol="ETHUSDT",
        order_purpose=OrderPurpose.ENTRY,
        order_type=OrderType.LIMIT,
        side=OrderSide.BUY,
        reduce_only=False,
        requested_price=D("3000"),
        stop_price=None,
        avg_fill_price=None,
        qty=D("0.1"),
        status=OrderStatus.NEW,
    )
    res_sol = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET",
            symbol="SOLUSDT",
            side="LONG",
            leverage=5,
            stop_loss=195.0,
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[pos_btc],
        pending_entries=[(pending_eth, D("2940"))],
        mark_prices={"SOLUSDT": D("200")},
    )
    assert res_sol.verdict == AuditVerdict.REJECTED
    assert "并发持仓" in res_sol.reasons[0]


def test_rule5_anti_martingale_and_no_widening_sl() -> None:
    engine = RiskEngine()
    params = RiskParams(allow_pyramiding=True)
    eq = engine.compute_equity_state(D("1000"), D("0"), D("0"), CapitalMode.COMPOUND)
    losing_pos = _make_position(symbol="BTCUSDT", side=Side.LONG, entry="100000", sl="98000", unrealized="-15")

    # Adding while losing -> REJECTED
    res_add = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET", symbol="BTCUSDT", side="LONG", leverage=5, stop_loss=97500.0
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[losing_pos],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("99250")},
    )
    assert res_add.verdict == AuditVerdict.REJECTED
    assert "反马丁" in res_add.reasons[0]

    # Opposite side while open -> REJECTED
    res_flip = engine.evaluate_action(
        TraderActionSpec(
            action="OPEN_MARKET", symbol="BTCUSDT", side="SHORT", leverage=5, stop_loss=101000.0
        ),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[losing_pos],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("99250")},
    )
    assert res_flip.verdict == AuditVerdict.REJECTED
    assert "反向" in res_flip.reasons[0]

    # Widening LONG stop_loss downward -> REJECTED
    res_widen = engine.evaluate_action(
        TraderActionSpec(action="MODIFY_TPSL", symbol="BTCUSDT", new_stop_loss=97500.0),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[losing_pos],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("99250")},
    )
    assert res_widen.verdict == AuditVerdict.REJECTED
    assert "严禁下移" in res_widen.reasons[0]

    # Tightening LONG stop_loss upward below mark -> APPROVED
    res_tighten = engine.evaluate_action(
        TraderActionSpec(action="MODIFY_TPSL", symbol="BTCUSDT", new_stop_loss=98500.0),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["BTCUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[losing_pos],
        pending_entries=[],
        mark_prices={"BTCUSDT": D("99250")},
    )
    assert res_tighten.verdict == AuditVerdict.APPROVED

    # Widening SHORT stop_loss upward -> REJECTED
    short_pos = _make_position(symbol="ETHUSDT", side=Side.SHORT, entry="3000", sl="3100")
    res_short_widen = engine.evaluate_action(
        TraderActionSpec(action="MODIFY_TPSL", symbol="ETHUSDT", new_stop_loss=3150.0),
        engine_state=EngineState.RUNNING,
        execution_mode=ExecutionMode.PAPER,
        whitelist_symbols=["ETHUSDT"],
        risk_params=params,
        equity=eq,
        open_positions=[short_pos],
        pending_entries=[],
        mark_prices={"ETHUSDT": D("2950")},
    )
    assert res_short_widen.verdict == AuditVerdict.REJECTED
    assert "严禁上移" in res_short_widen.reasons[0]


def test_rule6_drawdown_circuit_breakers() -> None:
    engine = RiskEngine()
    params = RiskParams(daily_dd_pct=6.0, max_dd_pct=25.0)

    ev_ok = engine.evaluate_drawdown(D("1000"), D("1200"), D("1150"), params)
    assert ev_ok.status == DrawdownStatus.NORMAL

    ev_daily = engine.evaluate_drawdown(D("1000"), D("1050"), D("939"), params)
    assert ev_daily.status == DrawdownStatus.COOLDOWN_DAILY_LOSS
    assert ev_daily.daily_drawdown_pct >= D("6")

    ev_halt = engine.evaluate_drawdown(D("1000"), D("1200"), D("890"), params)
    assert ev_halt.status == DrawdownStatus.HALTED_CIRCUIT_BREAKER
    assert ev_halt.total_drawdown_pct >= D("25")
