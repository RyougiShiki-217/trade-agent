"""Core domain models using Decimal for all monetary and quantity calculations."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, InvalidOperation
from typing import Any

from app.domain.enums import (
    ActionType,
    AlertDirection,
    AlertStatus,
    AuditVerdict,
    BinanceEnv,
    CapitalMode,
    DrawdownStatus,
    EngineState,
    ExecutionMode,
    HazardLevel,
    OrderPurpose,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionStatus,
    Side,
    StrategyStyle,
    ThesisStatus,
    TransferSource,
    TransferType,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def D(value: Decimal | int | float | str | None, default: str = "0") -> Decimal:
    """Safely convert numeric inputs to Decimal without binary float artifacts."""
    if value is None:
        return Decimal(default)
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def quantize_step(qty: Decimal, step_size: Decimal) -> Decimal:
    """Round quantity DOWN to the exchange stepSize."""
    step = D(step_size)
    if step <= Decimal("0"):
        return qty
    return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step


def quantize_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    """Round price to the nearest exchange tickSize."""
    tick = D(tick_size)
    if tick <= Decimal("0"):
        return price
    return (price / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick


def decimal_str(val: Decimal | None) -> str:
    if val is None:
        return "0"
    normalized = val.normalize()
    s = format(normalized, "f")
    return s if s != "-0" else "0"


@dataclass
class SymbolRules:
    symbol: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    maint_margin_rate: Decimal = Decimal("0.004")

    def clamp_qty(self, qty: Decimal) -> Decimal:
        return quantize_step(qty, self.step_size)

    def round_price(self, price: Decimal) -> Decimal:
        return quantize_tick(price, self.tick_size)


DEFAULT_SYMBOL_RULES: dict[str, SymbolRules] = {
    "BTCUSDT": SymbolRules(
        symbol="BTCUSDT",
        tick_size=Decimal("0.1"),
        step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("100"),
        maint_margin_rate=Decimal("0.004"),
    ),
    "ETHUSDT": SymbolRules(
        symbol="ETHUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("20"),
        maint_margin_rate=Decimal("0.005"),
    ),
    "SOLUSDT": SymbolRules(
        symbol="SOLUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        min_notional=Decimal("5"),
        maint_margin_rate=Decimal("0.005"),
    ),
}


def get_symbol_rules(symbol: str, overrides: dict[str, SymbolRules] | None = None) -> SymbolRules:
    sym = symbol.upper()
    if overrides and sym in overrides:
        return overrides[sym]
    if sym in DEFAULT_SYMBOL_RULES:
        return DEFAULT_SYMBOL_RULES[sym]
    return SymbolRules(
        symbol=sym,
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        min_notional=Decimal("5"),
        maint_margin_rate=Decimal("0.01"),
    )


@dataclass
class RiskParams:
    max_leverage: int = 15
    single_risk_pct: float = 2.0
    portfolio_risk_pct: float = 5.0
    max_concurrent_positions: int = 2
    min_sl_pct: float = 0.30
    liq_safety_ratio: float = 0.70
    max_symbol_margin_pct: float = 40.0
    max_total_margin_pct: float = 80.0
    daily_dd_pct: float = 6.0
    cooldown_hours: int = 12
    max_dd_pct: float = 25.0
    min_rr_ratio: float = 1.5
    allow_pyramiding: bool = False
    maker_fee: float = 0.0002
    taker_fee: float = 0.0005
    slippage_bps: float = 2.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_leverage": self.max_leverage,
            "single_risk_pct": self.single_risk_pct,
            "portfolio_risk_pct": self.portfolio_risk_pct,
            "max_concurrent_positions": self.max_concurrent_positions,
            "min_sl_pct": self.min_sl_pct,
            "liq_safety_ratio": self.liq_safety_ratio,
            "max_symbol_margin_pct": self.max_symbol_margin_pct,
            "max_total_margin_pct": self.max_total_margin_pct,
            "daily_dd_pct": self.daily_dd_pct,
            "cooldown_hours": self.cooldown_hours,
            "max_dd_pct": self.max_dd_pct,
            "min_rr_ratio": self.min_rr_ratio,
            "allow_pyramiding": self.allow_pyramiding,
            "maker_fee": self.maker_fee,
            "taker_fee": self.taker_fee,
            "slippage_bps": self.slippage_bps,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RiskParams:
        if not data:
            return cls()
        defaults = cls()
        return cls(
            max_leverage=int(data.get("max_leverage", defaults.max_leverage)),
            single_risk_pct=float(data.get("single_risk_pct", defaults.single_risk_pct)),
            portfolio_risk_pct=float(data.get("portfolio_risk_pct", defaults.portfolio_risk_pct)),
            max_concurrent_positions=int(
                data.get("max_concurrent_positions", defaults.max_concurrent_positions)
            ),
            min_sl_pct=float(data.get("min_sl_pct", defaults.min_sl_pct)),
            liq_safety_ratio=float(data.get("liq_safety_ratio", defaults.liq_safety_ratio)),
            max_symbol_margin_pct=float(
                data.get("max_symbol_margin_pct", defaults.max_symbol_margin_pct)
            ),
            max_total_margin_pct=float(
                data.get("max_total_margin_pct", defaults.max_total_margin_pct)
            ),
            daily_dd_pct=float(data.get("daily_dd_pct", defaults.daily_dd_pct)),
            cooldown_hours=int(data.get("cooldown_hours", defaults.cooldown_hours)),
            max_dd_pct=float(data.get("max_dd_pct", defaults.max_dd_pct)),
            min_rr_ratio=float(data.get("min_rr_ratio", defaults.min_rr_ratio)),
            allow_pyramiding=bool(data.get("allow_pyramiding", defaults.allow_pyramiding)),
            maker_fee=float(data.get("maker_fee", defaults.maker_fee)),
            taker_fee=float(data.get("taker_fee", defaults.taker_fee)),
            slippage_bps=float(data.get("slippage_bps", defaults.slippage_bps)),
        )


STRATEGY_STYLE_PRESETS: dict[StrategyStyle, dict[str, Any]] = {
    StrategyStyle.CONSERVATIVE: {
        "capital_mode": CapitalMode.SIMPLE.value,
        "risk_params": {
            "max_leverage": 6,
            "single_risk_pct": 1.0,
            "portfolio_risk_pct": 2.5,
            "max_concurrent_positions": 1,
            "min_sl_pct": 0.40,
            "max_symbol_margin_pct": 25.0,
            "max_total_margin_pct": 50.0,
            "daily_dd_pct": 3.0,
            "cooldown_hours": 18,
            "max_dd_pct": 12.0,
            "min_rr_ratio": 2.0,
            "allow_pyramiding": False,
        },
    },
    StrategyStyle.BALANCED: {
        "capital_mode": CapitalMode.COMPOUND.value,
        "risk_params": {
            "max_leverage": 15,
            "single_risk_pct": 2.0,
            "portfolio_risk_pct": 5.0,
            "max_concurrent_positions": 2,
            "min_sl_pct": 0.30,
            "max_symbol_margin_pct": 40.0,
            "max_total_margin_pct": 80.0,
            "daily_dd_pct": 6.0,
            "cooldown_hours": 12,
            "max_dd_pct": 25.0,
            "min_rr_ratio": 1.5,
            "allow_pyramiding": False,
        },
    },
    StrategyStyle.AGGRESSIVE: {
        "capital_mode": CapitalMode.COMPOUND.value,
        "risk_params": {
            "max_leverage": 20,
            "single_risk_pct": 3.0,
            "portfolio_risk_pct": 8.0,
            "max_concurrent_positions": 3,
            "min_sl_pct": 0.25,
            "max_symbol_margin_pct": 55.0,
            "max_total_margin_pct": 90.0,
            "daily_dd_pct": 9.0,
            "cooldown_hours": 8,
            "max_dd_pct": 35.0,
            "min_rr_ratio": 1.2,
            "allow_pyramiding": False,
        },
    },
}


def get_strategy_preset(
    style: StrategyStyle | str,
    base_risk: RiskParams | None = None,
    base_capital_mode: CapitalMode = CapitalMode.COMPOUND,
) -> tuple[CapitalMode, RiskParams]:
    """Return recommended (capital_mode, risk_params) merged onto `base_risk` preserving fees/slippage."""
    resolved = (
        style
        if isinstance(style, StrategyStyle)
        else StrategyStyle(str(style).upper().strip())
    )
    if resolved == StrategyStyle.CUSTOM:
        return base_capital_mode, base_risk or RiskParams()
    preset = STRATEGY_STYLE_PRESETS[resolved]
    merged = (base_risk or RiskParams()).to_dict()
    merged.update(preset["risk_params"])
    return CapitalMode(preset["capital_mode"]), RiskParams.from_dict(merged)


def serialize_strategy_presets() -> dict[str, dict[str, Any]]:
    return {
        st.value: {
            "capital_mode": data["capital_mode"],
            "risk_params": dict(data["risk_params"]),
        }
        for st, data in STRATEGY_STYLE_PRESETS.items()
    }


@dataclass
class LLMProviderSlot:
    provider: str = "openai"  # 'openai' | 'anthropic' | 'gemini' | 'deepseek' | 'openrouter' | 'agy_cli'
    model: str = "gpt-4o"
    base_url: str = "https://api.openai.com/v1"
    api_key_enc: str | None = None

    @property
    def is_keyless(self) -> bool:
        return self.provider.lower().strip() in {"agy_cli", "agy"}

    @property
    def is_configured(self) -> bool:
        return self.is_keyless or bool(self.api_key_enc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "api_key_enc": self.api_key_enc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, fallback: LLMProviderSlot | None = None) -> LLMProviderSlot:
        base = fallback or cls()
        if not data:
            return base
        return cls(
            provider=str(data.get("provider", base.provider)),
            model=str(data.get("model", base.model)),
            base_url=str(data.get("base_url", base.base_url)),
            api_key_enc=data.get("api_key_enc", base.api_key_enc),
        )


@dataclass
class LLMConfig:
    chief: LLMProviderSlot = field(
        default_factory=lambda: LLMProviderSlot(
            provider="openai",
            model="gpt-4o",
            base_url="https://api.openai.com/v1",
        )
    )
    helper: LLMProviderSlot = field(
        default_factory=lambda: LLMProviderSlot(
            provider="openai",
            model="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
        )
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "chief": self.chief.to_dict(),
            "helper": self.helper.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> LLMConfig:
        if not data:
            return cls()
        defaults = cls()
        return cls(
            chief=LLMProviderSlot.from_dict(data.get("chief"), defaults.chief),
            helper=LLMProviderSlot.from_dict(data.get("helper"), defaults.helper),
        )


@dataclass
class TPStage:
    price: Decimal
    close_pct: Decimal
    filled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "price": float(self.price),
            "close_pct": float(self.close_pct),
            "filled": self.filled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TPStage:
        return cls(
            price=D(data["price"]),
            close_pct=D(data["close_pct"]),
            filled=bool(data.get("filled", False)),
        )


@dataclass
class SystemConfig:
    engine_state: EngineState
    execution_mode: ExecutionMode
    capital_mode: CapitalMode
    initial_principal_usdt: Decimal
    whitelist_symbols: list[str]
    risk_params: RiskParams
    llm_config: LLMConfig
    binance_api_key_enc: str | None
    binance_api_secret_enc: str | None
    admin_password_hash: str
    cooldown_until: str | None
    hwm_equity_usdt: Decimal
    day_start_equity_usdt: Decimal
    day_start_date_utc: str
    updated_at: str
    binance_env: BinanceEnv = BinanceEnv.MAINNET
    proxy_url_enc: str | None = None
    last_funding_slot: str | None = None
    strategy_style: StrategyStyle = StrategyStyle.BALANCED
    custom_strategy_prompt: str = ""


@dataclass
class AccountBalance:
    total_wallet_balance: Decimal
    available_balance: Decimal
    used_margin: Decimal
    unrealized_pnl: Decimal
    realized_pnl: Decimal = Decimal("0")
    fees_paid: Decimal = Decimal("0")
    funding_paid: Decimal = Decimal("0")
    exchange_wallet_balance: Decimal | None = None


@dataclass
class EquityState:
    principal_usdt: Decimal
    realized_pnl_usdt: Decimal
    unrealized_pnl_usdt: Decimal
    locked_profit_usdt: Decimal
    equity_total_usdt: Decimal
    active_equity_usdt: Decimal
    sizing_base_usdt: Decimal
    capital_mode: CapitalMode
    withdrawn_profit_usdt: Decimal = Decimal("0")


@dataclass
class CapitalAccount:
    mode: ExecutionMode
    principal_usdt: Decimal
    withdrawn_profit_usdt: Decimal = Decimal("0")
    nav_shares: Decimal = Decimal("1000")
    hwm_equity_usdt: Decimal = Decimal("1000")
    day_start_equity_usdt: Decimal = Decimal("1000")
    day_start_date_utc: str = ""
    last_transfer_sync_ms: int | None = None
    sync_floor_ms: int | None = None
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass
class CapitalTransfer:
    id: str
    mode: ExecutionMode
    transfer_type: TransferType
    source: TransferSource
    exchange_tran_id: str | None
    amount_usdt: Decimal
    from_profit_usdt: Decimal
    from_principal_usdt: Decimal
    principal_before: Decimal
    principal_after: Decimal
    equity_before: Decimal
    equity_after: Decimal
    nav_before: Decimal
    nav_after: Decimal
    note: str = ""
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class TradeThesis:
    id: str
    mode: ExecutionMode
    symbol: str
    side: Side
    status: ThesisStatus
    market_regime: str
    htf_bias: str
    entry_logic: str
    invalidation_price: Decimal
    tp_stages: list[TPStage]
    expected_horizon: str
    confidence: float
    latest_management_note: str | None
    created_at: str
    updated_at: str


@dataclass
class Position:
    id: str
    thesis_id: str
    mode: ExecutionMode
    symbol: str
    side: Side
    status: PositionStatus
    leverage: int
    margin_mode: str
    qty_open: Decimal
    qty_remaining: Decimal
    avg_entry_price: Decimal
    avg_exit_price: Decimal | None
    initial_stop_loss: Decimal
    current_stop_loss: Decimal
    liquidation_price: Decimal
    margin_used_usdt: Decimal
    initial_risk_usdt: Decimal
    realized_pnl_usdt: Decimal = Decimal("0")
    unrealized_pnl_usdt: Decimal = Decimal("0")
    fees_paid_usdt: Decimal = Decimal("0")
    funding_paid_usdt: Decimal = Decimal("0")
    mae_price: Decimal | None = None
    mfe_price: Decimal | None = None
    r_multiple: Decimal | None = None
    close_reason: str | None = None
    opened_at: str = field(default_factory=utc_now_iso)
    closed_at: str | None = None


@dataclass
class Order:
    id: str
    client_order_id: str
    exchange_order_id: str | None
    position_id: str | None
    thesis_id: str | None
    mode: ExecutionMode
    symbol: str
    order_purpose: OrderPurpose
    order_type: OrderType
    side: OrderSide
    reduce_only: bool
    requested_price: Decimal | None
    stop_price: Decimal | None
    avg_fill_price: Decimal | None
    qty: Decimal
    filled_qty: Decimal = Decimal("0")
    fee_usdt: Decimal = Decimal("0")
    status: OrderStatus = OrderStatus.NEW
    expire_at: str | None = None
    error_message: str | None = None
    leverage: int | None = None
    initial_risk_usdt: Decimal | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass
class PriceWatchAlert:
    id: str
    mode: ExecutionMode
    symbol: str
    direction: AlertDirection
    price_low: Decimal
    price_high: Decimal
    intent_note: str
    status: AlertStatus
    last_triggered_at: str | None
    expires_at: str
    created_at: str


@dataclass
class EquitySnapshot:
    mode: ExecutionMode
    timestamp: str
    principal_usdt: Decimal
    realized_pnl_usdt: Decimal
    unrealized_pnl_usdt: Decimal
    locked_profit_usdt: Decimal
    equity_total_usdt: Decimal
    sizing_base_usdt: Decimal
    used_margin_usdt: Decimal
    open_risk_usdt: Decimal
    hwm_usdt: Decimal
    drawdown_pct: Decimal
    total_fees_usdt: Decimal = Decimal("0")
    total_funding_usdt: Decimal = Decimal("0")
    nav: Decimal = Decimal("1")
    id: int | None = None


@dataclass
class TradeReflection:
    position_id: str
    mode: ExecutionMode
    symbol: str
    regime_tag: str
    outcome_tag: str
    realized_pnl_usdt: Decimal
    r_multiple: Decimal | None
    mae_pct: Decimal | None
    mfe_pct: Decimal | None
    holding_minutes: int | None
    what_worked: str
    what_failed: str
    actionable_rule: str
    created_at: str
    id: int | None = None


@dataclass
class MacroHazardState:
    hazard_level: HazardLevel = HazardLevel.NORMAL
    summary: str = "No high-impact macro events or black-swan hazards detected."
    next_high_impact_event: str | None = None
    minutes_to_event: int | None = None
    fear_greed_index: int | None = None
    fear_greed_label: str | None = None
    confidence: float = 0.0
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hazard_level": self.hazard_level.value,
            "summary": self.summary,
            "next_high_impact_event": self.next_high_impact_event,
            "minutes_to_event": self.minutes_to_event,
            "fear_greed_index": self.fear_greed_index,
            "fear_greed_label": self.fear_greed_label,
            "confidence": self.confidence,
            "updated_at": self.updated_at,
        }


@dataclass
class OpenBracketRequest:
    symbol: str
    side: Side
    qty: Decimal
    leverage: int
    stop_loss: Decimal
    take_profits: list[TPStage]
    thesis_id: str
    entry_price_hint: Decimal
    initial_risk_usdt: Decimal
    liquidation_price_hint: Decimal


@dataclass
class LimitBracketRequest:
    symbol: str
    side: Side
    qty: Decimal
    leverage: int
    limit_price: Decimal
    stop_loss: Decimal
    take_profits: list[TPStage]
    thesis_id: str
    expire_at: str
    initial_risk_usdt: Decimal


@dataclass
class BracketResult:
    position: Position
    entry_order: Order
    stop_order: Order
    tp_orders: list[Order]


@dataclass
class RiskAuditResult:
    action: ActionType
    symbol: str | None
    verdict: AuditVerdict
    reasons: list[str]
    approved_qty: Decimal | None = None
    approved_leverage: int | None = None
    approved_risk_usdt: Decimal | None = None
    approved_margin_usdt: Decimal | None = None
    estimated_rr: Decimal | None = None
    estimated_liq_price: Decimal | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "symbol": self.symbol,
            "verdict": self.verdict.value,
            "reasons": self.reasons,
            "approved_qty": float(self.approved_qty) if self.approved_qty is not None else None,
            "approved_leverage": self.approved_leverage,
            "approved_risk_usdt": (
                float(self.approved_risk_usdt) if self.approved_risk_usdt is not None else None
            ),
            "approved_margin_usdt": (
                float(self.approved_margin_usdt) if self.approved_margin_usdt is not None else None
            ),
            "estimated_rr": float(self.estimated_rr) if self.estimated_rr is not None else None,
            "estimated_liq_price": (
                float(self.estimated_liq_price) if self.estimated_liq_price is not None else None
            ),
        }


@dataclass
class DrawdownEvaluation:
    status: DrawdownStatus
    daily_drawdown_pct: Decimal
    total_drawdown_pct: Decimal
    new_hwm_usdt: Decimal
    reason: str | None = None
