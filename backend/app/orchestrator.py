"""Central TradingOrchestrator tying perception, scheduler, agent, risk, brokers, and WebSockets."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from app.cognitive.llm_router import LLMRouter
from app.cognitive.prompts import HELPER_ANOMALY_RECON_SYSTEM_PROMPT, HELPER_NEWS_SYSTEM_PROMPT
from app.cognitive.reflection_worker import ReflectionWorker
from app.cognitive.trader_agent import TraderAgent
from app.config import SecretBox, is_offline_mode
from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import (
    AlertDirection,
    AlertStatus,
    BinanceEnv,
    DecisionRole,
    DrawdownStatus,
    EngineState,
    ExecutionMode,
    HazardLevel,
    OrderPurpose,
    ResetScope,
    ThesisStatus,
    TransferSource,
    TransferType,
    TriggerType,
)
from app.domain.models import (
    D,
    CapitalAccount,
    CapitalTransfer,
    EquitySnapshot,
    MacroHazardState,
    SystemConfig,
    utc_now_iso,
)
from app.domain.schemas import NewsHazardOutput
from app.execution.binance_live_broker import BinanceLiveBroker
from app.execution.broker import IBroker
from app.execution.ccxt_utils import normalize_proxy_url
from app.execution.paper_broker import PaperBroker
from app.execution.reconciler import StateReconciler
from app.perception.binance_ws import BinanceWebSocketHub, MarketDataCache
from app.perception.context_builder import ContextBuilder
from app.perception.derivatives_poller import DerivativesPoller
from app.perception.indicators import Candle
from app.perception.news_macro_worker import NewsMacroWorker
from app.risk.risk_engine import RiskEngine
from app.scheduler.wakeup_scheduler import WakeupEvent, WakeupScheduler

logger = logging.getLogger(__name__)

BroadcastFn = Callable[[str, dict[str, Any]], Awaitable[None]]


class TradingOrchestrator:
    """Manages lifecycle, state machine, background loops, and dual-mode execution."""

    def __init__(
        self,
        db: Database,
        secret_box: SecretBox,
        *,
        broadcast: BroadcastFn | None = None,
        offline: bool | None = None,
        live_broker_override: BinanceLiveBroker | None = None,
    ) -> None:
        self.db = db
        self.repo = Repository(db)
        self.secret_box = secret_box
        self.broadcast = broadcast
        self.offline = is_offline_mode() if offline is None else offline

        self.cache = MarketDataCache(["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        self.context_builder = ContextBuilder(self.cache)
        self.risk_engine = RiskEngine()
        self.llm_router = LLMRouter(secret_box)
        self.reflection_worker = ReflectionWorker(self.repo, self.llm_router)

        self.scheduler = WakeupScheduler(self._handle_wakeup)
        self.paper_broker = PaperBroker(
            self.repo, self.cache, on_fill_or_close=self._on_fill_or_close
        )
        self.live_broker = live_broker_override or BinanceLiveBroker(self.repo, secret_box)
        self.reconciler = StateReconciler(
            self.repo, self.cache, self.reflection_worker, on_event=self._on_fill_or_close
        )

        self.ws_hub = BinanceWebSocketHub(
            self.cache,
            on_mark_price=self._on_mark_price_tick,
            on_candle_close=self._on_candle_close,
            offline=self.offline,
        )
        self.deriv_poller = DerivativesPoller(self.cache, offline=self.offline)
        self.news_worker = NewsMacroWorker(
            summarize_fn=self._summarize_news,
            on_black_swan=self._on_black_swan,
            on_buffer_update=self._on_news_buffer_update,
            offline=self.offline,
            is_active_fn=self._is_engine_active_for_helper,
        )

        self.trader_agent = TraderAgent(
            repo=self.repo,
            cache=self.cache,
            context_builder=self.context_builder,
            llm_router=self.llm_router,
            risk_engine=self.risk_engine,
            reflection_worker=self.reflection_worker,
            get_broker=self.current_broker_sync,
            get_macro_state=lambda: self.news_worker.state,
            broadcast=self._emit,
        )

        self._active_mode = ExecutionMode.PAPER
        self._bg_task: asyncio.Task[None] | None = None
        self._stop_bg = asyncio.Event()
        self._last_snapshot_at: float = 0.0
        self._last_reconcile_at: float = 0.0
        self._last_anomaly_recon_mono: float = 0.0
        self._anomaly_recon_cooldown_sec: float = 1800.0
        self._last_prune_date: str = ""
        self._bg_reflection_tasks: set[asyncio.Task[Any]] = set()

    def _spawn_reflection(self, pos: Any) -> asyncio.Task[Any]:
        async def _run() -> None:
            try:
                await self.reflection_worker.reflect_closed_position(pos)
            except Exception as exc:
                logger.warning("Background reflection failed for %s: %s", pos.id, exc)

        task = asyncio.create_task(_run(), name=f"reflect-{pos.id[:8]}")
        self._bg_reflection_tasks.add(task)
        task.add_done_callback(self._bg_reflection_tasks.discard)
        return task

    def current_broker_sync(self) -> IBroker:
        if self._active_mode == ExecutionMode.LIVE:
            return self.live_broker
        return self.paper_broker

    async def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.broadcast is not None:
            try:
                await self.broadcast(event_type, payload)
            except Exception:
                pass

    def _sync_proxy_and_env_fields(self, cfg: SystemConfig) -> tuple[BinanceEnv, str | None]:
        raw_proxy = self.secret_box.decrypt(cfg.proxy_url_enc) if cfg.proxy_url_enc else None
        norm_proxy = normalize_proxy_url(raw_proxy) if raw_proxy else None
        return cfg.binance_env, norm_proxy

    async def apply_network_config(self) -> None:
        cfg = await self.repo.get_config()
        b_env, norm_proxy = self._sync_proxy_and_env_fields(cfg)
        await self.deriv_poller.reconfigure(b_env, norm_proxy)
        await self.ws_hub.reconfigure(b_env, norm_proxy)

    async def startup(self) -> None:
        cfg = await self.repo.get_config()
        self._active_mode = cfg.execution_mode
        b_env, norm_proxy = self._sync_proxy_and_env_fields(cfg)
        self.ws_hub.binance_env = b_env
        self.ws_hub.proxy_url = norm_proxy
        self.deriv_poller.binance_env = b_env
        self.deriv_poller.proxy_url = norm_proxy
        for sym in cfg.whitelist_symbols:
            self.cache.ensure_symbol(sym)
        await self.paper_broker.initialize(cfg.whitelist_symbols)

        # Warm kline/mark-price cache before running startup reconciliation or maintenance
        if not self.offline:
            try:
                await asyncio.wait_for(self.ws_hub.backfill_klines(), timeout=12.0)
            except Exception as exc:
                logger.warning("Startup kline warmup failed (fail-open): %s", exc)

        # Recover expired cooldowns & stuck RECONCILING state after crash/restart
        if cfg.engine_state == EngineState.COOLDOWN_DAILY_LOSS and cfg.cooldown_until:
            if datetime.now(timezone.utc).isoformat() >= cfg.cooldown_until:
                cfg = await self.repo.update_config(
                    engine_state=EngineState.RUNNING, cooldown_until=None
                )

        needs_live_init = (
            cfg.execution_mode == ExecutionMode.LIVE
            and cfg.engine_state
            in (
                EngineState.RECONCILING,
                EngineState.RUNNING,
                EngineState.PAUSED_NO_NEW_ENTRIES,
                EngineState.COOLDOWN_DAILY_LOSS,
            )
            and (not self.offline or getattr(self.live_broker, "_injected_client", False))
        )
        if cfg.engine_state == EngineState.RECONCILING:
            try:
                if needs_live_init:
                    await self.live_broker.initialize(cfg.whitelist_symbols)
                    notes = await self.reconciler.reconcile_live(self.live_broker)
                    for note in notes:
                        await self._emit("alert", {"level": "WARNING", "message": note})
                    await self.sync_live_transfers(raise_on_error=False)
                cfg = await self.repo.update_config(
                    engine_state=EngineState.RUNNING, cooldown_until=None
                )
            except Exception as exc:
                logger.warning("Startup RECONCILING recovery degraded to paused: %s", exc)
                cfg = await self.repo.update_config(engine_state=EngineState.PAUSED_NO_NEW_ENTRIES)
        elif needs_live_init:
            try:
                await self.live_broker.initialize(cfg.whitelist_symbols)
                notes = await self.reconciler.reconcile_live(self.live_broker)
                for note in notes:
                    await self._emit("alert", {"level": "WARNING", "message": note})
                await self.sync_live_transfers(raise_on_error=False)
            except Exception as exc:
                logger.warning("Startup LIVE init/reconcile failed: %s", exc)
                if cfg.engine_state == EngineState.RUNNING:
                    cfg = await self.repo.update_config(
                        engine_state=EngineState.PAUSED_NO_NEW_ENTRIES
                    )

        # Backfill any reflections interrupted by a crash/stop
        try:
            unreflected = await self.repo.list_unreflected_closed_positions(limit=20)
            for pos in unreflected:
                self._spawn_reflection(pos)
        except Exception as exc:
            logger.warning("Startup reflection backfill scan failed: %s", exc)

        # Prevent _maintenance_loop from firing immediately at t=0s before warm state settles
        now_mono = time.monotonic()
        self._last_snapshot_at = now_mono
        self._last_reconcile_at = now_mono

        await self.ws_hub.start()
        await self.deriv_poller.start()
        await self.news_worker.start()
        self.scheduler.start()
        self._stop_bg.clear()
        self._bg_task = asyncio.create_task(self._maintenance_loop(), name="orchestrator-maint")
        # Record initial snapshot if none exists for active mode
        snaps = await self.repo.get_equity_history(cfg.execution_mode, limit=1)
        if not snaps:
            await self.record_equity_snapshot()

    async def _drain_inflight_tasks(self) -> None:
        """Block indefinitely until all active AI inference, reflection, and LLM requests finish."""
        await self.scheduler.wait_current_in_flight()
        while self._bg_reflection_tasks:
            pending = list(self._bg_reflection_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
        await self.llm_router.wait_until_idle()

    async def shutdown(self) -> None:
        self._stop_bg.set()
        await self.ws_hub.stop()
        if self._bg_task is not None:
            await self._bg_task
            self._bg_task = None
        await self.scheduler.stop()
        await self.news_worker.stop()
        await self.deriv_poller.stop()
        while self._bg_reflection_tasks:
            pending = list(self._bg_reflection_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
        await self.llm_router.wait_until_idle()
        await self.live_broker.close()

    # ── Lifecycle Controls ───────────────────────────────────────────────────

    async def start_engine(self) -> dict[str, Any]:
        cfg = await self.repo.get_config()
        self._active_mode = cfg.execution_mode
        if cfg.engine_state == EngineState.HALTED_CIRCUIT_BREAKER:
            raise RuntimeError("系统处于回撤熔断锁定状态，请先确认风险并手动解除熔断")

        await self.repo.update_config(engine_state=EngineState.RECONCILING)
        notes: list[str] = []
        try:
            if cfg.execution_mode == ExecutionMode.LIVE:
                await self.live_broker.initialize(cfg.whitelist_symbols)
                notes = await self.reconciler.reconcile_live(self.live_broker)
                await self.sync_live_transfers(raise_on_error=False)
            else:
                await self.paper_broker.initialize(cfg.whitelist_symbols)
            cfg = await self.repo.update_config(engine_state=EngineState.RUNNING, cooldown_until=None)
        except Exception as exc:
            await self.repo.update_config(engine_state=EngineState.PAUSED_NO_NEW_ENTRIES)
            raise RuntimeError(f"对账或初始化失败，已降级为暂停开新仓: {exc}") from exc

        await self._emit("engine_state", {"state": cfg.engine_state.value, "mode": cfg.execution_mode.value})
        self.news_worker.wake_poll()
        return {"state": cfg.engine_state.value, "notes": notes}

    async def pause_engine(self) -> dict[str, Any]:
        cfg = await self.repo.update_config(engine_state=EngineState.PAUSED_NO_NEW_ENTRIES)
        await self._emit("engine_state", {"state": cfg.engine_state.value, "mode": cfg.execution_mode.value})
        return {"state": cfg.engine_state.value}

    async def stop_engine(self) -> dict[str, Any]:
        cfg = await self.repo.update_config(engine_state=EngineState.STOPPED)
        await self._drain_inflight_tasks()
        await self._emit("engine_state", {"state": cfg.engine_state.value, "mode": cfg.execution_mode.value})
        return {"state": cfg.engine_state.value}

    async def kill_switch(self, reason: str = "USER_KILL_SWITCH") -> dict[str, Any]:
        cfg = await self.repo.get_config()
        self._active_mode = cfg.execution_mode
        broker = self.current_broker_sync()
        closed = await broker.emergency_close_all(reason)
        for o in closed:
            if o.position_id:
                pos = await self.repo.get_position(o.position_id)
                if pos and pos.status.value != "OPEN":
                    await self.reflection_worker.reflect_closed_position(pos)
        cfg = await self.repo.update_config(engine_state=EngineState.STOPPED)
        await self.record_equity_snapshot()
        await self._emit("engine_state", {"state": cfg.engine_state.value, "mode": cfg.execution_mode.value})
        return {"state": cfg.engine_state.value, "closed_orders": len(closed)}

    async def reset_circuit_breaker(self) -> dict[str, Any]:
        cfg = await self.repo.get_config()
        broker = self.current_broker_sync()
        bal = await broker.get_account_balance()
        acc = await self.repo.get_capital_account(cfg.execution_mode)
        eq = self.risk_engine.compute_equity_state(
            acc.principal_usdt,
            bal.realized_pnl,
            bal.unrealized_pnl,
            cfg.capital_mode,
            withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
        )
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        acc.hwm_equity_usdt = eq.active_equity_usdt
        acc.day_start_equity_usdt = eq.active_equity_usdt
        acc.day_start_date_utc = today
        await self.repo.upsert_capital_account(acc, mirror_to_config=True)
        cfg = await self.repo.update_config(
            engine_state=EngineState.PAUSED_NO_NEW_ENTRIES,
            cooldown_until=None,
        )
        await self._emit("engine_state", {"state": cfg.engine_state.value, "mode": cfg.execution_mode.value})
        return {"state": cfg.engine_state.value, "reset_equity": float(eq.active_equity_usdt)}

    async def switch_mode(self, target_mode: ExecutionMode) -> dict[str, Any]:
        cfg = await self.repo.get_config()
        if cfg.engine_state == EngineState.RUNNING:
            await self.repo.update_config(engine_state=EngineState.STOPPED)
        await self._drain_inflight_tasks()
        self._active_mode = target_mode
        if target_mode == ExecutionMode.LIVE:
            await self.live_broker.initialize(cfg.whitelist_symbols)
        else:
            await self.paper_broker.initialize(cfg.whitelist_symbols)
        cfg = await self.repo.update_config(
            execution_mode=target_mode,
            engine_state=EngineState.STOPPED,
        )
        if target_mode == ExecutionMode.LIVE and self._has_live_exchange_access(cfg):
            await self.sync_live_transfers(raise_on_error=False)
        target_acc = await self.repo.get_capital_account(target_mode)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if target_acc.day_start_date_utc != today:
            bal = await self.current_broker_sync().get_account_balance()
            eq = self.risk_engine.compute_equity_state(
                target_acc.principal_usdt,
                bal.realized_pnl,
                bal.unrealized_pnl,
                cfg.capital_mode,
                withdrawn_profit_usdt=target_acc.withdrawn_profit_usdt,
            )
            target_acc.day_start_equity_usdt = eq.active_equity_usdt
            target_acc.day_start_date_utc = today
        cfg = await self.repo.update_config(
            execution_mode=target_mode,
            engine_state=EngineState.STOPPED,
            initial_principal_usdt=target_acc.principal_usdt,
            hwm_equity_usdt=target_acc.hwm_equity_usdt,
            day_start_equity_usdt=target_acc.day_start_equity_usdt,
            day_start_date_utc=target_acc.day_start_date_utc,
        )
        await self.repo.upsert_capital_account(target_acc, mirror_to_config=False)
        await self.record_equity_snapshot()
        await self._emit("engine_state", {"state": cfg.engine_state.value, "mode": cfg.execution_mode.value})
        return {"mode": target_mode.value, "state": cfg.engine_state.value}

    async def reset_paper(self, new_principal: Decimal | None = None) -> dict[str, Any]:
        await self.repo.reset_paper_data()
        cfg = await self.repo.get_config()
        paper_acc_old = await self.repo.get_capital_account(ExecutionMode.PAPER)
        p0 = D(new_principal) if new_principal is not None else paper_acc_old.principal_usdt
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        fresh_paper = CapitalAccount(
            mode=ExecutionMode.PAPER,
            principal_usdt=p0,
            withdrawn_profit_usdt=Decimal("0"),
            nav_shares=p0,
            hwm_equity_usdt=p0,
            day_start_equity_usdt=p0,
            day_start_date_utc=today,
            last_transfer_sync_ms=None,
            sync_floor_ms=None,
        )
        await self.repo.upsert_capital_account(
            fresh_paper, mirror_to_config=(cfg.execution_mode == ExecutionMode.PAPER)
        )
        if cfg.execution_mode == ExecutionMode.PAPER:
            await self.repo.update_config(
                cooldown_until=None,
                engine_state=EngineState.STOPPED,
            )
            await self.record_equity_snapshot()
        return {"ok": True, "principal_usdt": float(p0)}

    async def reset_database(
        self,
        scope: ResetScope,
        *,
        new_principal: Decimal | None = None,
        allow_open_live_positions: bool = False,
    ) -> dict[str, Any]:
        """Tiered database reset with graceful drain and live open-position guard."""
        if new_principal is not None and D(new_principal) <= Decimal("0"):
            raise ValueError("重置后的初始本金必须大于 0")

        live_open = await self.repo.list_open_positions(ExecutionMode.LIVE)
        if live_open and not allow_open_live_positions:
            syms = ", ".join(p.symbol for p in live_open)
            raise ValueError(
                f"检测到实盘存在 {len(live_open)} 笔未平仓持仓（{syms}），"
                "请先平仓后再重置，或勾选强制忽略本地持仓记录"
            )

        await self.repo.update_config(engine_state=EngineState.STOPPED, cooldown_until=None)
        await self._drain_inflight_tasks()

        async with self.scheduler.execution_lock():
            cfg = await self.repo.get_config()
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

            if scope == ResetScope.LIVE_LEDGER:
                live_old = await self.repo.get_capital_account(ExecutionMode.LIVE)
                p_live = D(new_principal) if new_principal is not None else live_old.principal_usdt
                await self.repo.reset_mode_ledger(ExecutionMode.LIVE)
                fresh_live = CapitalAccount(
                    mode=ExecutionMode.LIVE,
                    principal_usdt=p_live,
                    withdrawn_profit_usdt=Decimal("0"),
                    nav_shares=p_live,
                    hwm_equity_usdt=p_live,
                    day_start_equity_usdt=p_live,
                    day_start_date_utc=today,
                    last_transfer_sync_ms=None,
                    sync_floor_ms=None,
                )
                await self.repo.upsert_capital_account(
                    fresh_live, mirror_to_config=(cfg.execution_mode == ExecutionMode.LIVE)
                )
                self.live_broker._balance_cache = None
                await self.db.compact()
                if cfg.execution_mode == ExecutionMode.LIVE:
                    try:
                        await self.record_equity_snapshot()
                    except Exception as exc:
                        logger.warning("Post-reset LIVE snapshot skipped: %s", exc)
                await self._emit("engine_state", {"state": "STOPPED", "mode": cfg.execution_mode.value})
                return {
                    "ok": True,
                    "scope": scope.value,
                    "requires_setup": False,
                    "principal_usdt": float(p_live),
                }

            if scope == ResetScope.ALL_LEDGERS:
                paper_old = await self.repo.get_capital_account(ExecutionMode.PAPER)
                live_old = await self.repo.get_capital_account(ExecutionMode.LIVE)
                p_paper = D(new_principal) if new_principal is not None else paper_old.principal_usdt
                p_live = D(new_principal) if new_principal is not None else live_old.principal_usdt
                await self.repo.reset_all_ledgers()
                fresh_paper = CapitalAccount(
                    mode=ExecutionMode.PAPER,
                    principal_usdt=p_paper,
                    withdrawn_profit_usdt=Decimal("0"),
                    nav_shares=p_paper,
                    hwm_equity_usdt=p_paper,
                    day_start_equity_usdt=p_paper,
                    day_start_date_utc=today,
                    last_transfer_sync_ms=None,
                    sync_floor_ms=None,
                )
                fresh_live = CapitalAccount(
                    mode=ExecutionMode.LIVE,
                    principal_usdt=p_live,
                    withdrawn_profit_usdt=Decimal("0"),
                    nav_shares=p_live,
                    hwm_equity_usdt=p_live,
                    day_start_equity_usdt=p_live,
                    day_start_date_utc=today,
                    last_transfer_sync_ms=None,
                    sync_floor_ms=None,
                )
                await self.repo.upsert_capital_account(
                    fresh_paper, mirror_to_config=(cfg.execution_mode == ExecutionMode.PAPER)
                )
                await self.repo.upsert_capital_account(
                    fresh_live, mirror_to_config=(cfg.execution_mode == ExecutionMode.LIVE)
                )
                self.paper_broker._pending_entry_meta.clear()
                self.paper_broker._last_funding_slot = None
                self.live_broker._balance_cache = None
                await self.db.compact()
                try:
                    await self.record_equity_snapshot()
                except Exception as exc:
                    logger.warning("Post-reset snapshot skipped: %s", exc)
                await self._emit("engine_state", {"state": "STOPPED", "mode": cfg.execution_mode.value})
                return {
                    "ok": True,
                    "scope": scope.value,
                    "requires_setup": False,
                }

            if scope == ResetScope.FACTORY_RESET:
                await self.live_broker.close()
                self.paper_broker._pending_entry_meta.clear()
                self.paper_broker._last_funding_slot = None
                self._active_mode = ExecutionMode.PAPER
                await self.repo.factory_reset_database()
                await self.db.compact()
                await self.apply_network_config()
                try:
                    await self.record_equity_snapshot()
                except Exception as exc:
                    logger.warning("Post-factory-reset snapshot skipped: %s", exc)
                await self._emit("engine_state", {"state": "STOPPED", "mode": ExecutionMode.PAPER.value})
                return {
                    "ok": True,
                    "scope": scope.value,
                    "requires_setup": True,
                }

            raise ValueError(f"不支持的重置范围: {scope}")

    # ── Capital Transfers & Binance Sync ─────────────────────────────────────

    def _has_live_exchange_access(self, cfg: SystemConfig) -> bool:
        if getattr(self.live_broker, "_injected_client", False):
            return True
        return (
            not self.offline
            and bool(cfg.binance_api_key_enc)
            and bool(cfg.binance_api_secret_enc)
        )

    async def get_capital_status(self, *, refresh_exchange: bool = True) -> dict[str, Any]:
        cfg = await self.repo.get_config()
        mode = cfg.execution_mode
        acc = await self.repo.get_capital_account(mode)
        if (
            mode == ExecutionMode.LIVE
            and acc.last_transfer_sync_ms is None
            and self._has_live_exchange_access(cfg)
            and not self.scheduler.execution_lock().locked()
        ):
            await self.sync_live_transfers(raise_on_error=False)
            acc = await self.repo.get_capital_account(mode)

        if mode == ExecutionMode.LIVE and refresh_exchange and self._has_live_exchange_access(cfg):
            self.live_broker._balance_cache = None

        broker = self.current_broker_sync()
        bal = await broker.get_account_balance()
        ex_wallet = bal.exchange_wallet_balance
        ex_avail = bal.available_balance if ex_wallet is not None else None

        eq = self.risk_engine.compute_equity_state(
            acc.principal_usdt,
            bal.realized_pnl,
            bal.unrealized_pnl,
            cfg.capital_mode,
            withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
        )
        nav = self.risk_engine.compute_nav(eq.equity_total_usdt, acc.nav_shares)
        twr_pct = (nav - Decimal("1")) * Decimal("100")
        total_dep, total_wd = await self.repo.get_transfer_totals(mode)
        has_act = await self.repo.has_ledger_activity(mode)
        return {
            "mode": mode.value,
            "capital_mode": cfg.capital_mode.value,
            "principal_usdt": round(float(eq.principal_usdt), 2),
            "withdrawn_profit_usdt": round(float(acc.withdrawn_profit_usdt), 2),
            "locked_profit_usdt": round(float(eq.locked_profit_usdt), 2),
            "realized_pnl_usdt": round(float(eq.realized_pnl_usdt), 2),
            "unrealized_pnl_usdt": round(float(eq.unrealized_pnl_usdt), 2),
            "equity_total_usdt": round(float(eq.equity_total_usdt), 2),
            "active_equity_usdt": round(float(eq.active_equity_usdt), 2),
            "sizing_base_usdt": round(float(eq.sizing_base_usdt), 2),
            "nav": round(float(nav), 4),
            "twr_return_pct": round(float(twr_pct), 2),
            "total_deposited_usdt": round(float(total_dep), 2),
            "total_withdrawn_usdt": round(float(total_wd), 2),
            "net_contributed_usdt": round(float(eq.principal_usdt - acc.withdrawn_profit_usdt), 2),
            "used_margin_usdt": round(float(bal.used_margin), 2),
            "has_ledger_activity": has_act,
            "exchange_wallet_balance_usdt": (
                round(float(ex_wallet), 2) if ex_wallet is not None else None
            ),
            "exchange_available_balance_usdt": (
                round(float(ex_avail), 2) if ex_avail is not None else None
            ),
            "last_transfer_sync_ms": acc.last_transfer_sync_ms if mode == ExecutionMode.LIVE else None,
            "sync_floor_ms": acc.sync_floor_ms if mode == ExecutionMode.LIVE else None,
        }

    async def _apply_transfer_unlocked(
        self,
        *,
        mode: ExecutionMode,
        transfer_type: TransferType,
        amount_usdt: Decimal,
        source: TransferSource,
        exchange_tran_id: str | None = None,
        note: str = "",
        created_at: str | None = None,
        realized_pnl_override: Decimal | None = None,
        unrealized_pnl_override: Decimal | None = None,
        record_snapshot: bool = True,
    ) -> CapitalTransfer:
        amt = D(amount_usdt)
        if amt <= Decimal("0"):
            raise ValueError("划转金额必须大于 0")
        if exchange_tran_id and await self.repo.has_transfer_by_exchange_id(mode, exchange_tran_id):
            raise ValueError(f"重复的币安划转流水 ID: {exchange_tran_id}")

        cfg = await self.repo.get_config()
        acc = await self.repo.get_capital_account(mode)
        realized_db, unrealized_db, _, _ = await self.repo.get_aggregate_pnl(mode)
        realized = realized_pnl_override if realized_pnl_override is not None else realized_db
        unrealized = unrealized_pnl_override if unrealized_pnl_override is not None else unrealized_db
        open_positions = await self.repo.list_open_positions(mode)
        used_margin = sum((p.margin_used_usdt for p in open_positions), Decimal("0"))

        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        res = self.risk_engine.apply_transfer_accounting(
            transfer_type=transfer_type,
            amount_usdt=amt,
            principal_usdt=acc.principal_usdt,
            withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
            realized_pnl_usdt=realized,
            unrealized_pnl_usdt=unrealized,
            capital_mode=cfg.capital_mode,
            nav_shares=acc.nav_shares,
            hwm_equity_usdt=acc.hwm_equity_usdt,
            day_start_equity_usdt=acc.day_start_equity_usdt,
            day_start_date_utc=acc.day_start_date_utc,
            today_utc=today_utc,
        )

        if transfer_type == TransferType.WITHDRAW and D(res["equity_after"]) < used_margin:
            await self._emit(
                "alert",
                {
                    "level": "WARNING",
                    "message": (
                        f"币安已同步出金 {amt:.2f} USDT，出金后总权益 {D(res['equity_after']):.2f} USDT "
                        f"低于当前持仓保证金 {used_margin:.2f} USDT，请注意核查保证金安全！"
                    ),
                },
            )

        acc.principal_usdt = D(res["principal_after"])
        acc.withdrawn_profit_usdt = D(res["withdrawn_profit_after"])
        acc.nav_shares = D(res["nav_shares_after"])
        acc.hwm_equity_usdt = D(res["hwm_after"])
        acc.day_start_equity_usdt = D(res["day_start_after"])
        acc.day_start_date_utc = str(res["day_start_date_utc"])
        await self.repo.upsert_capital_account(acc, mirror_to_config=(cfg.execution_mode == mode))

        transfer = CapitalTransfer(
            id=str(uuid.uuid4()),
            mode=mode,
            transfer_type=transfer_type,
            source=source,
            exchange_tran_id=exchange_tran_id,
            amount_usdt=amt,
            from_profit_usdt=D(res["from_profit"]),
            from_principal_usdt=D(res["from_principal"]),
            principal_before=D(res["principal_before"]),
            principal_after=D(res["principal_after"]),
            equity_before=D(res["equity_before"]),
            equity_after=D(res["equity_after"]),
            nav_before=D(res["nav_before"]),
            nav_after=D(res["nav_after"]),
            note=(note or "").strip()[:200],
            created_at=created_at or utc_now_iso(),
        )
        await self.repo.insert_capital_transfer(transfer)

        if mode == ExecutionMode.LIVE:
            self.live_broker._balance_cache = None

        if record_snapshot and cfg.execution_mode == mode:
            try:
                await self.record_equity_snapshot()
            except Exception as exc:
                logger.warning("Post-transfer equity snapshot failed: %s", exc)

        await self._emit(
            "capital_transfer",
            {
                "id": transfer.id,
                "mode": transfer.mode.value,
                "type": transfer.transfer_type.value,
                "source": transfer.source.value,
                "amount_usdt": round(float(transfer.amount_usdt), 2),
                "principal_after": round(float(transfer.principal_after), 2),
                "equity_after": round(float(transfer.equity_after), 2),
                "nav_after": round(float(transfer.nav_after), 4),
            },
        )
        return transfer

    async def _sync_live_transfers_unlocked(self, *, raise_on_error: bool = False) -> dict[str, Any]:
        cfg = await self.repo.get_config()
        if cfg.execution_mode != ExecutionMode.LIVE:
            return {"synced": 0, "items": []}
        if not self._has_live_exchange_access(cfg):
            if raise_on_error:
                raise RuntimeError("实盘模式未配置币安 API Key / Secret 或处于离线模式")
            return {"synced": 0, "items": []}

        try:
            acc = await self.repo.get_capital_account(ExecutionMode.LIVE)
            ex_avail, ex_wallet, ex_unrealized = await self.live_broker.fetch_exchange_usdt_snapshot(
                force_refresh=True
            )
            now_ms = await self.live_broker.get_server_time_ms()
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

            # Branch 1: Not yet bootstrapped / anchored
            if acc.last_transfer_sync_ms is None:
                has_act = await self.repo.has_ledger_activity(ExecutionMode.LIVE)
                recent_rows: list[dict[str, Any]] = []
                try:
                    recent_rows = await self.live_broker.fetch_transfer_incomes(
                        since_ms=max(0, now_ms - 300_000)
                    )
                except Exception as exc:
                    logger.debug("Initial recent transfer probe skipped: %s", exc)
                floor_ms = max([now_ms] + [int(r["time_ms"]) for r in recent_rows])

                if not has_act:
                    if ex_wallet <= Decimal("0"):
                        acc.principal_usdt = Decimal("0")
                        acc.withdrawn_profit_usdt = Decimal("0")
                        acc.nav_shares = Decimal("0")
                        acc.hwm_equity_usdt = Decimal("0")
                        acc.day_start_equity_usdt = Decimal("0")
                        acc.day_start_date_utc = today
                        acc.last_transfer_sync_ms = None
                        acc.sync_floor_ms = None
                        await self.repo.upsert_capital_account(acc, mirror_to_config=True)
                        return {
                            "synced": 0,
                            "bootstrapped": False,
                            "waiting_for_funds": True,
                            "principal_usdt": 0.0,
                            "exchange_wallet_balance_usdt": 0.0,
                            "items": [],
                        }
                    boot_acc = CapitalAccount(
                        mode=ExecutionMode.LIVE,
                        principal_usdt=ex_wallet,
                        withdrawn_profit_usdt=Decimal("0"),
                        nav_shares=ex_wallet,
                        hwm_equity_usdt=ex_wallet,
                        day_start_equity_usdt=ex_wallet,
                        day_start_date_utc=today,
                        last_transfer_sync_ms=floor_ms,
                        sync_floor_ms=floor_ms,
                    )
                    await self.repo.upsert_capital_account(boot_acc, mirror_to_config=True)
                    try:
                        await self.record_equity_snapshot()
                    except Exception as exc:
                        logger.warning("Post-bootstrap snapshot failed: %s", exc)
                    await self._emit(
                        "alert",
                        {
                            "level": "INFO",
                            "message": f"已自动按币安合约账户余额初始化实盘资金：{ex_wallet:.2f} USDT",
                        },
                    )
                    return {
                        "synced": 0,
                        "bootstrapped": True,
                        "principal_usdt": round(float(ex_wallet), 2),
                        "exchange_wallet_balance_usdt": round(float(ex_wallet), 2),
                        "exchange_available_balance_usdt": round(float(ex_avail), 2),
                        "items": [],
                    }

                # Existing ledger without watermark: anchor safely without replaying old history
                acc.sync_floor_ms = floor_ms
                acc.last_transfer_sync_ms = floor_ms
                await self.repo.upsert_capital_account(acc, mirror_to_config=False)
                return {
                    "synced": 0,
                    "anchored": True,
                    "exchange_wallet_balance_usdt": round(float(ex_wallet), 2),
                    "items": [],
                }

            # Branch 2: Incremental multi-type transfer sync
            floor_ms = int(acc.sync_floor_ms or 0)
            since_ms = max(floor_ms, int(acc.last_transfer_sync_ms) - 60_000)
            incomes = await self.live_broker.fetch_transfer_incomes(since_ms=since_ms)
            max_seen_ms = max([int(acc.last_transfer_sync_ms)] + [int(r["time_ms"]) for r in incomes])

            new_rows: list[dict[str, Any]] = []
            for row in incomes:
                tran_id = str(row["tran_id"])
                time_ms = int(row["time_ms"])
                if floor_ms > 0 and time_ms <= floor_ms:
                    continue
                if await self.repo.has_transfer_by_exchange_id(ExecutionMode.LIVE, tran_id):
                    continue
                new_rows.append(row)

            synced_items: list[dict[str, Any]] = []
            if new_rows:
                net_new = sum((D(r["amount"]) for r in new_rows), Decimal("0"))
                wallet_before_batch = ex_wallet - net_new
                true_realized_before = (
                    wallet_before_batch - acc.principal_usdt + acc.withdrawn_profit_usdt
                )
                _, unrealized_db, _, _ = await self.repo.get_aggregate_pnl(ExecutionMode.LIVE)
                eff_unrealized = ex_unrealized if ex_unrealized is not None else unrealized_db

                for row in new_rows:
                    tran_id = str(row["tran_id"])
                    time_ms = int(row["time_ms"])
                    amt_signed = D(row["amount"])
                    t_type = (
                        TransferType.DEPOSIT if amt_signed > Decimal("0") else TransferType.WITHDRAW
                    )
                    created_iso = (
                        datetime.fromtimestamp(time_ms / 1000.0, tz=timezone.utc).isoformat()
                        if time_ms > 0
                        else utc_now_iso()
                    )
                    inc_type = str(row.get("income_type") or "TRANSFER")
                    inc_info = str(row.get("info") or inc_type)
                    tr = await self._apply_transfer_unlocked(
                        mode=ExecutionMode.LIVE,
                        transfer_type=t_type,
                        amount_usdt=abs(amt_signed),
                        source=TransferSource.BINANCE_SYNC,
                        exchange_tran_id=tran_id,
                        note=f"Binance auto-sync ({inc_type}: {inc_info})",
                        created_at=created_iso,
                        realized_pnl_override=true_realized_before,
                        unrealized_pnl_override=eff_unrealized,
                        record_snapshot=False,
                    )
                    synced_items.append(
                        {
                            "id": tr.id,
                            "type": tr.transfer_type.value,
                            "amount_usdt": round(float(tr.amount_usdt), 2),
                            "tran_id": tran_id,
                            "income_type": inc_type,
                        }
                    )

                self.live_broker._balance_cache = None
                try:
                    await self.record_equity_snapshot()
                except Exception as exc:
                    logger.warning("Post-sync equity snapshot failed: %s", exc)

            safe_advance_ms = max(int(acc.last_transfer_sync_ms), max_seen_ms, now_ms - 120_000, floor_ms)
            if safe_advance_ms > int(acc.last_transfer_sync_ms):
                # Reload updated account so we never clobber principal/HWM/NAV shares
                fresh_acc = await self.repo.get_capital_account(ExecutionMode.LIVE)
                fresh_acc.last_transfer_sync_ms = safe_advance_ms
                await self.repo.upsert_capital_account(fresh_acc, mirror_to_config=False)

            if synced_items:
                dep_sum = sum(x["amount_usdt"] for x in synced_items if x["type"] == "DEPOSIT")
                wd_sum = sum(x["amount_usdt"] for x in synced_items if x["type"] == "WITHDRAW")
                parts: list[str] = []
                if dep_sum > 0:
                    parts.append(f"入金 +{dep_sum:.2f} USDT")
                if wd_sum > 0:
                    parts.append(f"出金 -{wd_sum:.2f} USDT")
                await self._emit(
                    "alert",
                    {
                        "level": "INFO",
                        "message": f"已自动同步 {len(synced_items)} 笔币安划转：{', '.join(parts)}",
                    },
                )
            return {
                "synced": len(synced_items),
                "exchange_wallet_balance_usdt": round(float(ex_wallet), 2),
                "items": synced_items,
            }
        except Exception as exc:
            logger.warning("Binance transfer sync failed: %s", exc)
            if raise_on_error:
                raise
            return {"synced": 0, "error": str(exc), "items": []}

    async def sync_live_transfers(self, *, raise_on_error: bool = False) -> dict[str, Any]:
        cfg = await self.repo.get_config()
        if cfg.execution_mode != ExecutionMode.LIVE:
            return {"synced": 0, "items": []}
        if not self._has_live_exchange_access(cfg):
            if raise_on_error:
                raise RuntimeError("实盘模式未配置币安 API Key / Secret 或处于离线模式")
            return {"synced": 0, "items": []}
        async with self.scheduler.execution_lock():
            return await self._sync_live_transfers_unlocked(raise_on_error=raise_on_error)

    async def manual_wake(self, reason: str = "Manual inspection triggered by user") -> bool:
        return self.scheduler.enqueue(TriggerType.MANUAL_WAKE, reason)

    # ── Event Callbacks ──────────────────────────────────────────────────────

    async def _handle_wakeup(self, event: WakeupEvent) -> None:
        cfg = await self.repo.get_config()
        if cfg.engine_state in (EngineState.STOPPED, EngineState.HALTED_CIRCUIT_BREAKER):
            if event.trigger_type != TriggerType.MANUAL_WAKE:
                return
        if cfg.execution_mode == ExecutionMode.LIVE and self._has_live_exchange_access(cfg):
            await self._sync_live_transfers_unlocked(raise_on_error=False)
        # Fetch fresh depth imbalance on active whitelist symbols before decision
        if not self.offline:
            for sym in cfg.whitelist_symbols:
                await self.deriv_poller.fetch_orderbook_imbalance(sym)
            if event.trigger_type == TriggerType.VOLATILITY_OI_ANOMALY and event.symbol:
                flash_note = await self._run_anomaly_web_recon(event.symbol, event.summary)
                if flash_note:
                    event = dataclasses.replace(event, summary=f"{event.summary} | {flash_note}")
        await self.trader_agent.run_decision_cycle(event)
        await self.record_equity_snapshot()
        cfg_after = await self.repo.get_config()
        if cfg_after.engine_state in (EngineState.RUNNING, EngineState.PAUSED_NO_NEW_ENTRIES):
            await self._check_and_enforce_drawdown_unlocked()

    async def _on_fill_or_close(self, symbol: str, summary: str) -> None:
        self.scheduler.enqueue(TriggerType.ORDER_FILL_OR_CLOSE, summary, symbol=symbol)

    async def _on_black_swan(self, hazard: MacroHazardState) -> None:
        cfg = await self.repo.get_config()
        open_pos = await self.current_broker_sync().get_positions()
        if open_pos:
            self.scheduler.enqueue(
                TriggerType.MACRO_BLACK_SWAN,
                hazard.summary,
                dedup_key=hazard.updated_at[:13],
            )

    async def _is_engine_active_for_helper(self) -> bool:
        cfg = await self.repo.get_config()
        return cfg.engine_state not in (EngineState.STOPPED, EngineState.HALTED_CIRCUIT_BREAKER)

    async def get_news_buffer_snapshot(self, cfg: SystemConfig | None = None) -> dict[str, Any]:
        cur_cfg = cfg if cfg is not None else await self.repo.get_config()
        snap = self.news_worker.get_buffer_snapshot()
        snap["offline_mode"] = self.offline
        snap["engine_active"] = cur_cfg.engine_state not in (
            EngineState.STOPPED,
            EngineState.HALTED_CIRCUIT_BREAKER,
        )
        return snap

    async def _on_news_buffer_update(self, snapshot: dict[str, Any]) -> None:
        cfg = await self.repo.get_config()
        payload = dict(snapshot)
        payload["offline_mode"] = self.offline
        payload["engine_active"] = cfg.engine_state not in (
            EngineState.STOPPED,
            EngineState.HALTED_CIRCUIT_BREAKER,
        )
        await self._emit("news_buffer", payload)

    async def _summarize_news(self, headlines: list[str]) -> MacroHazardState | None:
        cfg = await self.repo.get_config()
        if cfg.engine_state in (EngineState.STOPPED, EngineState.HALTED_CIRCUIT_BREAKER):
            return None
        slot = cfg.llm_config.helper
        if not slot.is_configured:
            return None
        headline_block = (
            "\n".join(f"- {h}" for h in headlines)
            if headlines
            else "(No new RSS headlines in this polling window; use web search if available to verify breaking crypto risks and upcoming 24h macro events.)"
        )
        prompt = (
            f"Current UTC Time: {utc_now_iso()}\n"
            f"Tracked Perpetual Symbols: {', '.join(cfg.whitelist_symbols)}\n"
            f"Latest RSS Headlines:\n{headline_block}"
        )
        res = await self.llm_router.invoke_structured(
            slot,
            HELPER_NEWS_SYSTEM_PROMPT,
            prompt,
            NewsHazardOutput,
            temperature=0.1,
            enable_web_search=True,
        )
        consumed_news = list(headlines)
        trigger_summary = f"Macro & news web recon ({len(consumed_news)} RSS items)"
        log_id = await self.repo.insert_decision_log(
            mode=cfg.execution_mode,
            role=DecisionRole.HELPER_NEWS.value,
            trigger_type="MACRO_WEB_RECON",
            trigger_summary=trigger_summary,
            model_name=res.model_name,
            market_assessment=res.parsed.hazard_level if res.parsed else None,
            inner_monologue=res.parsed.summary if res.parsed else res.error,
            consumed_news=consumed_news,
            prompt_tokens=res.prompt_tokens,
            completion_tokens=res.completion_tokens,
            cached_tokens=res.cached_tokens,
            latency_ms=res.latency_ms,
            status=res.status,
        )
        await self._emit(
            "decision_log",
            {
                "id": log_id,
                "mode": cfg.execution_mode.value,
                "role": DecisionRole.HELPER_NEWS.value,
                "trigger_type": "MACRO_WEB_RECON",
                "trigger_summary": trigger_summary,
                "model_name": res.model_name,
                "market_assessment": res.parsed.hazard_level if res.parsed else None,
                "inner_monologue": res.parsed.summary if res.parsed else res.error,
                "consumed_news": consumed_news,
                "latency_ms": res.latency_ms,
                "status": res.status,
                "created_at": utc_now_iso(),
            },
        )
        if res.parsed is None:
            return None
        return MacroHazardState(
            hazard_level=HazardLevel(res.parsed.hazard_level),
            summary=res.parsed.summary,
            next_high_impact_event=res.parsed.next_high_impact_event,
            minutes_to_event=res.parsed.minutes_to_event,
            confidence=res.parsed.confidence,
        )

    async def _run_anomaly_web_recon(self, symbol: str, anomaly_summary: str) -> str | None:
        """Fail-open flash web recon triggered by volatility/volume/OI anomalies with 30m global cooldown."""
        cfg = await self.repo.get_config()
        slot = cfg.llm_config.helper
        if not slot.is_configured:
            return None
        now_mono = time.monotonic()
        if (
            self._last_anomaly_recon_mono > 0.0
            and now_mono - self._last_anomaly_recon_mono < self._anomaly_recon_cooldown_sec
        ):
            return None
        self._last_anomaly_recon_mono = now_mono

        base_asset = symbol.upper().replace("USDT", "") or symbol.upper()
        try:
            quick_headlines = await self.news_worker.fetch_symbol_search_headlines(
                f"({base_asset} OR crypto OR bitcoin) when:2h", limit=6
            )
        except Exception:
            quick_headlines = []
        buffered_headlines = self.news_worker.drain_news_buffer(reason="ANOMALY_RECON")
        if buffered_headlines:
            await self._on_news_buffer_update(self.news_worker.get_buffer_snapshot())

        parts = [
            f"Current UTC Time: {utc_now_iso()}",
            f"Symbol: {symbol.upper()}",
            f"Detected Market Anomaly: {anomaly_summary}",
        ]
        if quick_headlines:
            parts.append("Quick RSS Search Hints:\n" + "\n".join(f"- {h}" for h in quick_headlines))
        if buffered_headlines:
            parts.append(
                "Buffered RSS Headlines:\n" + "\n".join(f"- {h}" for h in buffered_headlines[-10:])
            )
        prompt = "\n".join(parts)

        try:
            res = await asyncio.wait_for(
                self.llm_router.invoke_structured(
                    slot,
                    HELPER_ANOMALY_RECON_SYSTEM_PROMPT,
                    prompt,
                    NewsHazardOutput,
                    temperature=0.1,
                    enable_web_search=True,
                ),
                timeout=45.0,
            )
        except Exception as exc:
            logger.warning("Anomaly flash web recon failed (fail-open) for %s: %s", symbol, exc)
            return None

        consumed_news = list(buffered_headlines) + [
            h if h.startswith("[") else f"[QuickSearch] {h}" for h in quick_headlines
        ]
        log_id = await self.repo.insert_decision_log(
            mode=cfg.execution_mode,
            role=DecisionRole.HELPER_NEWS.value,
            trigger_type="ANOMALY_WEB_RECON",
            trigger_summary=anomaly_summary,
            model_name=res.model_name,
            market_assessment=res.parsed.hazard_level if res.parsed else None,
            inner_monologue=res.parsed.summary if res.parsed else res.error,
            consumed_news=consumed_news,
            prompt_tokens=res.prompt_tokens,
            completion_tokens=res.completion_tokens,
            cached_tokens=res.cached_tokens,
            latency_ms=res.latency_ms,
            status=res.status,
        )
        await self._emit(
            "decision_log",
            {
                "id": log_id,
                "mode": cfg.execution_mode.value,
                "role": DecisionRole.HELPER_NEWS.value,
                "trigger_type": "ANOMALY_WEB_RECON",
                "trigger_summary": anomaly_summary,
                "model_name": res.model_name,
                "market_assessment": res.parsed.hazard_level if res.parsed else None,
                "inner_monologue": res.parsed.summary if res.parsed else res.error,
                "consumed_news": consumed_news,
                "latency_ms": res.latency_ms,
                "status": res.status,
                "created_at": utc_now_iso(),
            },
        )
        if res.parsed is None:
            return None

        self.news_worker.state = MacroHazardState(
            hazard_level=HazardLevel(res.parsed.hazard_level),
            summary=res.parsed.summary,
            next_high_impact_event=res.parsed.next_high_impact_event,
            minutes_to_event=res.parsed.minutes_to_event,
            fear_greed_index=self.news_worker.state.fear_greed_index,
            fear_greed_label=self.news_worker.state.fear_greed_label,
            confidence=res.parsed.confidence,
            updated_at=utc_now_iso(),
        )
        self.news_worker._last_recon_mono = time.monotonic()
        await self._on_news_buffer_update(self.news_worker.get_buffer_snapshot())
        return f"Helper Web Recon [{res.parsed.hazard_level}]: {res.parsed.summary}"

    async def _on_mark_price_tick(
        self, symbol: str, mark_price: Decimal, best_bid: Decimal, best_ask: Decimal
    ) -> None:
        cfg = await self.repo.get_config()
        # 1. Drive PaperBroker triggers
        if cfg.execution_mode == ExecutionMode.PAPER:
            closed_list = await self.paper_broker.on_mark_price_tick(
                symbol, mark_price, best_bid, best_ask
            )
            for pos in closed_list:
                self._spawn_reflection(pos)

        # 2. Check AI Price Watch Alerts
        await self._check_price_alerts(cfg.execution_mode, symbol, mark_price)

        # 3. Rule 6 drawdown check & rapid 1m-5m price shock recon on running / paused states
        if cfg.engine_state in (EngineState.RUNNING, EngineState.PAUSED_NO_NEW_ENTRIES):
            self._detect_rapid_price_shock(symbol, mark_price)
            await self.check_and_enforce_drawdown()

    async def _check_price_alerts(
        self, mode: ExecutionMode, symbol: str, mark_price: Decimal
    ) -> None:
        alerts = await self.repo.list_alerts(mode, include_inactive=False)
        now_iso = utc_now_iso()
        for a in alerts:
            if a.symbol != symbol.upper():
                continue
            if a.expires_at <= now_iso:
                a.status = AlertStatus.EXPIRED
                await self.repo.upsert_alert(a)
                continue
            hit = False
            if a.direction == AlertDirection.ABOVE and mark_price >= a.price_high:
                hit = True
            elif a.direction == AlertDirection.BELOW and mark_price <= a.price_low:
                hit = True
            elif a.direction == AlertDirection.ENTER_ZONE and a.price_low <= mark_price <= a.price_high:
                hit = True
            if hit:
                a.status = AlertStatus.TRIGGERED
                a.last_triggered_at = now_iso
                await self.repo.upsert_alert(a)
                self.scheduler.enqueue(
                    TriggerType.PRICE_WATCH_HIT,
                    f"Price alert triggered: {a.symbol} @ {mark_price} ({a.intent_note})",
                    symbol=a.symbol,
                    dedup_key=a.id,
                )

    async def _on_candle_close(self, symbol: str, interval: str, candle: Candle) -> None:
        cfg = await self.repo.get_config()
        if cfg.engine_state not in (EngineState.RUNNING, EngineState.PAUSED_NO_NEW_ENTRIES):
            return
        if interval == "5m":
            await self._detect_5m_shock(symbol, candle)
        elif interval == "15m":
            await self._detect_anomaly(symbol, candle)
        # Adaptive heartbeat: 15m when holding positions/pending orders, 1h when completely flat
        if interval in ("15m", "1h"):
            broker = self.current_broker_sync()
            has_activity = bool(await broker.get_positions()) or any(
                o.order_purpose == OrderPurpose.ENTRY for o in await broker.get_open_orders()
            )
            if has_activity and interval == "15m":
                self.scheduler.enqueue(TriggerType.ADAPTIVE_HEARTBEAT, "15m active position / pending order review heartbeat")
            elif not has_activity and interval == "1h":
                self.scheduler.enqueue(TriggerType.ADAPTIVE_HEARTBEAT, "1h flat-portfolio market scan heartbeat")

    def _detect_rapid_price_shock(
        self,
        symbol: str,
        mark_price: Decimal,
        *,
        now_monotonic: float | None = None,
    ) -> bool:
        """Immediately trigger Helper anomaly web recon on sharp 1m/5m price shocks."""
        sym = symbol.upper()
        move_60 = self.cache.get_rapid_price_move_pct(
            sym, window_sec=60.0, now_monotonic=now_monotonic
        )
        move_300 = self.cache.get_rapid_price_move_pct(
            sym, window_sec=300.0, now_monotonic=now_monotonic
        )
        chosen: tuple[float, float] | None = None
        if move_60 is not None and abs(move_60[0]) >= 1.8:
            chosen = move_60
        elif move_300 is not None and abs(move_300[0]) >= 2.2:
            chosen = move_300
        if chosen is None:
            return False
        pct, elapsed_sec = chosen
        return self.scheduler.enqueue(
            TriggerType.VOLATILITY_OI_ANOMALY,
            f"{sym} rapid price shock: {pct:+.2f}% in {elapsed_sec:.0f}s (mark={mark_price})",
            symbol=sym,
            now_monotonic=now_monotonic,
        )

    async def _detect_5m_shock(self, symbol: str, candle: Candle) -> bool:
        if candle.open <= 0:
            return False
        sym = symbol.upper()
        body_pct = (candle.close - candle.open) / candle.open * 100.0
        range_pct = (candle.high - candle.low) / candle.open * 100.0
        candles = self.cache.get_candles(sym, "5m")
        avg_vol = (
            sum(c.volume for c in candles[-21:-1]) / 20.0 if len(candles) >= 22 else 0.0
        )
        reasons: list[str] = []
        if abs(body_pct) >= 2.0:
            reasons.append(f"5m body {body_pct:+.2f}%")
        if range_pct >= 2.5:
            reasons.append(f"5m range {range_pct:.2f}%")
        if avg_vol > 0 and candle.volume > 4.0 * avg_vol and range_pct >= 1.5:
            reasons.append(f"5m volume > 4x MA20 with {range_pct:.2f}% range")
        if not reasons:
            return False
        return self.scheduler.enqueue(
            TriggerType.VOLATILITY_OI_ANOMALY,
            f"{sym} 5m shock: {', '.join(reasons)}",
            symbol=sym,
        )

    async def _detect_anomaly(self, symbol: str, candle: Candle) -> None:
        candles = self.cache.get_candles(symbol, "15m")
        if len(candles) < 22:
            return
        ranges = [c.high - c.low for c in candles[-15:-1]]
        avg_range = sum(ranges) / len(ranges) if ranges else 0.0
        cur_range = candle.high - candle.low
        avg_vol = sum(c.volume for c in candles[-21:-1]) / 20.0
        q = self.cache.quotes.get(symbol.upper())
        oi_chg = abs(q.derivatives.oi_change_15m_pct) if q else 0.0

        reasons: list[str] = []
        if avg_range > 0 and cur_range > 2.0 * avg_range:
            reasons.append(f"15m range {cur_range:.2f} > 2x avg")
        if avg_vol > 0 and candle.volume > 3.0 * avg_vol:
            reasons.append("15m volume > 3x MA20")
        if oi_chg > 3.0:
            reasons.append(f"15m OI change {oi_chg:.1f}%")
        if reasons:
            self.scheduler.enqueue(
                TriggerType.VOLATILITY_OI_ANOMALY,
                f"{symbol} anomaly: {', '.join(reasons)}",
                symbol=symbol,
            )

    async def _evaluate_and_enforce_drawdown(
        self, *, can_sync_live: bool, holding_lock: bool
    ) -> None:
        cfg = await self.repo.get_config()
        acc = await self.repo.get_capital_account(cfg.execution_mode)
        broker = self.current_broker_sync()
        bal = await broker.get_account_balance()
        eq = self.risk_engine.compute_equity_state(
            acc.principal_usdt,
            bal.realized_pnl,
            bal.unrealized_pnl,
            cfg.capital_mode,
            withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
        )
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        day_start = acc.day_start_equity_usdt
        acc_dirty = False
        if acc.day_start_date_utc != today_utc:
            day_start = eq.active_equity_usdt
            acc.day_start_date_utc = today_utc
            acc.day_start_equity_usdt = day_start
            acc_dirty = True

        ev = self.risk_engine.evaluate_drawdown(
            day_start, acc.hwm_equity_usdt, eq.active_equity_usdt, cfg.risk_params
        )

        # Pre-breach LIVE transfer sync: avoid false circuit breaker after Binance withdrawal
        if (
            ev.status != DrawdownStatus.NORMAL
            and cfg.execution_mode == ExecutionMode.LIVE
            and self._has_live_exchange_access(cfg)
            and can_sync_live
        ):
            if holding_lock:
                await self._sync_live_transfers_unlocked(raise_on_error=False)
            elif self.scheduler.execution_lock().locked():
                return
            else:
                await self.sync_live_transfers(raise_on_error=False)

            cfg = await self.repo.get_config()
            acc = await self.repo.get_capital_account(cfg.execution_mode)
            bal = await broker.get_account_balance()
            eq = self.risk_engine.compute_equity_state(
                acc.principal_usdt,
                bal.realized_pnl,
                bal.unrealized_pnl,
                cfg.capital_mode,
                withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
            )
            acc_dirty = False
            day_start = acc.day_start_equity_usdt
            if acc.day_start_date_utc != today_utc:
                day_start = eq.active_equity_usdt
                acc.day_start_date_utc = today_utc
                acc.day_start_equity_usdt = day_start
                acc_dirty = True
            ev = self.risk_engine.evaluate_drawdown(
                day_start, acc.hwm_equity_usdt, eq.active_equity_usdt, cfg.risk_params
            )

        if ev.new_hwm_usdt > acc.hwm_equity_usdt:
            acc.hwm_equity_usdt = ev.new_hwm_usdt
            acc_dirty = True
        if acc_dirty:
            await self.repo.upsert_capital_account(acc, mirror_to_config=True)

        if ev.status == DrawdownStatus.HALTED_CIRCUIT_BREAKER:
            logger.critical("MAX DRAWDOWN CIRCUIT BREAKER TRIGGERED: %s", ev.reason)
            await broker.emergency_close_all("MAX_DD_CIRCUIT_BREAKER")
            await self.repo.update_config(engine_state=EngineState.HALTED_CIRCUIT_BREAKER)
            await self._emit("alert", {"level": "CRITICAL", "message": ev.reason})
        elif ev.status == DrawdownStatus.COOLDOWN_DAILY_LOSS and cfg.engine_state == EngineState.RUNNING:
            until = (
                datetime.now(timezone.utc) + timedelta(hours=cfg.risk_params.cooldown_hours)
            ).isoformat()
            logger.warning("DAILY LOSS COOLDOWN TRIGGERED: %s", ev.reason)
            for o in await broker.get_open_orders():
                if o.order_purpose == OrderPurpose.ENTRY:
                    await broker.cancel_order(o.symbol, o.id)
            await self.repo.update_config(
                engine_state=EngineState.COOLDOWN_DAILY_LOSS, cooldown_until=until
            )
            await self._emit("alert", {"level": "WARNING", "message": ev.reason})

    async def _check_and_enforce_drawdown_unlocked(self) -> None:
        await self._evaluate_and_enforce_drawdown(can_sync_live=True, holding_lock=True)

    async def check_and_enforce_drawdown(self) -> None:
        await self._evaluate_and_enforce_drawdown(can_sync_live=True, holding_lock=False)

    async def record_equity_snapshot(self) -> EquitySnapshot:
        cfg = await self.repo.get_config()
        acc = await self.repo.get_capital_account(cfg.execution_mode)
        broker = self.current_broker_sync()
        bal = await broker.get_account_balance()
        open_positions = await broker.get_positions()
        open_orders = await broker.get_open_orders()
        theses = await self.repo.list_theses(cfg.execution_mode, [ThesisStatus.PENDING])
        tmap = {t.id: t for t in theses}
        pending_entries = [
            (o, tmap[o.thesis_id].invalidation_price if o.thesis_id in tmap else None)
            for o in open_orders
            if o.order_purpose == OrderPurpose.ENTRY
        ]
        open_risk = self.risk_engine.compute_portfolio_open_risk(
            open_positions, pending_entries, cfg.risk_params
        )
        eq = self.risk_engine.compute_equity_state(
            acc.principal_usdt,
            bal.realized_pnl,
            bal.unrealized_pnl,
            cfg.capital_mode,
            withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
        )
        nav = self.risk_engine.compute_nav(eq.equity_total_usdt, acc.nav_shares)
        hwm = max(acc.hwm_equity_usdt, eq.active_equity_usdt)
        dd_pct = (
            ((hwm - eq.active_equity_usdt) / hwm) * Decimal("100")
            if hwm > 0 and eq.active_equity_usdt < hwm
            else Decimal("0")
        )
        snap = EquitySnapshot(
            mode=cfg.execution_mode,
            timestamp=utc_now_iso(),
            principal_usdt=eq.principal_usdt,
            realized_pnl_usdt=eq.realized_pnl_usdt,
            unrealized_pnl_usdt=eq.unrealized_pnl_usdt,
            locked_profit_usdt=eq.locked_profit_usdt,
            equity_total_usdt=eq.equity_total_usdt,
            sizing_base_usdt=eq.sizing_base_usdt,
            used_margin_usdt=bal.used_margin,
            open_risk_usdt=open_risk,
            hwm_usdt=hwm,
            drawdown_pct=dd_pct,
            total_fees_usdt=bal.fees_paid,
            total_funding_usdt=bal.funding_paid,
            nav=nav,
        )
        await self.repo.insert_equity_snapshot(snap)
        return snap

    async def _maintenance_loop(self) -> None:
        while not self._stop_bg.is_set():
            try:
                now_mono = time.monotonic()
                cfg = await self.repo.get_config()

                # Check cooldown expiry
                if cfg.engine_state == EngineState.COOLDOWN_DAILY_LOSS and cfg.cooldown_until:
                    if datetime.now(timezone.utc).isoformat() >= cfg.cooldown_until:
                        await self.repo.update_config(
                            engine_state=EngineState.RUNNING, cooldown_until=None
                        )
                        await self._emit("engine_state", {"state": "RUNNING", "mode": cfg.execution_mode.value})

                # Settle 8h paper funding fees
                if cfg.execution_mode == ExecutionMode.PAPER:
                    await self.paper_broker.settle_funding_if_due()

                # Periodic 60s LIVE reconciliation (self-heal symbol rules if uninitialized)
                if (
                    cfg.execution_mode == ExecutionMode.LIVE
                    and cfg.engine_state in (EngineState.RUNNING, EngineState.PAUSED_NO_NEW_ENTRIES, EngineState.COOLDOWN_DAILY_LOSS)
                    and now_mono - self._last_reconcile_at >= 60.0
                ):
                    self._last_reconcile_at = now_mono
                    if not self.live_broker.symbol_rules and (
                        not self.offline or getattr(self.live_broker, "_injected_client", False)
                    ):
                        await self.live_broker.initialize(cfg.whitelist_symbols)
                    notes = await self.reconciler.reconcile_live(self.live_broker)
                    for note in notes:
                        await self._emit("alert", {"level": "WARNING", "message": note})
                    if self._has_live_exchange_access(cfg):
                        await self.sync_live_transfers(raise_on_error=False)

                # 5m equity snapshot
                if now_mono - self._last_snapshot_at >= 300.0:
                    self._last_snapshot_at = now_mono
                    await self.record_equity_snapshot()

                # Daily 90-day retention pruning
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                if self._last_prune_date != today:
                    self._last_prune_date = today
                    await self.repo.prune_old_records(90)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Maintenance loop error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_bg.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                pass
