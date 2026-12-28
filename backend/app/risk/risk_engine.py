"""Deterministic Hard Risk Engine (Rule 0 ~ Rule 6) implemented strictly in Decimal.

No LLM output or prompt instruction can bypass these checks.
"""

from __future__ import annotations

from decimal import Decimal

from app.domain.enums import (
    ActionType,
    AuditVerdict,
    CapitalMode,
    DrawdownStatus,
    EngineState,
    ExecutionMode,
    OrderPurpose,
    OrderSide,
    Side,
    TransferType,
)
from app.domain.models import (
    D,
    DrawdownEvaluation,
    EquityState,
    Order,
    Position,
    RiskAuditResult,
    RiskParams,
    SymbolRules,
    get_symbol_rules,
    quantize_step,
)
from app.domain.schemas import TraderActionSpec


class RiskEngine:
    """Evaluates every AI trading action against deterministic mathematical rules."""

    def __init__(self, symbol_rules_overrides: dict[str, SymbolRules] | None = None) -> None:
        self.symbol_rules_overrides = symbol_rules_overrides or {}

    def rules_for(self, symbol: str) -> SymbolRules:
        return get_symbol_rules(symbol, self.symbol_rules_overrides)

    # ── Rule 0: Equity & Capital Allocation ──────────────────────────────────

    @staticmethod
    def compute_equity_state(
        principal_usdt: Decimal,
        realized_pnl_usdt: Decimal,
        unrealized_pnl_usdt: Decimal,
        capital_mode: CapitalMode,
        withdrawn_profit_usdt: Decimal = Decimal("0"),
    ) -> EquityState:
        p0 = D(principal_usdt)
        realized = D(realized_pnl_usdt)
        withdrawn_profit = D(withdrawn_profit_usdt)
        retained_realized = realized - withdrawn_profit
        unrealized = D(unrealized_pnl_usdt)
        equity_total = p0 + retained_realized + unrealized

        if capital_mode == CapitalMode.SIMPLE:
            locked_profit = max(Decimal("0"), retained_realized)
            active_equity = equity_total - locked_profit
            sizing_base = p0 + min(Decimal("0"), retained_realized) + min(Decimal("0"), unrealized)
        else:
            locked_profit = Decimal("0")
            active_equity = equity_total
            sizing_base = p0 + retained_realized + min(Decimal("0"), unrealized)

        sizing_base = max(Decimal("0"), sizing_base)
        return EquityState(
            principal_usdt=p0,
            realized_pnl_usdt=realized,
            unrealized_pnl_usdt=unrealized,
            locked_profit_usdt=locked_profit,
            equity_total_usdt=equity_total,
            active_equity_usdt=active_equity,
            sizing_base_usdt=sizing_base,
            capital_mode=capital_mode,
            withdrawn_profit_usdt=withdrawn_profit,
        )

    @staticmethod
    def compute_nav(equity_total: Decimal, nav_shares: Decimal) -> Decimal:
        """Compute fund-share NAV (1.0000 baseline); strictly Decimal."""
        shares = D(nav_shares)
        if shares > Decimal("0"):
            return max(Decimal("0"), D(equity_total) / shares)
        return Decimal("1")

    @classmethod
    def apply_transfer_accounting(
        cls,
        *,
        transfer_type: TransferType,
        amount_usdt: Decimal,
        principal_usdt: Decimal,
        withdrawn_profit_usdt: Decimal,
        realized_pnl_usdt: Decimal,
        unrealized_pnl_usdt: Decimal,
        capital_mode: CapitalMode,
        nav_shares: Decimal,
        hwm_equity_usdt: Decimal,
        day_start_equity_usdt: Decimal,
        day_start_date_utc: str,
        today_utc: str,
    ) -> dict[str, Decimal | str]:
        """Compute exact post-transfer principal, profit split, NAV shares, and scaled Rule 6 baselines."""
        amt = D(amount_usdt)
        p_before = D(principal_usdt)
        wp_before = D(withdrawn_profit_usdt)
        realized = D(realized_pnl_usdt)
        unrealized = D(unrealized_pnl_usdt)
        shares_before = D(nav_shares)

        eq_before = cls.compute_equity_state(
            p_before, realized, unrealized, capital_mode, wp_before
        )
        nav_before = (
            cls.compute_nav(eq_before.equity_total_usdt, shares_before)
            if eq_before.equity_total_usdt > Decimal("0") and shares_before > Decimal("0")
            else Decimal("1")
        )

        if transfer_type == TransferType.DEPOSIT:
            from_profit = Decimal("0")
            from_principal = Decimal("0")
            p_after = p_before + amt
            wp_after = wp_before
            cashflow = amt
        else:
            retained_profit_avail = max(Decimal("0"), realized - wp_before)
            from_profit = min(amt, retained_profit_avail)
            from_principal = amt - from_profit
            wp_after = wp_before + from_profit
            p_after = p_before - from_principal
            cashflow = -amt

        eq_after = cls.compute_equity_state(
            p_after, realized, unrealized, capital_mode, wp_after
        )

        if (
            eq_before.equity_total_usdt > Decimal("0")
            and shares_before > Decimal("0")
            and nav_before > Decimal("0")
        ):
            nav_shares_after = shares_before + (cashflow / nav_before)
            if nav_shares_after <= Decimal("0"):
                nav_shares_after = max(Decimal("0"), eq_after.equity_total_usdt)
        else:
            nav_before = Decimal("1")
            nav_shares_after = max(Decimal("0"), eq_after.equity_total_usdt)

        nav_after = (
            cls.compute_nav(eq_after.equity_total_usdt, nav_shares_after)
            if nav_shares_after > Decimal("0")
            else Decimal("1")
        )

        # Rule 6 proportional drawdown baseline scaling (NAV-consistent)
        base_day_start = (
            eq_before.active_equity_usdt
            if day_start_date_utc != today_utc
            else D(day_start_equity_usdt)
        )
        base_hwm = max(D(hwm_equity_usdt), eq_before.active_equity_usdt)
        if eq_before.active_equity_usdt > Decimal("0") and eq_after.active_equity_usdt > Decimal("0"):
            scale = eq_after.active_equity_usdt / eq_before.active_equity_usdt
            hwm_after = base_hwm * scale
            day_start_after = base_day_start * scale
        else:
            hwm_after = max(Decimal("0"), eq_after.active_equity_usdt)
            day_start_after = max(Decimal("0"), eq_after.active_equity_usdt)

        return {
            "from_profit": from_profit,
            "from_principal": from_principal,
            "principal_before": p_before,
            "principal_after": p_after,
            "withdrawn_profit_after": wp_after,
            "equity_before": eq_before.equity_total_usdt,
            "equity_after": eq_after.equity_total_usdt,
            "active_equity_before": eq_before.active_equity_usdt,
            "active_equity_after": eq_after.active_equity_usdt,
            "nav_before": nav_before,
            "nav_after": nav_after,
            "nav_shares_after": nav_shares_after,
            "hwm_after": hwm_after,
            "day_start_after": day_start_after,
            "day_start_date_utc": today_utc,
        }

    # ── Liquidation & Open Risk Math ─────────────────────────────────────────

    @staticmethod
    def estimate_liquidation_price(
        entry_price: Decimal,
        side: Side,
        leverage: int,
        maint_margin_rate: Decimal,
    ) -> Decimal:
        lev = max(1, leverage)
        inv_lev = Decimal("1") / Decimal(lev)
        if side == Side.LONG:
            liq = entry_price * (Decimal("1") - inv_lev + maint_margin_rate)
            return max(Decimal("0"), liq)
        liq = entry_price * (Decimal("1") + inv_lev - maint_margin_rate)
        return liq

    @staticmethod
    def compute_open_risk_for_position(pos: Position, taker_fee: Decimal) -> Decimal:
        direction = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
        price_risk = direction * (pos.avg_entry_price - pos.current_stop_loss) * pos.qty_remaining
        fee_risk = Decimal("2") * pos.avg_entry_price * pos.qty_remaining * taker_fee
        return max(Decimal("0"), price_risk + fee_risk)

    @staticmethod
    def compute_open_risk_for_pending_entry(
        order: Order, stop_loss: Decimal | None, taker_fee: Decimal
    ) -> Decimal:
        if stop_loss is None or order.requested_price is None:
            return Decimal("0")
        entry = order.requested_price
        qty = max(Decimal("0"), order.qty - order.filled_qty)
        direction = Decimal("1") if order.side == OrderSide.BUY else Decimal("-1")
        price_risk = direction * (entry - stop_loss) * qty
        fee_risk = Decimal("2") * entry * qty * taker_fee
        return max(Decimal("0"), price_risk + fee_risk)

    def compute_portfolio_open_risk(
        self,
        open_positions: list[Position],
        pending_entries: list[tuple[Order, Decimal | None]],
        risk_params: RiskParams,
    ) -> Decimal:
        taker_fee = D(risk_params.taker_fee)
        total = Decimal("0")
        for pos in open_positions:
            total += self.compute_open_risk_for_position(pos, taker_fee)
        for order, sl in pending_entries:
            if order.order_purpose == OrderPurpose.ENTRY:
                total += self.compute_open_risk_for_pending_entry(order, sl, taker_fee)
        return total

    @staticmethod
    def compute_weighted_rr(
        entry_price: Decimal,
        stop_loss: Decimal,
        side: Side,
        take_profits: list[tuple[Decimal, Decimal]] | None,
        taker_fee: Decimal,
    ) -> Decimal | None:
        if not take_profits:
            return None
        sl_dist = abs(entry_price - stop_loss)
        unit_risk = sl_dist + Decimal("2") * entry_price * taker_fee
        if unit_risk <= Decimal("0"):
            return None
        total_pct = sum(pct for _, pct in take_profits)
        if total_pct <= Decimal("0"):
            return None
        weighted_reward = Decimal("0")
        for price, pct in take_profits:
            direction = Decimal("1") if side == Side.LONG else Decimal("-1")
            gross_reward = direction * (price - entry_price)
            net_reward = gross_reward - Decimal("2") * entry_price * taker_fee
            weighted_reward += net_reward * (pct / total_pct)
        return weighted_reward / unit_risk

    # ── Rule 6: Drawdown Circuit Breakers ────────────────────────────────────

    @staticmethod
    def evaluate_drawdown(
        day_start_equity: Decimal,
        hwm_equity: Decimal,
        active_equity: Decimal,
        risk_params: RiskParams,
    ) -> DrawdownEvaluation:
        day_start = D(day_start_equity)
        hwm = max(D(hwm_equity), active_equity)
        current = D(active_equity)

        daily_dd_pct = Decimal("0")
        if day_start > Decimal("0") and current < day_start:
            daily_dd_pct = ((day_start - current) / day_start) * Decimal("100")

        total_dd_pct = Decimal("0")
        if hwm > Decimal("0") and current < hwm:
            total_dd_pct = ((hwm - current) / hwm) * Decimal("100")

        if total_dd_pct >= D(risk_params.max_dd_pct):
            return DrawdownEvaluation(
                status=DrawdownStatus.HALTED_CIRCUIT_BREAKER,
                daily_drawdown_pct=daily_dd_pct,
                total_drawdown_pct=total_dd_pct,
                new_hwm_usdt=hwm,
                reason=(
                    f"总高点回撤 {total_dd_pct:.2f}% >= 熔断阈值 {risk_params.max_dd_pct:.2f}%，"
                    "触发紧急全平并锁定停机"
                ),
            )

        if daily_dd_pct >= D(risk_params.daily_dd_pct):
            return DrawdownEvaluation(
                status=DrawdownStatus.COOLDOWN_DAILY_LOSS,
                daily_drawdown_pct=daily_dd_pct,
                total_drawdown_pct=total_dd_pct,
                new_hwm_usdt=hwm,
                reason=(
                    f"单日回撤 {daily_dd_pct:.2f}% >= 冷却阈值 {risk_params.daily_dd_pct:.2f}%，"
                    f"进入 {risk_params.cooldown_hours}h 禁开新仓冷却"
                ),
            )

        return DrawdownEvaluation(
            status=DrawdownStatus.NORMAL,
            daily_drawdown_pct=daily_dd_pct,
            total_drawdown_pct=total_dd_pct,
            new_hwm_usdt=hwm,
        )

    # ── Action Entrypoint ────────────────────────────────────────────────────

    def evaluate_action(
        self,
        action: TraderActionSpec,
        *,
        engine_state: EngineState,
        execution_mode: ExecutionMode,
        whitelist_symbols: list[str],
        risk_params: RiskParams,
        equity: EquityState,
        open_positions: list[Position],
        pending_entries: list[tuple[Order, Decimal | None]],
        mark_prices: dict[str, Decimal],
        live_available_usdt: Decimal | None = None,
        market_data_stale: bool = False,
    ) -> RiskAuditResult:
        atype = ActionType(action.action)

        # Management / read / alert actions
        if atype == ActionType.WAIT_NO_ACTION:
            return RiskAuditResult(atype, None, AuditVerdict.APPROVED, ["观望动作直接放行"])

        if atype in {ActionType.UPSERT_PRICE_ALERT, ActionType.DELETE_PRICE_ALERT}:
            if atype == ActionType.UPSERT_PRICE_ALERT:
                if not action.symbol or action.symbol not in whitelist_symbols:
                    return RiskAuditResult(
                        atype, action.symbol, AuditVerdict.REJECTED, ["闹钟币种不在白名单内"]
                    )
                if action.price_low is None or action.price_high is None or action.price_low > action.price_high:
                    return RiskAuditResult(
                        atype, action.symbol, AuditVerdict.REJECTED, ["价格区间不合法 (low > high)"]
                    )
            return RiskAuditResult(atype, action.symbol, AuditVerdict.APPROVED, ["价格闹钟放行"])

        if atype in {ActionType.CLOSE_POSITION, ActionType.PARTIAL_CLOSE, ActionType.CANCEL_PENDING_ORDER}:
            if atype == ActionType.CANCEL_PENDING_ORDER:
                if not action.order_id:
                    return RiskAuditResult(atype, None, AuditVerdict.REJECTED, ["缺少 order_id"])
                return RiskAuditResult(atype, action.symbol, AuditVerdict.APPROVED, ["撤单放行"])
            if not action.symbol:
                return RiskAuditResult(atype, None, AuditVerdict.REJECTED, ["缺少 symbol"])
            pos = next((p for p in open_positions if p.symbol == action.symbol), None)
            if pos is None:
                return RiskAuditResult(
                    atype, action.symbol, AuditVerdict.REJECTED, [f"无 {action.symbol} 活跃持仓"]
                )
            return RiskAuditResult(atype, action.symbol, AuditVerdict.APPROVED, ["减仓/平仓放行"])

        if atype == ActionType.MODIFY_TPSL:
            return self._evaluate_modify_tpsl(action, open_positions, mark_prices)

        # Opening actions
        if atype in {ActionType.OPEN_MARKET, ActionType.PLACE_LIMIT_ENTRY}:
            return self._evaluate_entry(
                action,
                atype=atype,
                engine_state=engine_state,
                execution_mode=execution_mode,
                whitelist_symbols=whitelist_symbols,
                risk_params=risk_params,
                equity=equity,
                open_positions=open_positions,
                pending_entries=pending_entries,
                mark_prices=mark_prices,
                live_available_usdt=live_available_usdt,
                market_data_stale=market_data_stale,
            )

        return RiskAuditResult(atype, action.symbol, AuditVerdict.REJECTED, ["未知动作类型"])

    # ── Rule 5: MODIFY_TPSL ──────────────────────────────────────────────────

    def _evaluate_modify_tpsl(
        self,
        action: TraderActionSpec,
        open_positions: list[Position],
        mark_prices: dict[str, Decimal],
    ) -> RiskAuditResult:
        atype = ActionType.MODIFY_TPSL
        if not action.symbol:
            return RiskAuditResult(atype, None, AuditVerdict.REJECTED, ["缺少 symbol"])
        pos = next((p for p in open_positions if p.symbol == action.symbol), None)
        if pos is None:
            return RiskAuditResult(
                atype, action.symbol, AuditVerdict.REJECTED, [f"无 {action.symbol} 活跃持仓"]
            )

        reasons: list[str] = []
        if action.new_stop_loss is not None:
            new_sl = D(action.new_stop_loss)
            cur_sl = pos.current_stop_loss
            mark = mark_prices.get(pos.symbol)

            if pos.side == Side.LONG:
                if new_sl < cur_sl:
                    return RiskAuditResult(
                        atype,
                        pos.symbol,
                        AuditVerdict.REJECTED,
                        [f"Rule 5 拦截: 多单严禁下移放大止损 ({new_sl} < {cur_sl})"],
                    )
                if mark is not None and new_sl >= mark:
                    return RiskAuditResult(
                        atype,
                        pos.symbol,
                        AuditVerdict.REJECTED,
                        [f"Rule 5 拦截: 多单新止损 {new_sl} 不得大于等于当前标记价 {mark}"],
                    )
            else:
                if new_sl > cur_sl:
                    return RiskAuditResult(
                        atype,
                        pos.symbol,
                        AuditVerdict.REJECTED,
                        [f"Rule 5 拦截: 空单严禁上移放大止损 ({new_sl} > {cur_sl})"],
                    )
                if mark is not None and new_sl <= mark:
                    return RiskAuditResult(
                        atype,
                        pos.symbol,
                        AuditVerdict.REJECTED,
                        [f"Rule 5 拦截: 空单新止损 {new_sl} 不得小于等于当前标记价 {mark}"],
                    )
            reasons.append(f"止损合法收紧: {cur_sl} -> {new_sl}")

        if action.new_take_profits:
            total_pct = sum(tp.close_pct for tp in action.new_take_profits)
            if total_pct > 100.01:
                return RiskAuditResult(
                    atype, pos.symbol, AuditVerdict.REJECTED, [f"止盈比例总和 {total_pct}% > 100%"]
                )
            reasons.append("止盈目标更新合法")

        if not reasons:
            return RiskAuditResult(atype, pos.symbol, AuditVerdict.REJECTED, ["未提供止盈或止损更新"])

        return RiskAuditResult(atype, pos.symbol, AuditVerdict.APPROVED, reasons)

    # ── Rules 0~5: OPEN_MARKET / PLACE_LIMIT_ENTRY ───────────────────────────

    def _evaluate_entry(
        self,
        action: TraderActionSpec,
        *,
        atype: ActionType,
        engine_state: EngineState,
        execution_mode: ExecutionMode,
        whitelist_symbols: list[str],
        risk_params: RiskParams,
        equity: EquityState,
        open_positions: list[Position],
        pending_entries: list[tuple[Order, Decimal | None]],
        mark_prices: dict[str, Decimal],
        live_available_usdt: Decimal | None,
        market_data_stale: bool,
    ) -> RiskAuditResult:
        symbol = action.symbol
        reasons: list[str] = []
        clamped = False

        if engine_state != EngineState.RUNNING:
            return RiskAuditResult(
                atype, symbol, AuditVerdict.REJECTED, [f"引擎状态 {engine_state.value} 禁止开新仓"]
            )
        if market_data_stale:
            return RiskAuditResult(
                atype, symbol, AuditVerdict.REJECTED, ["行情数据断流超过阈值，禁止开新仓"]
            )
        if not symbol or symbol not in whitelist_symbols:
            return RiskAuditResult(
                atype, symbol, AuditVerdict.REJECTED, [f"{symbol} 不在白名单 {whitelist_symbols} 内"]
            )
        if action.side is None:
            return RiskAuditResult(atype, symbol, AuditVerdict.REJECTED, ["缺少开仓方向 side"])
        side = Side(action.side)

        # Rule 0: Positive sizing base
        e_base = equity.sizing_base_usdt
        if e_base <= Decimal("0"):
            return RiskAuditResult(
                atype, symbol, AuditVerdict.REJECTED, ["Rule 0 拦截: 可用下单基数 E_base <= 0"]
            )

        # Entry price
        if atype == ActionType.PLACE_LIMIT_ENTRY:
            if action.limit_price is None:
                return RiskAuditResult(
                    atype, symbol, AuditVerdict.REJECTED, ["限价开仓缺少 limit_price"]
                )
            entry_price = D(action.limit_price)
        else:
            mark = mark_prices.get(symbol)
            if mark is None or mark <= Decimal("0"):
                return RiskAuditResult(
                    atype, symbol, AuditVerdict.REJECTED, [f"缺少 {symbol} 实时标记价格"]
                )
            entry_price = mark

        # Rule 1: Mandatory stop_loss on valid side
        if action.stop_loss is None:
            return RiskAuditResult(
                atype, symbol, AuditVerdict.REJECTED, ["Rule 1 拦截: 开仓强制要求携带 stop_loss"]
            )
        stop_loss = D(action.stop_loss)
        if side == Side.LONG and stop_loss >= entry_price:
            return RiskAuditResult(
                atype, symbol, AuditVerdict.REJECTED, [f"Rule 1 拦截: 多单止损 {stop_loss} >= 入场价 {entry_price}"]
            )
        if side == Side.SHORT and stop_loss <= entry_price:
            return RiskAuditResult(
                atype, symbol, AuditVerdict.REJECTED, [f"Rule 1 拦截: 空单止损 {stop_loss} <= 入场价 {entry_price}"]
            )

        # Rule 1b: Minimum stop distance
        sl_dist = abs(entry_price - stop_loss)
        sl_dist_pct = (sl_dist / entry_price) * Decimal("100")
        min_sl_pct = D(risk_params.min_sl_pct)
        if sl_dist_pct < min_sl_pct:
            return RiskAuditResult(
                atype,
                symbol,
                AuditVerdict.REJECTED,
                [f"Rule 1 拦截: 止损距离 {sl_dist_pct:.3f}% < 最小阈值 {min_sl_pct:.3f}%"],
            )

        # Rule 5: Check existing position on same symbol (anti-martingale / one-way mode)
        existing_pos = next((p for p in open_positions if p.symbol == symbol), None)
        if existing_pos is not None:
            if existing_pos.side != side:
                return RiskAuditResult(
                    atype,
                    symbol,
                    AuditVerdict.REJECTED,
                    [f"Rule 5 拦截: {symbol} 已存在反向 {existing_pos.side.value} 持仓，请先平仓"],
                )
            if not risk_params.allow_pyramiding:
                return RiskAuditResult(
                    atype,
                    symbol,
                    AuditVerdict.REJECTED,
                    [f"Rule 5 拦截: 已关闭顺势加仓，且 {symbol} 已有同向持仓"],
                )
            if existing_pos.unrealized_pnl_usdt <= Decimal("0"):
                return RiskAuditResult(
                    atype,
                    symbol,
                    AuditVerdict.REJECTED,
                    [
                        f"Rule 5 反马丁拦截: {symbol} 持仓浮亏 ({existing_pos.unrealized_pnl_usdt:.2f} USDT)，"
                        "严禁逆势加仓摊平"
                    ],
                )

        # Rule 4a: Max concurrent distinct symbols
        active_symbols = {p.symbol for p in open_positions}
        for pending_order, _ in pending_entries:
            if pending_order.order_purpose == OrderPurpose.ENTRY:
                active_symbols.add(pending_order.symbol)
        if symbol not in active_symbols and len(active_symbols) >= risk_params.max_concurrent_positions:
            return RiskAuditResult(
                atype,
                symbol,
                AuditVerdict.REJECTED,
                [
                    f"Rule 4 拦截: 当前并发持仓/挂单币种数 {len(active_symbols)} "
                    f">= 上限 {risk_params.max_concurrent_positions}"
                ],
            )

        # Rule 3a: Leverage clamp
        req_leverage = int(action.leverage or 1)
        leverage = max(1, min(req_leverage, risk_params.max_leverage))
        if leverage != req_leverage:
            clamped = True
            reasons.append(f"Rule 3 钳制: 杠杆 {req_leverage}x -> {leverage}x (上限)")

        # Rule 1c: Liquidation safety buffer (clamp leverage down if needed)
        sym_rules = self.rules_for(symbol)
        liq_ratio = D(risk_params.liq_safety_ratio)
        liq_price = self.estimate_liquidation_price(
            entry_price, side, leverage, sym_rules.maint_margin_rate
        )
        if sl_dist > liq_ratio * abs(entry_price - liq_price):
            found_safe_lev = None
            for cand in range(leverage - 1, 0, -1):
                cand_liq = self.estimate_liquidation_price(
                    entry_price, side, cand, sym_rules.maint_margin_rate
                )
                if sl_dist <= liq_ratio * abs(entry_price - cand_liq):
                    found_safe_lev = cand
                    liq_price = cand_liq
                    break
            if found_safe_lev is None:
                return RiskAuditResult(
                    atype,
                    symbol,
                    AuditVerdict.REJECTED,
                    [
                        f"Rule 1 拦截: 即使降至 1x 杠杆，止损距离 {sl_dist_pct:.2f}% "
                        f"仍超过强平安全缓冲 {liq_ratio * 100:.0f}%"
                    ],
                )
            reasons.append(f"Rule 1 钳制: 为满足强平安全垫，杠杆 {leverage}x -> {found_safe_lev}x")
            leverage = found_safe_lev
            clamped = True

        # Check Reward:Risk ratio on TP stages
        taker_fee = D(risk_params.taker_fee)
        tp_pairs = None
        if action.take_profits:
            total_tp_pct = sum(tp.close_pct for tp in action.take_profits)
            if total_tp_pct > 100.01:
                return RiskAuditResult(
                    atype, symbol, AuditVerdict.REJECTED, [f"止盈比例总和 {total_tp_pct}% > 100%"]
                )
            tp_pairs = [(D(tp.price), D(tp.close_pct)) for tp in action.take_profits]
            for tp_p, _ in tp_pairs:
                if side == Side.LONG and tp_p <= entry_price:
                    return RiskAuditResult(
                        atype, symbol, AuditVerdict.REJECTED, [f"多单止盈价 {tp_p} <= 入场价 {entry_price}"]
                    )
                if side == Side.SHORT and tp_p >= entry_price:
                    return RiskAuditResult(
                        atype, symbol, AuditVerdict.REJECTED, [f"空单止盈价 {tp_p} >= 入场价 {entry_price}"]
                    )
        est_rr = self.compute_weighted_rr(entry_price, stop_loss, side, tp_pairs, taker_fee)
        if est_rr is not None and est_rr < D(risk_params.min_rr_ratio):
            return RiskAuditResult(
                atype,
                symbol,
                AuditVerdict.REJECTED,
                [f"预期盈亏比 {est_rr:.2f} < 最低要求 {risk_params.min_rr_ratio:.2f}"],
                estimated_rr=est_rr,
            )

        # Rule 2: Risk-based position sizing
        unit_risk = sl_dist + Decimal("2") * entry_price * taker_fee
        r_single = D(risk_params.single_risk_pct) / Decimal("100")
        req_risk_pct = (
            D(action.risk_pct) / Decimal("100") if action.risk_pct is not None else r_single
        )
        r_eff = min(req_risk_pct, r_single)
        if req_risk_pct > r_single:
            clamped = True
            reasons.append(
                f"Rule 2 钳制: 单笔风险 {req_risk_pct * 100:.2f}% -> {r_single * 100:.2f}%"
            )
        r_max_usdt = e_base * r_eff
        q_max_by_risk = r_max_usdt / unit_risk

        if action.qty is not None:
            req_qty = D(action.qty)
            if req_qty > q_max_by_risk:
                qty = q_max_by_risk
                clamped = True
                reasons.append(f"Rule 2 钳制: 请求数量 {req_qty} > 以损定量上限 {q_max_by_risk:.6f}")
            else:
                qty = req_qty
        else:
            qty = q_max_by_risk

        # Rule 4b: Portfolio Open Risk Budget
        existing_open_risk = self.compute_portfolio_open_risk(
            open_positions, pending_entries, risk_params
        )
        portfolio_cap_usdt = e_base * (D(risk_params.portfolio_risk_pct) / Decimal("100"))
        remaining_risk_budget = portfolio_cap_usdt - existing_open_risk
        if remaining_risk_budget <= Decimal("0"):
            return RiskAuditResult(
                atype,
                symbol,
                AuditVerdict.REJECTED,
                [
                    f"Rule 4 拦截: 组合总风险敞口已满 ({existing_open_risk:.2f} / "
                    f"{portfolio_cap_usdt:.2f} USDT)"
                ],
            )
        if qty * unit_risk > remaining_risk_budget:
            qty = remaining_risk_budget / unit_risk
            clamped = True
            reasons.append(
                f"Rule 4 钳制: 按剩余组合风险预算 {remaining_risk_budget:.2f} USDT 缩减数量"
            )

        # Rule 3b: Per-symbol margin & total margin caps
        sym_used_margin = sum(
            (p.margin_used_usdt for p in open_positions if p.symbol == symbol), Decimal("0")
        )
        total_used_margin = sum((p.margin_used_usdt for p in open_positions), Decimal("0"))
        for pending_order, _ in pending_entries:
            if pending_order.order_purpose == OrderPurpose.ENTRY and pending_order.requested_price:
                est_m = (pending_order.requested_price * pending_order.qty) / Decimal(
                    max(1, risk_params.max_leverage)
                )
                total_used_margin += est_m
                if pending_order.symbol == symbol:
                    sym_used_margin += est_m

        max_sym_margin = e_base * (D(risk_params.max_symbol_margin_pct) / Decimal("100"))
        max_total_margin = e_base * (D(risk_params.max_total_margin_pct) / Decimal("100"))
        avail_margin = min(max_sym_margin - sym_used_margin, max_total_margin - total_used_margin)
        if avail_margin <= Decimal("0"):
            return RiskAuditResult(
                atype,
                symbol,
                AuditVerdict.REJECTED,
                ["Rule 3 拦截: 单币种或总保证金占用已达上限"],
            )
        max_qty_by_margin = (avail_margin * Decimal(leverage)) / entry_price
        if qty > max_qty_by_margin:
            qty = max_qty_by_margin
            clamped = True
            reasons.append(
                f"Rule 3 钳制: 受保证金上限约束 ({avail_margin:.2f} USDT)，缩减数量"
            )

        # Quantize down to stepSize and validate minQty / minNotional
        qty = quantize_step(qty, sym_rules.step_size)
        notional = qty * entry_price
        if qty < sym_rules.min_qty or notional < sym_rules.min_notional:
            return RiskAuditResult(
                atype,
                symbol,
                AuditVerdict.REJECTED,
                [
                    f"Rule 2 拦截: 最终数量 {qty} (名义价值 {notional:.2f} USDT) 低于交易所最小限制 "
                    f"(minQty={sym_rules.min_qty}, minNotional={sym_rules.min_notional})"
                ],
            )

        req_margin = notional / Decimal(leverage)
        est_risk = qty * unit_risk

        # Rule 0b: Live exchange available balance guard
        if execution_mode == ExecutionMode.LIVE and live_available_usdt is not None:
            needed = req_margin * Decimal("1.05")
            if live_available_usdt < needed:
                return RiskAuditResult(
                    atype,
                    symbol,
                    AuditVerdict.REJECTED,
                    [
                        f"Rule 0 拦截: 币安合约可用余额 {live_available_usdt:.2f} USDT "
                        f"< 所需保证金x1.05 ({needed:.2f} USDT)"
                    ],
                )

        if not reasons:
            reasons.append("全部硬风控规则校验通过")

        return RiskAuditResult(
            action=atype,
            symbol=symbol,
            verdict=AuditVerdict.CLAMPED if clamped else AuditVerdict.APPROVED,
            reasons=reasons,
            approved_qty=qty,
            approved_leverage=leverage,
            approved_risk_usdt=est_risk,
            approved_margin_usdt=req_margin,
            estimated_rr=est_rr,
            estimated_liq_price=liq_price,
        )
