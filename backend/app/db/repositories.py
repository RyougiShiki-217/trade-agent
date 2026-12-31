"""Structured CRUD repositories for all 8 SQLite tables."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.db.database import Database
from app.domain.enums import (
    AlertDirection,
    AlertStatus,
    BinanceEnv,
    CapitalMode,
    EngineState,
    ExecutionMode,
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
from app.domain.models import (
    D,
    CapitalAccount,
    CapitalTransfer,
    EquitySnapshot,
    LLMConfig,
    Order,
    Position,
    PriceWatchAlert,
    RiskParams,
    SystemConfig,
    TPStage,
    TradeReflection,
    TradeThesis,
    utc_now_iso,
)


class Repository:
    """Unified async repository over the single SQLite WAL connection."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ── system_config ────────────────────────────────────────────────────────

    async def get_config(self) -> SystemConfig:
        cur = await self.db.conn.execute("SELECT * FROM system_config WHERE id = 1")
        row = await cur.fetchone()
        if row is None:
            raise RuntimeError("system_config row 1 missing")
        raw_env = str(row["binance_env"] or "MAINNET").upper()
        if raw_env == "TESTNET":
            binance_env = BinanceEnv.DEMO
        elif raw_env == "DEMO":
            binance_env = BinanceEnv.DEMO
        else:
            binance_env = BinanceEnv.MAINNET
        raw_style = str(row["strategy_style"] or "BALANCED").upper() if "strategy_style" in row.keys() else "BALANCED"
        try:
            strategy_style = StrategyStyle(raw_style)
        except ValueError:
            strategy_style = StrategyStyle.BALANCED
        custom_strategy_prompt = (
            str(row["custom_strategy_prompt"] or "")
            if "custom_strategy_prompt" in row.keys()
            else ""
        )
        return SystemConfig(
            engine_state=EngineState(row["engine_state"]),
            execution_mode=ExecutionMode(row["execution_mode"]),
            capital_mode=CapitalMode(row["capital_mode"]),
            initial_principal_usdt=D(row["initial_principal_usdt"]),
            whitelist_symbols=json.loads(row["whitelist_symbols_json"]),
            risk_params=RiskParams.from_dict(json.loads(row["risk_params_json"])),
            llm_config=LLMConfig.from_dict(json.loads(row["llm_config_json"])),
            binance_api_key_enc=row["binance_api_key_enc"],
            binance_api_secret_enc=row["binance_api_secret_enc"],
            admin_password_hash=row["admin_password_hash"],
            cooldown_until=row["cooldown_until"],
            hwm_equity_usdt=D(row["hwm_equity_usdt"]),
            day_start_equity_usdt=D(row["day_start_equity_usdt"]),
            day_start_date_utc=row["day_start_date_utc"],
            updated_at=row["updated_at"],
            binance_env=binance_env,
            proxy_url_enc=row["proxy_url_enc"],
            last_funding_slot=row["last_funding_slot"],
            strategy_style=strategy_style,
            custom_strategy_prompt=custom_strategy_prompt,
        )

    async def update_config(self, **fields: Any) -> SystemConfig:
        allowed_map = {
            "engine_state": lambda v: v.value if isinstance(v, EngineState) else v,
            "execution_mode": lambda v: v.value if isinstance(v, ExecutionMode) else v,
            "capital_mode": lambda v: v.value if isinstance(v, CapitalMode) else v,
            "strategy_style": lambda v: v.value if isinstance(v, StrategyStyle) else str(v).upper(),
            "custom_strategy_prompt": lambda v: str(v or ""),
            "initial_principal_usdt": lambda v: float(D(v)),
            "whitelist_symbols": lambda v: json.dumps([s.upper().strip() for s in v]),
            "risk_params": lambda v: json.dumps(v.to_dict() if isinstance(v, RiskParams) else v),
            "llm_config": lambda v: json.dumps(v.to_dict() if isinstance(v, LLMConfig) else v),
            "binance_api_key_enc": lambda v: v,
            "binance_api_secret_enc": lambda v: v,
            "binance_env": lambda v: v.value if isinstance(v, BinanceEnv) else str(v).upper(),
            "proxy_url_enc": lambda v: v,
            "last_funding_slot": lambda v: v,
            "admin_password_hash": lambda v: v,
            "cooldown_until": lambda v: v,
            "hwm_equity_usdt": lambda v: float(D(v)),
            "day_start_equity_usdt": lambda v: float(D(v)),
            "day_start_date_utc": lambda v: v,
        }
        col_map = {
            "whitelist_symbols": "whitelist_symbols_json",
            "risk_params": "risk_params_json",
            "llm_config": "llm_config_json",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for k, v in fields.items():
            if k not in allowed_map:
                raise ValueError(f"Unsupported config field: {k}")
            col = col_map.get(k, k)
            assignments.append(f"{col} = ?")
            values.append(allowed_map[k](v))
        if not assignments:
            return await self.get_config()
        assignments.append("updated_at = ?")
        values.append(utc_now_iso())
        sql = f"UPDATE system_config SET {', '.join(assignments)} WHERE id = 1"
        await self.db.conn.execute(sql, tuple(values))
        # Keep active mode's capital_accounts row in sync when capital fields are updated directly
        if "execution_mode" not in fields:
            cap_fields = {
                "initial_principal_usdt",
                "hwm_equity_usdt",
                "day_start_equity_usdt",
                "day_start_date_utc",
            }
            if cap_fields.intersection(fields.keys()):
                cur_m = await self.db.conn.execute(
                    "SELECT execution_mode FROM system_config WHERE id = 1"
                )
                row_m = await cur_m.fetchone()
                if row_m is not None:
                    active_mode = ExecutionMode(row_m[0])
                    cap_sets: list[str] = []
                    cap_vals: list[Any] = []
                    if "initial_principal_usdt" in fields:
                        p_val = float(D(fields["initial_principal_usdt"]))
                        cap_sets.append("principal_usdt = ?")
                        cap_vals.append(p_val)
                        if not await self._has_ledger_activity_uncommitted(active_mode):
                            cap_sets.append("nav_shares = ?")
                            cap_vals.append(p_val)
                    if "hwm_equity_usdt" in fields:
                        cap_sets.append("hwm_equity_usdt = ?")
                        cap_vals.append(float(D(fields["hwm_equity_usdt"])))
                    if "day_start_equity_usdt" in fields:
                        cap_sets.append("day_start_equity_usdt = ?")
                        cap_vals.append(float(D(fields["day_start_equity_usdt"])))
                    if "day_start_date_utc" in fields:
                        cap_sets.append("day_start_date_utc = ?")
                        cap_vals.append(fields["day_start_date_utc"])
                    if cap_sets:
                        cap_sets.append("updated_at = ?")
                        cap_vals.append(utc_now_iso())
                        cap_vals.append(active_mode.value)
                        await self.db.conn.execute(
                            f"UPDATE capital_accounts SET {', '.join(cap_sets)} WHERE mode = ?",
                            tuple(cap_vals),
                        )
        await self.db.conn.commit()
        return await self.get_config()

    async def _has_ledger_activity_uncommitted(self, mode: ExecutionMode) -> bool:
        cur1 = await self.db.conn.execute(
            "SELECT 1 FROM positions WHERE mode = ? LIMIT 1", (mode.value,)
        )
        if await cur1.fetchone() is not None:
            return True
        cur2 = await self.db.conn.execute(
            "SELECT 1 FROM capital_transfers WHERE mode = ? LIMIT 1", (mode.value,)
        )
        return await cur2.fetchone() is not None

    async def has_ledger_activity(self, mode: ExecutionMode) -> bool:
        """Return True if any position or capital transfer exists for the given mode."""
        return await self._has_ledger_activity_uncommitted(mode)

    # ── capital_accounts ─────────────────────────────────────────────────────

    @staticmethod
    def _row_to_capital_account(r: Any) -> CapitalAccount:
        cols = set(r.keys())
        return CapitalAccount(
            mode=ExecutionMode(r["mode"]),
            principal_usdt=D(r["principal_usdt"]),
            withdrawn_profit_usdt=D(r["withdrawn_profit_usdt"]),
            nav_shares=D(r["nav_shares"]),
            hwm_equity_usdt=D(r["hwm_equity_usdt"]),
            day_start_equity_usdt=D(r["day_start_equity_usdt"]),
            day_start_date_utc=str(r["day_start_date_utc"]),
            last_transfer_sync_ms=(
                int(r["last_transfer_sync_ms"]) if r["last_transfer_sync_ms"] is not None else None
            ),
            sync_floor_ms=(
                int(r["sync_floor_ms"])
                if "sync_floor_ms" in cols and r["sync_floor_ms"] is not None
                else None
            ),
            updated_at=str(r["updated_at"]),
        )

    async def get_capital_account(self, mode: ExecutionMode) -> CapitalAccount:
        cur = await self.db.conn.execute(
            "SELECT * FROM capital_accounts WHERE mode = ?", (mode.value,)
        )
        row = await cur.fetchone()
        if row is not None:
            return self._row_to_capital_account(row)
        cfg = await self.get_config()
        acc = CapitalAccount(
            mode=mode,
            principal_usdt=cfg.initial_principal_usdt,
            withdrawn_profit_usdt=Decimal("0"),
            nav_shares=cfg.initial_principal_usdt,
            hwm_equity_usdt=cfg.hwm_equity_usdt,
            day_start_equity_usdt=cfg.day_start_equity_usdt,
            day_start_date_utc=cfg.day_start_date_utc,
            last_transfer_sync_ms=None,
            sync_floor_ms=None,
            updated_at=utc_now_iso(),
        )
        return await self.upsert_capital_account(acc, mirror_to_config=False)

    async def upsert_capital_account(
        self, acc: CapitalAccount, *, mirror_to_config: bool = True
    ) -> CapitalAccount:
        acc.updated_at = utc_now_iso()
        await self.db.conn.execute(
            """
            INSERT INTO capital_accounts (
                mode, principal_usdt, withdrawn_profit_usdt, nav_shares,
                hwm_equity_usdt, day_start_equity_usdt, day_start_date_utc,
                last_transfer_sync_ms, sync_floor_ms, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mode) DO UPDATE SET
                principal_usdt = excluded.principal_usdt,
                withdrawn_profit_usdt = excluded.withdrawn_profit_usdt,
                nav_shares = excluded.nav_shares,
                hwm_equity_usdt = excluded.hwm_equity_usdt,
                day_start_equity_usdt = excluded.day_start_equity_usdt,
                day_start_date_utc = excluded.day_start_date_utc,
                last_transfer_sync_ms = excluded.last_transfer_sync_ms,
                sync_floor_ms = excluded.sync_floor_ms,
                updated_at = excluded.updated_at
            """,
            (
                acc.mode.value,
                float(D(acc.principal_usdt)),
                float(D(acc.withdrawn_profit_usdt)),
                float(D(acc.nav_shares)),
                float(D(acc.hwm_equity_usdt)),
                float(D(acc.day_start_equity_usdt)),
                acc.day_start_date_utc,
                int(acc.last_transfer_sync_ms) if acc.last_transfer_sync_ms is not None else None,
                int(acc.sync_floor_ms) if acc.sync_floor_ms is not None else None,
                acc.updated_at,
            ),
        )
        if mirror_to_config:
            cur_m = await self.db.conn.execute(
                "SELECT execution_mode FROM system_config WHERE id = 1"
            )
            row_m = await cur_m.fetchone()
            if row_m is not None and str(row_m[0]) == acc.mode.value:
                await self.db.conn.execute(
                    """
                    UPDATE system_config SET
                        initial_principal_usdt = ?,
                        hwm_equity_usdt = ?,
                        day_start_equity_usdt = ?,
                        day_start_date_utc = ?,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (
                        float(D(acc.principal_usdt)),
                        float(D(acc.hwm_equity_usdt)),
                        float(D(acc.day_start_equity_usdt)),
                        acc.day_start_date_utc,
                        acc.updated_at,
                    ),
                )
        await self.db.conn.commit()
        return acc

    # ── capital_transfers ────────────────────────────────────────────────────

    @staticmethod
    def _row_to_capital_transfer(r: Any) -> CapitalTransfer:
        return CapitalTransfer(
            id=r["id"],
            mode=ExecutionMode(r["mode"]),
            transfer_type=TransferType(r["transfer_type"]),
            source=TransferSource(r["source"]),
            exchange_tran_id=r["exchange_tran_id"],
            amount_usdt=D(r["amount_usdt"]),
            from_profit_usdt=D(r["from_profit_usdt"]),
            from_principal_usdt=D(r["from_principal_usdt"]),
            principal_before=D(r["principal_before"]),
            principal_after=D(r["principal_after"]),
            equity_before=D(r["equity_before"]),
            equity_after=D(r["equity_after"]),
            nav_before=D(r["nav_before"]),
            nav_after=D(r["nav_after"]),
            note=str(r["note"] or ""),
            created_at=str(r["created_at"]),
        )

    async def insert_capital_transfer(self, t: CapitalTransfer) -> None:
        await self.db.conn.execute(
            """
            INSERT INTO capital_transfers (
                id, mode, transfer_type, source, exchange_tran_id,
                amount_usdt, from_profit_usdt, from_principal_usdt,
                principal_before, principal_after,
                equity_before, equity_after, nav_before, nav_after,
                note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                t.id,
                t.mode.value,
                t.transfer_type.value,
                t.source.value,
                t.exchange_tran_id,
                float(D(t.amount_usdt)),
                float(D(t.from_profit_usdt)),
                float(D(t.from_principal_usdt)),
                float(D(t.principal_before)),
                float(D(t.principal_after)),
                float(D(t.equity_before)),
                float(D(t.equity_after)),
                float(D(t.nav_before)),
                float(D(t.nav_after)),
                t.note or "",
                t.created_at,
            ),
        )
        await self.db.conn.commit()

    async def has_transfer_by_exchange_id(
        self, mode: ExecutionMode, exchange_tran_id: str
    ) -> bool:
        cur = await self.db.conn.execute(
            "SELECT 1 FROM capital_transfers WHERE mode = ? AND exchange_tran_id = ? LIMIT 1",
            (mode.value, exchange_tran_id),
        )
        return await cur.fetchone() is not None

    async def list_capital_transfers(
        self,
        mode: ExecutionMode,
        *,
        page: int = 1,
        page_size: int = 50,
        since_iso: str | None = None,
    ) -> tuple[list[CapitalTransfer], int]:
        if since_iso:
            cur_cnt = await self.db.conn.execute(
                "SELECT COUNT(*) FROM capital_transfers WHERE mode = ? AND created_at >= ?",
                (mode.value, since_iso),
            )
            total = int((await cur_cnt.fetchone())[0])
            cur = await self.db.conn.execute(
                """
                SELECT * FROM capital_transfers
                WHERE mode = ? AND created_at >= ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (mode.value, since_iso, page_size),
            )
        else:
            offset = max(0, (page - 1) * page_size)
            cur_cnt = await self.db.conn.execute(
                "SELECT COUNT(*) FROM capital_transfers WHERE mode = ?",
                (mode.value,),
            )
            total = int((await cur_cnt.fetchone())[0])
            cur = await self.db.conn.execute(
                """
                SELECT * FROM capital_transfers
                WHERE mode = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                (mode.value, page_size, offset),
            )
        return [self._row_to_capital_transfer(r) for r in await cur.fetchall()], total

    async def get_transfer_totals(self, mode: ExecutionMode) -> tuple[Decimal, Decimal]:
        """Return (total_deposited_usdt, total_withdrawn_usdt)."""
        cur = await self.db.conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN transfer_type = 'DEPOSIT' THEN amount_usdt ELSE 0.0 END), 0.0) AS deposited,
                COALESCE(SUM(CASE WHEN transfer_type = 'WITHDRAW' THEN amount_usdt ELSE 0.0 END), 0.0) AS withdrawn
            FROM capital_transfers
            WHERE mode = ?
            """,
            (mode.value,),
        )
        r = await cur.fetchone()
        return D(r["deposited"]), D(r["withdrawn"])

    async def initialize_admin_password_once(self, password_hash: str) -> bool:
        """Atomically set admin_password_hash ONLY when uninitialized ('')."""
        if not password_hash:
            raise ValueError("password_hash must not be empty")
        cur = await self.db.conn.execute(
            "UPDATE system_config SET admin_password_hash = ?, updated_at = ? "
            "WHERE id = 1 AND admin_password_hash = ''",
            (password_hash, utc_now_iso()),
        )
        await self.db.conn.commit()
        return (cur.rowcount or 0) > 0

    # ── equity_snapshots ─────────────────────────────────────────────────────

    async def insert_equity_snapshot(self, snap: EquitySnapshot) -> int:
        cur = await self.db.conn.execute(
            """
            INSERT INTO equity_snapshots (
                mode, timestamp, principal_usdt, realized_pnl_usdt, unrealized_pnl_usdt,
                locked_profit_usdt, equity_total_usdt, sizing_base_usdt, used_margin_usdt,
                open_risk_usdt, hwm_usdt, drawdown_pct, total_fees_usdt, total_funding_usdt, nav
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snap.mode.value,
                snap.timestamp,
                float(snap.principal_usdt),
                float(snap.realized_pnl_usdt),
                float(snap.unrealized_pnl_usdt),
                float(snap.locked_profit_usdt),
                float(snap.equity_total_usdt),
                float(snap.sizing_base_usdt),
                float(snap.used_margin_usdt),
                float(snap.open_risk_usdt),
                float(snap.hwm_usdt),
                float(snap.drawdown_pct),
                float(snap.total_fees_usdt),
                float(snap.total_funding_usdt),
                float(snap.nav),
            ),
        )
        await self.db.conn.commit()
        return int(cur.lastrowid)

    async def get_equity_history(
        self, mode: ExecutionMode, since_iso: str | None = None, limit: int = 1000
    ) -> list[EquitySnapshot]:
        if since_iso:
            cur = await self.db.conn.execute(
                """
                SELECT * FROM equity_snapshots
                WHERE mode = ? AND timestamp >= ?
                ORDER BY timestamp ASC LIMIT ?
                """,
                (mode.value, since_iso, limit),
            )
        else:
            cur = await self.db.conn.execute(
                """
                SELECT * FROM equity_snapshots
                WHERE mode = ?
                ORDER BY timestamp ASC LIMIT ?
                """,
                (mode.value, limit),
            )
        rows = await cur.fetchall()
        return [
            EquitySnapshot(
                id=r["id"],
                mode=ExecutionMode(r["mode"]),
                timestamp=r["timestamp"],
                principal_usdt=D(r["principal_usdt"]),
                realized_pnl_usdt=D(r["realized_pnl_usdt"]),
                unrealized_pnl_usdt=D(r["unrealized_pnl_usdt"]),
                locked_profit_usdt=D(r["locked_profit_usdt"]),
                equity_total_usdt=D(r["equity_total_usdt"]),
                sizing_base_usdt=D(r["sizing_base_usdt"]),
                used_margin_usdt=D(r["used_margin_usdt"]),
                open_risk_usdt=D(r["open_risk_usdt"]),
                hwm_usdt=D(r["hwm_usdt"]),
                drawdown_pct=D(r["drawdown_pct"]),
                total_fees_usdt=D(r["total_fees_usdt"]),
                total_funding_usdt=D(r["total_funding_usdt"]),
                nav=(
                    D(r["nav"])
                    if "nav" in r.keys() and r["nav"] is not None and D(r["nav"]) > Decimal("0")
                    else Decimal("1")
                ),
            )
            for r in rows
        ]

    # ── trade_theses ─────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_thesis(r: Any) -> TradeThesis:
        return TradeThesis(
            id=r["id"],
            mode=ExecutionMode(r["mode"]),
            symbol=r["symbol"],
            side=Side(r["side"]),
            status=ThesisStatus(r["status"]),
            market_regime=r["market_regime"],
            htf_bias=r["htf_bias"],
            entry_logic=r["entry_logic"],
            invalidation_price=D(r["invalidation_price"]),
            tp_stages=[TPStage.from_dict(x) for x in json.loads(r["tp_stages_json"])],
            expected_horizon=r["expected_horizon"],
            confidence=float(r["confidence"]),
            latest_management_note=r["latest_management_note"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    async def upsert_thesis(self, thesis: TradeThesis) -> None:
        await self.db.conn.execute(
            """
            INSERT INTO trade_theses (
                id, mode, symbol, side, status, market_regime, htf_bias,
                entry_logic, invalidation_price, tp_stages_json,
                expected_horizon, confidence, latest_management_note,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                invalidation_price = excluded.invalidation_price,
                tp_stages_json = excluded.tp_stages_json,
                latest_management_note = excluded.latest_management_note,
                updated_at = excluded.updated_at
            """,
            (
                thesis.id,
                thesis.mode.value,
                thesis.symbol.upper(),
                thesis.side.value,
                thesis.status.value,
                thesis.market_regime,
                thesis.htf_bias,
                thesis.entry_logic,
                float(thesis.invalidation_price),
                json.dumps([tp.to_dict() for tp in thesis.tp_stages]),
                thesis.expected_horizon,
                thesis.confidence,
                thesis.latest_management_note,
                thesis.created_at,
                thesis.updated_at,
            ),
        )
        await self.db.conn.commit()

    async def get_thesis(self, thesis_id: str) -> TradeThesis | None:
        cur = await self.db.conn.execute("SELECT * FROM trade_theses WHERE id = ?", (thesis_id,))
        row = await cur.fetchone()
        return self._row_to_thesis(row) if row else None

    async def list_theses(
        self, mode: ExecutionMode, statuses: list[ThesisStatus] | None = None
    ) -> list[TradeThesis]:
        if statuses:
            ph = ",".join("?" for _ in statuses)
            cur = await self.db.conn.execute(
                f"SELECT * FROM trade_theses WHERE mode = ? AND status IN ({ph}) ORDER BY updated_at DESC",
                (mode.value, *[s.value for s in statuses]),
            )
        else:
            cur = await self.db.conn.execute(
                "SELECT * FROM trade_theses WHERE mode = ? ORDER BY updated_at DESC",
                (mode.value,),
            )
        return [self._row_to_thesis(r) for r in await cur.fetchall()]

    # ── positions ────────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_position(r: Any) -> Position:
        return Position(
            id=r["id"],
            thesis_id=r["thesis_id"],
            mode=ExecutionMode(r["mode"]),
            symbol=r["symbol"],
            side=Side(r["side"]),
            status=PositionStatus(r["status"]),
            leverage=int(r["leverage"]),
            margin_mode=r["margin_mode"],
            qty_open=D(r["qty_open"]),
            qty_remaining=D(r["qty_remaining"]),
            avg_entry_price=D(r["avg_entry_price"]),
            avg_exit_price=D(r["avg_exit_price"]) if r["avg_exit_price"] is not None else None,
            initial_stop_loss=D(r["initial_stop_loss"]),
            current_stop_loss=D(r["current_stop_loss"]),
            liquidation_price=D(r["liquidation_price"]),
            margin_used_usdt=D(r["margin_used_usdt"]),
            initial_risk_usdt=D(r["initial_risk_usdt"]),
            realized_pnl_usdt=D(r["realized_pnl_usdt"]),
            unrealized_pnl_usdt=D(r["unrealized_pnl_usdt"]),
            fees_paid_usdt=D(r["fees_paid_usdt"]),
            funding_paid_usdt=D(r["funding_paid_usdt"]),
            mae_price=D(r["mae_price"]) if r["mae_price"] is not None else None,
            mfe_price=D(r["mfe_price"]) if r["mfe_price"] is not None else None,
            r_multiple=D(r["r_multiple"]) if r["r_multiple"] is not None else None,
            close_reason=r["close_reason"],
            opened_at=r["opened_at"],
            closed_at=r["closed_at"],
        )

    async def upsert_position(self, pos: Position) -> None:
        await self.db.conn.execute(
            """
            INSERT INTO positions (
                id, thesis_id, mode, symbol, side, status, leverage, margin_mode,
                qty_open, qty_remaining, avg_entry_price, avg_exit_price,
                initial_stop_loss, current_stop_loss, liquidation_price,
                margin_used_usdt, initial_risk_usdt, realized_pnl_usdt,
                unrealized_pnl_usdt, fees_paid_usdt, funding_paid_usdt,
                mae_price, mfe_price, r_multiple, close_reason, opened_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                leverage = excluded.leverage,
                qty_remaining = excluded.qty_remaining,
                avg_entry_price = excluded.avg_entry_price,
                avg_exit_price = excluded.avg_exit_price,
                current_stop_loss = excluded.current_stop_loss,
                liquidation_price = excluded.liquidation_price,
                margin_used_usdt = excluded.margin_used_usdt,
                realized_pnl_usdt = excluded.realized_pnl_usdt,
                unrealized_pnl_usdt = excluded.unrealized_pnl_usdt,
                fees_paid_usdt = excluded.fees_paid_usdt,
                funding_paid_usdt = excluded.funding_paid_usdt,
                mae_price = excluded.mae_price,
                mfe_price = excluded.mfe_price,
                r_multiple = excluded.r_multiple,
                close_reason = excluded.close_reason,
                closed_at = excluded.closed_at
            """,
            (
                pos.id,
                pos.thesis_id,
                pos.mode.value,
                pos.symbol.upper(),
                pos.side.value,
                pos.status.value,
                pos.leverage,
                pos.margin_mode,
                float(pos.qty_open),
                float(pos.qty_remaining),
                float(pos.avg_entry_price),
                float(pos.avg_exit_price) if pos.avg_exit_price is not None else None,
                float(pos.initial_stop_loss),
                float(pos.current_stop_loss),
                float(pos.liquidation_price),
                float(pos.margin_used_usdt),
                float(pos.initial_risk_usdt),
                float(pos.realized_pnl_usdt),
                float(pos.unrealized_pnl_usdt),
                float(pos.fees_paid_usdt),
                float(pos.funding_paid_usdt),
                float(pos.mae_price) if pos.mae_price is not None else None,
                float(pos.mfe_price) if pos.mfe_price is not None else None,
                float(pos.r_multiple) if pos.r_multiple is not None else None,
                pos.close_reason,
                pos.opened_at,
                pos.closed_at,
            ),
        )
        await self.db.conn.commit()

    async def get_position(self, position_id: str) -> Position | None:
        cur = await self.db.conn.execute("SELECT * FROM positions WHERE id = ?", (position_id,))
        row = await cur.fetchone()
        return self._row_to_position(row) if row else None

    async def list_open_positions(self, mode: ExecutionMode) -> list[Position]:
        cur = await self.db.conn.execute(
            "SELECT * FROM positions WHERE mode = ? AND status = 'OPEN' ORDER BY opened_at ASC",
            (mode.value,),
        )
        return [self._row_to_position(r) for r in await cur.fetchall()]

    async def list_closed_positions(
        self, mode: ExecutionMode, page: int = 1, page_size: int = 50
    ) -> tuple[list[Position], int]:
        offset = max(0, (page - 1) * page_size)
        cur_cnt = await self.db.conn.execute(
            "SELECT COUNT(*) FROM positions WHERE mode = ? AND status != 'OPEN'",
            (mode.value,),
        )
        total = int((await cur_cnt.fetchone())[0])
        cur = await self.db.conn.execute(
            """
            SELECT * FROM positions
            WHERE mode = ? AND status != 'OPEN'
            ORDER BY COALESCE(closed_at, opened_at) DESC
            LIMIT ? OFFSET ?
            """,
            (mode.value, page_size, offset),
        )
        return [self._row_to_position(r) for r in await cur.fetchall()], total

    async def get_aggregate_pnl(self, mode: ExecutionMode) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        """Return (realized_pnl_net, unrealized_pnl, total_fees, total_funding)."""
        cur = await self.db.conn.execute(
            """
            SELECT
                COALESCE(SUM(realized_pnl_usdt), 0.0) AS realized,
                COALESCE(SUM(CASE WHEN status = 'OPEN' THEN unrealized_pnl_usdt ELSE 0.0 END), 0.0) AS unrealized,
                COALESCE(SUM(fees_paid_usdt), 0.0) AS fees,
                COALESCE(SUM(funding_paid_usdt), 0.0) AS funding
            FROM positions
            WHERE mode = ?
            """,
            (mode.value,),
        )
        r = await cur.fetchone()
        return D(r["realized"]), D(r["unrealized"]), D(r["fees"]), D(r["funding"])

    # ── orders ───────────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_order(r: Any) -> Order:
        return Order(
            id=r["id"],
            client_order_id=r["client_order_id"],
            exchange_order_id=r["exchange_order_id"],
            position_id=r["position_id"],
            thesis_id=r["thesis_id"],
            mode=ExecutionMode(r["mode"]),
            symbol=r["symbol"],
            order_purpose=OrderPurpose(r["order_purpose"]),
            order_type=OrderType(r["order_type"]),
            side=OrderSide(r["side"]),
            reduce_only=bool(r["reduce_only"]),
            requested_price=D(r["requested_price"]) if r["requested_price"] is not None else None,
            stop_price=D(r["stop_price"]) if r["stop_price"] is not None else None,
            avg_fill_price=D(r["avg_fill_price"]) if r["avg_fill_price"] is not None else None,
            qty=D(r["qty"]),
            filled_qty=D(r["filled_qty"]),
            fee_usdt=D(r["fee_usdt"]),
            status=OrderStatus(r["status"]),
            expire_at=r["expire_at"],
            error_message=r["error_message"],
            leverage=int(r["leverage"]) if r["leverage"] is not None else None,
            initial_risk_usdt=(
                D(r["initial_risk_usdt"]) if r["initial_risk_usdt"] is not None else None
            ),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    async def upsert_order(self, order: Order) -> None:
        await self.db.conn.execute(
            """
            INSERT INTO orders (
                id, client_order_id, exchange_order_id, position_id, thesis_id,
                mode, symbol, order_purpose, order_type, side, reduce_only,
                requested_price, stop_price, avg_fill_price, qty, filled_qty,
                fee_usdt, status, expire_at, error_message, leverage, initial_risk_usdt,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                exchange_order_id = excluded.exchange_order_id,
                position_id = excluded.position_id,
                requested_price = excluded.requested_price,
                stop_price = excluded.stop_price,
                avg_fill_price = excluded.avg_fill_price,
                qty = excluded.qty,
                filled_qty = excluded.filled_qty,
                fee_usdt = excluded.fee_usdt,
                status = excluded.status,
                expire_at = excluded.expire_at,
                error_message = excluded.error_message,
                leverage = excluded.leverage,
                initial_risk_usdt = excluded.initial_risk_usdt,
                updated_at = excluded.updated_at
            """,
            (
                order.id,
                order.client_order_id,
                order.exchange_order_id,
                order.position_id,
                order.thesis_id,
                order.mode.value,
                order.symbol.upper(),
                order.order_purpose.value,
                order.order_type.value,
                order.side.value,
                1 if order.reduce_only else 0,
                float(order.requested_price) if order.requested_price is not None else None,
                float(order.stop_price) if order.stop_price is not None else None,
                float(order.avg_fill_price) if order.avg_fill_price is not None else None,
                float(order.qty),
                float(order.filled_qty),
                float(order.fee_usdt),
                order.status.value,
                order.expire_at,
                order.error_message,
                int(order.leverage) if order.leverage is not None else None,
                float(order.initial_risk_usdt) if order.initial_risk_usdt is not None else None,
                order.created_at,
                order.updated_at,
            ),
        )
        await self.db.conn.commit()

    async def get_order(self, order_id: str) -> Order | None:
        cur = await self.db.conn.execute(
            "SELECT * FROM orders WHERE id = ? OR client_order_id = ?",
            (order_id, order_id),
        )
        row = await cur.fetchone()
        return self._row_to_order(row) if row else None

    async def list_open_orders(
        self, mode: ExecutionMode, symbol: str | None = None
    ) -> list[Order]:
        if symbol:
            cur = await self.db.conn.execute(
                """
                SELECT * FROM orders
                WHERE mode = ? AND symbol = ? AND status IN ('NEW', 'PARTIALLY_FILLED')
                ORDER BY created_at ASC
                """,
                (mode.value, symbol.upper()),
            )
        else:
            cur = await self.db.conn.execute(
                """
                SELECT * FROM orders
                WHERE mode = ? AND status IN ('NEW', 'PARTIALLY_FILLED')
                ORDER BY created_at ASC
                """,
                (mode.value,),
            )
        return [self._row_to_order(r) for r in await cur.fetchall()]

    async def list_orders_for_position(self, position_id: str) -> list[Order]:
        cur = await self.db.conn.execute(
            "SELECT * FROM orders WHERE position_id = ? ORDER BY created_at ASC",
            (position_id,),
        )
        return [self._row_to_order(r) for r in await cur.fetchall()]

    # ── price_watch_alerts ───────────────────────────────────────────────────

    @staticmethod
    def _row_to_alert(r: Any) -> PriceWatchAlert:
        return PriceWatchAlert(
            id=r["id"],
            mode=ExecutionMode(r["mode"]),
            symbol=r["symbol"],
            direction=AlertDirection(r["direction"]),
            price_low=D(r["price_low"]),
            price_high=D(r["price_high"]),
            intent_note=r["intent_note"],
            status=AlertStatus(r["status"]),
            last_triggered_at=r["last_triggered_at"],
            expires_at=r["expires_at"],
            created_at=r["created_at"],
        )

    async def upsert_alert(self, alert: PriceWatchAlert) -> None:
        await self.db.conn.execute(
            """
            INSERT INTO price_watch_alerts (
                id, mode, symbol, direction, price_low, price_high,
                intent_note, status, last_triggered_at, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                direction = excluded.direction,
                price_low = excluded.price_low,
                price_high = excluded.price_high,
                intent_note = excluded.intent_note,
                status = excluded.status,
                last_triggered_at = excluded.last_triggered_at,
                expires_at = excluded.expires_at
            """,
            (
                alert.id,
                alert.mode.value,
                alert.symbol.upper(),
                alert.direction.value,
                float(alert.price_low),
                float(alert.price_high),
                alert.intent_note,
                alert.status.value,
                alert.last_triggered_at,
                alert.expires_at,
                alert.created_at,
            ),
        )
        await self.db.conn.commit()

    async def list_alerts(
        self, mode: ExecutionMode, include_inactive: bool = False
    ) -> list[PriceWatchAlert]:
        if include_inactive:
            cur = await self.db.conn.execute(
                "SELECT * FROM price_watch_alerts WHERE mode = ? ORDER BY created_at DESC LIMIT 100",
                (mode.value,),
            )
        else:
            cur = await self.db.conn.execute(
                "SELECT * FROM price_watch_alerts WHERE mode = ? AND status = 'ACTIVE' ORDER BY created_at DESC",
                (mode.value,),
            )
        return [self._row_to_alert(r) for r in await cur.fetchall()]

    async def get_alert(self, alert_id: str) -> PriceWatchAlert | None:
        cur = await self.db.conn.execute(
            "SELECT * FROM price_watch_alerts WHERE id = ?", (alert_id,)
        )
        row = await cur.fetchone()
        return self._row_to_alert(row) if row else None

    # ── ai_decision_logs ─────────────────────────────────────────────────────

    async def insert_decision_log(
        self,
        *,
        mode: ExecutionMode,
        role: str,
        trigger_type: str,
        trigger_summary: str,
        model_name: str,
        market_assessment: str | None = None,
        inner_monologue: str | None = None,
        raw_actions: Any = None,
        risk_audit: Any = None,
        execution_results: Any = None,
        consumed_news: list[str] | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
        latency_ms: int = 0,
        status: str = "SUCCESS",
        created_at: str | None = None,
    ) -> int:
        ts = created_at or utc_now_iso()
        cur = await self.db.conn.execute(
            """
            INSERT INTO ai_decision_logs (
                mode, role, trigger_type, trigger_summary, model_name,
                market_assessment, inner_monologue, raw_actions_json,
                risk_audit_json, execution_results_json, consumed_news_json,
                prompt_tokens, completion_tokens, cached_tokens, latency_ms,
                status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mode.value,
                role,
                trigger_type,
                trigger_summary,
                model_name,
                market_assessment,
                inner_monologue,
                json.dumps(raw_actions, ensure_ascii=False) if raw_actions is not None else None,
                json.dumps(risk_audit, ensure_ascii=False) if risk_audit is not None else None,
                (
                    json.dumps(execution_results, ensure_ascii=False)
                    if execution_results is not None
                    else None
                ),
                (
                    json.dumps(consumed_news, ensure_ascii=False)
                    if consumed_news is not None
                    else None
                ),
                prompt_tokens,
                completion_tokens,
                cached_tokens,
                latency_ms,
                status,
                ts,
            ),
        )
        await self.db.conn.commit()
        return int(cur.lastrowid)

    async def list_decision_logs(
        self,
        mode: ExecutionMode,
        page: int = 1,
        page_size: int = 50,
        roles: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        offset = max(0, (page - 1) * page_size)
        if roles:
            ph = ",".join("?" for _ in roles)
            where_sql = f"WHERE mode = ? AND role IN ({ph})"
            params: tuple[Any, ...] = (mode.value, *roles)
        else:
            where_sql = "WHERE mode = ?"
            params = (mode.value,)
        cur_cnt = await self.db.conn.execute(
            f"SELECT COUNT(*) FROM ai_decision_logs {where_sql}",
            params,
        )
        total = int((await cur_cnt.fetchone())[0])
        cur = await self.db.conn.execute(
            f"""
            SELECT * FROM ai_decision_logs
            {where_sql}
            ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        )
        items: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            has_consumed_col = "consumed_news_json" in r.keys()
            consumed_raw = r["consumed_news_json"] if has_consumed_col else None
            items.append(
                {
                    "id": r["id"],
                    "mode": r["mode"],
                    "role": r["role"],
                    "trigger_type": r["trigger_type"],
                    "trigger_summary": r["trigger_summary"],
                    "model_name": r["model_name"],
                    "market_assessment": r["market_assessment"],
                    "inner_monologue": r["inner_monologue"],
                    "raw_actions": json.loads(r["raw_actions_json"]) if r["raw_actions_json"] else [],
                    "risk_audit": json.loads(r["risk_audit_json"]) if r["risk_audit_json"] else [],
                    "execution_results": (
                        json.loads(r["execution_results_json"]) if r["execution_results_json"] else []
                    ),
                    "consumed_news": json.loads(consumed_raw) if consumed_raw else [],
                    "prompt_tokens": r["prompt_tokens"],
                    "completion_tokens": r["completion_tokens"],
                    "cached_tokens": r["cached_tokens"],
                    "latency_ms": r["latency_ms"],
                    "status": r["status"],
                    "created_at": r["created_at"],
                }
            )
        return items, total

    # ── trade_reflections ────────────────────────────────────────────────────

    @staticmethod
    def _row_to_reflection(r: Any) -> TradeReflection:
        return TradeReflection(
            id=r["id"],
            position_id=r["position_id"],
            mode=ExecutionMode(r["mode"]),
            symbol=r["symbol"],
            regime_tag=r["regime_tag"],
            outcome_tag=r["outcome_tag"],
            realized_pnl_usdt=D(r["realized_pnl_usdt"]),
            r_multiple=D(r["r_multiple"]) if r["r_multiple"] is not None else None,
            mae_pct=D(r["mae_pct"]) if r["mae_pct"] is not None else None,
            mfe_pct=D(r["mfe_pct"]) if r["mfe_pct"] is not None else None,
            holding_minutes=r["holding_minutes"],
            what_worked=r["what_worked"],
            what_failed=r["what_failed"],
            actionable_rule=r["actionable_rule"],
            created_at=r["created_at"],
        )

    async def upsert_reflection(self, ref: TradeReflection) -> None:
        await self.db.conn.execute(
            """
            INSERT INTO trade_reflections (
                position_id, mode, symbol, regime_tag, outcome_tag,
                realized_pnl_usdt, r_multiple, mae_pct, mfe_pct,
                holding_minutes, what_worked, what_failed, actionable_rule, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(position_id) DO NOTHING
            """,
            (
                ref.position_id,
                ref.mode.value,
                ref.symbol.upper(),
                ref.regime_tag,
                ref.outcome_tag,
                float(ref.realized_pnl_usdt),
                float(ref.r_multiple) if ref.r_multiple is not None else None,
                float(ref.mae_pct) if ref.mae_pct is not None else None,
                float(ref.mfe_pct) if ref.mfe_pct is not None else None,
                ref.holding_minutes,
                ref.what_worked,
                ref.what_failed,
                ref.actionable_rule,
                ref.created_at,
            ),
        )
        await self.db.conn.commit()

    async def list_reflections(self, mode: ExecutionMode, limit: int = 50) -> list[TradeReflection]:
        cur = await self.db.conn.execute(
            "SELECT * FROM trade_reflections WHERE mode = ? ORDER BY created_at DESC LIMIT ?",
            (mode.value, limit),
        )
        return [self._row_to_reflection(r) for r in await cur.fetchall()]

    async def retrieve_relevant_reflections(
        self, mode: ExecutionMode, regimes: list[str] | None = None, limit: int = 5
    ) -> list[TradeReflection]:
        """Return latest 3 + up to 2 regime-matched lessons (deduplicated)."""
        cur_latest = await self.db.conn.execute(
            "SELECT * FROM trade_reflections WHERE mode = ? ORDER BY created_at DESC LIMIT 3",
            (mode.value,),
        )
        selected = [self._row_to_reflection(r) for r in await cur_latest.fetchall()]
        seen = {x.position_id for x in selected}
        if regimes and len(selected) < limit:
            ph = ",".join("?" for _ in regimes)
            cur_reg = await self.db.conn.execute(
                f"""
                SELECT * FROM trade_reflections
                WHERE mode = ? AND regime_tag IN ({ph})
                ORDER BY created_at DESC LIMIT ?
                """,
                (mode.value, *regimes, limit * 2),
            )
            for r in await cur_reg.fetchall():
                if len(selected) >= limit:
                    break
                if r["position_id"] not in seen:
                    selected.append(self._row_to_reflection(r))
                    seen.add(r["position_id"])
        return selected[:limit]

    async def list_unreflected_closed_positions(
        self, mode: ExecutionMode | None = None, limit: int = 20
    ) -> list[Position]:
        """Return closed positions lacking a trade_reflections row (for restart backfill)."""
        if mode is not None:
            cur = await self.db.conn.execute(
                """
                SELECT p.* FROM positions p
                LEFT JOIN trade_reflections r ON r.position_id = p.id
                WHERE p.mode = ? AND p.status != 'OPEN' AND r.position_id IS NULL
                ORDER BY COALESCE(p.closed_at, p.opened_at) DESC
                LIMIT ?
                """,
                (mode.value, limit),
            )
        else:
            cur = await self.db.conn.execute(
                """
                SELECT p.* FROM positions p
                LEFT JOIN trade_reflections r ON r.position_id = p.id
                WHERE p.status != 'OPEN' AND r.position_id IS NULL
                ORDER BY COALESCE(p.closed_at, p.opened_at) DESC
                LIMIT ?
                """,
                (limit,),
            )
        return [self._row_to_position(r) for r in await cur.fetchall()]

    # ── Maintenance / Reset ──────────────────────────────────────────────────

    async def reset_mode_ledger(self, mode: ExecutionMode) -> None:
        """Delete all ledger/log records for a single execution mode in FK-safe order."""
        m = mode.value
        await self.db.conn.execute("DELETE FROM trade_reflections WHERE mode = ?", (m,))
        await self.db.conn.execute("DELETE FROM orders WHERE mode = ?", (m,))
        await self.db.conn.execute("DELETE FROM positions WHERE mode = ?", (m,))
        await self.db.conn.execute("DELETE FROM trade_theses WHERE mode = ?", (m,))
        await self.db.conn.execute("DELETE FROM price_watch_alerts WHERE mode = ?", (m,))
        await self.db.conn.execute("DELETE FROM equity_snapshots WHERE mode = ?", (m,))
        await self.db.conn.execute("DELETE FROM capital_transfers WHERE mode = ?", (m,))
        await self.db.conn.execute("DELETE FROM ai_decision_logs WHERE mode = ?", (m,))
        if mode == ExecutionMode.PAPER:
            await self.db.conn.execute("UPDATE system_config SET last_funding_slot = NULL WHERE id = 1")
        await self.db.conn.commit()

    async def reset_paper_data(self) -> None:
        """Delete all PAPER mode ledger records cleanly."""
        await self.reset_mode_ledger(ExecutionMode.PAPER)

    async def reset_all_ledgers(self) -> None:
        """Delete all PAPER and LIVE ledger/log records while preserving system_config."""
        await self.db.conn.execute("DELETE FROM trade_reflections")
        await self.db.conn.execute("DELETE FROM orders")
        await self.db.conn.execute("DELETE FROM positions")
        await self.db.conn.execute("DELETE FROM trade_theses")
        await self.db.conn.execute("DELETE FROM price_watch_alerts")
        await self.db.conn.execute("DELETE FROM equity_snapshots")
        await self.db.conn.execute("DELETE FROM capital_transfers")
        await self.db.conn.execute("DELETE FROM ai_decision_logs")
        await self.db.conn.execute("UPDATE system_config SET last_funding_slot = NULL WHERE id = 1")
        await self.db.conn.commit()

    async def factory_reset_database(self) -> None:
        """Wipe all 10 tables in FK-safe order and re-seed default system_config + capital_accounts."""
        await self.db.conn.execute("DELETE FROM trade_reflections")
        await self.db.conn.execute("DELETE FROM orders")
        await self.db.conn.execute("DELETE FROM positions")
        await self.db.conn.execute("DELETE FROM trade_theses")
        await self.db.conn.execute("DELETE FROM price_watch_alerts")
        await self.db.conn.execute("DELETE FROM equity_snapshots")
        await self.db.conn.execute("DELETE FROM capital_transfers")
        await self.db.conn.execute("DELETE FROM ai_decision_logs")
        await self.db.conn.execute("DELETE FROM capital_accounts")
        await self.db.conn.execute("DELETE FROM system_config")
        await self.db.conn.commit()
        await self.db.reseed_defaults()

    async def prune_old_records(self, retention_days: int = 90) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
        cur1 = await self.db.conn.execute(
            "DELETE FROM equity_snapshots WHERE timestamp < ?", (cutoff,)
        )
        cur2 = await self.db.conn.execute(
            "DELETE FROM ai_decision_logs WHERE created_at < ?", (cutoff,)
        )
        await self.db.conn.commit()
        return (cur1.rowcount or 0) + (cur2.rowcount or 0)
