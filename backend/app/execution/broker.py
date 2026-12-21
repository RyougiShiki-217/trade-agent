"""Unified IBroker abstract protocol shared by PaperBroker and BinanceLiveBroker."""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from app.domain.models import (
    AccountBalance,
    BracketResult,
    LimitBracketRequest,
    OpenBracketRequest,
    Order,
    Position,
    TPStage,
)


class BracketRollbackError(RuntimeError):
    """Raised when entry succeeded but protective SL failed and emergency close rolled back."""


class IBroker(Protocol):
    async def initialize(self, symbols: list[str]) -> None: ...
    async def get_account_balance(self) -> AccountBalance: ...
    async def get_positions(self) -> list[Position]: ...
    async def get_open_orders(self, symbol: str | None = None) -> list[Order]: ...
    async def set_leverage_and_margin_mode(self, symbol: str, leverage: int) -> None: ...
    async def open_bracket_order(self, req: OpenBracketRequest) -> BracketResult: ...
    async def place_limit_bracket_order(self, req: LimitBracketRequest) -> Order: ...
    async def update_tpsl(
        self,
        symbol: str,
        new_sl: Decimal | None,
        new_tps: list[TPStage] | None,
    ) -> None: ...
    async def close_position(
        self,
        symbol: str,
        close_pct: Decimal = Decimal("100"),
        reason: str = "AI_CLOSE",
    ) -> Order: ...
    async def cancel_order(self, symbol: str, order_id: str) -> None: ...
    async def emergency_close_all(self, reason: str) -> list[Order]: ...
