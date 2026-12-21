"""Pydantic v2 schemas for LLM structured outputs and API requests."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class TPStageSpec(BaseModel):
    price: float = Field(gt=0)
    close_pct: float = Field(gt=0, le=100)


class ThesisSpec(BaseModel):
    market_regime: str = Field(min_length=1, max_length=64)
    htf_bias: str = Field(min_length=1, max_length=32)
    entry_logic: str = Field(min_length=1, max_length=1000)
    invalidation_price: float = Field(gt=0)
    expected_horizon: str = Field(default="1h-24h", max_length=64)
    confidence: float = Field(default=0.6, ge=0.0, le=1.0)


class TraderActionSpec(BaseModel):
    action: Literal[
        "OPEN_MARKET",
        "PLACE_LIMIT_ENTRY",
        "MODIFY_TPSL",
        "PARTIAL_CLOSE",
        "CLOSE_POSITION",
        "CANCEL_PENDING_ORDER",
        "UPSERT_PRICE_ALERT",
        "DELETE_PRICE_ALERT",
        "WAIT_NO_ACTION",
    ]
    symbol: str | None = None
    side: Literal["LONG", "SHORT"] | None = None
    leverage: int | None = Field(default=None, ge=1, le=125)
    limit_price: float | None = Field(default=None, gt=0)
    risk_pct: float | None = Field(default=None, gt=0, le=100)
    qty: float | None = Field(default=None, gt=0)
    stop_loss: float | None = Field(default=None, gt=0)
    take_profits: list[TPStageSpec] | None = None
    expire_minutes: int | None = Field(default=180, ge=5, le=10080)
    thesis: ThesisSpec | None = None

    # Management fields
    new_stop_loss: float | None = Field(default=None, gt=0)
    new_take_profits: list[TPStageSpec] | None = None
    close_pct: float | None = Field(default=None, gt=0, lt=100)
    order_id: str | None = None

    # Alert fields
    alert_id: str | None = None
    direction: Literal["ABOVE", "BELOW", "ENTER_ZONE"] | None = None
    price_low: float | None = Field(default=None, gt=0)
    price_high: float | None = Field(default=None, gt=0)
    intent_note: str | None = Field(default=None, max_length=500)

    # Explanation
    reason: str | None = Field(default=None, max_length=1000)

    @field_validator("symbol")
    @classmethod
    def upper_symbol(cls, v: str | None) -> str | None:
        return v.upper().strip() if v else None


class TraderDecisionOutput(BaseModel):
    market_assessment: str = Field(min_length=1, max_length=2000)
    inner_monologue: str = Field(min_length=1, max_length=4000)
    actions: list[TraderActionSpec] = Field(default_factory=list, max_length=10)


class NewsHazardOutput(BaseModel):
    hazard_level: Literal["NORMAL", "UPCOMING_HIGH_IMPACT_EVENT", "BLACK_SWAN_ALERT"]
    summary: str = Field(min_length=1, max_length=500)
    next_high_impact_event: str | None = None
    minutes_to_event: int | None = None
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class ReflectionOutput(BaseModel):
    outcome_tag: Literal[
        "WIN_EXECUTED_WELL",
        "WIN_LUCKY",
        "LOSS_NORMAL_RISK",
        "LOSS_MISTAKE",
        "BREAKEVEN",
    ]
    what_worked: str = Field(min_length=1, max_length=500)
    what_failed: str = Field(min_length=1, max_length=500)
    actionable_rule: str = Field(min_length=1, max_length=300)
