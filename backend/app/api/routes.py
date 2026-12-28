"""Complete FastAPI REST + WebSocket route definitions matching ARCHITECTURE.md Section 9.2."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field

from app.api.auth import (
    COOKIE_NAME,
    LoginRateLimiter,
    authenticate_admin,
    create_access_token,
    decode_access_token,
    extract_token_from_request,
    extract_token_from_ws,
    get_jwt_secret_from_app,
    require_auth,
)
from app.cognitive.llm_router import (
    AGY_DEFAULT_MODELS,
    list_agy_models,
    resolve_agy_binary,
    resolve_agy_home,
)
from app.config import SecretBox, hash_password
from app.domain.enums import (
    BinanceEnv,
    CapitalMode,
    EngineState,
    ExecutionMode,
    OrderPurpose,
    ResetScope,
    StrategyStyle,
    ThesisStatus,
    TransferType,
)
from app.domain.models import (
    D,
    CapitalAccount,
    LLMConfig,
    LLMProviderSlot,
    RiskParams,
    get_strategy_preset,
    serialize_strategy_presets,
)
from app.execution.ccxt_utils import create_binanceusdm_client, mask_proxy_url, normalize_proxy_url
from app.orchestrator import TradingOrchestrator

router = APIRouter()
_rate_limiter = LoginRateLimiter()


def _orch(request: Request) -> TradingOrchestrator:
    return request.app.state.orchestrator


def _box(request: Request) -> SecretBox:
    return request.app.state.secret_box


# ── Auth ─────────────────────────────────────────────────────────────────────

class LoginBody(BaseModel):
    password: str = Field(min_length=1)


class SetupPasswordBody(BaseModel):
    password: str = Field(min_length=6, max_length=128)
    confirm_password: str | None = None


@router.get("/api/auth/status")
async def auth_status(request: Request) -> dict[str, bool]:
    cfg = await _orch(request).repo.get_config()
    initialized = bool(cfg.admin_password_hash and cfg.admin_password_hash.strip())
    token = extract_token_from_request(request)
    authenticated = bool(
        initialized
        and token
        and decode_access_token(token, get_jwt_secret_from_app(request)) is not None
    )
    return {"initialized": initialized, "authenticated": authenticated}


@router.post("/api/auth/setup")
async def setup_initial_password(
    body: SetupPasswordBody, request: Request, response: Response
) -> dict[str, Any]:
    if body.confirm_password is not None and body.password != body.confirm_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="两次输入的密码不一致")
    pw_hash = hash_password(body.password)
    created = await _orch(request).repo.initialize_admin_password_once(pw_hash)
    if not created:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="管理员密码已完成初始化，请直接登录",
        )
    token = create_access_token(request.app.state.jwt_secret)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="strict",
        max_age=86400,
    )
    return {"ok": True, "token": token}


@router.post("/api/auth/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    ip = request.client.host if request.client else "unknown"
    _rate_limiter.check_allowed(ip)
    cfg = await _orch(request).repo.get_config()
    if not cfg.admin_password_hash or not cfg.admin_password_hash.strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="系统首次部署尚未设置管理员密码，请刷新页面完成初始化",
        )
    ok = await authenticate_admin(_orch(request).repo, body.password)
    if not ok:
        _rate_limiter.record_failure(ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="密码错误")
    _rate_limiter.record_success(ip)
    token = create_access_token(request.app.state.jwt_secret)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="strict",
        max_age=86400,
    )
    return {"ok": True, "token": token}


@router.post("/api/auth/logout")
async def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(COOKIE_NAME)
    return {"ok": True}


@router.get("/api/auth/me")
async def auth_me(user: str = Depends(require_auth)) -> dict[str, Any]:
    return {"authenticated": True, "user": user}


# ── Dashboard & Telemetry ────────────────────────────────────────────────────

@router.get("/api/dashboard/summary")
async def dashboard_summary(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    acc = await orch.repo.get_capital_account(cfg.execution_mode)
    total_dep, total_wd = await orch.repo.get_transfer_totals(cfg.execution_mode)
    has_act = await orch.repo.has_ledger_activity(cfg.execution_mode)
    broker = orch.current_broker_sync()
    bal = await broker.get_account_balance()
    open_positions = await broker.get_positions()
    open_orders = await broker.get_open_orders()
    theses = await orch.repo.list_theses(cfg.execution_mode, [ThesisStatus.PENDING])
    tmap = {t.id: t for t in theses}
    pending_entries = [
        (o, tmap[o.thesis_id].invalidation_price if o.thesis_id in tmap else None)
        for o in open_orders
        if o.order_purpose == OrderPurpose.ENTRY
    ]
    open_risk = orch.risk_engine.compute_portfolio_open_risk(
        open_positions, pending_entries, cfg.risk_params
    )
    eq = orch.risk_engine.compute_equity_state(
        acc.principal_usdt,
        bal.realized_pnl,
        bal.unrealized_pnl,
        cfg.capital_mode,
        withdrawn_profit_usdt=acc.withdrawn_profit_usdt,
    )
    nav = orch.risk_engine.compute_nav(eq.equity_total_usdt, acc.nav_shares)
    twr_return_pct = float((nav - Decimal("1")) * Decimal("100"))
    hwm = max(acc.hwm_equity_usdt, eq.active_equity_usdt)
    total_dd = (
        float((hwm - eq.active_equity_usdt) / hwm * Decimal("100"))
        if hwm > 0 and eq.active_equity_usdt < hwm
        else 0.0
    )
    daily_dd = (
        float((acc.day_start_equity_usdt - eq.active_equity_usdt) / acc.day_start_equity_usdt * Decimal("100"))
        if acc.day_start_equity_usdt > 0 and eq.active_equity_usdt < acc.day_start_equity_usdt
        else 0.0
    )
    return {
        "engine_state": cfg.engine_state.value,
        "execution_mode": cfg.execution_mode.value,
        "binance_env": cfg.binance_env.value,
        "capital_mode": cfg.capital_mode.value,
        "strategy_style": cfg.strategy_style.value,
        "ws_connected": orch.ws_hub.connected,
        "offline_mode": orch.offline,
        "is_thinking": orch.scheduler.is_thinking,
        "cooldown_until": cfg.cooldown_until,
        "principal_usdt": round(float(eq.principal_usdt), 2),
        "equity_total_usdt": round(float(eq.equity_total_usdt), 2),
        "active_equity_usdt": round(float(eq.active_equity_usdt), 2),
        "locked_profit_usdt": round(float(eq.locked_profit_usdt), 2),
        "sizing_base_usdt": round(float(eq.sizing_base_usdt), 2),
        "realized_pnl_usdt": round(float(eq.realized_pnl_usdt), 2),
        "unrealized_pnl_usdt": round(float(eq.unrealized_pnl_usdt), 2),
        "total_return_pct": round(twr_return_pct, 2),
        "nav": round(float(nav), 4),
        "twr_return_pct": round(twr_return_pct, 2),
        "withdrawn_profit_usdt": round(float(acc.withdrawn_profit_usdt), 2),
        "total_deposited_usdt": round(float(total_dep), 2),
        "total_withdrawn_usdt": round(float(total_wd), 2),
        "net_contributed_usdt": round(float(eq.principal_usdt - acc.withdrawn_profit_usdt), 2),
        "has_ledger_activity": has_act,
        "exchange_wallet_balance_usdt": (
            round(float(bal.exchange_wallet_balance), 2)
            if bal.exchange_wallet_balance is not None
            else None
        ),
        "used_margin_usdt": round(float(bal.used_margin), 2),
        "available_balance_usdt": round(float(bal.available_balance), 2),
        "open_risk_usdt": round(float(open_risk), 2),
        "max_portfolio_risk_usdt": round(
            float(eq.sizing_base_usdt) * cfg.risk_params.portfolio_risk_pct / 100.0, 2
        ),
        "hwm_usdt": round(float(hwm), 2),
        "daily_drawdown_pct": round(daily_dd, 2),
        "total_drawdown_pct": round(total_dd, 2),
        "total_fees_usdt": round(float(bal.fees_paid), 2),
        "total_funding_usdt": round(float(bal.funding_paid), 2),
        "open_position_count": len(open_positions),
        "pending_order_count": len(pending_entries),
        "macro_hazard": orch.news_worker.state.to_dict(),
        "mark_prices": {k: float(v) for k, v in orch.cache.get_mark_prices().items()},
    }


@router.get("/api/equity/history")
async def equity_history(
    request: Request,
    range: str = Query(default="7d"),
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    days_map = {"24h": 1, "7d": 7, "30d": 30, "90d": 90, "all": 3650}
    days = days_map.get(range, 7)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    snaps = await orch.repo.get_equity_history(cfg.execution_mode, since_iso=since)
    transfers, _ = await orch.repo.list_capital_transfers(
        cfg.execution_mode, since_iso=since, page_size=500
    )
    return {
        "mode": cfg.execution_mode.value,
        "points": [
            {
                "timestamp": s.timestamp,
                "principal": round(float(s.principal_usdt), 2),
                "equity": round(float(s.equity_total_usdt), 2),
                "locked_profit": round(float(s.locked_profit_usdt), 2),
                "hwm": round(float(s.hwm_usdt), 2),
                "drawdown_pct": round(float(s.drawdown_pct), 2),
                "open_risk": round(float(s.open_risk_usdt), 2),
                "nav": round(float(s.nav), 4),
            }
            for s in snaps
        ],
        "transfers": [
            {
                "id": t.id,
                "timestamp": t.created_at,
                "type": t.transfer_type.value,
                "source": t.source.value,
                "amount_usdt": round(float(t.amount_usdt), 2),
                "equity_after": round(float(t.equity_after), 2),
                "nav_after": round(float(t.nav_after), 4),
                "note": t.note,
            }
            for t in transfers
        ],
    }


@router.get("/api/positions/active")
async def positions_active(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    positions = await orch.repo.list_open_positions(cfg.execution_mode)
    theses = await orch.repo.list_theses(cfg.execution_mode, [ThesisStatus.ACTIVE, ThesisStatus.PENDING])
    tmap = {t.id: t for t in theses}
    marks = orch.cache.get_mark_prices()

    items: list[dict[str, Any]] = []
    for p in positions:
        orders = await orch.repo.list_orders_for_position(p.id)
        th = tmap.get(p.thesis_id)
        open_risk = orch.risk_engine.compute_open_risk_for_position(p, D(cfg.risk_params.taker_fee))
        items.append(
            {
                "id": p.id,
                "symbol": p.symbol,
                "side": p.side.value,
                "leverage": p.leverage,
                "margin_mode": p.margin_mode,
                "qty_open": float(p.qty_open),
                "qty_remaining": float(p.qty_remaining),
                "avg_entry_price": float(p.avg_entry_price),
                "mark_price": float(marks.get(p.symbol, p.avg_entry_price)),
                "initial_stop_loss": float(p.initial_stop_loss),
                "current_stop_loss": float(p.current_stop_loss),
                "liquidation_price": float(p.liquidation_price),
                "margin_used_usdt": round(float(p.margin_used_usdt), 2),
                "initial_risk_usdt": round(float(p.initial_risk_usdt), 2),
                "open_risk_usdt": round(float(open_risk), 2),
                "realized_pnl_usdt": round(float(p.realized_pnl_usdt), 2),
                "unrealized_pnl_usdt": round(float(p.unrealized_pnl_usdt), 2),
                "fees_paid_usdt": round(float(p.fees_paid_usdt), 2),
                "funding_paid_usdt": round(float(p.funding_paid_usdt), 2),
                "opened_at": p.opened_at,
                "thesis": (
                    {
                        "id": th.id,
                        "market_regime": th.market_regime,
                        "htf_bias": th.htf_bias,
                        "entry_logic": th.entry_logic,
                        "invalidation_price": float(th.invalidation_price),
                        "expected_horizon": th.expected_horizon,
                        "confidence": th.confidence,
                        "latest_management_note": th.latest_management_note,
                        "tp_stages": [s.to_dict() for s in th.tp_stages],
                    }
                    if th
                    else None
                ),
                "protection_orders": [
                    {
                        "id": o.id,
                        "purpose": o.order_purpose.value,
                        "type": o.order_type.value,
                        "side": o.side.value,
                        "stop_price": float(o.stop_price) if o.stop_price else None,
                        "qty": float(o.qty),
                        "status": o.status.value,
                    }
                    for o in orders
                    if o.status.value in ("NEW", "PARTIALLY_FILLED")
                ],
            }
        )
    return {"items": items}


@router.get("/api/positions/history")
async def positions_history(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    positions, total = await orch.repo.list_closed_positions(cfg.execution_mode, page, page_size)
    wins = sum(1 for p in positions if p.realized_pnl_usdt > 0)
    gross_win = sum((float(p.realized_pnl_usdt) for p in positions if p.realized_pnl_usdt > 0), 0.0)
    gross_loss = abs(
        sum((float(p.realized_pnl_usdt) for p in positions if p.realized_pnl_usdt < 0), 0.0)
    )
    r_vals = [float(p.r_multiple) for p in positions if p.r_multiple is not None]
    return {
        "total": total,
        "page": page,
        "stats": {
            "win_rate_pct": round((wins / len(positions) * 100.0) if positions else 0.0, 1),
            "profit_factor": round((gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0), 2),
            "avg_r_multiple": round((sum(r_vals) / len(r_vals)) if r_vals else 0.0, 2),
        },
        "items": [
            {
                "id": p.id,
                "symbol": p.symbol,
                "side": p.side.value,
                "status": p.status.value,
                "leverage": p.leverage,
                "qty_open": float(p.qty_open),
                "avg_entry_price": float(p.avg_entry_price),
                "avg_exit_price": float(p.avg_exit_price) if p.avg_exit_price else None,
                "realized_pnl_usdt": round(float(p.realized_pnl_usdt), 2),
                "fees_paid_usdt": round(float(p.fees_paid_usdt), 2),
                "funding_paid_usdt": round(float(p.funding_paid_usdt), 2),
                "r_multiple": round(float(p.r_multiple), 2) if p.r_multiple is not None else None,
                "close_reason": p.close_reason,
                "opened_at": p.opened_at,
                "closed_at": p.closed_at,
            }
            for p in positions
        ],
    }


@router.get("/api/orders/pending")
async def orders_pending(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    orders = await orch.repo.list_open_orders(cfg.execution_mode)
    return {
        "items": [
            {
                "id": o.id,
                "client_order_id": o.client_order_id,
                "symbol": o.symbol,
                "purpose": o.order_purpose.value,
                "type": o.order_type.value,
                "side": o.side.value,
                "reduce_only": o.reduce_only,
                "requested_price": float(o.requested_price) if o.requested_price else None,
                "stop_price": float(o.stop_price) if o.stop_price else None,
                "qty": float(o.qty),
                "status": o.status.value,
                "expire_at": o.expire_at,
                "created_at": o.created_at,
            }
            for o in orders
        ]
    }


@router.get("/api/alerts")
async def get_alerts(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    alerts = await orch.repo.list_alerts(cfg.execution_mode, include_inactive=True)
    return {
        "items": [
            {
                "id": a.id,
                "symbol": a.symbol,
                "direction": a.direction.value,
                "price_low": float(a.price_low),
                "price_high": float(a.price_high),
                "intent_note": a.intent_note,
                "status": a.status.value,
                "last_triggered_at": a.last_triggered_at,
                "expires_at": a.expires_at,
                "created_at": a.created_at,
            }
            for a in alerts
        ]
    }


@router.get("/api/logs/decisions")
async def logs_decisions(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    items, total = await orch.repo.list_decision_logs(cfg.execution_mode, page, page_size)
    return {"total": total, "page": page, "items": items}


@router.get("/api/reflections")
async def get_reflections(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    refs = await orch.repo.list_reflections(cfg.execution_mode, limit=50)
    return {
        "items": [
            {
                "id": r.id,
                "position_id": r.position_id,
                "symbol": r.symbol,
                "regime_tag": r.regime_tag,
                "outcome_tag": r.outcome_tag,
                "realized_pnl_usdt": round(float(r.realized_pnl_usdt), 2),
                "r_multiple": round(float(r.r_multiple), 2) if r.r_multiple is not None else None,
                "mae_pct": round(float(r.mae_pct), 2) if r.mae_pct is not None else None,
                "mfe_pct": round(float(r.mfe_pct), 2) if r.mfe_pct is not None else None,
                "holding_minutes": r.holding_minutes,
                "what_worked": r.what_worked,
                "what_failed": r.what_failed,
                "actionable_rule": r.actionable_rule,
                "created_at": r.created_at,
            }
            for r in refs
        ]
    }


# ── Engine Controls ──────────────────────────────────────────────────────────

@router.post("/api/control/start")
async def control_start(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    try:
        return await _orch(request).start_engine()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/control/pause")
async def control_pause(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    return await _orch(request).pause_engine()


@router.post("/api/control/stop")
async def control_stop(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    return await _orch(request).stop_engine()


class KillSwitchBody(BaseModel):
    confirm: str


@router.post("/api/control/kill-switch")
async def control_kill_switch(
    body: KillSwitchBody, request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    if body.confirm != "KILL":
        raise HTTPException(status_code=400, detail="请传入 {\"confirm\": \"KILL\"} 确认紧急全平")
    return await _orch(request).kill_switch()


@router.post("/api/control/reset-breaker")
async def control_reset_breaker(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    return await _orch(request).reset_circuit_breaker()


@router.post("/api/control/manual-wake")
async def control_manual_wake(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    queued = await _orch(request).manual_wake()
    return {"queued": queued}


# ── Configuration ────────────────────────────────────────────────────────────

def _serialize_config_masked(
    cfg: Any, box: SecretBox, *, has_ledger_activity: bool = False
) -> dict[str, Any]:
    chief = cfg.llm_config.chief
    helper = cfg.llm_config.helper
    bn_key = box.decrypt(cfg.binance_api_key_enc) if cfg.binance_api_key_enc else ""
    bn_sec = box.decrypt(cfg.binance_api_secret_enc) if cfg.binance_api_secret_enc else ""
    raw_proxy = box.decrypt(cfg.proxy_url_enc) if cfg.proxy_url_enc else ""
    proxy_masked, proxy_has_auth = mask_proxy_url(raw_proxy)
    c_key = box.decrypt(chief.api_key_enc) if chief.api_key_enc else ""
    h_key = box.decrypt(helper.api_key_enc) if helper.api_key_enc else ""
    chief_agy = resolve_agy_binary(chief.base_url) if chief.is_keyless else None
    default_agy = resolve_agy_binary(None)
    resolved_agy = chief_agy or default_agy
    agy_auth_ready = bool(
        resolved_agy and (Path(resolve_agy_home(resolved_agy)) / ".gemini" / "antigravity-cli").exists()
    )
    return {
        "engine_state": cfg.engine_state.value,
        "execution_mode": cfg.execution_mode.value,
        "binance_env": cfg.binance_env.value,
        "capital_mode": cfg.capital_mode.value,
        "strategy_style": cfg.strategy_style.value,
        "strategy_presets": serialize_strategy_presets(),
        "initial_principal_usdt": float(cfg.initial_principal_usdt),
        "has_ledger_activity": has_ledger_activity,
        "whitelist_symbols": cfg.whitelist_symbols,
        "risk_params": cfg.risk_params.to_dict(),
        "agy_cli_detected": bool(resolved_agy),
        "agy_cli_path": resolved_agy,
        "agy_auth_ready": agy_auth_ready,
        "llm_config": {
            "chief": {
                "provider": chief.provider,
                "model": chief.model,
                "base_url": chief.base_url,
                "api_key_masked": box.mask_secret(c_key),
                "has_api_key": bool(c_key),
                "is_keyless": chief.is_keyless,
                "is_configured": chief.is_configured,
            },
            "helper": {
                "provider": helper.provider,
                "model": helper.model,
                "base_url": helper.base_url,
                "api_key_masked": box.mask_secret(h_key),
                "has_api_key": bool(h_key),
                "is_keyless": helper.is_keyless,
                "is_configured": helper.is_configured,
            },
        },
        "binance_api_key_masked": box.mask_secret(bn_key),
        "has_binance_credentials": bool(bn_key and bn_sec),
        "binance_env": cfg.binance_env.value,
        "proxy_url_masked": proxy_masked,
        "has_proxy": bool(raw_proxy),
        "proxy_has_auth": proxy_has_auth,
        "updated_at": cfg.updated_at,
    }


@router.get("/api/config/agy-status")
async def agy_status(
    path: str | None = Query(default=None),
    refresh: bool = Query(default=False),
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    resolved = resolve_agy_binary(path)
    auth_ready = bool(
        resolved and (Path(resolve_agy_home(resolved)) / ".gemini" / "antigravity-cli").exists()
    )
    models = await list_agy_models(path, force_refresh=refresh) if resolved else AGY_DEFAULT_MODELS
    return {
        "detected": bool(resolved),
        "path": resolved,
        "auth_ready": auth_ready,
        "models": models,
    }


@router.get("/api/config")
async def get_config(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    has_act = await orch.repo.has_ledger_activity(cfg.execution_mode)
    return _serialize_config_masked(cfg, _box(request), has_ledger_activity=has_act)


class LLMSlotUpdate(BaseModel):
    provider: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None


class ConfigUpdateBody(BaseModel):
    capital_mode: str | None = None
    strategy_style: str | None = None
    apply_style_preset: bool = False
    initial_principal_usdt: float | None = Field(default=None, gt=0)
    whitelist_symbols: list[str] | None = None
    risk_params: dict[str, Any] | None = None
    chief_llm: LLMSlotUpdate | None = None
    helper_llm: LLMSlotUpdate | None = None
    binance_api_key: str | None = None
    binance_api_secret: str | None = None
    binance_env: str | None = None
    proxy_url: str | None = None
    clear_proxy: bool = False
    new_admin_password: str | None = Field(default=None, min_length=6)


@router.put("/api/config")
async def update_config(
    body: ConfigUpdateBody, request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    orch = _orch(request)
    box = _box(request)
    cfg = await orch.repo.get_config()
    updates: dict[str, Any] = {}

    target_style = cfg.strategy_style
    if body.strategy_style is not None:
        try:
            target_style = StrategyStyle(body.strategy_style.upper().strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="不支持的策略风格预设")
        updates["strategy_style"] = target_style

    if body.apply_style_preset:
        preset_cap, preset_risk = get_strategy_preset(target_style, cfg.risk_params)
        updates["capital_mode"] = preset_cap
        updates["risk_params"] = preset_risk

    if body.capital_mode is not None:
        updates["capital_mode"] = CapitalMode(body.capital_mode)
    if body.initial_principal_usdt is not None:
        new_p = D(body.initial_principal_usdt)
        if new_p != cfg.initial_principal_usdt:
            if await orch.repo.has_ledger_activity(cfg.execution_mode):
                raise HTTPException(
                    status_code=400,
                    detail="当前模式已有交易或划转记录，请使用总览页的「入金 / 出金」功能调整资金",
                )
            today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            updates["initial_principal_usdt"] = new_p
            updates["hwm_equity_usdt"] = new_p
            updates["day_start_equity_usdt"] = new_p
            updates["day_start_date_utc"] = today_utc
            cur_acc = await orch.repo.get_capital_account(cfg.execution_mode)
            cur_acc.principal_usdt = new_p
            cur_acc.withdrawn_profit_usdt = Decimal("0")
            cur_acc.nav_shares = new_p
            cur_acc.hwm_equity_usdt = new_p
            cur_acc.day_start_equity_usdt = new_p
            cur_acc.day_start_date_utc = today_utc
            await orch.repo.upsert_capital_account(cur_acc, mirror_to_config=False)
    if body.whitelist_symbols is not None:
        cleaned = [s.upper().strip() for s in body.whitelist_symbols if s.strip()]
        if not cleaned:
            raise HTTPException(status_code=400, detail="白名单至少保留一个交易对")
        updates["whitelist_symbols"] = cleaned
        for sym in cleaned:
            orch.cache.ensure_symbol(sym)
    if body.risk_params is not None:
        base_risk_obj = updates.get("risk_params", cfg.risk_params)
        merged = base_risk_obj.to_dict()
        merged.update(body.risk_params)
        updates["risk_params"] = RiskParams.from_dict(merged)

    def _merge_slot(cur: LLMProviderSlot, upd: LLMSlotUpdate | None) -> LLMProviderSlot:
        if upd is None:
            return cur
        return LLMProviderSlot(
            provider=upd.provider if upd.provider is not None else cur.provider,
            model=upd.model if upd.model is not None else cur.model,
            base_url=upd.base_url if upd.base_url is not None else cur.base_url,
            api_key_enc=(
                box.encrypt(upd.api_key) if upd.api_key else cur.api_key_enc
            ),
        )

    if body.chief_llm is not None or body.helper_llm is not None:
        updates["llm_config"] = LLMConfig(
            chief=_merge_slot(cfg.llm_config.chief, body.chief_llm),
            helper=_merge_slot(cfg.llm_config.helper, body.helper_llm),
        )

    if body.binance_api_key:
        updates["binance_api_key_enc"] = box.encrypt(body.binance_api_key)
    if body.binance_api_secret:
        updates["binance_api_secret_enc"] = box.encrypt(body.binance_api_secret)
    if body.binance_env is not None:
        try:
            target_env = BinanceEnv(body.binance_env.upper().strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="不支持的币安环境类型")
        if target_env != cfg.binance_env:
            updates["binance_env"] = target_env
            if cfg.execution_mode == ExecutionMode.LIVE and cfg.engine_state == EngineState.RUNNING:
                updates["engine_state"] = EngineState.STOPPED
    cur_proxy = box.decrypt(cfg.proxy_url_enc) if cfg.proxy_url_enc else None
    _, cur_has_auth = mask_proxy_url(cur_proxy)
    if body.clear_proxy:
        updates["proxy_url_enc"] = None
    elif body.proxy_url is not None:
        raw_p = body.proxy_url.strip()
        if not raw_p:
            if not cur_has_auth:
                updates["proxy_url_enc"] = None
        else:
            try:
                norm_p = normalize_proxy_url(raw_p)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            updates["proxy_url_enc"] = box.encrypt(norm_p) if norm_p else None
    if body.new_admin_password:
        updates["admin_password_hash"] = hash_password(body.new_admin_password)

    new_cfg = await orch.repo.update_config(**updates)
    await orch.apply_network_config()
    has_act = await orch.repo.has_ledger_activity(new_cfg.execution_mode)
    return _serialize_config_masked(new_cfg, box, has_ledger_activity=has_act)


class SwitchModeBody(BaseModel):
    mode: str


@router.post("/api/config/switch-mode")
async def switch_mode(
    body: SwitchModeBody, request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    try:
        target = ExecutionMode(body.mode.upper())
        return await _orch(request).switch_mode(target)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class ResetPaperBody(BaseModel):
    principal_usdt: float | None = Field(default=None, gt=0)


class TestLLMBody(BaseModel):
    role: Literal["chief", "helper"] = "chief"
    provider: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None


class _PingOutput(BaseModel):
    ok: bool
    reply: str


@router.post("/api/config/test-llm")
async def test_llm_connectivity(
    body: TestLLMBody, request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    orch = _orch(request)
    box = _box(request)
    cfg = await orch.repo.get_config()
    base_slot = cfg.llm_config.chief if body.role == "chief" else cfg.llm_config.helper
    slot = LLMProviderSlot(
        provider=body.provider if body.provider is not None else base_slot.provider,
        model=body.model if body.model is not None else base_slot.model,
        base_url=body.base_url if body.base_url is not None else base_slot.base_url,
        api_key_enc=box.encrypt(body.api_key) if body.api_key else base_slot.api_key_enc,
    )
    res = await orch.llm_router.invoke_structured(
        slot,
        'You are a connectivity check assistant. Output strictly valid JSON only: {"ok": true, "reply": "connected"}',
        "Return the connectivity confirmation JSON.",
        _PingOutput,
        temperature=0.0,
    )
    return {
        "ok": res.status == "SUCCESS" and res.parsed is not None,
        "status": res.status,
        "model": res.model_name,
        "latency_ms": res.latency_ms,
        "prompt_tokens": res.prompt_tokens,
        "completion_tokens": res.completion_tokens,
        "reply": res.parsed.reply if res.parsed else None,
        "error": res.error,
    }


class TestBinanceBody(BaseModel):
    binance_env: str | None = None
    proxy_url: str | None = None
    clear_proxy: bool = False
    binance_api_key: str | None = None
    binance_api_secret: str | None = None


@router.post("/api/config/test-binance")
async def test_binance_connectivity(
    body: TestBinanceBody, request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    orch = _orch(request)
    box = _box(request)
    cfg = await orch.repo.get_config()

    env_raw = body.binance_env.upper().strip() if body.binance_env else cfg.binance_env.value
    try:
        target_env = BinanceEnv(env_raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="不支持的币安环境类型")

    cur_proxy = box.decrypt(cfg.proxy_url_enc) if cfg.proxy_url_enc else None
    _, cur_has_auth = mask_proxy_url(cur_proxy)
    force_direct = False
    if body.clear_proxy:
        eff_proxy: str | None = None
        force_direct = True
    elif body.proxy_url is not None:
        raw_p = body.proxy_url.strip()
        if raw_p:
            try:
                eff_proxy = normalize_proxy_url(raw_p)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        elif cur_has_auth:
            eff_proxy = cur_proxy
        else:
            eff_proxy = None
            force_direct = True
    else:
        eff_proxy = cur_proxy

    key = body.binance_api_key or (box.decrypt(cfg.binance_api_key_enc) if cfg.binance_api_key_enc else "")
    sec = body.binance_api_secret or (
        box.decrypt(cfg.binance_api_secret_enc) if cfg.binance_api_secret_enc else ""
    )

    client = create_binanceusdm_client(
        api_key=key or None,
        api_secret=sec or None,
        binance_env=target_env,
        proxy_url=eff_proxy,
        allow_env_fallback=not force_direct,
        timeout_ms=10000,
    )
    actual_proxy = client.httpProxy or client.httpsProxy or client.socksProxy
    actual_masked, _ = mask_proxy_url(actual_proxy)
    t0 = time.monotonic()
    try:
        await client.load_time_difference()
        ticker = await client.fapiPublicGetTickerPrice({"symbol": "BTCUSDT"})
        btc_price = float(ticker["price"]) if isinstance(ticker, dict) and ticker.get("price") is not None else None
        auth_tested = False
        usdt_avail: float | None = None
        if key and sec:
            bal = await client.fetch_balance()
            info = bal.get("info") if isinstance(bal.get("info"), dict) else {}
            assets = info.get("assets") if isinstance(info.get("assets"), list) else []
            usdt_raw = next((a for a in assets if str(a.get("asset", "")).upper() == "USDT"), None)
            if usdt_raw is not None and usdt_raw.get("availableBalance") is not None:
                usdt_avail = float(D(usdt_raw["availableBalance"]))
            else:
                usdt_ccxt = bal.get("USDT") if isinstance(bal.get("USDT"), dict) else {}
                usdt_avail = float(D(usdt_ccxt.get("free", 0)))
            auth_tested = True
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": True,
            "env": target_env.value,
            "using_proxy": bool(actual_proxy),
            "proxy_masked": actual_masked,
            "latency_ms": latency_ms,
            "btc_price": btc_price,
            "auth_tested": auth_tested,
            "usdt_available": round(usdt_avail, 2) if usdt_avail is not None else None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "env": target_env.value,
            "using_proxy": bool(actual_proxy),
            "proxy_masked": actual_masked,
            "error": str(exc)[:400],
        }
    finally:
        await client.close()


@router.post("/api/paper/reset")
async def paper_reset(
    body: ResetPaperBody, request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    p0 = D(body.principal_usdt) if body.principal_usdt is not None else None
    return await _orch(request).reset_paper(p0)


class DatabaseResetBody(BaseModel):
    scope: Literal["LIVE_LEDGER", "ALL_LEDGERS", "FACTORY_RESET"]
    confirm: str
    principal_usdt: float | None = Field(default=None, gt=0)
    allow_open_live_positions: bool = False


@router.post("/api/database/reset")
async def database_reset(
    body: DatabaseResetBody,
    request: Request,
    response: Response,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    if body.confirm != "RESET":
        raise HTTPException(
            status_code=400,
            detail='请传入 {"confirm": "RESET"} 确认执行数据库重置',
        )
    try:
        res = await _orch(request).reset_database(
            ResetScope(body.scope),
            new_principal=D(body.principal_usdt) if body.principal_usdt is not None else None,
            allow_open_live_positions=body.allow_open_live_positions,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if res.get("requires_setup"):
        response.delete_cookie(COOKIE_NAME)
    return res


# ── Capital Transfers & Binance Sync ─────────────────────────────────────────

class CapitalTransferBody(BaseModel):
    type: Literal["DEPOSIT", "WITHDRAW"]
    amount_usdt: float = Field(gt=0)
    note: str = Field(default="", max_length=200)


@router.get("/api/capital/status")
async def capital_status(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    return await _orch(request).get_capital_status(refresh_exchange=True)


@router.post("/api/capital/transfer")
async def capital_transfer(
    body: CapitalTransferBody, request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    try:
        tr = await _orch(request).record_capital_transfer(
            TransferType(body.type),
            D(body.amount_usdt),
            note=body.note,
        )
        return {
            "ok": True,
            "transfer": {
                "id": tr.id,
                "mode": tr.mode.value,
                "type": tr.transfer_type.value,
                "source": tr.source.value,
                "exchange_tran_id": tr.exchange_tran_id,
                "amount_usdt": round(float(tr.amount_usdt), 2),
                "from_profit_usdt": round(float(tr.from_profit_usdt), 2),
                "from_principal_usdt": round(float(tr.from_principal_usdt), 2),
                "principal_before": round(float(tr.principal_before), 2),
                "principal_after": round(float(tr.principal_after), 2),
                "equity_before": round(float(tr.equity_before), 2),
                "equity_after": round(float(tr.equity_after), 2),
                "nav_before": round(float(tr.nav_before), 4),
                "nav_after": round(float(tr.nav_after), 4),
                "note": tr.note,
                "created_at": tr.created_at,
            },
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/capital/sync-binance")
async def capital_sync_binance(request: Request, _user: str = Depends(require_auth)) -> dict[str, Any]:
    try:
        return await _orch(request).sync_live_transfers(raise_on_error=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/capital/init-from-binance")
async def capital_init_from_binance(
    request: Request, _user: str = Depends(require_auth)
) -> dict[str, Any]:
    try:
        return await _orch(request).init_live_principal_from_binance()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/capital/transfers")
async def capital_transfers(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    orch = _orch(request)
    cfg = await orch.repo.get_config()
    items, total = await orch.repo.list_capital_transfers(
        cfg.execution_mode, page=page, page_size=page_size
    )
    return {
        "total": total,
        "page": page,
        "items": [
            {
                "id": t.id,
                "mode": t.mode.value,
                "type": t.transfer_type.value,
                "source": t.source.value,
                "exchange_tran_id": t.exchange_tran_id,
                "amount_usdt": round(float(t.amount_usdt), 2),
                "from_profit_usdt": round(float(t.from_profit_usdt), 2),
                "from_principal_usdt": round(float(t.from_principal_usdt), 2),
                "principal_before": round(float(t.principal_before), 2),
                "principal_after": round(float(t.principal_after), 2),
                "equity_before": round(float(t.equity_before), 2),
                "equity_after": round(float(t.equity_after), 2),
                "nav_before": round(float(t.nav_before), 4),
                "nav_after": round(float(t.nav_after), 4),
                "note": t.note,
                "created_at": t.created_at,
            }
            for t in items
        ],
    }


# ── WebSocket Stream ─────────────────────────────────────────────────────────

@router.websocket("/ws/stream")
async def ws_stream(ws: WebSocket) -> None:
    token = extract_token_from_ws(ws)
    secret = ws.app.state.jwt_secret
    if not token or decode_access_token(token, secret) is None:
        await ws.close(code=4401)
        return
    cfg = await ws.app.state.orchestrator.repo.get_config()
    if not cfg.admin_password_hash or not cfg.admin_password_hash.strip():
        await ws.close(code=4401)
        return
    hub = ws.app.state.ws_hub
    await hub.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.disconnect(ws)
    except Exception:
        hub.disconnect(ws)
