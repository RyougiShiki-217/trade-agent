"""Post-trade asynchronous reflection generator and episodic memory retriever."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import Decimal

from app.cognitive.llm_router import LLMRouter
from app.cognitive.prompts import HELPER_REFLECTION_SYSTEM_PROMPT
from app.db.repositories import Repository
from app.domain.enums import DecisionRole, ExecutionMode, Side
from app.domain.models import Position, TradeReflection, utc_now_iso
from app.domain.schemas import ReflectionOutput

logger = logging.getLogger(__name__)


def _calc_mae_mfe_pct(pos: Position) -> tuple[Decimal | None, Decimal | None]:
    if pos.avg_entry_price <= 0:
        return None, None
    direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
    mae_pct = (
        direction * (pos.mae_price - pos.avg_entry_price) / pos.avg_entry_price * Decimal("100")
        if pos.mae_price is not None
        else None
    )
    mfe_pct = (
        direction * (pos.mfe_price - pos.avg_entry_price) / pos.avg_entry_price * Decimal("100")
        if pos.mfe_price is not None
        else None
    )
    return mae_pct, mfe_pct


def _calc_holding_minutes(pos: Position) -> int | None:
    if not pos.closed_at:
        return None
    try:
        t0 = datetime.fromisoformat(pos.opened_at)
        t1 = datetime.fromisoformat(pos.closed_at)
        return max(0, int((t1 - t0).total_seconds() // 60))
    except Exception:
        return None


def _deterministic_fallback(pos: Position, r_mult: Decimal | None) -> ReflectionOutput:
    pnl = pos.realized_pnl_usdt
    if r_mult is not None and r_mult >= Decimal("0.8"):
        tag = "WIN_EXECUTED_WELL"
        worked = f"顺势执行并实现 {r_mult:.2f}R 正收益。"
        failed = "继续关注是否过早止盈导致错失更大趋势段。"
        rule = "盈利达 1R 后及时推保本损并保留尾仓跟踪结构。"
    elif pnl > Decimal("0"):
        tag = "WIN_LUCKY"
        worked = f"成功落袋盈利 {pnl:.2f} USDT。"
        failed = "实际盈亏比偏小，需核查入场位置与目标设置。"
        rule = "仅在预期盈亏比 >= 1.5 时扣动扳机。"
    elif pnl < Decimal("-0.5"):
        tag = "LOSS_NORMAL_RISK"
        worked = f"严格按硬风控止损控制亏损于 {pnl:.2f} USDT，未扛单。"
        failed = f"入场时机或止损缓冲偏弱（平仓原因：{pos.close_reason}）。"
        rule = "确认 4H/1H 共振且 CVD 未背离后再顺势入场。"
    else:
        tag = "BREAKEVEN"
        worked = "及时保本离场保护本金。"
        failed = "行情缺乏动能或入场略早。"
        rule = "震荡区间内耐心等待边缘价格闹钟触发。"
    return ReflectionOutput(
        outcome_tag=tag,
        what_worked=worked,
        what_failed=failed,
        actionable_rule=rule,
    )


class ReflectionWorker:
    """Generates structured post-trade reflections stored in trade_reflections."""

    def __init__(self, repo: Repository, llm_router: LLMRouter) -> None:
        self.repo = repo
        self.llm_router = llm_router

    async def reflect_closed_position(self, pos: Position) -> TradeReflection:
        thesis = await self.repo.get_thesis(pos.thesis_id)
        regime_tag = thesis.market_regime if thesis else "UNKNOWN"
        mae_pct, mfe_pct = _calc_mae_mfe_pct(pos)
        holding_min = _calc_holding_minutes(pos)
        r_mult = pos.r_multiple

        cfg = await self.repo.get_config()
        slot = cfg.llm_config.helper
        payload = {
            "symbol": pos.symbol,
            "side": pos.side.value,
            "leverage": pos.leverage,
            "avg_entry": float(pos.avg_entry_price),
            "avg_exit": float(pos.avg_exit_price) if pos.avg_exit_price is not None else None,
            "realized_pnl_usdt": round(float(pos.realized_pnl_usdt), 2),
            "fees_paid_usdt": round(float(pos.fees_paid_usdt), 2),
            "funding_paid_usdt": round(float(pos.funding_paid_usdt), 2),
            "r_multiple": round(float(r_mult), 2) if r_mult is not None else None,
            "mae_pct": round(float(mae_pct), 2) if mae_pct is not None else None,
            "mfe_pct": round(float(mfe_pct), 2) if mfe_pct is not None else None,
            "holding_minutes": holding_min,
            "close_reason": pos.close_reason,
            "thesis": {
                "market_regime": regime_tag,
                "htf_bias": thesis.htf_bias if thesis else None,
                "entry_logic": thesis.entry_logic if thesis else None,
                "invalidation_price": float(thesis.invalidation_price) if thesis else None,
            },
        }

        output: ReflectionOutput | None = None
        if slot.is_configured:
            res = await self.llm_router.invoke_structured(
                slot,
                HELPER_REFLECTION_SYSTEM_PROMPT,
                json.dumps(payload, ensure_ascii=False),
                ReflectionOutput,
                temperature=0.2,
            )
            await self.repo.insert_decision_log(
                mode=pos.mode,
                role=DecisionRole.HELPER_REFLECTION.value,
                trigger_type="ORDER_FILL_OR_CLOSE",
                trigger_summary=f"平仓复盘 {pos.symbol}",
                model_name=res.model_name,
                market_assessment=res.parsed.outcome_tag if res.parsed else None,
                inner_monologue=res.parsed.actionable_rule if res.parsed else res.error,
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
                cached_tokens=res.cached_tokens,
                cost_usd=res.cost_usd,
                latency_ms=res.latency_ms,
                status=res.status,
            )
            output = res.parsed

        if output is None:
            output = _deterministic_fallback(pos, r_mult)

        ref = TradeReflection(
            position_id=pos.id,
            mode=pos.mode,
            symbol=pos.symbol,
            regime_tag=regime_tag,
            outcome_tag=output.outcome_tag,
            realized_pnl_usdt=pos.realized_pnl_usdt,
            r_multiple=r_mult,
            mae_pct=mae_pct,
            mfe_pct=mfe_pct,
            holding_minutes=holding_min,
            what_worked=output.what_worked,
            what_failed=output.what_failed,
            actionable_rule=output.actionable_rule,
            created_at=utc_now_iso(),
        )
        await self.repo.upsert_reflection(ref)
        return ref

    async def retrieve_lessons(
        self, mode: ExecutionMode, active_regimes: list[str] | None = None, limit: int = 5
    ) -> list[TradeReflection]:
        return await self.repo.retrieve_relevant_reflections(mode, active_regimes, limit=limit)
