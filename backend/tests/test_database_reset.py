"""Tests for tiered database reset (LIVE_LEDGER, ALL_LEDGERS, FACTORY_RESET)."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import SecretBox
from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import (
    ExecutionMode,
    PositionStatus,
    ResetScope,
    Side,
    ThesisStatus,
    TransferSource,
    TransferType,
)
from app.domain.models import CapitalTransfer, Position, TPStage, TradeReflection, TradeThesis, utc_now_iso
from app.main import create_app
from app.orchestrator import TradingOrchestrator


async def _seed_mode_activity(
    repo: Repository,
    mode: ExecutionMode,
    *,
    symbol: str = "ETHUSDT",
    status: PositionStatus = PositionStatus.CLOSED,
) -> str:
    now = utc_now_iso()
    th_id = str(uuid.uuid4())
    pos_id = str(uuid.uuid4())
    await repo.upsert_thesis(
        TradeThesis(
            id=th_id,
            mode=mode,
            symbol=symbol,
            side=Side.LONG,
            status=ThesisStatus.ACTIVE if status == PositionStatus.OPEN else ThesisStatus.CLOSED,
            market_regime="TREND",
            htf_bias="BULL",
            entry_logic="seed trade",
            invalidation_price=Decimal("2900"),
            tp_stages=[TPStage(Decimal("3200"), Decimal("100"), status != PositionStatus.OPEN)],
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
            symbol=symbol,
            side=Side.LONG,
            status=status,
            leverage=5,
            margin_mode="ISOLATED",
            qty_open=Decimal("1"),
            qty_remaining=Decimal("1") if status == PositionStatus.OPEN else Decimal("0"),
            avg_entry_price=Decimal("3000"),
            avg_exit_price=None if status == PositionStatus.OPEN else Decimal("3050"),
            initial_stop_loss=Decimal("2900"),
            current_stop_loss=Decimal("2900"),
            liquidation_price=Decimal("2400"),
            margin_used_usdt=Decimal("600") if status == PositionStatus.OPEN else Decimal("0"),
            initial_risk_usdt=Decimal("100"),
            realized_pnl_usdt=Decimal("0") if status == PositionStatus.OPEN else Decimal("50"),
            unrealized_pnl_usdt=Decimal("0"),
            opened_at=now,
            closed_at=None if status == PositionStatus.OPEN else now,
        )
    )
    if status != PositionStatus.OPEN:
        await repo.upsert_reflection(
            TradeReflection(
                position_id=pos_id,
                mode=mode,
                symbol=symbol,
                regime_tag="TREND",
                outcome_tag="WIN_EXECUTED_WELL",
                realized_pnl_usdt=Decimal("50"),
                r_multiple=Decimal("0.5"),
                mae_pct=Decimal("-0.5"),
                mfe_pct=Decimal("2.0"),
                holding_minutes=60,
                what_worked="good",
                what_failed="none",
                actionable_rule="stay disciplined",
                created_at=now,
            )
        )
    await repo.insert_decision_log(
        mode=mode,
        role="CHIEF_TRADER",
        trigger_type="MANUAL_WAKE",
        trigger_summary=f"seed log {mode.value}",
        model_name="mock-model",
    )
    return pos_id


def test_database_reset_requires_confirm_and_blocks_open_live_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADE_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADE_AGENT_OFFLINE", "1")
    app = create_app()
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "strongpassword"}).status_code == 200
        # Missing/wrong confirm must return 400
        assert (
            client.post("/api/database/reset", json={"scope": "LIVE_LEDGER", "confirm": "NOPE"}).status_code
            == 400
        )

        # Seed an OPEN LIVE position
        orch = app.state.orchestrator
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(
                _seed_mode_activity(orch.repo, ExecutionMode.LIVE, symbol="SOLUSDT", status=PositionStatus.OPEN)
            )
        finally:
            loop.close()

        # Without override, reset must be blocked
        r_block = client.post(
            "/api/database/reset",
            json={"scope": "LIVE_LEDGER", "confirm": "RESET"},
        )
        assert r_block.status_code == 400
        assert "未平仓持仓" in r_block.json()["detail"]

        # With explicit override, reset succeeds
        r_ok = client.post(
            "/api/database/reset",
            json={
                "scope": "LIVE_LEDGER",
                "confirm": "RESET",
                "allow_open_live_positions": True,
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True


def test_live_ledger_reset_preserves_config_and_paper_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADE_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADE_AGENT_OFFLINE", "1")
    app = create_app()
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "strongpassword"}).status_code == 200
        client.put(
            "/api/config",
            json={
                "strategy_style": "CONSERVATIVE",
                "binance_env": "DEMO",
                "binance_api_key": "demo_key_123456",
                "binance_api_secret": "demo_sec_123456",
                "chief_llm": {"provider": "agy_cli", "model": "gemini-4-carbon-high", "base_url": "agy"},
            },
        )
        orch = app.state.orchestrator

        async def _seed_both() -> None:
            await _seed_mode_activity(orch.repo, ExecutionMode.PAPER, symbol="ETHUSDT")
            await _seed_mode_activity(orch.repo, ExecutionMode.LIVE, symbol="BTCUSDT")
            await orch.repo.insert_capital_transfer(
                CapitalTransfer(
                    id=str(uuid.uuid4()),
                    mode=ExecutionMode.PAPER,
                    transfer_type=TransferType.DEPOSIT,
                    source=TransferSource.MANUAL,
                    exchange_tran_id=None,
                    amount_usdt=Decimal("100"),
                    from_profit_usdt=Decimal("0"),
                    from_principal_usdt=Decimal("0"),
                    principal_before=Decimal("1000"),
                    principal_after=Decimal("1100"),
                    equity_before=Decimal("1000"),
                    equity_after=Decimal("1100"),
                    nav_before=Decimal("1"),
                    nav_after=Decimal("1"),
                    note="paper keep",
                )
            )
            live_acc = await orch.repo.get_capital_account(ExecutionMode.LIVE)
            live_acc.last_transfer_sync_ms = 1700000000000
            live_acc.sync_floor_ms = 1700000000000
            await orch.repo.upsert_capital_account(live_acc, mirror_to_config=False)

        asyncio.run(_seed_both())

        res = client.post(
            "/api/database/reset",
            json={"scope": "LIVE_LEDGER", "confirm": "RESET", "principal_usdt": 50},
        )
        assert res.status_code == 200
        assert res.json()["requires_setup"] is False
        assert res.json()["principal_usdt"] == 50.0

        async def _verify() -> None:
            live_pos, live_total = await orch.repo.list_closed_positions(ExecutionMode.LIVE)
            assert live_total == 0 and live_pos == []
            assert await orch.repo.list_reflections(ExecutionMode.LIVE) == []
            live_acc = await orch.repo.get_capital_account(ExecutionMode.LIVE)
            assert live_acc.principal_usdt == Decimal("50")
            assert live_acc.hwm_equity_usdt == Decimal("50")
            assert live_acc.nav_shares == Decimal("50")
            assert live_acc.last_transfer_sync_ms is None
            assert live_acc.sync_floor_ms is None

            # PAPER data is 100% preserved
            _, paper_total = await orch.repo.list_closed_positions(ExecutionMode.PAPER)
            assert paper_total == 1
            paper_dep, _ = await orch.repo.get_transfer_totals(ExecutionMode.PAPER)
            assert paper_dep == Decimal("100")

        asyncio.run(_verify())

        # Config & credentials preserved
        cfg = client.get("/api/config").json()
        assert cfg["strategy_style"] == "CONSERVATIVE"
        assert cfg["binance_env"] == "DEMO"
        assert cfg["has_binance_credentials"] is True
        assert cfg["llm_config"]["chief"]["provider"] == "agy_cli"


def test_all_ledgers_reset_clears_both_modes_and_preserves_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADE_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADE_AGENT_OFFLINE", "1")
    app = create_app()
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "strongpassword"}).status_code == 200
        client.put("/api/config", json={"strategy_style": "AGGRESSIVE", "binance_env": "MAINNET"})
        orch = app.state.orchestrator

        async def _seed_both() -> None:
            await _seed_mode_activity(orch.repo, ExecutionMode.PAPER, symbol="ETHUSDT")
            await _seed_mode_activity(orch.repo, ExecutionMode.LIVE, symbol="SOLUSDT")
            await orch.repo.insert_capital_transfer(
                CapitalTransfer(
                    id=str(uuid.uuid4()),
                    mode=ExecutionMode.PAPER,
                    transfer_type=TransferType.DEPOSIT,
                    source=TransferSource.MANUAL,
                    exchange_tran_id=None,
                    amount_usdt=Decimal("123"),
                    from_profit_usdt=Decimal("0"),
                    from_principal_usdt=Decimal("0"),
                    principal_before=Decimal("1000"),
                    principal_after=Decimal("1123"),
                    equity_before=Decimal("1000"),
                    equity_after=Decimal("1123"),
                    nav_before=Decimal("1"),
                    nav_after=Decimal("1"),
                    note="clear me",
                )
            )

        asyncio.run(_seed_both())

        res = client.post(
            "/api/database/reset",
            json={"scope": "ALL_LEDGERS", "confirm": "RESET"},
        )
        assert res.status_code == 200
        assert res.json()["requires_setup"] is False

        async def _verify() -> None:
            assert await orch.repo.has_ledger_activity(ExecutionMode.PAPER) is False
            assert await orch.repo.has_ledger_activity(ExecutionMode.LIVE) is False
            assert await orch.repo.list_reflections(ExecutionMode.PAPER) == []
            assert await orch.repo.list_reflections(ExecutionMode.LIVE) == []
            assert await orch.repo.list_decision_logs(ExecutionMode.PAPER) == ([], 0)
            assert await orch.repo.list_decision_logs(ExecutionMode.LIVE) == ([], 0)

        asyncio.run(_verify())
        cfg = client.get("/api/config").json()
        assert cfg["strategy_style"] == "AGGRESSIVE"
        assert cfg["has_ledger_activity"] is False
        assert client.get("/api/auth/status").json()["initialized"] is True


def test_factory_reset_wipes_everything_and_returns_to_first_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADE_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADE_AGENT_OFFLINE", "1")
    app = create_app()
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "oldpassword"}).status_code == 200
        client.put(
            "/api/config",
            json={
                "strategy_style": "CONSERVATIVE",
                "initial_principal_usdt": 150,
                "binance_api_key": "live_key_99999",
                "binance_api_secret": "live_sec_99999",
            },
        )
        orch = app.state.orchestrator
        asyncio.run(_seed_mode_activity(orch.repo, ExecutionMode.PAPER, symbol="ETHUSDT"))

        res = client.post(
            "/api/database/reset",
            json={"scope": "FACTORY_RESET", "confirm": "RESET"},
        )
        assert res.status_code == 200
        assert res.json()["requires_setup"] is True

        st = client.get("/api/auth/status").json()
        assert st["initialized"] is False
        assert st["authenticated"] is False

        # Re-setup brand-new password succeeds
        assert client.post("/api/auth/setup", json={"password": "newpassword1"}).status_code == 200
        cfg = client.get("/api/config").json()
        assert cfg["initial_principal_usdt"] == 1000.0
        assert cfg["execution_mode"] == "PAPER"
        assert cfg["strategy_style"] == "BALANCED"
        assert cfg["has_binance_credentials"] is False
        assert cfg["has_ledger_activity"] is False


@pytest.mark.asyncio
async def test_database_reset_drains_inflight_ai_task_before_wiping(tmp_path: Path) -> None:
    db = Database(tmp_path / "drain.db")
    box = SecretBox(data_dir=tmp_path)
    orch = TradingOrchestrator(db, box, offline=True)
    await db.connect()
    try:
        await _seed_mode_activity(orch.repo, ExecutionMode.PAPER, symbol="SOLUSDT")
        started = asyncio.Event()
        release = asyncio.Event()
        order_events: list[str] = []

        async def _fake_ai_decision() -> None:
            async with orch.scheduler.execution_lock():
                order_events.append("ai_started")
                started.set()
                await release.wait()
                order_events.append("ai_finished")

        ai_task = asyncio.create_task(_fake_ai_decision())
        await started.wait()

        reset_task = asyncio.create_task(
            orch.reset_database(ResetScope.ALL_LEDGERS)
        )
        await asyncio.sleep(0.05)
        assert not reset_task.done()

        release.set()
        await ai_task
        res = await reset_task
        order_events.append("reset_done")

        assert res["ok"] is True
        assert order_events == ["ai_started", "ai_finished", "reset_done"]
        assert await orch.repo.has_ledger_activity(ExecutionMode.PAPER) is False
    finally:
        await db.close()
