"""Tests for Binance dedicated-account auto-sync, multi-type income sync, NAV/TWR, and manual transfer removal."""

from __future__ import annotations

import asyncio
import time
import uuid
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
    PositionStatus,
    Side,
    ThesisStatus,
    TransferSource,
    TransferType,
    TriggerType,
)
from app.domain.models import (
    CapitalAccount,
    Position,
    TPStage,
    TradeThesis,
    utc_now_iso,
)
from app.execution.binance_live_broker import (
    BinanceLiveBroker,
    is_capital_transfer_income_type,
)
from app.main import create_app
from app.orchestrator import TradingOrchestrator
from app.scheduler.wakeup_scheduler import WakeupEvent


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
    """Minimal fake CCXT binanceusdm client supporting balance + unfiltered income()."""

    def __init__(
        self,
        wallet: float = 500.0,
        avail: float = 500.0,
        unrealized: float | None = 0.0,
    ) -> None:
        self.wallet = wallet
        self.avail = avail
        self.unrealized = unrealized
        self.timeDifference = 0
        self.incomes: list[dict[str, Any]] = []
        self.income_calls: int = 0
        self.last_income_params: dict[str, Any] | None = None
        self.emergency_closed: bool = False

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

    async def fetch_open_orders(
        self, symbol: str | None = None, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return []

    async def fetch_balance(self) -> dict[str, Any]:
        asset_entry: dict[str, Any] = {
            "asset": "USDT",
            "walletBalance": str(self.wallet),
            "availableBalance": str(self.avail),
        }
        info: dict[str, Any] = {
            "totalWalletBalance": str(self.wallet),
            "assets": [asset_entry],
        }
        if self.unrealized is not None:
            asset_entry["unrealizedProfit"] = str(self.unrealized)
            info["totalUnrealizedProfit"] = str(self.unrealized)
        return {
            "USDT": {"free": self.avail, "total": self.wallet},
            "info": info,
        }

    async def fapiprivate_get_income(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.income_calls += 1
        self.last_income_params = dict(params)
        start_time = int(params.get("startTime", 0))
        limit = int(params.get("limit", 1000))
        matched = [r for r in self.incomes if int(r["time"]) >= start_time]
        matched.sort(key=lambda r: int(r["time"]))
        return matched[:limit]

    async def close(self) -> None:
        return None


def _make_orch(
    tmp_path: Path, live_client: _MockTransferCCXT | None = None
) -> tuple[Database, TradingOrchestrator]:
    db = Database(tmp_path / "test.db")
    box = SecretBox(data_dir=tmp_path)
    live_broker = (
        BinanceLiveBroker(Repository(db), box, ccxt_client=live_client)
        if live_client is not None
        else None
    )
    orch = TradingOrchestrator(db, box, offline=True, live_broker_override=live_broker)
    return db, orch


def test_income_type_classifier() -> None:
    for inc in (
        "TRANSFER",
        "INTERNAL_TRANSFER",
        "COIN_SWAP_DEPOSIT",
        "COIN_SWAP_WITHDRAW",
        "CROSS_COLLATERAL_TRANSFER",
        "AUTO_EXCHANGE",
        "WELCOME_BONUS",
        "CONTEST_REWARD",
        "SUB_ACCOUNT_TRANSFER",
        "",
    ):
        assert is_capital_transfer_income_type(inc) is True

    for inc in (
        "REALIZED_PNL",
        "FUNDING_FEE",
        "COMMISSION",
        "COMMISSION_REBATE",
        "API_REBATE",
        "REFERRAL_KICKBACK",
        "INSURANCE_CLEAR",
        "DELIVERED_SETTLEMENT",
        "BFUSD_REWARD",
        "OPTIONS_PREMIUM_FEE",
        "OPTIONS_SETTLE_PROFIT",
    ):
        assert is_capital_transfer_income_type(inc) is False


@pytest.mark.asyncio
async def test_auto_bootstrap_on_switch_live_and_pre_bootstrap_exclusion(tmp_path: Path) -> None:
    now_ms = int(time.time() * 1000)
    mock_ccxt = _MockTransferCCXT(wallet=500.0, avail=500.0)
    # Transfer 2 seconds BEFORE bootstrap must be excluded by sync_floor_ms
    mock_ccxt.incomes.append(
        {
            "symbol": "",
            "incomeType": "TRANSFER",
            "income": "500.0",
            "asset": "USDT",
            "time": now_ms - 2_000,
            "info": "INITIAL_FUNDING",
            "tranId": "tran_pre_2s",
        }
    )
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        await orch.switch_mode(ExecutionMode.LIVE)
        acc = await orch.repo.get_capital_account(ExecutionMode.LIVE)
        assert acc.principal_usdt == Decimal("500")
        assert acc.hwm_equity_usdt == Decimal("500")
        assert acc.nav_shares == Decimal("500")
        assert acc.sync_floor_ms is not None
        assert acc.last_transfer_sync_ms is not None

        # Running sync immediately must NOT replay the transfer from 2s before bootstrap
        res = await orch.sync_live_transfers(raise_on_error=True)
        assert res["synced"] == 0
        assert mock_ccxt.last_income_params is not None
        assert "incomeType" not in mock_ccxt.last_income_params

        st = await orch.get_capital_status()
        assert st["principal_usdt"] == 500.0
        assert st["equity_total_usdt"] == 500.0
        assert st["exchange_wallet_balance_usdt"] == 500.0
        assert st["nav"] == 1.0
        assert "max_withdrawable_usdt" not in st
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_empty_subaccount_bootstraps_when_funded_later(tmp_path: Path) -> None:
    mock_ccxt = _MockTransferCCXT(wallet=0.0, avail=0.0)
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        await orch.switch_mode(ExecutionMode.LIVE)
        st0 = await orch.get_capital_status()
        assert st0["principal_usdt"] == 0.0
        assert st0["equity_total_usdt"] == 0.0
        assert st0["last_transfer_sync_ms"] is None

        # Fund sub-account with 100 USDT later
        now_ms = int(time.time() * 1000)
        mock_ccxt.wallet = 100.0
        mock_ccxt.avail = 100.0
        mock_ccxt.incomes.append(
            {
                "symbol": "",
                "incomeType": "INTERNAL_TRANSFER",
                "income": "100.0",
                "asset": "USDT",
                "time": now_ms,
                "info": "SUB_INIT",
                "tranId": "tran_init_100",
            }
        )
        res = await orch.sync_live_transfers(raise_on_error=True)
        assert res["bootstrapped"] is True
        assert res["principal_usdt"] == 100.0

        st1 = await orch.get_capital_status()
        assert st1["principal_usdt"] == 100.0
        assert st1["equity_total_usdt"] == 100.0
        assert st1["nav"] == 1.0
        acc = await orch.repo.get_capital_account(ExecutionMode.LIVE)
        assert acc.hwm_equity_usdt == Decimal("100")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_exchange_source_of_truth_balance_reflects_fees_and_funding(tmp_path: Path) -> None:
    mock_ccxt = _MockTransferCCXT(wallet=500.0, avail=450.0, unrealized=12.5)
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        await orch.switch_mode(ExecutionMode.LIVE)
        # Simulate real exchange fees/funding/PnL bringing wallet to 518.40 and uPnL -3.40
        mock_ccxt.wallet = 518.40
        mock_ccxt.avail = 460.00
        mock_ccxt.unrealized = -3.40
        orch.live_broker._balance_cache = None

        bal = await orch.live_broker.get_account_balance()
        assert bal.total_wallet_balance == Decimal("518.4")
        assert bal.realized_pnl == Decimal("18.4")
        assert bal.unrealized_pnl == Decimal("-3.4")
        assert bal.available_balance == Decimal("460")

        st = await orch.get_capital_status()
        assert st["realized_pnl_usdt"] == 18.4
        assert st["unrealized_pnl_usdt"] == -3.4
        assert st["equity_total_usdt"] == 515.0
        assert st["exchange_wallet_balance_usdt"] == 518.4
        assert st["exchange_available_balance_usdt"] == 460.0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_multi_type_income_sync_filters_trading_and_is_idempotent(tmp_path: Path) -> None:
    mock_ccxt = _MockTransferCCXT(wallet=500.0, avail=500.0)
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        await orch.switch_mode(ExecutionMode.LIVE)
        base_ms = int(time.time() * 1000) + 5_000

        # Realized profit of +50 on exchange before transfers arrive
        mock_ccxt.wallet = 550.0 + 100.0 + 25.0 - 40.0 + 10.0  # 645.0
        mock_ccxt.avail = 645.0
        mock_ccxt.incomes.extend(
            [
                {
                    "incomeType": "REALIZED_PNL",
                    "income": "60.0",
                    "asset": "USDT",
                    "time": base_ms + 10,
                    "tranId": "pnl_1",
                },
                {
                    "incomeType": "COMMISSION",
                    "income": "-5.0",
                    "asset": "USDT",
                    "time": base_ms + 20,
                    "tranId": "fee_1",
                },
                {
                    "incomeType": "FUNDING_FEE",
                    "income": "-5.0",
                    "asset": "USDT",
                    "time": base_ms + 30,
                    "tranId": "fund_1",
                },
                {
                    "incomeType": "COMMISSION_REBATE",
                    "income": "2.0",
                    "asset": "USDT",
                    "time": base_ms + 40,
                    "tranId": "reb_1",
                },
                {
                    "incomeType": "INTERNAL_TRANSFER",
                    "income": "100.0",
                    "asset": "USDT",
                    "time": base_ms + 100,
                    "info": "SUB_TO_SUB",
                    "tranId": "tr_int_1",
                },
                {
                    "incomeType": "COIN_SWAP_DEPOSIT",
                    "income": "25.0",
                    "asset": "USDT",
                    "time": base_ms + 200,
                    "info": "CONVERT",
                    "tranId": "tr_swap_in_1",
                },
                {
                    "incomeType": "COIN_SWAP_WITHDRAW",
                    "income": "-40.0",
                    "asset": "USDT",
                    "time": base_ms + 300,
                    "info": "CONVERT",
                    "tranId": "tr_swap_out_1",
                },
                {
                    "incomeType": "WELCOME_BONUS",
                    "income": "10.0",
                    "asset": "USDT",
                    "time": base_ms + 400,
                    "info": "BONUS",
                    "tranId": "tr_bonus_1",
                },
                {
                    "incomeType": "TRANSFER",
                    "income": "5.0",
                    "asset": "BNB",
                    "time": base_ms + 500,
                    "info": "BNB_IGNORED",
                    "tranId": "tr_bnb_1",
                },
            ]
        )

        s1 = await orch.sync_live_transfers(raise_on_error=True)
        assert s1["synced"] == 4
        st = await orch.get_capital_status()
        # Net transfer = +100 + 25 - 40 + 10 = +95; profit-first withdrawal takes 40 from +50 realized profit
        # => principal = 635, withdrawn_profit = 40, net_contributed = 595, equity = 645
        assert st["principal_usdt"] == 635.0
        assert st["withdrawn_profit_usdt"] == 40.0
        assert st["net_contributed_usdt"] == 595.0
        assert st["realized_pnl_usdt"] == 50.0
        assert st["equity_total_usdt"] == 645.0
        assert st["total_deposited_usdt"] == 135.0
        assert st["total_withdrawn_usdt"] == 40.0
        # NAV reflects pure +10% trading return (550 / 500 = 1.1000) without transfer dilution!
        assert abs(st["nav"] - 1.1) < 0.002

        # Second sync is strictly idempotent
        s2 = await orch.sync_live_transfers(raise_on_error=True)
        assert s2["synced"] == 0
        transfers, total = await orch.repo.list_capital_transfers(ExecutionMode.LIVE)
        assert total == 4
        assert all(t.source == TransferSource.BINANCE_SYNC for t in transfers)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_nav_no_dilution_drawdown_scaling_simple_and_full_withdraw(tmp_path: Path) -> None:
    db, orch = _make_orch(tmp_path)
    await db.connect()
    try:
        await orch.reset_paper(Decimal("100"))
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("20"))
        await orch.check_and_enforce_drawdown()

        # Deposit +400 => equity 520, NAV stays 1.2000
        await orch._apply_transfer_unlocked(
            mode=ExecutionMode.PAPER,
            transfer_type=TransferType.DEPOSIT,
            amount_usdt=Decimal("400"),
            source=TransferSource.BINANCE_SYNC,
            exchange_tran_id="d1",
        )
        st = await orch.get_capital_status()
        assert st["principal_usdt"] == 500.0
        assert st["nav"] == 1.2

        # Drawdown -15% then deposit +200 keeps exact 15% drawdown
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("-78"))
        await orch._apply_transfer_unlocked(
            mode=ExecutionMode.PAPER,
            transfer_type=TransferType.DEPOSIT,
            amount_usdt=Decimal("200"),
            source=TransferSource.BINANCE_SYNC,
            exchange_tran_id="d2",
        )
        acc = await orch.repo.get_capital_account(ExecutionMode.PAPER)
        dd_pct = ((acc.hwm_equity_usdt - Decimal("642")) / acc.hwm_equity_usdt) * Decimal("100")
        assert abs(dd_pct - Decimal("15")) < Decimal("0.01")

        # SIMPLE mode withdraws profit first
        await orch.reset_paper(Decimal("500"))
        await orch.repo.update_config(capital_mode=CapitalMode.SIMPLE)
        await _seed_closed_pnl(orch.repo, ExecutionMode.PAPER, Decimal("100"))
        tr1 = await orch._apply_transfer_unlocked(
            mode=ExecutionMode.PAPER,
            transfer_type=TransferType.WITHDRAW,
            amount_usdt=Decimal("80"),
            source=TransferSource.BINANCE_SYNC,
            exchange_tran_id="w1",
        )
        assert tr1.from_profit_usdt == Decimal("80")
        assert tr1.from_principal_usdt == Decimal("0")
        assert tr1.principal_after == Decimal("500")

        # 100% withdrawal to 0 followed by re-deposit does not divide by zero or lock out
        await orch.reset_paper(Decimal("200"))
        await orch.repo.update_config(capital_mode=CapitalMode.COMPOUND)
        tr_all = await orch._apply_transfer_unlocked(
            mode=ExecutionMode.PAPER,
            transfer_type=TransferType.WITHDRAW,
            amount_usdt=Decimal("200"),
            source=TransferSource.BINANCE_SYNC,
            exchange_tran_id="w_all",
        )
        assert tr_all.equity_after == Decimal("0")
        tr_redep = await orch._apply_transfer_unlocked(
            mode=ExecutionMode.PAPER,
            transfer_type=TransferType.DEPOSIT,
            amount_usdt=Decimal("150"),
            source=TransferSource.BINANCE_SYNC,
            exchange_tran_id="d_re",
        )
        assert tr_redep.equity_after == Decimal("150")
        assert tr_redep.principal_after == Decimal("150")
        st_re = await orch.get_capital_status()
        assert st_re["nav"] == 1.0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_pre_breach_sync_prevents_false_circuit_breaker_and_catches_real_loss(
    tmp_path: Path,
) -> None:
    mock_ccxt = _MockTransferCCXT(wallet=500.0, avail=500.0)
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        await orch.switch_mode(ExecutionMode.LIVE)
        await orch.repo.update_config(engine_state=EngineState.RUNNING)

        # User withdraws 300 USDT directly on Binance between 60s maintenance ticks (-60% raw drop)
        t_wd = int(time.time() * 1000) + 5_000
        mock_ccxt.wallet = 200.0
        mock_ccxt.avail = 200.0
        mock_ccxt.incomes.append(
            {
                "incomeType": "TRANSFER",
                "income": "-300.0",
                "asset": "USDT",
                "time": t_wd,
                "info": "UMFUTURE_MAIN",
                "tranId": "tr_big_wd",
            }
        )
        orch.live_broker._balance_cache = None

        await orch.check_and_enforce_drawdown()
        cfg1 = await orch.repo.get_config()
        assert cfg1.engine_state == EngineState.RUNNING
        acc1 = await orch.repo.get_capital_account(ExecutionMode.LIVE)
        assert acc1.principal_usdt == Decimal("200")
        assert acc1.hwm_equity_usdt == Decimal("200")

        # Now simulate a genuine trading loss (-40% from 200 => 120) with NO transfer income
        mock_ccxt.wallet = 120.0
        mock_ccxt.avail = 120.0
        orch.live_broker._balance_cache = None

        await orch.check_and_enforce_drawdown()
        cfg2 = await orch.repo.get_config()
        assert cfg2.engine_state == EngineState.HALTED_CIRCUIT_BREAKER
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_handle_wakeup_syncs_live_before_decision_without_deadlock(tmp_path: Path) -> None:
    mock_ccxt = _MockTransferCCXT(wallet=500.0, avail=500.0)
    db, orch = _make_orch(tmp_path, live_client=mock_ccxt)
    await db.connect()
    try:
        await orch.switch_mode(ExecutionMode.LIVE)
        await orch.repo.update_config(engine_state=EngineState.RUNNING)

        called_principal: list[Decimal] = []

        async def _fake_decision(event: WakeupEvent) -> dict[str, Any]:
            acc = await orch.repo.get_capital_account(ExecutionMode.LIVE)
            called_principal.append(acc.principal_usdt)
            return {"ok": True}

        orch.trader_agent.run_decision_cycle = _fake_decision  # type: ignore[method-assign]

        # User adds +200 USDT just before wakeup
        mock_ccxt.wallet = 700.0
        mock_ccxt.avail = 700.0
        mock_ccxt.incomes.append(
            {
                "incomeType": "INTERNAL_TRANSFER",
                "income": "200.0",
                "asset": "USDT",
                "time": int(time.time() * 1000) + 5_000,
                "info": "MAIN_TO_SUB",
                "tranId": "tr_pre_wake",
            }
        )
        orch.live_broker._balance_cache = None

        ev = WakeupEvent(
            priority=0,
            seq=1,
            trigger_type=TriggerType.MANUAL_WAKE,
            summary="test wakeup",
        )
        async with orch.scheduler.execution_lock():
            await orch._handle_wakeup(ev)

        assert called_principal == [Decimal("700")]
    finally:
        await db.close()


def test_manual_transfer_endpoints_removed_and_live_principal_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADE_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADE_AGENT_OFFLINE", "1")
    app = create_app()
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "strongpassword"}).status_code == 200

        # Manual endpoints are permanently removed (404, or 405 when matched by SPA GET catch-all)
        assert (
            client.post("/api/capital/transfer", json={"type": "DEPOSIT", "amount_usdt": 100}).status_code
            in (404, 405)
        )
        assert client.post("/api/capital/init-from-binance").status_code in (404, 405)

        # PAPER mode still allows setting initial principal before activity and via reset
        r1 = client.put("/api/config", json={"initial_principal_usdt": 100})
        assert r1.status_code == 200
        assert r1.json()["initial_principal_usdt"] == 100.0

        r_reset = client.post("/api/paper/reset", json={"principal_usdt": 250})
        assert r_reset.status_code == 200
        assert r_reset.json()["principal_usdt"] == 250.0

        # In LIVE mode, editing initial_principal_usdt manually is rejected
        orch = app.state.orchestrator
        asyncio.run(orch.repo.update_config(execution_mode=ExecutionMode.LIVE))
        r_live_bad = client.put("/api/config", json={"initial_principal_usdt": 500})
        assert r_live_bad.status_code == 400


@pytest.mark.asyncio
async def test_legacy_db_migration_adds_sync_floor_ms(tmp_path: Path) -> None:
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
            CREATE TABLE capital_accounts (
                mode TEXT PRIMARY KEY,
                principal_usdt REAL NOT NULL DEFAULT 250.0,
                withdrawn_profit_usdt REAL NOT NULL DEFAULT 0.0,
                nav_shares REAL NOT NULL DEFAULT 250.0,
                hwm_equity_usdt REAL NOT NULL DEFAULT 280.0,
                day_start_equity_usdt REAL NOT NULL DEFAULT 260.0,
                day_start_date_utc TEXT NOT NULL DEFAULT '2026-01-01',
                last_transfer_sync_ms INTEGER,
                updated_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
            );
            INSERT INTO capital_accounts (mode, last_transfer_sync_ms) VALUES ('LIVE', 1700000000000);
            """
        )
        await conn.commit()

    db = Database(db_path)
    await db.connect()
    try:
        repo = Repository(db)
        live_acc = await repo.get_capital_account(ExecutionMode.LIVE)
        assert live_acc.principal_usdt == Decimal("250")
        assert live_acc.last_transfer_sync_ms == 1700000000000
        assert live_acc.sync_floor_ms is None
    finally:
        await db.close()
