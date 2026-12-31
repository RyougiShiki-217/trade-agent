"""Chief Trader agent orchestration: context assembly -> LLM -> RiskEngine -> IBroker."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from app.cognitive.llm_router import LLMRouter
from app.cognitive.prompts import build_chief_trader_system_prompt
from app.cognitive.reflection_worker import ReflectionWorker
from app.db.repositories import Repository
from app.domain.enums import (
    ActionType,
    AlertDirection,
    AlertStatus,
    AuditVerdict,
    DecisionRole,
    ExecutionMode,
    OrderPurpose,
    Side,
    ThesisStatus,
)
from app.domain.models import (
    D,
    LimitBracketRequest,
    MacroHazardState,
    OpenBracketRequest,
    PriceWatchAlert,
    TPStage,
    TradeThesis,
    utc_now_iso,
)
from app.domain.schemas import TraderActionSpec, TraderDecisionOutput
from app.execution.broker import BracketRollbackError, IBroker
from app.perception.binance_ws import MarketDataCache
from app.perception.context_builder import ContextBuilder
from app.risk.risk_engine import RiskEngine
from app.scheduler.wakeup_scheduler import WakeupEvent

logger = logging.getLogger(__name__)

CHIEF_TRADER_TIMEOUT_SEC = 300.0

BroadcastCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class TraderAgent:
    """Single Chief Trader brain maintaining coherent theses and disciplined execution."""

    def __init__(
        self,
        *,
        repo: Repository,
        cache: MarketDataCache,
        context_builder: ContextBuilder,
        llm_router: LLMRouter,
        risk_engine: RiskEngine,
        reflection_worker: ReflectionWorker,
        get_broker: Callable[[], IBroker],
        get_macro_state: Callable[[], MacroHazardState],
        broadcast: BroadcastCallback | None = None,
    ) -> None:
        self.repo = repo
        self.cache = cache
        self.context_builder = context_builder
        self.llm_router = llm_router
        self.risk_engine = risk_engine
        self.reflection_worker = reflection_worker
        self.get_broker = get_broker
        self.get_macro_state = get_macro_state
        self.broadcast = broadcast

    async def run_decision_cycle(self, event: WakeupEvent) -> dict[str, Any]:
        cfg = await self.repo.get_config()
        mode = cfg.execution_mode
        broker = self.get_broker()

        balance = await broker.get_account_balance()
        open_positions = await broker.get_positions()
        open_orders = await broker.get_open_orders()
        theses = await self.repo.list_theses(mode, [ThesisStatus.ACTIVE, ThesisStatus.PENDING])
        alerts = await self.repo.list_alerts(mode, include_inactive=False)
        acc = await self.repo.get_capital_account(mode)

        equity = self.risk_engine.compute_equity_state(
            acc.principal_usdt,
            balance.realized_pnl,
            balance.unrealized_pnl,
            cfg.capital_mode,
            withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
        )

        # Map pending entry orders to their thesis invalidation stop loss
        thesis_map = {t.id: t for t in theses}
        pending_entries = [
            (o, thesis_map[o.thesis_id].invalidation_price if o.thesis_id in thesis_map else None)
            for o in open_orders
            if o.order_purpose == OrderPurpose.ENTRY
        ]
        open_risk_usdt = self.risk_engine.compute_portfolio_open_risk(
            open_positions, pending_entries, cfg.risk_params
        )

        active_regimes = list({t.market_regime for t in theses if t.market_regime})
        lessons = await self.reflection_worker.retrieve_lessons(mode, active_regimes, limit=5)

        snapshot = self.context_builder.build_portfolio_snapshot(cfg.whitelist_symbols)
        macro_state = self.get_macro_state()
        mark_prices = self.cache.get_mark_prices()

        user_payload = {
            "utc_time": utc_now_iso(),
            "trigger": {
                "type": event.trigger_type.value,
                "summary": event.summary,
                "symbol": event.symbol,
            },
            "engine_state": cfg.engine_state.value,
            "mode": mode.value,
            "strategy_style": cfg.strategy_style.value,
            "capital_and_risk": {
                "capital_mode": cfg.capital_mode.value,
                "principal_usdt": round(float(equity.principal_usdt), 2),
                "equity_total_usdt": round(float(equity.equity_total_usdt), 2),
                "locked_profit_usdt": round(float(equity.locked_profit_usdt), 2),
                "sizing_base_usdt": round(float(equity.sizing_base_usdt), 2),
                "used_margin_usdt": round(float(balance.used_margin), 2),
                "open_risk_usdt": round(float(open_risk_usdt), 2),
                "max_portfolio_risk_usdt": round(
                    float(equity.sizing_base_usdt) * cfg.risk_params.portfolio_risk_pct / 100.0, 2
                ),
                "max_single_risk_pct": cfg.risk_params.single_risk_pct,
                "max_leverage": cfg.risk_params.max_leverage,
                "max_concurrent_positions": cfg.risk_params.max_concurrent_positions,
                "min_rr_ratio": cfg.risk_params.min_rr_ratio,
                "allow_pyramiding": cfg.risk_params.allow_pyramiding,
            },
            "macro_hazard": macro_state.to_dict(),
            "active_positions": [
                {
                    "symbol": p.symbol,
                    "side": p.side.value,
                    "leverage": p.leverage,
                    "qty_remaining": float(p.qty_remaining),
                    "avg_entry": float(p.avg_entry_price),
                    "mark_price": float(mark_prices.get(p.symbol, p.avg_entry_price)),
                    "current_sl": float(p.current_stop_loss),
                    "liq_price": float(p.liquidation_price),
                    "unrealized_pnl_usdt": round(float(p.unrealized_pnl_usdt), 2),
                    "open_risk_usdt": round(
                        float(
                            self.risk_engine.compute_open_risk_for_position(
                                p, D(cfg.risk_params.taker_fee)
                            )
                        ),
                        2,
                    ),
                    "thesis": (
                        {
                            "market_regime": thesis_map[p.thesis_id].market_regime,
                            "htf_bias": thesis_map[p.thesis_id].htf_bias,
                            "entry_logic": thesis_map[p.thesis_id].entry_logic,
                            "invalidation_price": float(thesis_map[p.thesis_id].invalidation_price),
                            "expected_horizon": thesis_map[p.thesis_id].expected_horizon,
                            "latest_note": thesis_map[p.thesis_id].latest_management_note,
                        }
                        if p.thesis_id in thesis_map
                        else None
                    ),
                }
                for p in open_positions
            ],
            "pending_limit_entries": [
                {
                    "order_id": o.id,
                    "symbol": o.symbol,
                    "side": o.side.value,
                    "limit_price": float(o.requested_price or 0),
                    "qty": float(o.qty),
                    "expire_at": o.expire_at,
                }
                for o in open_orders
                if o.order_purpose == OrderPurpose.ENTRY
            ],
            "price_watch_alerts": [
                {
                    "alert_id": a.id,
                    "symbol": a.symbol,
                    "direction": a.direction.value,
                    "price_low": float(a.price_low),
                    "price_high": float(a.price_high),
                    "intent_note": a.intent_note,
                }
                for a in alerts
            ],
            "past_lessons": [
                {
                    "symbol": l.symbol,
                    "regime": l.regime_tag,
                    "outcome": l.outcome_tag,
                    "r_mult": float(l.r_multiple) if l.r_multiple is not None else None,
                    "rule": l.actionable_rule,
                }
                for l in lessons
            ],
            "market_snapshot": snapshot,
        }

        llm_res = await self.llm_router.invoke_structured(
            cfg.llm_config.chief,
            build_chief_trader_system_prompt(cfg.strategy_style, cfg.custom_strategy_prompt),
            json.dumps(user_payload, ensure_ascii=False, separators=(",", ":")),
            TraderDecisionOutput,
            temperature=0.2,
            timeout_sec=CHIEF_TRADER_TIMEOUT_SEC,
        )

        raw_actions: list[dict[str, Any]] = []
        risk_audit_list: list[dict[str, Any]] = []
        exec_results: list[dict[str, Any]] = []

        if llm_res.parsed is not None:
            decision = llm_res.parsed
            raw_actions = [a.model_dump() for a in decision.actions]
            live_avail = balance.available_balance if mode == ExecutionMode.LIVE else None
            stale = self.cache.is_stale(max_age_sec=60.0) if not self.cache.quotes else any(
                self.cache.is_stale(s, max_age_sec=60.0) for s in cfg.whitelist_symbols
            )

            for act in decision.actions:
                # Re-fetch current state so sequential actions within one turn stay consistent
                open_positions = await broker.get_positions()
                open_orders = await broker.get_open_orders()
                theses = await self.repo.list_theses(mode, [ThesisStatus.ACTIVE, ThesisStatus.PENDING])
                thesis_map = {t.id: t for t in theses}
                pending_entries = [
                    (
                        o,
                        thesis_map[o.thesis_id].invalidation_price if o.thesis_id in thesis_map else None,
                    )
                    for o in open_orders
                    if o.order_purpose == OrderPurpose.ENTRY
                ]

                audit = self.risk_engine.evaluate_action(
                    act,
                    engine_state=cfg.engine_state,
                    execution_mode=mode,
                    whitelist_symbols=cfg.whitelist_symbols,
                    risk_params=cfg.risk_params,
                    equity=equity,
                    open_positions=open_positions,
                    pending_entries=pending_entries,
                    mark_prices=mark_prices,
                    live_available_usdt=live_avail,
                    market_data_stale=stale,
                )
                risk_audit_list.append(audit.to_dict())

                if audit.verdict == AuditVerdict.REJECTED:
                    exec_results.append(
                        {"action": act.action, "symbol": act.symbol, "ok": False, "detail": "; ".join(audit.reasons)}
                    )
                    continue

                res_info = await self._execute_action(
                    act, audit, mode=mode, broker=broker, open_positions=open_positions, mark_prices=mark_prices
                )
                exec_results.append(res_info)

        log_id = await self.repo.insert_decision_log(
            mode=mode,
            role=DecisionRole.CHIEF_TRADER.value,
            trigger_type=event.trigger_type.value,
            trigger_summary=event.summary,
            model_name=llm_res.model_name,
            market_assessment=llm_res.parsed.market_assessment if llm_res.parsed else None,
            inner_monologue=(
                llm_res.parsed.inner_monologue
                if llm_res.parsed
                else (llm_res.error or "LLM 调用未返回合法决策")
            ),
            raw_actions=raw_actions,
            risk_audit=risk_audit_list,
            execution_results=exec_results,
            prompt_tokens=llm_res.prompt_tokens,
            completion_tokens=llm_res.completion_tokens,
            cached_tokens=llm_res.cached_tokens,
            latency_ms=llm_res.latency_ms,
            status=llm_res.status,
        )

        record = {
            "id": log_id,
            "mode": mode.value,
            "role": DecisionRole.CHIEF_TRADER.value,
            "trigger_type": event.trigger_type.value,
            "trigger_summary": event.summary,
            "model_name": llm_res.model_name,
            "market_assessment": llm_res.parsed.market_assessment if llm_res.parsed else None,
            "inner_monologue": llm_res.parsed.inner_monologue if llm_res.parsed else llm_res.error,
            "risk_audit": risk_audit_list,
            "execution_results": exec_results,
            "consumed_news": [],
            "latency_ms": llm_res.latency_ms,
            "status": llm_res.status,
            "created_at": utc_now_iso(),
        }
        if self.broadcast is not None:
            await self.broadcast("decision_log", record)
        return record

    async def _execute_action(
        self,
        act: TraderActionSpec,
        audit: Any,
        *,
        mode: ExecutionMode,
        broker: IBroker,
        open_positions: list[Any],
        mark_prices: dict[str, Decimal],
    ) -> dict[str, Any]:
        atype = ActionType(act.action)
        now = utc_now_iso()
        try:
            if atype == ActionType.WAIT_NO_ACTION:
                return {"action": atype.value, "ok": True, "detail": act.reason or "观望"}

            if atype == ActionType.UPSERT_PRICE_ALERT:
                exp = (
                    datetime.now(timezone.utc) + timedelta(minutes=act.expire_minutes or 720)
                ).isoformat()
                alert = PriceWatchAlert(
                    id=act.alert_id or str(uuid.uuid4()),
                    mode=mode,
                    symbol=act.symbol or "",
                    direction=AlertDirection(act.direction or "ENTER_ZONE"),
                    price_low=D(act.price_low),
                    price_high=D(act.price_high),
                    intent_note=act.intent_note or act.reason or "Price watch level triggered",
                    status=AlertStatus.ACTIVE,
                    last_triggered_at=None,
                    expires_at=exp,
                    created_at=now,
                )
                await self.repo.upsert_alert(alert)
                return {"action": atype.value, "symbol": alert.symbol, "ok": True, "alert_id": alert.id}

            if atype == ActionType.DELETE_PRICE_ALERT and act.alert_id:
                existing = await self.repo.get_alert(act.alert_id)
                if existing:
                    existing.status = AlertStatus.DELETED
                    await self.repo.upsert_alert(existing)
                return {"action": atype.value, "ok": True, "alert_id": act.alert_id}

            if atype == ActionType.CANCEL_PENDING_ORDER and act.order_id:
                await broker.cancel_order(act.symbol or "", act.order_id)
                return {"action": atype.value, "ok": True, "order_id": act.order_id}

            if atype == ActionType.CLOSE_POSITION and act.symbol:
                order = await broker.close_position(act.symbol, Decimal("100"), reason=act.reason or "AI_CLOSE")
                pos = await self.repo.get_position(order.position_id) if order.position_id else None
                if pos and pos.status.value != "OPEN":
                    await self.reflection_worker.reflect_closed_position(pos)
                return {"action": atype.value, "symbol": act.symbol, "ok": True, "detail": f"全平 @ {order.avg_fill_price}"}

            if atype == ActionType.PARTIAL_CLOSE and act.symbol:
                order = await broker.close_position(
                    act.symbol, D(act.close_pct or 50), reason=act.reason or "AI_PARTIAL_CLOSE"
                )
                return {
                    "action": atype.value,
                    "symbol": act.symbol,
                    "ok": True,
                    "detail": f"减仓 {act.close_pct}% @ {order.avg_fill_price}",
                }

            if atype == ActionType.MODIFY_TPSL and act.symbol:
                new_sl = D(act.new_stop_loss) if act.new_stop_loss is not None else None
                new_tps = (
                    [TPStage(D(t.price), D(t.close_pct)) for t in act.new_take_profits]
                    if act.new_take_profits
                    else None
                )
                await broker.update_tpsl(act.symbol, new_sl, new_tps)
                pos = next((p for p in open_positions if p.symbol == act.symbol), None)
                if pos:
                    th = await self.repo.get_thesis(pos.thesis_id)
                    if th:
                        if new_sl is not None:
                            th.invalidation_price = new_sl
                        if new_tps is not None:
                            th.tp_stages = new_tps
                        th.latest_management_note = act.reason or "Updated TP/SL"
                        th.updated_at = now
                        await self.repo.upsert_thesis(th)
                return {"action": atype.value, "symbol": act.symbol, "ok": True, "detail": act.reason or "已更新 TPSL"}

            if atype in {ActionType.OPEN_MARKET, ActionType.PLACE_LIMIT_ENTRY}:
                side = Side(act.side or "LONG")
                tp_stages = [TPStage(D(t.price), D(t.close_pct)) for t in (act.take_profits or [])]
                thesis_id = str(uuid.uuid4())
                th_spec = act.thesis
                thesis = TradeThesis(
                    id=thesis_id,
                    mode=mode,
                    symbol=act.symbol or "",
                    side=side,
                    status=ThesisStatus.PENDING,
                    market_regime=th_spec.market_regime if th_spec else "UNSPECIFIED",
                    htf_bias=th_spec.htf_bias if th_spec else side.value,
                    entry_logic=th_spec.entry_logic if th_spec else (act.reason or "AI entry decision"),
                    invalidation_price=D(th_spec.invalidation_price if th_spec else act.stop_loss),
                    tp_stages=tp_stages,
                    expected_horizon=th_spec.expected_horizon if th_spec else "4h-24h",
                    confidence=th_spec.confidence if th_spec else 0.6,
                    latest_management_note=None,
                    created_at=now,
                    updated_at=now,
                )
                await self.repo.upsert_thesis(thesis)

                if atype == ActionType.OPEN_MARKET:
                    res = await broker.open_bracket_order(
                        OpenBracketRequest(
                            symbol=act.symbol or "",
                            side=side,
                            qty=audit.approved_qty,
                            leverage=audit.approved_leverage,
                            stop_loss=D(act.stop_loss),
                            take_profits=tp_stages,
                            thesis_id=thesis_id,
                            entry_price_hint=mark_prices.get(act.symbol or "", Decimal("0")),
                            initial_risk_usdt=audit.approved_risk_usdt or Decimal("0"),
                            liquidation_price_hint=audit.estimated_liq_price or Decimal("0"),
                        )
                    )
                    return {
                        "action": atype.value,
                        "symbol": act.symbol,
                        "ok": True,
                        "detail": f"开仓成交 {res.position.qty_open} @ {res.position.avg_entry_price} ({res.position.leverage}x)",
                    }
                else:
                    exp = (
                        datetime.now(timezone.utc) + timedelta(minutes=act.expire_minutes or 180)
                    ).isoformat()
                    order = await broker.place_limit_bracket_order(
                        LimitBracketRequest(
                            symbol=act.symbol or "",
                            side=side,
                            qty=audit.approved_qty,
                            leverage=audit.approved_leverage,
                            limit_price=D(act.limit_price),
                            stop_loss=D(act.stop_loss),
                            take_profits=tp_stages,
                            thesis_id=thesis_id,
                            expire_at=exp,
                            initial_risk_usdt=audit.approved_risk_usdt or Decimal("0"),
                        )
                    )
                    return {
                        "action": atype.value,
                        "symbol": act.symbol,
                        "ok": True,
                        "detail": f"限价埋伏单 {order.qty} @ {order.requested_price}",
                    }
        except BracketRollbackError as exc:
            logger.critical("Bracket rollback triggered: %s", exc)
            return {"action": atype.value, "symbol": act.symbol, "ok": False, "detail": f"止损挂载失败已回滚: {exc}"}
        except Exception as exc:
            logger.exception("Action execution failed: %s", act)
            return {"action": atype.value, "symbol": act.symbol, "ok": False, "detail": str(exc)}

        return {"action": atype.value, "symbol": act.symbol, "ok": False, "detail": "未执行的动作"}
