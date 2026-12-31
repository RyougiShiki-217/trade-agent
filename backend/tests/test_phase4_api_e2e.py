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

        async def mock_invoke(
            slot,
            sys_p,
            usr_p,
            schema,
            temperature=0.2,
            enable_web_search=False,
            timeout_sec=None,
        ):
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
        assert "cost_usd" not in logs_resp["items"][0]
        assert "token_cost" not in client.get("/api/dashboard/summary").json()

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
        # Default invocation WITHOUT -d must launch as background daemon
        r_start = subprocess.run(
            [str(start_sh), "--host", "127.0.0.1", "--port", str(free_port)],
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

        # Force-kill flag (-f) must be rejected because stop blocks for in-flight tasks
        r_bad_flag = subprocess.run(
            [str(stop_sh), "-f"],
            cwd=str(root_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert r_bad_flag.returncode != 0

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
            subprocess.run([str(stop_sh)], cwd=str(root_dir), env=env, check=False)


@pytest.mark.asyncio
async def test_legacy_db_migration_and_binance_env_proxy_config(tmp_path: Path) -> None:
    import aiosqlite
    from app.db.database import Database
    from app.domain.enums import BinanceEnv
    from app.execution.ccxt_utils import (
        create_binanceusdm_client,
        get_binance_ws_base,
        mask_proxy_url,
        normalize_proxy_url,
    )

    # 1. Verify legacy system_config table without binance_env / proxy_url_enc migrates cleanly
    legacy_db = tmp_path / "legacy.db"
    async with aiosqlite.connect(str(legacy_db)) as conn:
        await conn.execute(
            """
            CREATE TABLE system_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                engine_state TEXT NOT NULL DEFAULT 'STOPPED',
                execution_mode TEXT NOT NULL DEFAULT 'PAPER',
                capital_mode TEXT NOT NULL DEFAULT 'COMPOUND',
                initial_principal_usdt REAL NOT NULL DEFAULT 1000.0,
                whitelist_symbols_json TEXT NOT NULL DEFAULT '["BTCUSDT"]',
                risk_params_json TEXT NOT NULL DEFAULT '{}',
                llm_config_json TEXT NOT NULL DEFAULT '{}',
                binance_api_key_enc TEXT,
                binance_api_secret_enc TEXT,
                admin_password_hash TEXT NOT NULL DEFAULT '',
                cooldown_until TEXT,
                hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
                day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
                day_start_date_utc TEXT NOT NULL DEFAULT '2026-01-01',
                updated_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
            );
            """
        )
        await conn.execute("INSERT INTO system_config (id) VALUES (1);")
        await conn.commit()

    db = Database(legacy_db)
    await db.connect()
    try:
        cur = await db.conn.execute("PRAGMA table_info(system_config);")
        cols = {str(r[1]) for r in await cur.fetchall()}
        assert "binance_env" in cols and "proxy_url_enc" in cols
    finally:
        await db.close()

    # 2. Verify CCXT demo routing, WS URLs, and HTTP/SOCKS proxy helpers
    assert normalize_proxy_url("127.0.0.1:7890/") == "http://127.0.0.1:7890"
    assert mask_proxy_url("http://alice:secret99@127.0.0.1:7890") == (
        "http://alice:****@127.0.0.1:7890",
        True,
    )
    assert get_binance_ws_base(BinanceEnv.DEMO) == "wss://fstream.binance.com/stream"
    assert get_binance_ws_base(BinanceEnv.MAINNET) == "wss://fstream.binance.com/stream"

    ex_demo = create_binanceusdm_client(binance_env=BinanceEnv.DEMO, proxy_url="http://127.0.0.1:7890")
    ex_main_socks = create_binanceusdm_client(binance_env=BinanceEnv.MAINNET, proxy_url="socks5://127.0.0.1:1080")
    try:
        assert "demo-fapi.binance.com" in ex_demo.urls["api"]["fapiPublic"]
        assert "fapiData" in ex_demo.urls["api"]
        assert ex_demo.httpProxy == "http://127.0.0.1:7890"
        assert "fapi.binance.com" in ex_main_socks.urls["api"]["fapiPublic"]
        assert ex_main_socks.socksProxy == "socks5://127.0.0.1:1080"
    finally:
        await ex_demo.close()
        await ex_main_socks.close()

    # 2b. Verify legacy "TESTNET" value in SQLite maps safely to BinanceEnv.DEMO
    from app.db.repositories import Repository
    legacy_tn_db = tmp_path / "legacy_tn.db"
    db_tn = Database(legacy_tn_db)
    await db_tn.connect()
    try:
        await db_tn.conn.execute("UPDATE system_config SET binance_env = 'TESTNET' WHERE id = 1")
        await db_tn.conn.commit()
        repo_tn = Repository(db_tn)
        assert (await repo_tn.get_config()).binance_env == BinanceEnv.DEMO
    finally:
        await db_tn.close()

    # 3. Verify PUT /api/config masking, validation, auth preservation, and clearing
    app = create_app(db_path=tmp_path / "env_proxy.db", data_dir=tmp_path, offline=True)
    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"password": "testpass123", "confirm_password": "testpass123"}).status_code == 200
        bad = client.put("/api/config", json={"proxy_url": "ftp://bad.host:21"})
        assert bad.status_code == 400
        assert client.put("/api/config", json={"binance_env": "TESTNET"}).status_code == 400
        r_save = client.put(
            "/api/config",
            json={"binance_env": "DEMO", "proxy_url": "http://alice:secret99@127.0.0.1:7890"},
        )
        assert r_save.status_code == 200
        cfg = r_save.json()
        assert cfg["binance_env"] == "DEMO"
        assert cfg["has_proxy"] is True and cfg["proxy_has_auth"] is True
        assert cfg["proxy_url_masked"] == "http://alice:****@127.0.0.1:7890"
        assert "secret99" not in str(cfg)
        assert client.get("/api/dashboard/summary").json()["binance_env"] == "DEMO"

        # Empty string must NOT wipe auth proxy unless clear_proxy=True
        r_keep = client.put("/api/config", json={"proxy_url": ""})
        assert r_keep.status_code == 200
        assert r_keep.json()["has_proxy"] is True

        r_clear = client.put("/api/config", json={"clear_proxy": True})
        assert r_clear.status_code == 200
        assert r_clear.json()["has_proxy"] is False
        assert r_clear.json()["proxy_url_masked"] == ""

        # Reject portless proxy URLs and query strings
        assert client.put("/api/config", json={"proxy_url": "socks5://127.0.0.1"}).status_code == 400
        assert client.put("/api/config", json={"proxy_url": "http://127.0.0.1:7890?a=1"}).status_code == 400

        # Confirm proxy is strictly scoped to CCXT / Binance (not LLMRouter or NewsMacroWorker)
        assert not hasattr(app.state.orchestrator.llm_router, "proxy_url")
        assert not hasattr(app.state.orchestrator.news_worker, "proxy_url")

        # Save non-auth proxy and verify test-binance with proxy_url="" tests direct mode
        r_nonauth = client.put("/api/config", json={"proxy_url": "http://127.0.0.1:7890"})
        assert r_nonauth.status_code == 200
        r_test_direct = client.post(
            "/api/config/test-binance",
            json={"binance_env": "MAINNET", "proxy_url": ""},
        )
        assert r_test_direct.status_code == 200
        assert r_test_direct.json()["using_proxy"] is False
        assert r_test_direct.json()["proxy_masked"] == ""


@pytest.mark.asyncio
async def test_ccxt_proxy_end_to_end_http_and_socks5(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import struct
    from app.execution.ccxt_utils import (
        create_binanceusdm_client,
        format_ws_proxy_url,
        normalize_proxy_url,
    )

    # Normalization edge cases
    assert normalize_proxy_url("SOCKS5://127.0.0.1:1080/") == "socks5://127.0.0.1:1080"
    assert normalize_proxy_url("HTTP://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert format_ws_proxy_url("socks5://127.0.0.1:1080") == "socks5h://127.0.0.1:1080"
    assert format_ws_proxy_url("socks4://127.0.0.1:1080") == "socks4a://127.0.0.1:1080"
    assert format_ws_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert format_ws_proxy_url(None) is None
    with pytest.raises(ValueError):
        normalize_proxy_url("socks5://127.0.0.1")
    with pytest.raises(ValueError):
        normalize_proxy_url("http://127.0.0.1:7890?foo=bar")

    # Generic HTTPS_PROXY/HTTP_PROXY must NOT leak into CCXT client
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9998")
    monkeypatch.delenv("BINANCE_PROXY", raising=False)
    ex_direct = create_binanceusdm_client(proxy_url=None)
    try:
        assert ex_direct.aiohttp_trust_env is False
        assert not ex_direct.httpProxy and not ex_direct.httpsProxy and not ex_direct.socksProxy
    finally:
        await ex_direct.close()

    # socks4a:// must be normalized to socks4:// for python_socks compatibility
    ex_s4a = create_binanceusdm_client(proxy_url="SOCKS4A://127.0.0.1:1080")
    try:
        assert ex_s4a.socksProxy == "socks4://127.0.0.1:1080"
    finally:
        await ex_s4a.close()

    # Local target HTTP server
    async def handle_target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        body = b'{"serverTime": 1700000000999}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()

    target_srv = await asyncio.start_server(handle_target, "127.0.0.1", 0)
    target_port = target_srv.sockets[0].getsockname()[1]

    # Local HTTP forward + CONNECT proxy
    http_hits: list[str] = []

    async def handle_http_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        req = await reader.readuntil(b"\r\n\r\n")
        first_line = req.split(b"\r\n", 1)[0].decode()
        http_hits.append(first_line)
        if first_line.startswith("CONNECT "):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        tr, tw = await asyncio.open_connection("127.0.0.1", target_port)
        tw.write(f"GET /fapi/v1/time HTTP/1.1\r\nHost: 127.0.0.1:{target_port}\r\n\r\n".encode())
        await tw.drain()
        data = await tr.read(4096)
        writer.write(data)
        await writer.drain()
        tw.close()
        writer.close()

    http_proxy_srv = await asyncio.start_server(handle_http_proxy, "127.0.0.1", 0)
    http_proxy_port = http_proxy_srv.sockets[0].getsockname()[1]

    # Local SOCKS5 proxy
    socks_hits: list[tuple[int, str, int]] = []

    async def handle_socks5_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        hdr = await reader.readexactly(2)
        await reader.readexactly(hdr[1])
        writer.write(b"\x05\x00")
        await writer.drain()
        req = await reader.readexactly(4)
        atyp = req[3]
        if atyp == 1:
            addr = ".".join(str(b) for b in await reader.readexactly(4))
        elif atyp == 3:
            alen = (await reader.readexactly(1))[0]
            addr = (await reader.readexactly(alen)).decode()
        else:
            addr = "ipv6"
            await reader.readexactly(16)
        port = struct.unpack("!H", await reader.readexactly(2))[0]
        socks_hits.append((atyp, addr, port))
        writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
        await writer.drain()
        tr, tw = await asyncio.open_connection("127.0.0.1", target_port)

        async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                while chunk := await r.read(4096):
                    w.write(chunk)
                    await w.drain()
            except Exception:
                pass
            finally:
                try:
                    w.close()
                except Exception:
                    pass

        await asyncio.gather(pipe(reader, tw), pipe(tr, writer))

    socks_proxy_srv = await asyncio.start_server(handle_socks5_proxy, "127.0.0.1", 0)
    socks_proxy_port = socks_proxy_srv.sockets[0].getsockname()[1]

    try:
        # 1. HTTP forward proxy via CCXT
        ex_http = create_binanceusdm_client(
            base_url=f"http://127.0.0.1:{target_port}",
            proxy_url=f"HTTP://127.0.0.1:{http_proxy_port}",
            timeout_ms=3000,
        )
        try:
            res = await ex_http.fapiPublicGetTime()
            assert res["serverTime"] == 1700000000999
        finally:
            await ex_http.close()

        # 2. HTTPS CONNECT tunneling via CCXT httpProxy
        ex_connect = create_binanceusdm_client(
            binance_env="MAINNET",
            proxy_url=f"http://127.0.0.1:{http_proxy_port}",
            timeout_ms=3000,
        )
        try:
            with pytest.raises(Exception):
                await ex_connect.fapiPublicGetTime()
        finally:
            await ex_connect.close()

        # 3. SOCKS5 (uppercase) and socks5h via CCXT aiohttp_socks
        for raw_proxy in (
            f"SOCKS5://127.0.0.1:{socks_proxy_port}",
            f"socks5h://127.0.0.1:{socks_proxy_port}",
        ):
            ex_socks = create_binanceusdm_client(
                base_url=f"http://binance.invalid:{target_port}",
                proxy_url=raw_proxy,
                timeout_ms=3000,
            )
            try:
                res = await ex_socks.fapiPublicGetTime()
                assert res["serverTime"] == 1700000000999
            finally:
                await ex_socks.close()

        assert any(line.startswith("GET http://127.0.0.1:") for line in http_hits)
        assert "CONNECT fapi.binance.com:443 HTTP/1.1" in http_hits
        assert socks_hits == [
            (3, "binance.invalid", target_port),
            (3, "binance.invalid", target_port),
        ]
    finally:
        target_srv.close()
        http_proxy_srv.close()
        socks_proxy_srv.close()
        await target_srv.wait_closed()
        await http_proxy_srv.wait_closed()
        await socks_proxy_srv.wait_closed()


@pytest.mark.asyncio
async def test_strategy_style_presets_migration_and_api_switching(tmp_path: Path) -> None:
    import aiosqlite
    from app.db.database import Database
    from app.db.repositories import Repository
    from app.domain.enums import CapitalMode, StrategyStyle

    # 1. Legacy system_config without strategy_style migrates cleanly to BALANCED
    legacy_db = tmp_path / "legacy_style.db"
    async with aiosqlite.connect(str(legacy_db)) as conn:
        await conn.execute(
            """
            CREATE TABLE system_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                engine_state TEXT NOT NULL DEFAULT 'STOPPED',
                execution_mode TEXT NOT NULL DEFAULT 'PAPER',
                capital_mode TEXT NOT NULL DEFAULT 'COMPOUND',
                initial_principal_usdt REAL NOT NULL DEFAULT 1000.0,
                whitelist_symbols_json TEXT NOT NULL DEFAULT '["BTCUSDT"]',
                risk_params_json TEXT NOT NULL DEFAULT '{}',
                llm_config_json TEXT NOT NULL DEFAULT '{}',
                binance_api_key_enc TEXT,
                binance_api_secret_enc TEXT,
                binance_env TEXT NOT NULL DEFAULT 'MAINNET',
                proxy_url_enc TEXT,
                admin_password_hash TEXT NOT NULL DEFAULT '',
                cooldown_until TEXT,
                hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
                day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
                day_start_date_utc TEXT NOT NULL DEFAULT '2026-01-01',
                updated_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00+00:00'
            );
            """
        )
        await conn.execute("INSERT INTO system_config (id) VALUES (1);")
        await conn.commit()

    db = Database(legacy_db)
    await db.connect()
    try:
        repo = Repository(db)
        cfg = await repo.get_config()
        assert cfg.strategy_style == StrategyStyle.BALANCED
        assert cfg.custom_strategy_prompt == ""
    finally:
        await db.close()

    # 2. API exposes presets, validates enum, applies preset, and preserves custom fee/slippage
    app = create_app(db_path=tmp_path / "style_api.db", data_dir=tmp_path, offline=True)
    with TestClient(app) as client:
        assert client.post(
            "/api/auth/setup",
            json={"password": "testpass123", "confirm_password": "testpass123"},
        ).status_code == 200

        cfg0 = client.get("/api/config").json()
        assert cfg0["strategy_style"] == "BALANCED"
        assert set(cfg0["strategy_presets"].keys()) == {"CONSERVATIVE", "BALANCED", "AGGRESSIVE"}
        assert client.get("/api/dashboard/summary").json()["strategy_style"] == "BALANCED"

        # Invalid style -> HTTP 400
        assert client.put("/api/config", json={"strategy_style": "YOLO"}).status_code == 400

        # Set custom maker_fee and slippage_bps, then switch to CONSERVATIVE with apply_style_preset
        assert client.put(
            "/api/config",
            json={"risk_params": {"maker_fee": 0.0001, "slippage_bps": 4.5}},
        ).status_code == 200

        r_cons = client.put(
            "/api/config",
            json={"strategy_style": "CONSERVATIVE", "apply_style_preset": True},
        )
        assert r_cons.status_code == 200
        c_cfg = r_cons.json()
        assert c_cfg["strategy_style"] == "CONSERVATIVE"
        assert c_cfg["capital_mode"] == CapitalMode.SIMPLE.value
        assert c_cfg["risk_params"]["max_leverage"] == 6
        assert c_cfg["risk_params"]["single_risk_pct"] == 1.0
        assert c_cfg["risk_params"]["min_rr_ratio"] == 2.0
        assert c_cfg["risk_params"]["max_concurrent_positions"] == 1
        assert c_cfg["risk_params"]["maker_fee"] == 0.0001
        assert c_cfg["risk_params"]["slippage_bps"] == 4.5
        assert client.get("/api/dashboard/summary").json()["strategy_style"] == "CONSERVATIVE"

        # Switch to AGGRESSIVE with apply_style_preset
        r_agg = client.put(
            "/api/config",
            json={"strategy_style": "AGGRESSIVE", "apply_style_preset": True},
        )
        assert r_agg.status_code == 200
        a_cfg = r_agg.json()
        assert a_cfg["strategy_style"] == "AGGRESSIVE"
        assert a_cfg["capital_mode"] == CapitalMode.COMPOUND.value
        assert a_cfg["risk_params"]["max_leverage"] == 20
        assert a_cfg["risk_params"]["single_risk_pct"] == 3.0
        assert a_cfg["risk_params"]["min_rr_ratio"] == 1.2
        assert a_cfg["risk_params"]["max_concurrent_positions"] == 3
        assert a_cfg["risk_params"]["maker_fee"] == 0.0001
        assert a_cfg["risk_params"]["slippage_bps"] == 4.5

        # Switch to CUSTOM with custom params & strategy notes; apply_style_preset=True must NOT overwrite them
        r_custom = client.put(
            "/api/config",
            json={
                "strategy_style": "CUSTOM",
                "apply_style_preset": True,
                "capital_mode": "SIMPLE",
                "custom_strategy_prompt": "Only take 4H pullback retests near POC.",
                "risk_params": {
                    "max_leverage": 8,
                    "single_risk_pct": 1.25,
                    "max_symbol_margin_pct": 30.0,
                    "max_total_margin_pct": 60.0,
                },
            },
        )
        assert r_custom.status_code == 200
        cu_cfg = r_custom.json()
        assert cu_cfg["strategy_style"] == "CUSTOM"
        assert cu_cfg["capital_mode"] == CapitalMode.SIMPLE.value
        assert cu_cfg["custom_strategy_prompt"] == "Only take 4H pullback retests near POC."
        assert cu_cfg["risk_params"]["max_leverage"] == 8
        assert cu_cfg["risk_params"]["single_risk_pct"] == 1.25
        assert cu_cfg["risk_params"]["max_symbol_margin_pct"] == 30.0
        assert cu_cfg["risk_params"]["max_total_margin_pct"] == 60.0
        assert cu_cfg["risk_params"]["maker_fee"] == 0.0001
        assert client.get("/api/dashboard/summary").json()["strategy_style"] == "CUSTOM"

        # Switching to CUSTOM again with apply_style_preset=True preserves existing custom settings
        r_custom_keep = client.put(
            "/api/config",
            json={"strategy_style": "CUSTOM", "apply_style_preset": True},
        )
        assert r_custom_keep.status_code == 200
        assert r_custom_keep.json()["capital_mode"] == CapitalMode.SIMPLE.value
        assert r_custom_keep.json()["risk_params"]["max_leverage"] == 8


def test_news_buffer_api_and_ws_live_stream(tmp_path: Path) -> None:
    import time as _time
    from app.domain.enums import EngineState
    from app.domain.models import MacroHazardState

    app = create_app(
        db_path=tmp_path / "news_buf.db",
        data_dir=tmp_path,
        offline=True,
    )

    with TestClient(app) as client:
        assert client.get("/api/news/buffer").status_code == 401
        r_setup = client.post(
            "/api/auth/setup", json={"password": "testpass123", "confirm_password": "testpass123"}
        )
        assert r_setup.status_code == 200
        token = r_setup.json()["token"]

        r0 = client.get("/api/news/buffer")
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["count"] == 0
        assert d0["capacity"] == 30
        assert d0["offline_mode"] is True
        assert d0["engine_active"] is False
        assert d0["items"] == []
        for field in (
            "poll_interval_sec",
            "consume_interval_sec",
            "last_poll_at",
            "last_consumed_at",
            "last_consumed_count",
            "last_consume_reason",
            "next_consume_in_sec",
        ):
            assert field in d0

        orch = app.state.orchestrator
        worker = orch.news_worker
        worker.offline = False
        orch.offline = False
        batches = [
            ["[CoinDesk] Bitcoin ETF inflows rise steadily"],
            ["[Decrypt] USDT depegged briefly across venues"],
        ]

        async def fake_fng() -> tuple[int | None, str | None]:
            return 60, "Greed"

        async def fake_fetch() -> list[str]:
            return batches.pop(0) if batches else []

        async def fake_summarize(_batch: list[str]) -> MacroHazardState:
            return MacroHazardState()

        worker._fetch_fear_greed = fake_fng  # type: ignore[method-assign]
        worker._fetch_filtered_headlines = fake_fetch  # type: ignore[method-assign]
        worker.summarize_fn = fake_summarize
        worker._last_recon_mono = _time.monotonic()

        with client.websocket_connect(f"/ws/stream?token={token}") as ws:
            async def _run_polls() -> None:
                await orch.repo.update_config(engine_state=EngineState.RUNNING)
                await worker.refresh_once()
                await worker.refresh_once()

            assert client.portal is not None
            client.portal.call(_run_polls)
            msg1 = ws.receive_json()
            assert msg1["type"] == "news_buffer"
            assert msg1["data"]["count"] == 1
            assert msg1["data"]["engine_active"] is True
            assert msg1["data"]["offline_mode"] is False
            assert msg1["data"]["items"][0]["source"] == "CoinDesk"
            assert msg1["data"]["items"][0]["title"] == "Bitcoin ETF inflows rise steadily"
            assert msg1["data"]["items"][0]["is_critical"] is False

            msg2 = ws.receive_json()
            assert msg2["type"] == "news_buffer"
            assert msg2["data"]["count"] == 0
            assert msg2["data"]["last_consumed_count"] == 2
            assert msg2["data"]["last_consume_reason"] == "CRITICAL_FALLBACK"

        r_after = client.get("/api/news/buffer").json()
        assert r_after["count"] == 0
        assert r_after["last_consumed_count"] == 2
        assert r_after["last_consume_reason"] == "CRITICAL_FALLBACK"


def test_decision_logs_role_separation_pagination_and_consumed_news(tmp_path: Path) -> None:
    import sqlite3
    from app.cognitive.llm_router import LLMCallResult
    from app.domain.enums import DecisionRole, EngineState, ExecutionMode
    from app.domain.models import LLMConfig, LLMProviderSlot
    from app.domain.schemas import NewsHazardOutput

    # 1. Legacy DB without consumed_news_json column migrates idempotently
    legacy_db = tmp_path / "legacy_logs.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        """
        CREATE TABLE ai_decision_logs (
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
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    app = create_app(db_path=legacy_db, data_dir=tmp_path, offline=True)
    with TestClient(app) as client:
        r_setup = client.post(
            "/api/auth/setup", json={"password": "testpass123", "confirm_password": "testpass123"}
        )
        assert r_setup.status_code == 200
        token = r_setup.json()["token"]

        # Verify column exists after migration
        conn_check = sqlite3.connect(legacy_db)
        cols = {row[1] for row in conn_check.execute("PRAGMA table_info(ai_decision_logs)").fetchall()}
        conn_check.close()
        assert "consumed_news_json" in cols

        orch = app.state.orchestrator

        async def mock_helper_invoke(
            slot,
            system_prompt,
            user_prompt,
            schema,
            temperature=0.1,
            enable_web_search=False,
            timeout_sec=None,
        ):
            parsed = NewsHazardOutput(
                hazard_level="NORMAL",
                summary="Routine crypto headlines digested.",
                confidence=0.9,
            )
            return LLMCallResult(
                parsed=parsed,
                raw_text="{}",
                model_name="mock-helper",
                prompt_tokens=100,
                completion_tokens=40,
                cached_tokens=0,
                latency_ms=120,
                status="SUCCESS",
            )

        orch.llm_router.invoke_structured = mock_helper_invoke  # type: ignore[method-assign]
        consumed_batch = [
            "[CoinDesk] Bitcoin ETF inflows rise steadily",
            "[Fed] Federal Reserve releases monetary policy report",
        ]

        # 2. Verify _summarize_news persists & broadcasts consumed_news over WS
        with client.websocket_connect(f"/ws/stream?token={token}") as ws:
            async def _run_summary() -> None:
                await orch.repo.update_config(
                    engine_state=EngineState.RUNNING,
                    llm_config=LLMConfig(
                        chief=LLMProviderSlot(provider="agy_cli", model="default", base_url="agy", api_key_enc=None),
                        helper=LLMProviderSlot(provider="agy_cli", model="default", base_url="agy", api_key_enc=None),
                    ),
                )
                await orch._summarize_news(consumed_batch)

            assert client.portal is not None
            client.portal.call(_run_summary)
            ws_msg = ws.receive_json()
            assert ws_msg["type"] == "decision_log"
            assert ws_msg["data"]["role"] == DecisionRole.HELPER_NEWS.value
            assert ws_msg["data"]["consumed_news"] == consumed_batch

        # 3. Seed 13 CHIEF_TRADER + 11 extra helper logs (total 12 helper logs incl. the 1 above)
        async def _seed_logs() -> None:
            for i in range(13):
                await orch.repo.insert_decision_log(
                    mode=ExecutionMode.PAPER,
                    role=DecisionRole.CHIEF_TRADER.value,
                    trigger_type="ADAPTIVE_HEARTBEAT",
                    trigger_summary=f"chief-{i}",
                    model_name="mock-chief",
                )
            for i in range(6):
                await orch.repo.insert_decision_log(
                    mode=ExecutionMode.PAPER,
                    role=DecisionRole.HELPER_NEWS.value,
                    trigger_type="MACRO_WEB_RECON",
                    trigger_summary=f"helper-news-{i}",
                    model_name="mock-helper",
                    consumed_news=[f"[TheBlock] Headline {i}"],
                )
            for i in range(5):
                await orch.repo.insert_decision_log(
                    mode=ExecutionMode.PAPER,
                    role=DecisionRole.HELPER_REFLECTION.value,
                    trigger_type="ORDER_FILL_OR_CLOSE",
                    trigger_summary=f"helper-ref-{i}",
                    model_name="mock-helper",
                )

        assert client.portal is not None
        client.portal.call(_seed_logs)

        # Chief pagination (default page_size=10)
        c1 = client.get("/api/logs/decisions?role_group=chief&page=1").json()
        c2 = client.get("/api/logs/decisions?role_group=chief&page=2").json()
        assert c1["total"] == 13 and c1["page_size"] == 10 and c1["total_pages"] == 2
        assert len(c1["items"]) == 10 and len(c2["items"]) == 3
        assert all(it["role"] == "CHIEF_TRADER" for it in c1["items"] + c2["items"])
        c_ids = [it["id"] for it in c1["items"] + c2["items"]]
        assert c_ids == sorted(c_ids, reverse=True) and len(set(c_ids)) == 13

        # Helper pagination (combines HELPER_NEWS + HELPER_REFLECTION, default page_size=10)
        h1 = client.get("/api/logs/decisions?role_group=helper&page=1").json()
        h2 = client.get("/api/logs/decisions?role_group=helper&page=2").json()
        assert h1["total"] == 12 and h1["page_size"] == 10 and h1["total_pages"] == 2
        assert len(h1["items"]) == 10 and len(h2["items"]) == 2
        assert all(it["role"] in ("HELPER_NEWS", "HELPER_REFLECTION") for it in h1["items"] + h2["items"])
        h_ids = [it["id"] for it in h1["items"] + h2["items"]]
        assert h_ids == sorted(h_ids, reverse=True) and len(set(h_ids)) == 12

        # Oldest helper log is our _summarize_news log with exact consumed_news preserved
        assert h2["items"][-1]["consumed_news"] == consumed_batch

        # Default role_group=all returns combined total with page_size=10
        a1 = client.get("/api/logs/decisions").json()
        assert a1["total"] == 25 and a1["page_size"] == 10 and a1["total_pages"] == 3
        assert a1["role_group"] == "all" and len(a1["items"]) == 10
