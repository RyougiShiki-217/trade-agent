"""Unified cloud LLM router supporting OpenAI-compatible, Anthropic, and Gemini APIs."""

from __future__ import annotations

import asyncio
import json
import logging
import os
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
    cost_usd: float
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


def _calc_cost(slot: LLMProviderSlot, prompt_tokens: int, completion_tokens: int) -> float:
    return (
        (prompt_tokens / 1_000_000.0) * slot.input_cost_per_1m
        + (completion_tokens / 1_000_000.0) * slot.output_cost_per_1m
    )


def resolve_agy_binary(configured_path: str | None = None) -> str | None:
    """Resolve the local Antigravity CLI (`agy`) executable path."""
    if configured_path:
        cleaned = configured_path.strip()
        if cleaned and not cleaned.startswith(("http://", "https://")):
            found = shutil.which(cleaned)
            if found:
                return found
            cand = Path(cleaned).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)

    env_bin = os.environ.get("AGY_CLI_BIN", "").strip()
    if env_bin:
        found = shutil.which(env_bin)
        if found:
            return found
        cand = Path(env_bin).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    which_agy = shutil.which("agy")
    if which_agy:
        return which_agy

    for raw_path in (
        "~/.local/bin/agy",
        "~/.gemini/antigravity-cli/bin/agy",
        "~/.antigravity/bin/agy",
        "/usr/local/bin/agy",
    ):
        cand = Path(raw_path).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


class LLMRouter:
    """Routes structured JSON calls to configured Chief / Helper LLM providers."""

    def __init__(self, secret_box: SecretBox, timeout_sec: float = 45.0) -> None:
        self.secret_box = secret_box
        self.timeout_sec = timeout_sec

    async def invoke_structured(
        self,
        slot: LLMProviderSlot,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        temperature: float = 0.2,
    ) -> LLMCallResult[T]:
        api_key = self.secret_box.decrypt(slot.api_key_enc) if slot.api_key_enc else None
        if not slot.is_keyless and not api_key:
            return LLMCallResult(
                parsed=None,
                raw_text="",
                model_name=slot.model,
                prompt_tokens=0,
                completion_tokens=0,
                cached_tokens=0,
                cost_usd=0.0,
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
                    slot, api_key or "", system_prompt, prompt_text, temperature, schema=schema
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
                    cost_usd=_calc_cost(slot, total_pt, total_ct),
                    latency_ms=latency_ms,
                    status="SUCCESS",
                )
            except (ValidationError, json.JSONDecodeError) as exc:
                last_err = str(exc)
                if attempt == 0:
                    prompt_text = (
                        f"{user_prompt}\n\n"
                        f"[上一次输出 JSON 校验失败，请严格修复并只输出合法 JSON]:\n{last_err[:500]}"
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
                    cost_usd=_calc_cost(slot, total_pt, total_ct),
                    latency_ms=latency_ms,
                    status="PARSE_ERROR",
                    error=last_err[:500],
                )
            except Exception as exc:
                latency_ms = int((time.monotonic() - t0) * 1000)
                return LLMCallResult(
                    parsed=None,
                    raw_text=last_raw,
                    model_name=slot.model,
                    prompt_tokens=total_pt,
                    completion_tokens=total_ct,
                    cached_tokens=total_cached,
                    cost_usd=_calc_cost(slot, total_pt, total_ct),
                    latency_ms=latency_ms,
                    status="API_ERROR",
                    error=str(exc)[:500],
                )

        latency_ms = int((time.monotonic() - t0) * 1000)
        return LLMCallResult(
            parsed=None,
            raw_text=last_raw,
            model_name=slot.model,
            prompt_tokens=total_pt,
            completion_tokens=total_ct,
            cached_tokens=total_cached,
            cost_usd=_calc_cost(slot, total_pt, total_ct),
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
    ) -> tuple[str, int, int, int]:
        prov = slot.provider.lower().strip()
        if prov in ("agy_cli", "agy"):
            return await self._call_agy_cli(slot, system_prompt, user_prompt, schema)
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            if prov == "anthropic":
                return await self._call_anthropic(client, slot, api_key, system_prompt, user_prompt, temperature)
            if prov == "gemini":
                return await self._call_gemini(client, slot, api_key, system_prompt, user_prompt, temperature)
            return await self._call_openai_compat(client, slot, api_key, system_prompt, user_prompt, temperature)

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
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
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
    ) -> tuple[str, int, int, int]:
        agy_bin = resolve_agy_binary(slot.base_url)
        if not agy_bin:
            raise RuntimeError(
                "未在本机找到 agy 命令，请确认已安装并登录 Antigravity CLI，或在配置页填写 agy 可执行文件绝对路径"
            )

        instruction = (
            "重要运行约束：你当前作为纯量化交易推理引擎在无头模式运行，"
            "禁止调用任何文件读写、搜索或终端命令工具，仅依据下方系统规则与输入数据直接输出合法 JSON。"
        )
        combined_stdin = (
            f"### SYSTEM INSTRUCTIONS\n{system_prompt}\n\n### INPUT PAYLOAD\n{user_prompt}\n"
        ).encode("utf-8")

        env = os.environ.copy()
        env["AGY_CLI_NONINTERACTIVE_HEADLESS"] = "true"
        timeout = max(self.timeout_sec, 120.0)
        model_arg = slot.model.strip() if slot.model else ""
        use_model = model_arg and model_arg.lower() not in {"default", "auto", ""}

        with tempfile.TemporaryDirectory(prefix="ta_agy_") as tmp_cwd:
            schema_file = Path(tmp_cwd) / "schema.json"
            schema_file.write_text(
                json.dumps(schema.model_json_schema(), ensure_ascii=False), encoding="utf-8"
            )
            cmd = [
                agy_bin,
                "-p",
                instruction,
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
                    for tok in ("--json-schema", "--sandbox", "unknown flag", "unknown option", "unrecognized")
                ):
                    fallback_cmd = [agy_bin, "-p", instruction, "--output-format", "json"]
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
    ) -> tuple[str, int, int, int]:
        base = slot.base_url.rstrip("/")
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
    ) -> tuple[str, int, int, int]:
        base = slot.base_url.rstrip("/") if slot.base_url else "https://api.anthropic.com"
        url = f"{base}/v1/messages" if not base.endswith("/v1") else f"{base}/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": slot.model,
            "max_tokens": 2048,
            "temperature": temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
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
    ) -> tuple[str, int, int, int]:
        base = slot.base_url.rstrip("/") if slot.base_url else "https://generativelanguage.googleapis.com"
        url = f"{base}/v1beta/models/{slot.model}:generateContent"
        headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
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
