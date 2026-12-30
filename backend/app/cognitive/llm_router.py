"""Unified cloud LLM router supporting OpenAI-compatible, Anthropic, and Gemini APIs."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pwd
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.config import SecretBox
from app.domain.models import LLMProviderSlot

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


@dataclass
class LLMCallResult(Generic[T]):
    parsed: T | None
    raw_text: str
    model_name: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    latency_ms: int
    status: str  # 'SUCCESS' | 'PARSE_ERROR' | 'API_ERROR'
    error: str | None = None


def _extract_json_text(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    # Locate outer JSON object if extra prose wraps it
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


AGY_MODEL_ALIASES: dict[str, str] = {
    "gemini-4-carbon": "gemini-4-carbon-high",
    "gemini-4-neon": "gemini-4-neon-high",
    "gemini-4-hydrogen": "gemini-4-hydrogen-low",
    "gemini-helium": "gemini-helium-medium",
}

AGY_DEFAULT_MODELS: list[dict[str, str]] = [
    {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"},
    {"id": "gemini-4-neon-xhigh", "label": "Gemini Neon (XHigh)"},
    {"id": "gemini-4-neon-medium", "label": "Gemini Neon (Medium)"},
    {"id": "gemini-4-neon-low", "label": "Gemini Neon (Low)"},
    {"id": "gemini-4-carbon-high", "label": "Gemini Carbon (High)"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini Carbon (Medium)"},
    {"id": "gemini-4-carbon-low", "label": "Gemini Carbon (Low)"},
    {"id": "gemini-helium-high", "label": "Gemini Helium (High)"},
    {"id": "gemini-helium-xhigh", "label": "Gemini Helium (XHigh)"},
    {"id": "gemini-helium-medium", "label": "Gemini Helium (Medium)"},
    {"id": "gemini-helium-low", "label": "Gemini Helium (Low)"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini Hydrogen (High)"},
    {"id": "gemini-4-hydrogen-xhigh", "label": "Gemini Hydrogen (XHigh)"},
    {"id": "gemini-4-hydrogen-medium", "label": "Gemini Hydrogen (Medium)"},
    {"id": "gemini-4-hydrogen-low", "label": "Gemini Hydrogen (Low)"},
    {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
    {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)"},
    {"id": "claude-opus-5-5-low", "label": "Claude Opus 5.5 (Low)"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
    {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
    {"id": "claude-sonnet-5-5-low", "label": "Claude Sonnet 5.5 (Low)"},
]


def _real_user_home() -> Path:
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir and pw_dir != "/":
            return Path(pw_dir)
    except Exception:
        pass
    if os.getuid() == 0:
        return Path("/root")
    return Path.home()


def normalize_agy_model(model: str | None) -> str:
    raw = (model or "").strip()
    if not raw or raw.lower() in {"default", "auto"}:
        return ""
    return AGY_MODEL_ALIASES.get(raw.lower(), raw)


def resolve_agy_binary(configured_path: str | None = None) -> str | None:
    """Resolve the local Antigravity CLI (`agy`) executable path even in minimal PATH/HOME."""
    real_home = _real_user_home()

    def _is_exec(path_obj: Path) -> bool:
        try:
            return path_obj.is_file() and os.access(path_obj, os.X_OK)
        except OSError:
            return False

    if configured_path:
        cleaned = configured_path.strip()
        if cleaned and cleaned != "agy" and not cleaned.startswith(("http://", "https://")):
            found = shutil.which(cleaned)
            if found:
                return found
            cand = Path(cleaned).expanduser()
            if _is_exec(cand):
                return str(cand)
            if cleaned.startswith("~/"):
                alt = real_home / cleaned[2:]
                if _is_exec(alt):
                    return str(alt)

    env_bin = os.environ.get("AGY_CLI_BIN", "").strip()
    if env_bin:
        found = shutil.which(env_bin)
        if found:
            return found
        cand = Path(env_bin).expanduser()
        if _is_exec(cand):
            return str(cand)

    path_parts = [
        os.environ.get("PATH", ""),
        str(real_home / ".local" / "bin"),
        "/root/.local/bin",
        str(real_home / ".bun" / "bin"),
        "/usr/local/bin",
        "/usr/bin",
    ]
    search_path = os.pathsep.join(p for p in path_parts if p)
    which_agy = shutil.which("agy", path=search_path)
    if which_agy:
        return which_agy

    candidates: list[Path] = [
        real_home / ".local" / "bin" / "agy",
        Path("~/.local/bin/agy").expanduser(),
        Path("/root/.local/bin/agy"),
        real_home / ".gemini" / "antigravity-cli" / "bin" / "agy",
        Path("/root/.gemini/antigravity-cli/bin/agy"),
        real_home / ".antigravity" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/usr/bin/agy"),
        Path("/opt/antigravity/bin/agy"),
    ]
    try:
        home_dir = Path("/home")
        if home_dir.is_dir():
            for entry in sorted(home_dir.iterdir()):
                candidates.append(entry / ".local" / "bin" / "agy")
    except OSError:
        pass

    for cand in candidates:
        if _is_exec(cand):
            return str(cand)
    return None


def _safe_exists(path_obj: Path) -> bool:
    """Return True if path exists, treating PermissionError / OSError as absent."""
    try:
        return path_obj.exists()
    except OSError:
        return False


def _infer_home_from_agy_bin(agy_bin: str | None) -> Path | None:
    if not agy_bin:
        return None
    try:
        p = Path(agy_bin).resolve()
    except OSError:
        return None
    # <home>/.local/bin/agy
    if len(p.parents) >= 3 and p.parents[0].name == "bin" and p.parents[1].name == ".local":
        return p.parents[2]
    # <home>/.gemini/antigravity-cli/bin/agy
    if (
        len(p.parents) >= 4
        and p.parents[0].name == "bin"
        and p.parents[1].name == "antigravity-cli"
        and p.parents[2].name == ".gemini"
    ):
        return p.parents[3]
    # <home>/.antigravity/bin/agy
    if len(p.parents) >= 3 and p.parents[0].name == "bin" and p.parents[1].name == ".antigravity":
        return p.parents[2]
    return None


def resolve_agy_home(agy_bin: str | None = None) -> str:
    """Return a valid HOME directory containing `.gemini/antigravity-cli` (or `.gemini`)."""
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add(cand: Path | str | None) -> None:
        if not cand:
            return
        raw = str(cand).strip()
        if not raw or raw == "/":
            return
        if raw not in seen:
            seen.add(raw)
            candidates.append(Path(raw))

    _add(os.environ.get("AGY_HOME", "").strip())
    _add(os.environ.get("HOME", "").strip())
    _add(_infer_home_from_agy_bin(agy_bin))
    _add(_real_user_home())
    _add(Path("/root"))
    try:
        home_dir = Path("/home")
        if home_dir.is_dir():
            for entry in sorted(home_dir.iterdir()):
                if entry.is_dir():
                    _add(entry)
    except OSError:
        pass

    for cand in candidates:
        if _safe_exists(cand / ".gemini" / "antigravity-cli"):
            return str(cand)
    for cand in candidates:
        if _safe_exists(cand / ".gemini"):
            return str(cand)
    return str(_real_user_home())


def build_agy_env(
    agy_bin: str,
    *,
    headless: bool = True,
    runtime_root: Path = Path("/run/user"),
) -> dict[str, str]:
    """Build subprocess env for `agy` including XDG & D-Bus session bus for systemd/keyring."""
    env = os.environ.copy()
    agy_home = resolve_agy_home(agy_bin)
    env["HOME"] = agy_home
    env["PATH"] = f"{Path(agy_bin).parent}{os.pathsep}{env.get('PATH', '')}"
    if headless:
        env["AGY_CLI_NONINTERACTIVE_HEADLESS"] = "true"

    home_path = Path(agy_home)
    env.setdefault("XDG_CONFIG_HOME", str(home_path / ".config"))
    env.setdefault("XDG_DATA_HOME", str(home_path / ".local" / "share"))
    env.setdefault("XDG_CACHE_HOME", str(home_path / ".cache"))

    target_uid = os.getuid()
    target_user = ""
    try:
        for pw in pwd.getpwall():
            if pw.pw_dir == agy_home:
                target_uid = pw.pw_uid
                target_user = pw.pw_name
                break
        if not target_user:
            target_user = pwd.getpwuid(target_uid).pw_name
    except Exception:
        pass
    if target_user:
        env.setdefault("USER", target_user)
        env.setdefault("LOGNAME", target_user)

    if not env.get("XDG_RUNTIME_DIR", "").strip():
        cand_rt = runtime_root / str(target_uid)
        try:
            if _safe_exists(cand_rt) and os.access(cand_rt, os.R_OK | os.X_OK):
                env["XDG_RUNTIME_DIR"] = str(cand_rt)
        except OSError:
            pass

    if not env.get("DBUS_SESSION_BUS_ADDRESS", "").strip():
        rt_dir = env.get("XDG_RUNTIME_DIR", "").strip()
        if rt_dir:
            bus_sock = Path(rt_dir) / "bus"
            if _safe_exists(bus_sock):
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"

    return env


def is_agy_auth_ready(agy_bin: str | None) -> bool:
    """Check whether the resolved `agy` user home has `.gemini/antigravity-cli` accessible."""
    if not agy_bin:
        return False
    return _safe_exists(Path(resolve_agy_home(agy_bin)) / ".gemini" / "antigravity-cli")


_AGY_MODELS_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}
_AGY_MODELS_CACHE_TTL_SEC = 300.0


async def list_agy_models(
    configured_path: str | None = None,
    force_refresh: bool = False,
) -> list[dict[str, str]]:
    """Query `agy models` for live model IDs, falling back to AGY_DEFAULT_MODELS."""
    agy_bin = resolve_agy_binary(configured_path)
    if not agy_bin:
        return list(AGY_DEFAULT_MODELS)
    if not force_refresh and agy_bin in _AGY_MODELS_CACHE:
        ts, cached = _AGY_MODELS_CACHE[agy_bin]
        if time.monotonic() - ts < _AGY_MODELS_CACHE_TTL_SEC:
            return list(cached)
    env = build_agy_env(agy_bin, headless=False)
    try:
        proc = await asyncio.create_subprocess_exec(
            agy_bin,
            "models",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            proc.kill()
            await proc.wait()
            return list(AGY_DEFAULT_MODELS)
        if proc.returncode != 0:
            return list(AGY_DEFAULT_MODELS)
        text = stdout_b.decode("utf-8", errors="replace").replace("\r", "\n")
        models: list[dict[str, str]] = []
        seen: set[str] = set()
        for line in text.splitlines():
            clean = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line).strip()
            if not clean:
                continue
            m = re.match(r"^([a-z0-9][a-z0-9._-]+)(?:\t+|\s{2,})(.+)$", clean)
            if m:
                model_id = m.group(1)
                if model_id in {"id", "model", "models", "name"}:
                    continue
                if model_id not in seen:
                    seen.add(model_id)
                    models.append({"id": model_id, "label": m.group(2).strip()})
                continue
            m_slug = re.match(r"^([a-z0-9]+(?:-[a-z0-9._]+)+)$", clean)
            if m_slug:
                model_id = m_slug.group(1)
                if model_id not in seen:
                    seen.add(model_id)
                    models.append({"id": model_id, "label": model_id})
        if models:
            _AGY_MODELS_CACHE[agy_bin] = (time.monotonic(), models)
            return list(models)
        return list(AGY_DEFAULT_MODELS)
    except Exception:
        return list(AGY_DEFAULT_MODELS)


class LLMRouter:
    """Routes structured JSON calls to configured Chief / Helper LLM providers."""

    def __init__(self, secret_box: SecretBox, timeout_sec: float = 45.0) -> None:
        self.secret_box = secret_box
        self.timeout_sec = timeout_sec
        self._active_calls = 0
        self._idle_event = asyncio.Event()
        self._idle_event.set()

    @property
    def active_calls(self) -> int:
        return self._active_calls

    async def wait_until_idle(self) -> None:
        await self._idle_event.wait()

    async def invoke_structured(
        self,
        slot: LLMProviderSlot,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        temperature: float = 0.2,
        enable_web_search: bool = False,
        timeout_sec: float | None = None,
    ) -> LLMCallResult[T]:
        self._active_calls += 1
        self._idle_event.clear()
        try:
            return await self._invoke_structured_inner(
                slot,
                system_prompt,
                user_prompt,
                schema,
                temperature=temperature,
                enable_web_search=enable_web_search,
                timeout_sec=timeout_sec,
            )
        finally:
            self._active_calls = max(0, self._active_calls - 1)
            if self._active_calls == 0:
                self._idle_event.set()

    async def _invoke_structured_inner(
        self,
        slot: LLMProviderSlot,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        temperature: float = 0.2,
        enable_web_search: bool = False,
        timeout_sec: float | None = None,
    ) -> LLMCallResult[T]:
        eff_timeout = timeout_sec if timeout_sec is not None else self.timeout_sec
        api_key = self.secret_box.decrypt(slot.api_key_enc) if slot.api_key_enc else None
        if not slot.is_keyless and not api_key:
            return LLMCallResult(
                parsed=None,
                raw_text="",
                model_name=slot.model,
                prompt_tokens=0,
                completion_tokens=0,
                cached_tokens=0,
                latency_ms=0,
                status="API_ERROR",
                error=f"未配置 {slot.provider}/{slot.model} 的 API Key",
            )

        total_pt = 0
        total_ct = 0
        total_cached = 0
        t0 = time.monotonic()
        prompt_text = user_prompt
        last_raw = ""
        last_err = ""

        for attempt in range(2):
            try:
                raw_text, pt, ct, cached = await self._call_provider(
                    slot,
                    api_key or "",
                    system_prompt,
                    prompt_text,
                    temperature,
                    schema=schema,
                    enable_web_search=enable_web_search,
                    timeout_sec=eff_timeout,
                )
                total_pt += pt
                total_ct += ct
                total_cached += cached
                last_raw = raw_text

                json_str = _extract_json_text(raw_text)
                parsed = schema.model_validate_json(json_str)
                latency_ms = int((time.monotonic() - t0) * 1000)
                return LLMCallResult(
                    parsed=parsed,
                    raw_text=raw_text,
                    model_name=slot.model,
                    prompt_tokens=total_pt,
                    completion_tokens=total_ct,
                    cached_tokens=total_cached,
                    latency_ms=latency_ms,
                    status="SUCCESS",
                )
            except (ValidationError, json.JSONDecodeError) as exc:
                last_err = str(exc)
                if attempt == 0:
                    prompt_text = (
                        f"{user_prompt}\n\n"
                        f"[Previous JSON output failed schema validation. Fix the errors below and output ONLY valid JSON]:\n{last_err[:500]}"
                    )
                    continue
                latency_ms = int((time.monotonic() - t0) * 1000)
                return LLMCallResult(
                    parsed=None,
                    raw_text=last_raw,
                    model_name=slot.model,
                    prompt_tokens=total_pt,
                    completion_tokens=total_ct,
                    cached_tokens=total_cached,
                    latency_ms=latency_ms,
                    status="PARSE_ERROR",
                    error=last_err[:500],
                )
            except Exception as exc:
                latency_ms = int((time.monotonic() - t0) * 1000)
                err_msg = str(exc).strip()
                formatted_err = (
                    f"{type(exc).__name__}: {err_msg}"
                    if err_msg
                    else f"{type(exc).__name__} (timeout={int(eff_timeout)}s)"
                )
                return LLMCallResult(
                    parsed=None,
                    raw_text=last_raw,
                    model_name=slot.model,
                    prompt_tokens=total_pt,
                    completion_tokens=total_ct,
                    cached_tokens=total_cached,
                    latency_ms=latency_ms,
                    status="API_ERROR",
                    error=formatted_err[:500],
                )

        latency_ms = int((time.monotonic() - t0) * 1000)
        return LLMCallResult(
            parsed=None,
            raw_text=last_raw,
            model_name=slot.model,
            prompt_tokens=total_pt,
            completion_tokens=total_ct,
            cached_tokens=total_cached,
            latency_ms=latency_ms,
            status="PARSE_ERROR",
            error=last_err[:500],
        )

    async def _call_provider(
        self,
        slot: LLMProviderSlot,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        schema: type[BaseModel],
        enable_web_search: bool = False,
        timeout_sec: float | None = None,
    ) -> tuple[str, int, int, int]:
        eff_timeout = timeout_sec if timeout_sec is not None else self.timeout_sec
        prov = slot.provider.lower().strip()
        if prov in ("agy_cli", "agy"):
            return await self._call_agy_cli(
                slot,
                system_prompt,
                user_prompt,
                schema,
                enable_web_search=enable_web_search,
                timeout_sec=eff_timeout,
            )
        async with httpx.AsyncClient(timeout=eff_timeout) as client:
            if prov == "anthropic":
                return await self._call_anthropic(
                    client, slot, api_key, system_prompt, user_prompt, temperature,
                    enable_web_search=enable_web_search,
                )
            if prov == "gemini":
                return await self._call_gemini(
                    client, slot, api_key, system_prompt, user_prompt, temperature,
                    enable_web_search=enable_web_search,
                )
            return await self._call_openai_compat(
                client, slot, api_key, system_prompt, user_prompt, temperature,
                enable_web_search=enable_web_search,
            )

    async def _run_agy_subprocess(
        self,
        cmd: list[str],
        stdin_bytes: bytes,
        cwd: str,
        env: dict[str, str],
        timeout: float,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise TimeoutError(f"agy CLI timed out after {int(timeout)}s")
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    async def _call_agy_cli(
        self,
        slot: LLMProviderSlot,
        system_prompt: str,
        user_prompt: str,
        schema: type[BaseModel],
        enable_web_search: bool = False,
        timeout_sec: float | None = None,
    ) -> tuple[str, int, int, int]:
        agy_bin = resolve_agy_binary(slot.base_url)
        if not agy_bin:
            raise RuntimeError(
                "未在本机找到 agy 命令，请确认已安装并登录 Antigravity CLI，或在配置页填写 agy 可执行文件绝对路径"
            )

        if enable_web_search:
            instruction = (
                "CRITICAL RUNTIME CONSTRAINT: You are running in headless mode as a crypto & macro risk "
                "intelligence analyst. You MAY invoke ONLY the read-only `search_web` tool (at most 2 targeted "
                "queries) to verify breaking crypto news and upcoming 24h macro schedules. Do NOT invoke any "
                "file, edit, browser, or shell/terminal tools. Output ONLY valid JSON matching the schema."
            )
        else:
            instruction = (
                "CRITICAL RUNTIME CONSTRAINT: You are running in headless mode as a pure quantitative "
                "trading inference engine. Do NOT invoke any file, search, browser, or shell tools. "
                "Rely strictly on the SYSTEM INSTRUCTIONS and INPUT PAYLOAD below and output ONLY valid JSON."
            )
        full_prompt = (
            f"{instruction}\n\n"
            f"### SYSTEM INSTRUCTIONS\n{system_prompt}\n\n"
            f"### INPUT PAYLOAD\n{user_prompt}\n"
        )
        combined_stdin = b""

        env = build_agy_env(agy_bin, headless=True)
        timeout = max(timeout_sec if timeout_sec is not None else self.timeout_sec, 120.0)
        model_arg = normalize_agy_model(slot.model)
        use_model = bool(model_arg)

        with tempfile.TemporaryDirectory(prefix="ta_agy_") as tmp_cwd:
            schema_file = Path(tmp_cwd) / "schema.json"
            schema_file.write_text(
                json.dumps(schema.model_json_schema(), ensure_ascii=False), encoding="utf-8"
            )
            # Attach the full prompt directly to -p=... because agy 1.6.1 ignores stdin when -p is non-empty.
            cmd = [
                agy_bin,
                f"-p={full_prompt}",
                "--disable-slash-commands",
                "--output-format",
                "json",
                "--json-schema",
                str(schema_file),
                "--sandbox",
            ]
            if use_model:
                cmd.extend(["--model", model_arg])

            rc, stdout_text, stderr_text = await self._run_agy_subprocess(
                cmd, combined_stdin, tmp_cwd, env, timeout
            )
            if rc != 0:
                err_low = stderr_text.lower()
                if any(
                    tok in err_low
                    for tok in (
                        "--json-schema",
                        "--sandbox",
                        "--disable-slash-commands",
                        "unknown flag",
                        "unknown option",
                        "unrecognized",
                    )
                ):
                    fallback_cmd = [agy_bin, f"-p={full_prompt}", "--output-format", "json"]
                    if use_model:
                        fallback_cmd.extend(["--model", model_arg])
                    rc, stdout_text, stderr_text = await self._run_agy_subprocess(
                        fallback_cmd, combined_stdin, tmp_cwd, env, timeout
                    )
            if rc != 0:
                raise RuntimeError(f"agy CLI 调用失败 (exit={rc}): {stderr_text[:400]}")

        try:
            envelope = json.loads(stdout_text)
        except json.JSONDecodeError:
            return stdout_text, 0, 0, 0

        if not isinstance(envelope, dict):
            return stdout_text, 0, 0, 0

        if str(envelope.get("status", "")).upper() == "ERROR":
            raise RuntimeError(
                str(envelope.get("error") or envelope.get("response") or stderr_text)[:400]
            )

        usage = envelope.get("usage") or {}
        pt = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        ct = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0) + int(
            usage.get("thinking_tokens") or 0
        )
        cached = int(usage.get("cache_read_tokens") or usage.get("cached_tokens") or 0)

        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            extracted = json.dumps(structured, ensure_ascii=False)
        elif isinstance(structured, str) and structured.strip():
            extracted = structured
        elif isinstance(envelope.get("response"), str) and envelope["response"].strip():
            extracted = envelope["response"]
        elif isinstance(envelope.get("response"), dict):
            extracted = json.dumps(envelope["response"], ensure_ascii=False)
        elif envelope.get("result") is not None:
            res_val = envelope["result"]
            extracted = res_val if isinstance(res_val, str) else json.dumps(res_val, ensure_ascii=False)
        else:
            extracted = json.dumps(envelope, ensure_ascii=False)

        return extracted, pt, ct, cached

    async def _call_openai_compat(
        self,
        client: httpx.AsyncClient,
        slot: LLMProviderSlot,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        enable_web_search: bool = False,
    ) -> tuple[str, int, int, int]:
        base = slot.base_url.rstrip("/")
        base_low = base.lower()
        url = f"{base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": slot.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        used_openrouter_web = False
        used_openai_web = False
        if enable_web_search:
            if "openrouter.ai" in base_low:
                payload["plugins"] = [{"id": "web", "max_results": 3}]
                used_openrouter_web = True
            elif "api.openai.com" in base_low:
                payload.pop("response_format", None)
                payload["web_search_options"] = {"search_context_size": "low"}
                used_openai_web = True
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code == 400 and used_openrouter_web:
            payload.pop("plugins", None)
            resp = await client.post(url, headers=headers, json=payload)
        elif resp.status_code == 400 and used_openai_web:
            payload.pop("web_search_options", None)
            payload["response_format"] = {"type": "json_object"}
            resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code == 400 and "response_format" in resp.text:
            payload.pop("response_format", None)
            resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        pt = int(usage.get("prompt_tokens", 0))
        ct = int(usage.get("completion_tokens", 0))
        cached = int(usage.get("prompt_tokens_details", {}).get("cached_tokens", 0))
        return text, pt, ct, cached

    async def _call_anthropic(
        self,
        client: httpx.AsyncClient,
        slot: LLMProviderSlot,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        enable_web_search: bool = False,
    ) -> tuple[str, int, int, int]:
        base = slot.base_url.rstrip("/") if slot.base_url else "https://api.anthropic.com"
        url = f"{base}/v1/messages" if not base.endswith("/v1") else f"{base}/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": slot.model,
            "max_tokens": 2048,
            "temperature": temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if enable_web_search:
            payload["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}]
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code == 400 and enable_web_search:
            payload.pop("tools", None)
            resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        text = "".join(
            block.get("text", "") for block in data.get("content", []) if block.get("type") == "text"
        )
        usage = data.get("usage", {})
        pt = int(usage.get("input_tokens", 0))
        ct = int(usage.get("output_tokens", 0))
        cached = int(usage.get("cache_read_input_tokens", 0))
        return text, pt, ct, cached

    async def _call_gemini(
        self,
        client: httpx.AsyncClient,
        slot: LLMProviderSlot,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        enable_web_search: bool = False,
    ) -> tuple[str, int, int, int]:
        base = slot.base_url.rstrip("/") if slot.base_url else "https://generativelanguage.googleapis.com"
        url = f"{base}/v1beta/models/{slot.model}:generateContent"
        headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": (
                {"temperature": temperature}
                if enable_web_search
                else {
                    "temperature": temperature,
                    "responseMimeType": "application/json",
                }
            ),
        }
        if enable_web_search:
            payload["tools"] = [{"google_search": {}}]
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code == 400 and enable_web_search:
            payload.pop("tools", None)
            payload["generationConfig"] = {
                "temperature": temperature,
                "responseMimeType": "application/json",
            }
            resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        usage = data.get("usageMetadata", {})
        pt = int(usage.get("promptTokenCount", 0))
        ct = int(usage.get("candidatesTokenCount", 0))
        cached = int(usage.get("cachedContentTokenCount", 0))
        return text, pt, ct, cached
