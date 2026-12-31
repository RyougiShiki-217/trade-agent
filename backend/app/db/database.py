"""Async SQLite (WAL) connection manager and schema initialization."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from app.config import get_db_path
from app.domain.models import LLMConfig, RiskParams, utc_now_iso

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS system_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    engine_state TEXT NOT NULL DEFAULT 'STOPPED',
    execution_mode TEXT NOT NULL DEFAULT 'PAPER',
    capital_mode TEXT NOT NULL DEFAULT 'COMPOUND',
    strategy_style TEXT NOT NULL DEFAULT 'BALANCED',
    custom_strategy_prompt TEXT NOT NULL DEFAULT '',
    initial_principal_usdt REAL NOT NULL DEFAULT 1000.0,
    whitelist_symbols_json TEXT NOT NULL DEFAULT '["BTCUSDT","ETHUSDT","SOLUSDT"]',
    risk_params_json TEXT NOT NULL,
    llm_config_json TEXT NOT NULL,
    binance_api_key_enc TEXT,
    binance_api_secret_enc TEXT,
    binance_env TEXT NOT NULL DEFAULT 'MAINNET',
    proxy_url_enc TEXT,
    last_funding_slot TEXT,
    admin_password_hash TEXT NOT NULL,
    cooldown_until TEXT,
    hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_date_utc TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    principal_usdt REAL NOT NULL,
    realized_pnl_usdt REAL NOT NULL,
    unrealized_pnl_usdt REAL NOT NULL,
    locked_profit_usdt REAL NOT NULL DEFAULT 0.0,
    equity_total_usdt REAL NOT NULL,
    sizing_base_usdt REAL NOT NULL,
    used_margin_usdt REAL NOT NULL,
    open_risk_usdt REAL NOT NULL,
    hwm_usdt REAL NOT NULL,
    drawdown_pct REAL NOT NULL,
    total_fees_usdt REAL NOT NULL DEFAULT 0.0,
    total_funding_usdt REAL NOT NULL DEFAULT 0.0,
    nav REAL NOT NULL DEFAULT 1.0
);
CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity_snapshots(mode, timestamp DESC);

CREATE TABLE IF NOT EXISTS capital_accounts (
    mode TEXT PRIMARY KEY,
    principal_usdt REAL NOT NULL DEFAULT 1000.0,
    withdrawn_profit_usdt REAL NOT NULL DEFAULT 0.0,
    nav_shares REAL NOT NULL DEFAULT 1000.0,
    hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_date_utc TEXT NOT NULL,
    last_transfer_sync_ms INTEGER,
    sync_floor_ms INTEGER,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capital_transfers (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    transfer_type TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'MANUAL',
    exchange_tran_id TEXT,
    amount_usdt REAL NOT NULL,
    from_profit_usdt REAL NOT NULL DEFAULT 0.0,
    from_principal_usdt REAL NOT NULL DEFAULT 0.0,
    principal_before REAL NOT NULL,
    principal_after REAL NOT NULL,
    equity_before REAL NOT NULL,
    equity_after REAL NOT NULL,
    nav_before REAL NOT NULL DEFAULT 1.0,
    nav_after REAL NOT NULL DEFAULT 1.0,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfers_mode_ts ON capital_transfers(mode, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_mode_tran_id
    ON capital_transfers(mode, exchange_tran_id) WHERE exchange_tran_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS trade_theses (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,
    market_regime TEXT NOT NULL,
    htf_bias TEXT NOT NULL,
    entry_logic TEXT NOT NULL,
    invalidation_price REAL NOT NULL,
    tp_stages_json TEXT NOT NULL,
    expected_horizon TEXT NOT NULL,
    confidence REAL NOT NULL,
    latest_management_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_theses_status ON trade_theses(mode, status);

CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,
    thesis_id TEXT NOT NULL REFERENCES trade_theses(id),
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,
    leverage INTEGER NOT NULL,
    margin_mode TEXT NOT NULL DEFAULT 'ISOLATED',
    qty_open REAL NOT NULL,
    qty_remaining REAL NOT NULL,
    avg_entry_price REAL NOT NULL,
    avg_exit_price REAL,
    initial_stop_loss REAL NOT NULL,
    current_stop_loss REAL NOT NULL,
    liquidation_price REAL NOT NULL,
    margin_used_usdt REAL NOT NULL,
    initial_risk_usdt REAL NOT NULL,
    realized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
    funding_paid_usdt REAL NOT NULL DEFAULT 0.0,
    mae_price REAL,
    mfe_price REAL,
    r_multiple REAL,
    close_reason TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_positions_mode_status ON positions(mode, status);
CREATE INDEX IF NOT EXISTS idx_positions_opened ON positions(mode, opened_at DESC);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL UNIQUE,
    exchange_order_id TEXT,
    position_id TEXT REFERENCES positions(id),
    thesis_id TEXT REFERENCES trade_theses(id),
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    order_purpose TEXT NOT NULL,
    order_type TEXT NOT NULL,
    side TEXT NOT NULL,
    reduce_only INTEGER NOT NULL DEFAULT 0,
    requested_price REAL,
    stop_price REAL,
    avg_fill_price REAL,
    qty REAL NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    fee_usdt REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL,
    expire_at TEXT,
    error_message TEXT,
    leverage INTEGER,
    initial_risk_usdt REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_mode_status ON orders(mode, status);
CREATE INDEX IF NOT EXISTS idx_orders_pos ON orders(position_id);

CREATE TABLE IF NOT EXISTS price_watch_alerts (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    price_low REAL NOT NULL,
    price_high REAL NOT NULL,
    intent_note TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    last_triggered_at TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alerts_active ON price_watch_alerts(mode, status, symbol);

CREATE TABLE IF NOT EXISTS ai_decision_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    role TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    trigger_summary TEXT NOT NULL,
    model_name TEXT NOT NULL,
    market_assessment TEXT,
    inner_monologue TEXT,
    raw_actions_json TEXT,
    risk_audit_json TEXT,
    execution_results_json TEXT,
    consumed_news_json TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_logs_created ON ai_decision_logs(mode, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_logs_mode_role_id ON ai_decision_logs(mode, role, id DESC);

CREATE TABLE IF NOT EXISTS trade_reflections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id TEXT NOT NULL UNIQUE REFERENCES positions(id),
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    regime_tag TEXT NOT NULL,
    outcome_tag TEXT NOT NULL,
    realized_pnl_usdt REAL NOT NULL,
    r_multiple REAL,
    mae_pct REAL,
    mfe_pct REAL,
    holding_minutes INTEGER,
    what_worked TEXT NOT NULL,
    what_failed TEXT NOT NULL,
    actionable_rule TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reflections_regime ON trade_reflections(mode, regime_tag, created_at DESC);
"""


class Database:
    """Single-process async SQLite WAL database wrapper."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_db_path()
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected; call connect() first")
        return self._conn

    async def connect(self) -> None:
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._conn.execute("PRAGMA synchronous = NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        await self._conn.execute("PRAGMA cache_size = -16000;")
        await self._conn.execute("PRAGMA busy_timeout = 5000;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._migrate_schema()
        await self._seed_default_config()
        await self._seed_capital_accounts()
        await self._conn.commit()

    async def _migrate_schema(self) -> None:
        cur = await self.conn.execute("PRAGMA table_info(system_config);")
        cols = {str(r[1]) for r in await cur.fetchall()}
        if "binance_env" not in cols:
            await self.conn.execute(
                "ALTER TABLE system_config ADD COLUMN binance_env TEXT NOT NULL DEFAULT 'MAINNET';"
            )
        if "proxy_url_enc" not in cols:
            await self.conn.execute(
                "ALTER TABLE system_config ADD COLUMN proxy_url_enc TEXT;"
            )
        if "last_funding_slot" not in cols:
            await self.conn.execute(
                "ALTER TABLE system_config ADD COLUMN last_funding_slot TEXT;"
            )
        if "strategy_style" not in cols:
            await self.conn.execute(
                "ALTER TABLE system_config ADD COLUMN strategy_style TEXT NOT NULL DEFAULT 'BALANCED';"
            )
        if "custom_strategy_prompt" not in cols:
            await self.conn.execute(
                "ALTER TABLE system_config ADD COLUMN custom_strategy_prompt TEXT NOT NULL DEFAULT '';"
            )

        cur_ord = await self.conn.execute("PRAGMA table_info(orders);")
        ord_cols = {str(r[1]) for r in await cur_ord.fetchall()}
        if "leverage" not in ord_cols:
            await self.conn.execute("ALTER TABLE orders ADD COLUMN leverage INTEGER;")
        if "initial_risk_usdt" not in ord_cols:
            await self.conn.execute("ALTER TABLE orders ADD COLUMN initial_risk_usdt REAL;")

        cur_eq = await self.conn.execute("PRAGMA table_info(equity_snapshots);")
        eq_cols = {str(r[1]) for r in await cur_eq.fetchall()}
        if "nav" not in eq_cols:
            await self.conn.execute(
                "ALTER TABLE equity_snapshots ADD COLUMN nav REAL NOT NULL DEFAULT 1.0;"
            )

        cur_cap = await self.conn.execute("PRAGMA table_info(capital_accounts);")
        cap_cols = {str(r[1]) for r in await cur_cap.fetchall()}
        if "sync_floor_ms" not in cap_cols:
            await self.conn.execute(
                "ALTER TABLE capital_accounts ADD COLUMN sync_floor_ms INTEGER;"
            )

        cur_logs = await self.conn.execute("PRAGMA table_info(ai_decision_logs);")
        log_cols = {str(r[1]) for r in await cur_logs.fetchall()}
        if "consumed_news_json" not in log_cols:
            await self.conn.execute(
                "ALTER TABLE ai_decision_logs ADD COLUMN consumed_news_json TEXT;"
            )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_logs_mode_role_id ON ai_decision_logs(mode, role, id DESC);"
        )

    async def _seed_capital_accounts(self) -> None:
        cur = await self.conn.execute(
            "SELECT initial_principal_usdt, hwm_equity_usdt, day_start_equity_usdt, "
            "day_start_date_utc, updated_at FROM system_config WHERE id = 1"
        )
        row = await cur.fetchone()
        if row is None:
            return
        p0 = float(row[0])
        hwm = float(row[1])
        day_start = float(row[2])
        day_date = str(row[3])
        updated_at = str(row[4])
        for mode in ("PAPER", "LIVE"):
            await self.conn.execute(
                """
                INSERT OR IGNORE INTO capital_accounts (
                    mode, principal_usdt, withdrawn_profit_usdt, nav_shares,
                    hwm_equity_usdt, day_start_equity_usdt, day_start_date_utc,
                    last_transfer_sync_ms, sync_floor_ms, updated_at
                ) VALUES (?, ?, 0.0, ?, ?, ?, ?, NULL, NULL, ?)
                """,
                (mode, p0, p0, hwm, day_start, day_date, updated_at),
            )

    async def _seed_default_config(self) -> None:
        cur = await self.conn.execute("SELECT id FROM system_config WHERE id = 1")
        row = await cur.fetchone()
        if row is not None:
            return
        now = utc_now_iso()
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        password_hash = ""
        await self.conn.execute(
            """
            INSERT INTO system_config (
                id, engine_state, execution_mode, capital_mode,
                initial_principal_usdt, whitelist_symbols_json,
                risk_params_json, llm_config_json,
                binance_api_key_enc, binance_api_secret_enc,
                admin_password_hash, cooldown_until,
                hwm_equity_usdt, day_start_equity_usdt, day_start_date_utc,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                "STOPPED",
                "PAPER",
                "COMPOUND",
                1000.0,
                json.dumps(["BTCUSDT", "ETHUSDT", "SOLUSDT"]),
                json.dumps(RiskParams().to_dict()),
                json.dumps(LLMConfig().to_dict()),
                None,
                None,
                password_hash,
                None,
                1000.0,
                1000.0,
                today_utc,
                now,
            ),
        )

    async def reseed_defaults(self) -> None:
        """Re-seed default system_config and capital_accounts rows (used after factory reset)."""
        await self._seed_default_config()
        await self._seed_capital_accounts()
        await self.conn.commit()

    async def compact(self) -> None:
        """Flush WAL and reclaim freed disk pages after large deletes."""
        await self.conn.commit()
        try:
            await self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception as exc:
            logger.warning("WAL checkpoint failed during compact: %s", exc)
        if str(self.db_path) != ":memory:":
            try:
                await self.conn.execute("VACUUM;")
                await self.conn.commit()
            except Exception as exc:
                logger.warning("SQLite VACUUM skipped during compact: %s", exc)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def get_journal_mode(self) -> str:
        cur = await self.conn.execute("PRAGMA journal_mode;")
        row = await cur.fetchone()
        return str(row[0]).lower() if row else ""
