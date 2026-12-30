"""Tests for keyless Antigravity CLI (`agy_cli`) headless subprocess provider."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.cognitive.llm_router import (
    LLMRouter,
    build_agy_env,
    is_agy_auth_ready,
    normalize_agy_model,
    resolve_agy_binary,
    resolve_agy_home,
)
from app.cognitive.reflection_worker import ReflectionWorker
from app.config import SecretBox
from app.db.database import Database
from app.db.repositories import Repository
from app.domain.enums import ExecutionMode, PositionStatus, Side, ThesisStatus
from app.domain.models import D, LLMConfig, LLMProviderSlot, Position, TradeThesis, utc_now_iso
from app.domain.schemas import TraderDecisionOutput
from app.main import create_app


def _write_mock_agy(path: Path, body: str) -> Path:
    script = f"#!/usr/bin/env python3\n{body}\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.mark.asyncio
async def test_agy_cli_structured_output_and_usage(tmp_path: Path) -> None:
    record_file = tmp_path / "captured.json"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
prompt_arg = next((a[3:] for a in args if a.startswith("-p=")), "")
stdin_text = prompt_arg + sys.stdin.read()
Path({str(record_file)!r}).write_text(json.dumps({{
    "args": args,
    "headless_env": os.environ.get("AGY_CLI_NONINTERACTIVE_HEADLESS"),
    "cwd_entries": os.listdir(os.getcwd()),
    "stdin_has_system": "SYSTEM INSTRUCTIONS" in stdin_text,
    "stdin_has_payload": "BTC snapshot" in stdin_text,
}}), encoding="utf-8")

# Verify schema.json exists when --json-schema is passed
assert "--json-schema" in args
schema_path = args[args.index("--json-schema") + 1]
assert Path(schema_path).is_file()

envelope = {{
    "conversation_id": "conv-123",
    "status": "SUCCESS",
    "response": "ignored because structured_output wins",
    "structured_output": {{
        "market_assessment": "BTC trending up",
        "inner_monologue": "Waiting for pullback entry",
        "actions": [{{"action": "WAIT_NO_ACTION", "reason": "no setup"}}]
    }},
    "usage": {{
        "input_tokens": 1200,
        "output_tokens": 180,
        "thinking_tokens": 50,
        "cache_read_tokens": 300
    }}
}}
print(json.dumps(envelope, ensure_ascii=False))
""",
    )

    assert resolve_agy_binary(str(mock_agy)) == str(mock_agy)
    # Leftover HTTP URL must not be treated as a binary path
    assert resolve_agy_binary("https://api.openai.com/v1") != "https://api.openai.com/v1"

    box = SecretBox(data_dir=tmp_path)
    router = LLMRouter(box)
    slot = LLMProviderSlot(
        provider="agy_cli",
        model="gemini-4-carbon",
        base_url=str(mock_agy),
        api_key_enc=None,
    )
    assert slot.is_keyless and slot.is_configured

    res = await router.invoke_structured(
        slot, "system prompt", "BTC snapshot", TraderDecisionOutput, temperature=0.2
    )
    assert res.status == "SUCCESS"
    assert res.parsed is not None
    assert res.parsed.actions[0].action == "WAIT_NO_ACTION"
    assert res.prompt_tokens == 1200
    assert res.completion_tokens == 230  # output_tokens + thinking_tokens
    assert res.cached_tokens == 300

    captured = json.loads(record_file.read_text(encoding="utf-8"))
    assert captured["headless_env"] == "true"
    assert "--output-format" in captured["args"]
    assert "json" in captured["args"]
    assert "--sandbox" in captured["args"]
    assert "--model" in captured["args"]
    assert "gemini-4-carbon-high" in captured["args"]
    assert captured["stdin_has_system"] is True
    assert captured["stdin_has_payload"] is True
    assert captured["cwd_entries"] == ["schema.json"]


@pytest.mark.asyncio
async def test_agy_cli_flag_fallback_and_reflection_keyless(tmp_path: Path) -> None:
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy_legacy",
        """
import json, sys
args = sys.argv[1:]
if "--json-schema" in args or "--sandbox" in args:
    print("error: unknown flag --json-schema", file=sys.stderr)
    sys.exit(2)
# Return JSON wrapped inside response text
resp_json = json.dumps({
    "outcome_tag": "WIN_EXECUTED_WELL",
    "what_worked": "Followed 4H trend",
    "what_failed": "None",
    "actionable_rule": "Keep trailing stops tight after 1R"
}, ensure_ascii=False)
print(json.dumps({
    "status": "SUCCESS",
    "response": f"```json\\n{resp_json}\\n```",
    "usage": {"input_tokens": 500, "output_tokens": 90}
}, ensure_ascii=False))
""",
    )

    db = Database(tmp_path / "agy_ref.db")
    await db.connect()
    try:
        repo = Repository(db)
        box = SecretBox(data_dir=tmp_path)
        await repo.update_config(
            llm_config=LLMConfig(
                chief=LLMProviderSlot(provider="agy_cli", model="default", base_url=str(mock_agy), api_key_enc=None),
                helper=LLMProviderSlot(provider="agy_cli", model="default", base_url=str(mock_agy), api_key_enc=None),
            )
        )
        now = utc_now_iso()
        await repo.upsert_thesis(
            TradeThesis(
                id="th-agy",
                mode=ExecutionMode.PAPER,
                symbol="BTCUSDT",
                side=Side.LONG,
                status=ThesisStatus.CLOSED,
                market_regime="TRENDING_UP",
                htf_bias="BULLISH",
                entry_logic="Test agy reflection",
                invalidation_price=D("95000"),
                tp_stages=[],
                expected_horizon="4h",
                confidence=0.7,
                latest_management_note=None,
                created_at=now,
                updated_at=now,
            )
        )
        pos = Position(
            id="pos-agy",
            thesis_id="th-agy",
            mode=ExecutionMode.PAPER,
            symbol="BTCUSDT",
            side=Side.LONG,
            status=PositionStatus.CLOSED,
            leverage=5,
            margin_mode="ISOLATED",
            qty_open=D("0.01"),
            qty_remaining=D("0"),
            avg_entry_price=D("96000"),
            avg_exit_price=D("98000"),
            initial_stop_loss=D("95000"),
            current_stop_loss=D("96100"),
            liquidation_price=D("77000"),
            margin_used_usdt=D("0"),
            initial_risk_usdt=D("10"),
            realized_pnl_usdt=D("19"),
            r_multiple=D("1.9"),
            close_reason="TP_HIT",
            opened_at=now,
            closed_at=now,
        )
        await repo.upsert_position(pos)

        worker = ReflectionWorker(repo, LLMRouter(box))
        ref = await worker.reflect_closed_position(pos)
        assert ref.actionable_rule == "Keep trailing stops tight after 1R"
        logs, total = await repo.list_decision_logs(ExecutionMode.PAPER)
        assert total == 1
        assert logs[0]["role"] == "HELPER_REFLECTION"
        assert logs[0]["status"] == "SUCCESS"
    finally:
        await db.close()


def test_api_config_and_test_llm_endpoint_with_agy_cli(tmp_path: Path) -> None:
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy_ping",
        """
import json
print(json.dumps({
    "status": "SUCCESS",
    "structured_output": {"ok": True, "reply": "agy-pong"},
    "usage": {"input_tokens": 42, "output_tokens": 12}
}))
""",
    )
    app = create_app(db_path=tmp_path / "api_agy.db", data_dir=tmp_path, offline=True)
    with TestClient(app) as client:
        assert (
            client.post("/api/auth/setup", json={"password": "testpass123", "confirm_password": "testpass123"}).status_code
            == 200
        )

        r_put = client.put(
            "/api/config",
            json={
                "chief_llm": {
                    "provider": "agy_cli",
                    "model": "gemini-4-carbon",
                    "base_url": str(mock_agy),
                }
            },
        )
        assert r_put.status_code == 200
        cfg = r_put.json()
        assert cfg["llm_config"]["chief"]["is_keyless"] is True
        assert cfg["llm_config"]["chief"]["is_configured"] is True
        assert cfg["agy_cli_detected"] is True
        assert cfg["agy_cli_path"] == str(mock_agy)

        r_ping = client.post("/api/config/test-llm", json={"role": "chief"})
        assert r_ping.status_code == 200
        ping = r_ping.json()
        assert ping["ok"] is True
        assert ping["reply"] == "agy-pong"
        assert ping["prompt_tokens"] == 42
        assert ping["completion_tokens"] == 12


def test_resolve_agy_minimal_path_and_model_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_agy = _write_mock_agy(
        tmp_path / "mock_agy_models",
        """
import sys
if len(sys.argv) > 1 and sys.argv[1] == "models":
    print("gemini-4-carbon-high          Gemini Carbon (High)")
    print("gemini-4-hydrogen-low         Gemini Hydrogen (Low)")
    print("gemini-helium-high\\tGemini Helium (High)")
    print("gemini-helium-low\\tGemini Helium (Low)")
    sys.exit(0)
print('{"status":"SUCCESS","structured_output":{"ok":true,"reply":"ok"}}')
""",
    )
    assert normalize_agy_model("gemini-4-carbon") == "gemini-4-carbon-high"
    assert normalize_agy_model("gemini-4-hydrogen") == "gemini-4-hydrogen-low"
    assert normalize_agy_model("gemini-4-neon") == "gemini-4-neon-high"
    assert normalize_agy_model("default") == ""

    # Even with stripped PATH and broken HOME="/", /root/.local/bin/agy or explicit path still resolves
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/")
    assert resolve_agy_binary(str(fake_agy)) == str(fake_agy)
    # Default probe should also succeed if /root/.local/bin/agy exists and is accessible
    try:
        has_root_agy = os.getuid() == 0 and Path("/root/.local/bin/agy").is_file()
    except OSError:
        has_root_agy = False
    if has_root_agy:
        assert resolve_agy_binary(None) == "/root/.local/bin/agy"

    # Non-root PermissionError regression check on /root/.gemini probes
    orig_exists = Path.exists

    def _deny_root_exists(self: Path) -> bool:
        if str(self).startswith("/root/.gemini"):
            raise PermissionError(13, "Permission denied", str(self))
        return orig_exists(self)

    with monkeypatch.context() as m:
        m.setattr(Path, "exists", _deny_root_exists)
        m.setenv("HOME", str(tmp_path / "nonroot_home"))
        assert resolve_agy_home(str(fake_agy))
        assert is_agy_auth_ready(str(fake_agy)) is False

    app = create_app(db_path=tmp_path / "status_agy.db", data_dir=tmp_path, offline=True)
    with TestClient(app) as client:
        assert (
            client.post("/api/auth/setup", json={"password": "testpass123", "confirm_password": "testpass123"}).status_code
            == 200
        )
        r = client.get(f"/api/config/agy-status?path={fake_agy}")
        assert r.status_code == 200
        data = r.json()
        assert data["detected"] is True
        assert data["path"] == str(fake_agy)
        model_ids = [m["id"] for m in data["models"]]
        assert "gemini-4-carbon-high" in model_ids
        assert "gemini-4-hydrogen-low" in model_ids
        assert "gemini-helium-high" in model_ids
        assert "gemini-helium-low" in model_ids

        # Update mock agy script: cached call returns old models, refresh=true returns updated models.
        _write_mock_agy(
            fake_agy,
            """
import sys
if len(sys.argv) > 1 and sys.argv[1] == "models":
    print("gemini-4-neon-xhigh           Gemini Neon (XHigh)")
    sys.exit(0)
print('{"status":"SUCCESS","structured_output":{"ok":true,"reply":"ok"}}')
""",
        )
        r_cached = client.get(f"/api/config/agy-status?path={fake_agy}")
        assert r_cached.status_code == 200
        cached_ids = [m["id"] for m in r_cached.json()["models"]]
        assert "gemini-4-carbon-high" in cached_ids
        assert "gemini-4-neon-xhigh" not in cached_ids

        r_refreshed = client.get(f"/api/config/agy-status?path={fake_agy}&refresh=true")
        assert r_refreshed.status_code == 200
        refreshed_ids = [m["id"] for m in r_refreshed.json()["models"]]
        assert refreshed_ids == ["gemini-4-neon-xhigh"]


@pytest.mark.asyncio
async def test_agy_cli_web_search_toggle(tmp_path: Path) -> None:
    record_file = tmp_path / "ws_captured.json"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy_ws",
        f"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
prompt_arg = next((a[3:] for a in args if a.startswith("-p=")), "")
Path({str(record_file)!r}).write_text(json.dumps({{
    "prompt": prompt_arg,
    "headless_env": os.environ.get("AGY_CLI_NONINTERACTIVE_HEADLESS"),
    "cwd_entries": os.listdir(os.getcwd()),
    "has_sandbox": "--sandbox" in args,
}}), encoding="utf-8")
print(json.dumps({{
    "status": "SUCCESS",
    "structured_output": {{
        "market_assessment": "ok",
        "inner_monologue": "ok",
        "actions": [{{"action": "WAIT_NO_ACTION", "reason": "ok"}}]
    }}
}}))
""",
    )
    box = SecretBox(data_dir=tmp_path)
    router = LLMRouter(box)
    slot = LLMProviderSlot(provider="agy_cli", model="default", base_url=str(mock_agy), api_key_enc=None)

    await router.invoke_structured(slot, "sys", "usr", TraderDecisionOutput, enable_web_search=False)
    cap_off = json.loads(record_file.read_text(encoding="utf-8"))
    assert "Do NOT invoke any file, search, browser, or shell tools" in cap_off["prompt"]
    assert cap_off["headless_env"] == "true"
    assert cap_off["has_sandbox"] is True
    assert cap_off["cwd_entries"] == ["schema.json"]

    await router.invoke_structured(slot, "sys", "usr", TraderDecisionOutput, enable_web_search=True)
    cap_on = json.loads(record_file.read_text(encoding="utf-8"))
    assert "ONLY the read-only `search_web` tool" in cap_on["prompt"]
    assert cap_on["headless_env"] == "true"
    assert cap_on["has_sandbox"] is True
    assert cap_on["cwd_entries"] == ["schema.json"]


@pytest.mark.asyncio
async def test_chief_trader_300s_timeout_and_nonempty_error_formatting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import httpx
    from app.cognitive.trader_agent import CHIEF_TRADER_TIMEOUT_SEC, TraderAgent
    from app.cognitive.reflection_worker import ReflectionWorker
    from app.domain.enums import TriggerType
    from app.domain.models import MacroHazardState
    from app.execution.paper_broker import PaperBroker
    from app.perception.binance_ws import MarketDataCache
    from app.perception.context_builder import ContextBuilder
    from app.risk.risk_engine import RiskEngine
    from app.scheduler.wakeup_scheduler import WakeupEvent

    assert CHIEF_TRADER_TIMEOUT_SEC == 300.0

    # 1. Verify empty-message TimeoutError / ReadTimeout format cleanly instead of ""
    box = SecretBox(data_dir=tmp_path)
    router = LLMRouter(box)
    slot_api = LLMProviderSlot(
        provider="openai",
        model="gpt-4o",
        base_url="https://api.openai.com/v1",
        api_key_enc=box.encrypt("sk-test"),
    )

    async def _raise_empty_timeout(*args, **kwargs):
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(router, "_call_provider", _raise_empty_timeout)
    res_http = await router.invoke_structured(
        slot_api, "sys", "usr", TraderDecisionOutput, timeout_sec=300.0
    )
    assert res_http.status == "API_ERROR"
    assert res_http.error is not None and "ReadTimeout" in res_http.error
    assert "timeout=300s" in res_http.error

    async def _raise_empty_asyncio_timeout(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(router, "_call_provider", _raise_empty_asyncio_timeout)
    res_async = await router.invoke_structured(
        slot_api, "sys", "usr", TraderDecisionOutput, timeout_sec=300.0
    )
    assert res_async.status == "API_ERROR"
    assert res_async.error is not None and "TimeoutError" in res_async.error

    # 2. Verify _call_agy_cli passes timeout_sec=300.0 to _run_agy_subprocess
    captured_timeouts: list[float] = []
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy_to",
        'print(\'{"status":"SUCCESS","structured_output":{"market_assessment":"ok","inner_monologue":"ok","actions":[{"action":"WAIT_NO_ACTION","reason":"ok"}]}}\')',
    )
    slot_agy = LLMProviderSlot(provider="agy_cli", model="default", base_url=str(mock_agy))
    real_run = router._run_agy_subprocess

    async def _spy_run(cmd, stdin_bytes, cwd, env, timeout):
        captured_timeouts.append(timeout)
        return await real_run(cmd, stdin_bytes, cwd, env, timeout)

    router_agy = LLMRouter(box)
    monkeypatch.setattr(router_agy, "_run_agy_subprocess", _spy_run)
    await router_agy.invoke_structured(
        slot_agy, "sys", "usr", TraderDecisionOutput, timeout_sec=300.0
    )
    assert captured_timeouts == [300.0]

    # 3. Verify TraderAgent passes timeout_sec=300.0
    seen_agent_timeouts: list[float | None] = []
    db = Database(tmp_path / "ta_timeout.db")
    await db.connect()
    try:
        repo = Repository(db)
        cache = MarketDataCache(["BTCUSDT"])
        broker = PaperBroker(repo, cache)

        class _SpyRouter(LLMRouter):
            async def invoke_structured(
                self,
                slot,
                system_prompt,
                user_prompt,
                schema,
                temperature=0.2,
                enable_web_search=False,
                timeout_sec=None,
            ):
                seen_agent_timeouts.append(timeout_sec)
                return await router_agy.invoke_structured(
                    slot_agy,
                    system_prompt,
                    user_prompt,
                    schema,
                    temperature=temperature,
                    enable_web_search=enable_web_search,
                    timeout_sec=timeout_sec,
                )

        spy_router = _SpyRouter(box)
        agent = TraderAgent(
            repo=repo,
            cache=cache,
            context_builder=ContextBuilder(cache),
            llm_router=spy_router,
            risk_engine=RiskEngine(),
            reflection_worker=ReflectionWorker(repo, spy_router),
            get_broker=lambda: broker,
            get_macro_state=lambda: MacroHazardState(),
        )
        await agent.run_decision_cycle(
            WakeupEvent(priority=0, seq=1, trigger_type=TriggerType.MANUAL_WAKE, summary="timeout check")
        )
        assert seen_agent_timeouts == [300.0]
    finally:
        await db.close()


def test_resolve_agy_home_and_build_agy_env_dbus_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # HOME points to an empty .gemini dir, while agy binary lives under <real_user>/.local/bin/agy
    empty_home = tmp_path / "empty_home"
    (empty_home / ".gemini").mkdir(parents=True)

    user_home = tmp_path / "alice"
    agy_bin = user_home / ".local" / "bin" / "agy"
    agy_bin.parent.mkdir(parents=True)
    _write_mock_agy(agy_bin, "print('ok')")
    (user_home / ".gemini" / "antigravity-cli").mkdir(parents=True)

    rt_root = tmp_path / "run_user"
    uid = os.getuid()
    rt_dir = rt_root / str(uid)
    rt_dir.mkdir(parents=True)
    (rt_dir / "bus").write_text("", encoding="utf-8")

    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.delenv("AGY_HOME", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    # Prefer home containing .gemini/antigravity-cli over empty .gemini
    assert resolve_agy_home(str(agy_bin)) == str(user_home)

    env = build_agy_env(str(agy_bin), headless=True, runtime_root=rt_root)
    assert env["HOME"] == str(user_home)
    assert env["AGY_CLI_NONINTERACTIVE_HEADLESS"] == "true"
    assert env["XDG_CONFIG_HOME"] == str(user_home / ".config")
    assert env["XDG_DATA_HOME"] == str(user_home / ".local" / "share")
    assert env["XDG_CACHE_HOME"] == str(user_home / ".cache")
    assert env["XDG_RUNTIME_DIR"] == str(rt_dir)
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={rt_dir / 'bus'}"

    # Explicitly set env vars must be preserved untouched
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/custom/rt")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/custom/bus")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/custom/cfg")
    env2 = build_agy_env(str(agy_bin), headless=False, runtime_root=rt_root)
    assert env2["XDG_RUNTIME_DIR"] == "/custom/rt"
    assert env2["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/custom/bus"
    assert env2["XDG_CONFIG_HOME"] == "/custom/cfg"
    assert "AGY_CLI_NONINTERACTIVE_HEADLESS" not in env2
