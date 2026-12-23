"""Phase 4 E2E tests: Full FastAPI + JWT Auth + WebSocket + Orchestrator + PaperBroker + Static SPA."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.cognitive.llm_router import LLMCallResult
from app.domain.models import D
from app.domain.schemas import TraderDecisionOutput
from app.main import bind_available_socket, create_app


def test_full_api_e2e_lifecycle_and_spa(tmp_path: Path) -> None:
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

        # 2. Fresh deployment requires WebUI setup before protected routes or login
        st0 = client.get("/api/auth/status")
        assert st0.status_code == 200
        assert st0.json() == {"initialized": False, "authenticated": False}
        assert client.get("/api/dashboard/summary").status_code == 401
        assert client.post("/api/auth/login", json={"password": "testpass123"}).status_code == 403

        # 3. One-time initial password setup, mismatch validation, replay lock, and normal login
        assert (
            client.post("/api/auth/setup", json={"password": "testpass123", "confirm_password": "wrong"}).status_code
            == 400
        )
        r_setup = client.post(
            "/api/auth/setup", json={"password": "testpass123", "confirm_password": "testpass123"}
        )
        assert r_setup.status_code == 200
        assert client.get("/api/auth/status").json() == {"initialized": True, "authenticated": True}
        # Cannot overwrite password once initialized
        assert (
            client.post("/api/auth/setup", json={"password": "hacked123", "confirm_password": "hacked123"}).status_code
            == 403
        )
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/auth/status").json() == {"initialized": True, "authenticated": False}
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


def test_auto_increment_port_binding() -> None:
    import socket

    s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s1.bind(("127.0.0.1", 0))
    s1.listen(1)
    p = s1.getsockname()[1]

    s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s2.bind(("127.0.0.1", p + 1))
        s2.listen(1)
        sock, actual = bind_available_socket("127.0.0.1", start_port=p, max_tries=10)
        try:
            assert actual == p + 2
        finally:
            sock.close()
    finally:
        s1.close()
        s2.close()


def test_cli_launcher_skips_occupied_port(tmp_path: Path) -> None:
    import os
    import socket
    import subprocess
    import sys
    import time
    import urllib.request

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    blocked_port = blocker.getsockname()[1]

    env = os.environ.copy()
    env["TRADE_AGENT_DATA_DIR"] = str(tmp_path)
    env["TRADE_AGENT_DB_PATH"] = str(tmp_path / "port_test.db")
    env["TRADE_AGENT_OFFLINE"] = "1"

    proc = subprocess.Popen(
        [sys.executable, "-m", "app.main", "--host", "127.0.0.1", "--port", str(blocked_port)],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    active_port_file = tmp_path / ".active_port"
    try:
        chosen_port = None
        for _ in range(50):
            if active_port_file.exists():
                val = active_port_file.read_text(encoding="utf-8").strip()
                if val.isdigit():
                    chosen_port = int(val)
                    break
            time.sleep(0.1)
        assert chosen_port is not None, "Server did not write .active_port"
        assert chosen_port >= blocked_port + 1

        healthy = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{chosen_port}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        healthy = True
                        break
            except Exception:
                time.sleep(0.1)
        assert healthy, f"Server on port {chosen_port} did not respond healthy"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        blocker.close()
        assert proc.returncode is not None


def test_start_daemon_and_stop_script(tmp_path: Path) -> None:
    import os
    import socket
    import subprocess
    import time
    import urllib.request

    root_dir = Path(__file__).resolve().parents[2]
    start_sh = root_dir / "start.sh"
    stop_sh = root_dir / "stop.sh"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    env = os.environ.copy()
    env["TRADE_AGENT_DATA_DIR"] = str(tmp_path)
    env["TRADE_AGENT_DB_PATH"] = str(tmp_path / "daemon.db")
    env["TRADE_AGENT_OFFLINE"] = "1"

    pid_file = tmp_path / ".server.pid"
    port_file = tmp_path / ".active_port"

    try:
        r_start = subprocess.run(
            [str(start_sh), "-d", "--host", "127.0.0.1", "--port", str(free_port)],
            cwd=str(root_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        assert "后台启动" in r_start.stdout
        assert pid_file.exists() and port_file.exists()
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        chosen_port = int(port_file.read_text(encoding="utf-8").strip())

        healthy = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{chosen_port}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        healthy = True
                        break
            except Exception:
                time.sleep(0.1)
        assert healthy

        r_stop = subprocess.run(
            [str(stop_sh)],
            cwd=str(root_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        assert "已停止" in r_stop.stdout
        assert not pid_file.exists() and not port_file.exists()
        # Verify process exited (allow zombie 'Z' in minimal PID namespaces without subreaper)
        try:
            os.kill(pid, 0)
            stat_path = Path(f"/proc/{pid}/stat")
            assert stat_path.exists() and stat_path.read_text(encoding="utf-8").split()[2] == "Z"
        except ProcessLookupError:
            pass
        with pytest.raises(Exception):
            urllib.request.urlopen(f"http://127.0.0.1:{chosen_port}/healthz", timeout=1)

        # Idempotent second stop exits cleanly
        r_stop2 = subprocess.run(
            [str(stop_sh)],
            cwd=str(root_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert "未在运行" in r_stop2.stdout
    finally:
        if pid_file.exists():
            subprocess.run([str(stop_sh), "-f"], cwd=str(root_dir), env=env, check=False)
