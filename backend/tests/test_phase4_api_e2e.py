"""Phase 4 E2E tests: Full FastAPI + JWT Auth + WebSocket + Orchestrator + PaperBroker + Static SPA."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.cognitive.llm_router import LLMCallResult
from app.domain.models import D
from app.domain.schemas import TraderDecisionOutput
from app.main import create_app


def test_full_api_e2e_lifecycle_and_spa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "testpass123")
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body><div id='root'>SPA_OK</div></body></html>", encoding="utf-8")
    (assets_dir / "main.js").write_text("console.log('ok');", encoding="utf-8")

    app = create_app(
        db_path=tmp_path / "e2e.db",
        data_dir=tmp_path,
        frontend_dist=dist_dir,
        offline=True,
    )

    with TestClient(app) as client:
        # 1. Static SPA served without auth
        r_spa = client.get("/")
        assert r_spa.status_code == 200
        assert "SPA_OK" in r_spa.text
        assert client.get("/healthz").status_code == 200

        # 2. Protected route rejected when unauthenticated
        assert client.get("/api/dashboard/summary").status_code == 401

        # 3. Wrong password rejected, right password succeeds
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        r_login = client.post("/api/auth/login", json={"password": "testpass123"})
        assert r_login.status_code == 200
        token = r_login.json()["token"]

        # 4. Update config (secrets masked on read-back)
        r_put = client.put(
            "/api/config",
            json={
                "initial_principal_usdt": 2000,
                "capital_mode": "SIMPLE",
                "chief_llm": {"api_key": "sk-secret-key-9999"},
                "binance_api_key": "bn-key-1111",
                "binance_api_secret": "bn-sec-2222",
            },
        )
        assert r_put.status_code == 200
        cfg = r_put.json()
        assert cfg["capital_mode"] == "SIMPLE"
        assert cfg["initial_principal_usdt"] == 2000.0
        assert cfg["llm_config"]["chief"]["api_key_masked"] == "sk-...9999"
        assert "9999" not in str(cfg["binance_api_key_masked"])

        # 5. Seed live quotes, start engine, mock LLM, wake & execute bracket trade
        orch = app.state.orchestrator
        orch.cache.update_mark_price("BTCUSDT", D("96000"), D("0.0001"), 0)
        orch.cache.update_book_ticker("BTCUSDT", D("95995"), D("96005"), D("10"), D("10"))
        orch.cache.update_mark_price("ETHUSDT", D("3200"), D("0.0001"), 0)
        orch.cache.update_book_ticker("ETHUSDT", D("3199"), D("3201"), D("20"), D("20"))
        orch.cache.update_mark_price("SOLUSDT", D("210"), D("0.0001"), 0)
        orch.cache.update_book_ticker("SOLUSDT", D("209.9"), D("210.1"), D("50"), D("50"))

        r_start = client.post("/api/control/start")
        assert r_start.status_code == 200
        assert r_start.json()["state"] == "RUNNING"

        async def mock_invoke(slot, sys_p, usr_p, schema, temperature=0.2):
            decision = TraderDecisionOutput.model_validate(
                {
                    "market_assessment": "BTC breakout",
                    "inner_monologue": "Enter long with strict SL",
                    "actions": [
                        {
                            "action": "OPEN_MARKET",
                            "symbol": "BTCUSDT",
                            "side": "LONG",
                            "leverage": 5,
                            "risk_pct": 1.5,
                            "stop_loss": 94500,
                            "take_profits": [{"price": 99000, "close_pct": 100}],
                            "thesis": {
                                "market_regime": "BREAKOUT",
                                "htf_bias": "BULLISH",
                                "entry_logic": "E2E breakout test",
                                "invalidation_price": 94500,
                                "expected_horizon": "4h",
                                "confidence": 0.75,
                            },
                        }
                    ],
                }
            )
            return LLMCallResult(
                parsed=decision,
                raw_text="{}",
                model_name="mock-e2e",
                prompt_tokens=1000,
                completion_tokens=150,
                cached_tokens=0,
                cost_usd=0.004,
                latency_ms=80,
                status="SUCCESS",
            )

        orch.llm_router.invoke_structured = mock_invoke  # type: ignore[method-assign]

        # Test WebSocket accepts authenticated connection
        with client.websocket_connect(f"/ws/stream?token={token}") as ws:
            assert client.post("/api/control/manual-wake").json()["queued"] is True
            # Run synchronously in the event loop via TestClient's async portal
            import anyio
            ws_msg = ws.receive_json()
            assert ws_msg["type"] == "decision_log"
            assert ws_msg["data"]["status"] == "SUCCESS"

        # 6. Check active positions & decision logs endpoints
        pos_resp = client.get("/api/positions/active").json()
        assert len(pos_resp["items"]) == 1
        assert pos_resp["items"][0]["symbol"] == "BTCUSDT"
        assert pos_resp["items"][0]["thesis"]["market_regime"] == "BREAKOUT"

        logs_resp = client.get("/api/logs/decisions").json()
        assert logs_resp["total"] >= 1
        assert logs_resp["items"][0]["risk_audit"][0]["verdict"] in ("APPROVED", "CLAMPED")

        # 7. Kill switch requires explicit confirmation
        assert client.post("/api/control/kill-switch", json={"confirm": "NO"}).status_code == 400
        r_kill = client.post("/api/control/kill-switch", json={"confirm": "KILL"})
        assert r_kill.status_code == 200
        assert r_kill.json()["state"] == "STOPPED"
        assert len(client.get("/api/positions/active").json()["items"]) == 0
        assert len(client.get("/api/reflections").json()["items"]) == 1
