"""Tests for deposit/withdrawal accounting, NAV/TWR, Rule 6 scaling, and LIVE Binance transfer sync."""

from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from fastapi.testclient import TestClient

from app.config import SecretBox
from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import (
    CapitalMode,
    EngineState,
    ExecutionMode,
    OrderPurpose,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionStatus,
    Side,
    ThesisStatus,
    TransferSource,
    TransferType,
)
from app.domain.models import (
    Order,
    Position,
    TPStage,
    TradeThesis,
    utc_now_iso,
)
from app.execution.binance_live_broker import BinanceLiveBroker
from app.main import create_app
from app.orchestrator import TradingOrchestrator


async def _seed_closed_pnl(repo: Repository, mode: ExecutionMode, realized_pnl: Decimal) -> None:
    now = utc_now_iso()
    th_id = str(uuid.uuid4())
    pos_id = str(uuid.uuid4())
    await repo.upsert_thesis(
        TradeThesis(
            id=th_id,
            mode=mode,
            symbol="ETHUSDT",
            side=Side.LONG,
            status=ThesisStatus.CLOSED,
            market_regime="TREND",
            htf_bias="BULL",
            entry_logic="seed pnl",
            invalidation_price=Decimal("2900"),
            tp_stages=[TPStage(Decimal("3200"), Decimal("100"), True)],
            expected_horizon="4h",
            confidence=0.8,
            latest_management_note=None,
            created_at=now,
            updated_at=now,
        )
    )
    await repo.upsert_position(
        Position(
            id=pos_id,
            thesis_id=th_id,
            mode=mode,
            symbol="ETHUSDT",
            side=Side.LONG,
            status=PositionStatus.CLOSED,
            leverage=5,
            margin_mode="ISOLATED",
            qty_open=Decimal("1"),
            qty_remaining=Decimal("0"),
            avg_entry_price=Decimal("3000"),
            avg_exit_price=Decimal("3020"),
            initial_stop_loss=Decimal("2900"),
            current_stop_loss=Decimal("2900"),
            liquidation_price=Decimal("2400"),
            margin_used_usdt=Decimal("0"),
            initial_risk_usdt=Decimal("100"),
            realized_pnl_usdt=realized_pnl,
            unrealized_pnl_usdt=Decimal("0"),
            opened_at=now,
            closed_at=now,
        )
    )


class _MockTransferCCXT:
    """Minimal fake CCXT binanceusdm client supporting balance + income(TRANSFER)."""

    def __init__(self, wallet: float = 500.0, avail: float = 500.0) -> None:
        self.wallet = wallet
        self.avail = avail
        self.incomes: list[dict[str, Any]] = []
        self.income_calls: int = 0

    async def load_time_difference(self) -> int:
        return 0

    async def load_markets(self, reload: bool = False) -> dict[str, Any]:
        return {
            "BTC/USDT:USDT": {
                "id": "BTCUSDT",
                "symbol": "BTC/USDT:USDT",
                "linear": True,
                "info": {
                    "symbol": "BTCUSDT",
                    "maintMarginPercent": "0.4",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                        {"filterType": "MIN_NOTIONAL", "notional": "100"},
                    ],
                },
            }
        }

    def market(self, symbol: str) -> dict[str, Any]:
        return {"symbol": symbol, "id": symbol.replace("/", "").replace(":USDT", "")}

    async def set_position_mode(self, hedged: bool) -> dict[str, Any]:
        return {}

    async def set_margin_mode(self, mode: str, symbol: str) -> dict[str, Any]:
        return {}

    async def fetch_positions(self) -> list[dict[str, Any]]:
        return []

    async def fetch_open_orders(self, symbol: str | None = None, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return []

    async def fetch_balance(self) -> dict[str, Any]:
        return {
            "USDT": {"free": self.avail, "total": self.wallet},
            "info": {
                "totalWalletBalance": str(self.wallet),
                "assets": [
                    {
                        "asset": "USDT",
                        "walletBalance": str(self.wallet),
                        "availableBalance": str(self.avail),
                    }
                ],
            },
        }

    async def fapiprivate_get_income(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.income_calls += 1
        start_time = int(params.get("startTime", 0))
        return [r for r in self.incomes if int(r["time"]) >= start_time]

    async def close(self) -> None:
        return None


def _make_orch(tmp_path: Path, live_client: _MockTransferCCXT | None = None) -> tuple[Database, TradingOrchestrator]:
    db = Database(tmp_path / "test.db")
    box = SecretBox(data_dir=tmp_path)
    live_broker = (
        BinanceLiveBroker(Repository(db), box, ccxt_client=live_client)
        if live_client is not None
        else None
    )
    orch = TradingOrchestrator(db, box, offline=True, live_broker_override=live_broker)
    return db, orch


@pytest.mark.asyncio
async def test_deposit_nav_no_dilution_and_proportional_drawdown(tmp_path: Path) -> None:
    db, orch = _make_orch(tmp_path)
    await db.connect()
    try:
        await orch.reset_paper(Decimal("100"))
        # Earn +20 USDT => equity 120, NAV 1.2000 (+20%)
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("20"))
        await orch.check_and_enforce_drawdown()

        st_before = await orch.get_capital_status()
        assert st_before["equity_total_usdt"] == 120.0
        assert st_before["nav"] == 1.2
        assert st_before["twr_return_pct"] == 20.0

        # Deposit +400 USDT => equity 520, NAV stays 1.2000, TWR stays +20.0%
        tr = await orch.record_capital_transfer(
            TransferType.DEPOSIT, Decimal("400"), note="月度定投"
        )
        assert tr.nav_before == tr.nav_after.quantize(Decimal("0.0001")) or abs(tr.nav_after - tr.nav_before) < Decimal("0.0001")
        st_after = await orch.get_capital_status()
        assert st_after["principal_usdt"] == 500.0
        assert st_after["equity_total_usdt"] == 520.0
        assert st_after["sizing_base_usdt"] == 520.0
        assert st_after["nav"] == 1.2
        assert st_after["twr_return_pct"] == 20.0

        # Now test depositing while in -15% drawdown preserves exact 15% drawdown %
        acc = await orch.repo.get_capital_account(ExecutionMode.PAPER)
        assert acc.hwm_equity_usdt == Decimal("520")
        # Simulate losing 78 USDT from 520 => 442 (-15.0% drawdown)
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("-78"))
        await orch.record_capital_transfer(TransferType.DEPOSIT, Decimal("200"), note="回撤加仓")
        acc2 = await orch.repo.get_capital_account(ExecutionMode.PAPER)
        # Active equity went 442 -> 642; scale = 642/442; drawdown must still be 15.00%
        dd_pct = ((acc2.hwm_equity_usdt - Decimal("642")) / acc2.hwm_equity_usdt) * Decimal("100")
        assert abs(dd_pct - Decimal("15")) < Decimal("0.01")

        # Same-day additional drop crossing daily_dd_pct (6%) triggers cooldown immediately
        await orch.repo.update_config(engine_state=EngineState.RUNNING)
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("-60"))
        await orch.check_and_enforce_drawdown()
        cfg_after = await orch.repo.get_config()
        assert cfg_after.engine_state == EngineState.COOLDOWN_DAILY_LOSS
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_large_withdrawal_never_triggers_false_circuit_breaker(tmp_path: Path) -> None:
    db, orch = _make_orch(tmp_path)
    await db.connect()
    try:
        await orch.reset_paper(Decimal("500"))
        await orch.repo.update_config(engine_state=EngineState.RUNNING)
        # Lose 50 USDT on a prior day => equity 450 (-10% total dd < 25% max_dd, 0% daily dd today)
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("-50"))
        acc0 = await orch.repo.get_capital_account(ExecutionMode.PAPER)
        acc0.day_start_equity_usdt = Decimal("450")
        await orch.repo.upsert_capital_account(acc0, mirror_to_config=True)
        await orch.check_and_enforce_drawdown()

        # Withdraw 300 USDT => equity 150 (naive unscaled HWM 500 would falsely show -70% dd & HALT!)
        await orch.record_capital_transfer(TransferType.WITHDRAW, Decimal("300"), note="大额提现")
        acc = await orch.repo.get_capital_account(ExecutionMode.PAPER)
        dd_pct = ((acc.hwm_equity_usdt - Decimal("150")) / acc.hwm_equity_usdt) * Decimal("100")
        assert abs(dd_pct - Decimal("10")) < Decimal("0.01")

        # Must NOT trigger false circuit breaker or false daily cooldown!
        await orch.check_and_enforce_drawdown()
        cfg = await orch.repo.get_config()
        assert cfg.engine_state == EngineState.RUNNING
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_simple_mode_withdraws_locked_profit_first(tmp_path: Path) -> None:
    db, orch = _make_orch(tmp_path)
    await db.connect()
    try:
        await orch.reset_paper(Decimal("500"))
        await orch.repo.update_config(capital_mode=CapitalMode.SIMPLE)
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("100"))

        st0 = await orch.get_capital_status()
        assert st0["locked_profit_usdt"] == 100.0
        assert st0["active_equity_usdt"] == 500.0

        # Withdraw 80 USDT -> strictly from locked profit, principal & HWM untouched
        tr1 = await orch.record_capital_transfer(TransferType.WITHDRAW, Decimal("80"), note="提利")
        assert tr1.from_profit_usdt == Decimal("80")
        assert tr1.from_principal_usdt == Decimal("0")
        assert tr1.principal_after == Decimal("500")
        st1 = await orch.get_capital_status()
        assert st1["locked_profit_usdt"] == 20.0
        assert st1["active_equity_usdt"] == 500.0
        assert st1["withdrawn_profit_usdt"] == 80.0
        acc1 = await orch.repo.get_capital_account(ExecutionMode.PAPER)
        assert acc1.hwm_equity_usdt == Decimal("500")

        # Withdraw 70 USDT -> remaining 20 profit + 50 principal
        tr2 = await orch.record_capital_transfer(TransferType.WITHDRAW, Decimal("70"), note="超额提现")
        assert tr2.from_profit_usdt == Decimal("20")
        assert tr2.from_principal_usdt == Decimal("50")
        assert tr2.principal_after == Decimal("450")
        st2 = await orch.get_capital_status()
        assert st2["locked_profit_usdt"] == 0.0
        assert st2["active_equity_usdt"] == 450.0
        assert st2["withdrawn_profit_usdt"] == 100.0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_withdrawal_safety_guards_with_open_position_and_pending_order(tmp_path: Path) -> None:
    db, orch = _make_orch(tmp_path)
    await db.connect()
    try:
        await orch.reset_paper(Decimal("200"))
        now = utc_now_iso()
        th_id = str(uuid.uuid4())
        pos_id = str(uuid.uuid4())
        await orch.repo.upsert_thesis(
            TradeThesis(
                id=th_id,
                mode=ExecutionMode.PAPER,
                symbol="SOLUSDT",
                side=Side.LONG,
                status=ThesisStatus.ACTIVE,
                market_regime="TREND",
                htf_bias="BULL",
                entry_logic="open pos",
                invalidation_price=Decimal("90"),
                tp_stages=[],
                expected_horizon="4h",
                confidence=0.7,
                latest_management_note=None,
                created_at=now,
                updated_at=now,
            )
        )
        # Open position using 80 USDT margin and -20 USDT unrealized loss
        await orch.repo.upsert_position(
            Position(
                id=pos_id,
                thesis_id=th_id,
                mode=ExecutionMode.PAPER,
                symbol="SOLUSDT",
                side=Side.LONG,
                status=PositionStatus.OPEN,
                leverage=5,
                margin_mode="ISOLATED",
                qty_open=Decimal("4"),
                qty_remaining=Decimal("4"),
                avg_entry_price=Decimal("100"),
                avg_exit_price=None,
                initial_stop_loss=Decimal("90"),
                current_stop_loss=Decimal("90"),
                liquidation_price=Decimal("80"),
                margin_used_usdt=Decimal("80"),
                initial_risk_usdt=Decimal("40"),
                realized_pnl_usdt=Decimal("0"),
                unrealized_pnl_usdt=Decimal("-20"),
                opened_at=now,
            )
        )
        # Pending limit entry requiring 40 USDT margin (200 * 1 / 5 = 40)
        await orch.repo.upsert_order(
            Order(
                id=str(uuid.uuid4()),
                client_order_id="ta_lim_guard_1",
                exchange_order_id="ex_1",
                position_id=None,
                thesis_id=th_id,
                mode=ExecutionMode.PAPER,
                symbol="SOLUSDT",
                order_purpose=OrderPurpose.ENTRY,
                order_type=OrderType.LIMIT,
                side=OrderSide.BUY,
                reduce_only=False,
                requested_price=Decimal("100"),
                stop_price=None,
                avg_fill_price=None,
                qty=Decimal("2"),
                status=OrderStatus.NEW,
                leverage=5,
                created_at=now,
                updated_at=now,
            )
        )
        # used_total = 80 + 40 = 120; safety cushion = 6; loss buf = 20; min_res = 1 => max_w = 200 - 120 - 20 - 6 - 1 = 53
        st = await orch.get_capital_status()
        assert st["max_withdrawable_usdt"] == 53.0

        with pytest.raises(ValueError, match="超过当前最大可提金额"):
            await orch.record_capital_transfer(TransferType.WITHDRAW, Decimal("60"))

        tr = await orch.record_capital_transfer(TransferType.WITHDRAW, Decimal("50"))
        assert tr.principal_after == Decimal("150")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_live_binance_transfer_sync_idempotency_and_watermark(tmp_path: Path) -> None:
    mock_ccxt = _MockTransferCCXT(wallet=500.0, avail=500.0)
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        old_ms = int(time.time() * 1000) - 3_600_000
        mock_ccxt.incomes.append(
            {
                "symbol": "",
                "incomeType": "TRANSFER",
                "income": "999.0",
                "asset": "USDT",
                "time": old_ms,
                "info": "OLD_PRE_INIT",
                "tranId": "tran_old_1",
            }
        )
        await orch.switch_mode(ExecutionMode.LIVE)
        # Clear anchored sync watermark by simulating fresh init via endpoint helper
        acc_reset = await orch.repo.get_capital_account(ExecutionMode.LIVE)
        acc_reset.last_transfer_sync_ms = None
        await orch.repo.upsert_capital_account(acc_reset, mirror_to_config=False)

        init_res = await orch.init_live_principal_from_binance()
        assert init_res["principal_usdt"] == 500.0

        # Old transfer before init watermark must NOT be synced
        s0 = await orch.sync_live_transfers(raise_on_error=True)
        assert s0["synced"] == 0

        # Add new +150 USDT, -30 USDT, and a BNB transfer (must be ignored)
        now_ms = int(time.time() * 1000) + 1000
        mock_ccxt.wallet = 620.0
        mock_ccxt.avail = 620.0
        mock_ccxt.incomes.extend(
            [
                {
                    "symbol": "",
                    "incomeType": "TRANSFER",
                    "income": "150.0",
                    "asset": "USDT",
                    "time": now_ms,
                    "info": "MAIN_UMFUTURE",
                    "tranId": "tran_dep_1",
                },
                {
                    "symbol": "",
                    "incomeType": "TRANSFER",
                    "income": "-30.0",
                    "asset": "USDT",
                    "time": now_ms + 500,
                    "info": "UMFUTURE_MAIN",
                    "tranId": "tran_wd_1",
                },
                {
                    "symbol": "",
                    "incomeType": "TRANSFER",
                    "income": "5.0",
                    "asset": "BNB",
                    "time": now_ms + 600,
                    "info": "MAIN_UMFUTURE",
                    "tranId": "tran_bnb_ignored",
                },
            ]
        )

        s1 = await orch.sync_live_transfers(raise_on_error=True)
        assert s1["synced"] == 2
        st = await orch.get_capital_status()
        assert st["principal_usdt"] == 620.0
        assert st["total_deposited_usdt"] == 150.0
        assert st["total_withdrawn_usdt"] == 30.0

        # Second sync with same tranIds must be strictly idempotent (0 duplicates)
        s2 = await orch.sync_live_transfers(raise_on_error=True)
        assert s2["synced"] == 0
        transfers, total = await orch.repo.list_capital_transfers(ExecutionMode.LIVE)
        assert total == 2
        assert all(t.source == TransferSource.BINANCE_SYNC for t in transfers)

        # Manual LIVE deposit exceeding Binance real walletBalance (620) must be rejected
        with pytest.raises(ValueError, match="超过币安真实合约钱包余额"):
            await orch.record_capital_transfer(TransferType.DEPOSIT, Decimal("100"))
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_paper_live_mode_isolation_and_paper_reset(tmp_path: Path) -> None:
    mock_ccxt = _MockTransferCCXT(wallet=300.0, avail=300.0)
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        # Deposit in PAPER
        await orch.reset_paper(Decimal("1000"))
        await orch.record_capital_transfer(TransferType.DEPOSIT, Decimal("250"), note="paper dep")

        # Switch to LIVE and init + deposit
        await orch.switch_mode(ExecutionMode.LIVE)
        await orch.init_live_principal_from_binance()
        mock_ccxt.wallet = 350.0
        mock_ccxt.avail = 350.0
        await orch.record_capital_transfer(TransferType.DEPOSIT, Decimal("50"), note="live dep")

        # Switch back to PAPER and verify PAPER principal is preserved (1250)
        await orch.switch_mode(ExecutionMode.PAPER)
        paper_st = await orch.get_capital_status()
        assert paper_st["principal_usdt"] == 1250.0

        # Reset PAPER to 500
        await orch.reset_paper(Decimal("500"))
        paper_after = await orch.get_capital_status()
        assert paper_after["principal_usdt"] == 500.0
        assert paper_after["total_deposited_usdt"] == 0.0

        # Switch back to LIVE and verify LIVE is completely untouched
        await orch.switch_mode(ExecutionMode.LIVE)
        live_after = await orch.get_capital_status()
        assert live_after["principal_usdt"] == 350.0
        assert live_after["total_deposited_usdt"] == 50.0
        live_acc = await orch.repo.get_capital_account(ExecutionMode.LIVE)
        assert live_acc.hwm_equity_usdt == Decimal("350")
        assert live_acc.nav_shares == Decimal("350")
    finally:
        await db.close()


def test_small_principal_first_setup_resets_hwm_and_locks_after_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADE_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADE_AGENT_OFFLINE", "1")
    app = create_app()
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "strongpassword"}).status_code == 200
        # Fresh DB starts at default 1000; update to 100 before any trades/transfers
        r1 = client.put("/api/config", json={"initial_principal_usdt": 100})
        assert r1.status_code == 200
        assert r1.json()["initial_principal_usdt"] == 100.0
        assert r1.json()["has_ledger_activity"] is False

        # HWM must have reset to 100 (no instant circuit breaker!)
        s1 = client.get("/api/dashboard/summary").json()
        assert s1["hwm_usdt"] == 100.0
        assert s1["total_drawdown_pct"] == 0.0
        assert s1["nav"] == 1.0

        # Perform a deposit via /api/capital/transfer
        rt = client.post(
            "/api/capital/transfer",
            json={"type": "DEPOSIT", "amount_usdt": 50, "note": "定投加仓"},
        )
        assert rt.status_code == 200
        assert rt.json()["transfer"]["principal_after"] == 150.0

        # Now initial_principal_usdt is locked; changing it directly returns 400
        r_bad = client.put("/api/config", json={"initial_principal_usdt": 200})
        assert r_bad.status_code == 400

        # Saving other config without changing initial_principal_usdt succeeds
        r_ok = client.put("/api/config", json={"capital_mode": "SIMPLE"})
        assert r_ok.status_code == 200
        assert r_ok.json()["has_ledger_activity"] is True

        # Check equity history includes nav and transfer marker
        eq = client.get("/api/equity/history?range=30d").json()
        assert len(eq["transfers"]) == 1
        assert eq["points"][-1]["nav"] == 1.0


@pytest.mark.asyncio
async def test_legacy_db_migration_to_capital_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(str(db_path)) as conn:
        await conn.executescript(
            """
            CREATE TABLE system_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                engine_state TEXT NOT NULL DEFAULT 'STOPPED',
                execution_mode TEXT NOT NULL DEFAULT 'PAPER',
                capital_mode TEXT NOT NULL DEFAULT 'COMPOUND',
                initial_principal_usdt REAL NOT NULL DEFAULT 250.0,
                whitelist_symbols_json TEXT NOT NULL DEFAULT '["ETHUSDT","SOLUSDT"]',
                risk_params_json TEXT NOT NULL DEFAULT '{}',
                llm_config_json TEXT NOT NULL DEFAULT '{}',
                binance_api_key_enc TEXT,
                binance_api_secret_enc TEXT,
                admin_password_hash TEXT NOT NULL DEFAULT '',
                cooldown_until TEXT,
                hwm_equity_usdt REAL NOT NULL DEFAULT 280.0,
                day_start_equity_usdt REAL NOT NULL DEFAULT 260.0,
                day_start_date_utc TEXT NOT NULL DEFAULT '2026-01-01',
                updated_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
            );
            INSERT INTO system_config (id) VALUES (1);
            CREATE TABLE equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                principal_usdt REAL NOT NULL,
                realized_pnl_usdt REAL NOT NULL,
                unrealized_pnl_usdt REAL NOT NULL,
                locked_profit_usdt REAL NOT NULL DEFAULT 0.0,
                equity_total_usdt REAL NOT NULL,
                sizing_base_usdt REAL NOT NULL,
                used_margin_usdt REAL NOT NULL,
                open_risk_usdt REAL NOT NULL,
                hwm_usdt REAL NOT NULL,
                drawdown_pct REAL NOT NULL,
                total_fees_usdt REAL NOT NULL DEFAULT 0.0,
                total_funding_usdt REAL NOT NULL DEFAULT 0.0
            );
            INSERT INTO equity_snapshots (
                mode, timestamp, principal_usdt, realized_pnl_usdt, unrealized_pnl_usdt,
                locked_profit_usdt, equity_total_usdt, sizing_base_usdt, used_margin_usdt,
                open_risk_usdt, hwm_usdt, drawdown_pct
            ) VALUES ('PAPER', '2026-01-01T00:00:00+00:00', 250, 0, 0, 0, 250, 250, 0, 0, 280, 10.7);
            """
        )
        await conn.commit()

    db = Database(db_path)
    await db.connect()
    try:
        repo = Repository(db)
        paper_acc = await repo.get_capital_account(ExecutionMode.PAPER)
        live_acc = await repo.get_capital_account(ExecutionMode.LIVE)
        assert paper_acc.principal_usdt == Decimal("250")
        assert paper_acc.hwm_equity_usdt == Decimal("280")
        assert paper_acc.nav_shares == Decimal("250")
        assert live_acc.principal_usdt == Decimal("250")
        snaps = await repo.get_equity_history(ExecutionMode.PAPER)
        assert len(snaps) == 1
        assert snaps[0].nav == Decimal("1")
    finally:
        await db.close()
