"""Unified async LLM Brain Client for the CTF-Agent conversational operator."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from backend.config import Settings
from backend.web.store import WebUIStore

MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "deepseek-chat": 128000,
    "deepseek-reasoner": 128000,
    "deepseek-flash": 1000000,
    "gpt-5.4": 1000000,
    "gpt-5.4-mini": 400000,
    "gpt-4o": 128000,
    "gpt-4o-mini": 128000,
    "gpt-4.1": 1000000,
    "o3-mini": 200000,
    "claude-opus-4": 1000000,
    "claude-sonnet-4": 200000,
    "claude-3-7-sonnet": 200000,
    "gemini-2.5-flash": 1048576,
    "gemini-2.5-pro": 1048576,
    "gemini-3-flash": 1000000,
}

MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "deepseek-flash": (0.14, 0.28),
    "gpt-5.4": (2.50, 10.00),
    "gpt-5.4-mini": (0.40, 1.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "claude-opus-4": (15.00, 75.00),
    "claude-sonnet-4": (3.00, 15.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
}

THINK_RE = re.compile(r"<think>(.*?)</think>", re.S | re.I)
BRAIN_SETTING_KEY = "llm_brain_config"

DeltaCallback = Callable[[str, str], Awaitable[None]]

BRAIN_PRESETS: list[dict[str, Any]] = [
    {
        "id": "deepseek",
        "label": "DeepSeek 官方",
        "protocol": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "suggested_models": ["deepseek-chat", "deepseek-reasoner", "deepseek-flash"],
        "api_key_env": "DEEPSEEK_API_KEY",
        "requires_key": True,
    },
    {
        "id": "openai",
        "label": "OpenAI / 兼容接口",
        "protocol": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o",
        "suggested_models": ["gpt-5.4", "gpt-5.4-mini", "gpt-4o", "gpt-4.1"],
        "api_key_env": "OPENAI_API_KEY",
        "requires_key": True,
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude 原生",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-sonnet-4-20250514",
        "suggested_models": ["claude-opus-4-6", "claude-sonnet-4-20250514", "claude-3-7-sonnet-20250219"],
        "api_key_env": "ANTHROPIC_API_KEY",
        "requires_key": True,
    },
    {
        "id": "gemini",
        "label": "Google Gemini 原生",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-2.5-flash",
        "suggested_models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-3-flash-preview"],
        "api_key_env": "GEMINI_API_KEY",
        "requires_key": True,
    },
    {
        "id": "ollama",
        "label": "本机 Ollama（免 Key）",
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5:7b",
        "suggested_models": ["qwen2.5:7b", "qwen3:8b", "deepseek-r1:8b", "llama3.1:8b"],
        "api_key_env": "",
        "requires_key": False,
    },
    {
        "id": "siliconflow",
        "label": "硅基流动 SiliconFlow",
        "protocol": "openai_compat",
        "base_url": "https://api.siliconflow.cn/v1",
        "default_model": "deepseek-ai/DeepSeek-V3",
        "suggested_models": ["deepseek-ai/DeepSeek-V3", "deepseek-ai/DeepSeek-R1", "Qwen/Qwen2.5-72B-Instruct"],
        "api_key_env": "SILICONFLOW_API_KEY",
        "requires_key": True,
    },
    {
        "id": "dashscope",
        "label": "阿里云百炼 DashScope",
        "protocol": "openai_compat",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "suggested_models": ["qwen-max", "qwen-plus", "qwq-plus", "deepseek-v3"],
        "api_key_env": "DASHSCOPE_API_KEY",
        "requires_key": True,
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "protocol": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "anthropic/claude-sonnet-4",
        "suggested_models": ["anthropic/claude-sonnet-4", "openai/gpt-4o", "deepseek/deepseek-chat-v3-0324"],
        "api_key_env": "OPENROUTER_API_KEY",
        "requires_key": True,
    },
    {
        "id": "custom",
        "label": "自定义 OpenAI 兼容 / 中转",
        "protocol": "openai_compat",
        "base_url": "http://127.0.0.1:8000/v1",
        "default_model": "custom-model",
        "suggested_models": [],
        "api_key_env": "API_KEY",
        "requires_key": False,
    },
]


def is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _new_call_id() -> str:
    return f"call_{uuid.uuid4().hex[:10]}"


def _sanitize_gemini_schema(schema: Any) -> Any:
    """Convert JSON Schema to Gemini OpenAPI 3.0 Schema subset (strip additionalProperties/$schema/default)."""
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in {"additionalProperties", "$schema", "default", "title", "examples"}:
            continue
        if k == "properties" and isinstance(v, dict):
            cleaned_props = {pk: _sanitize_gemini_schema(pv) for pk, pv in v.items()}
            if cleaned_props:
                out["properties"] = cleaned_props
        elif k == "items":
            out["items"] = _sanitize_gemini_schema(v)
        elif k in {"anyOf", "oneOf", "allOf"} and isinstance(v, list):
            out[k] = [_sanitize_gemini_schema(x) for x in v]
        else:
            out[k] = v
    if out.get("type") == "object" and not out.get("properties"):
        out.pop("required", None)
    return out


def get_context_window(model: str, is_local: bool = False) -> int:
    low = model.lower()
    # Match longest keys first so gpt-5.4-mini / gpt-4o-mini beat gpt-5.4 / gpt-4o
    for k, win in sorted(MODEL_CONTEXT_WINDOWS.items(), key=lambda kv: len(kv[0]), reverse=True):
        if k in low:
            return win
    return 32768 if is_local else 128000


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    is_local: bool = False,
    cached_prompt_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    if is_local:
        return 0.0
    low = model.lower()
    in_price, out_price = 0.50, 1.50
    for k, (ip, op) in sorted(MODEL_PRICING_PER_1M.items(), key=lambda kv: len(kv[0]), reverse=True):
        if k in low:
            in_price, out_price = ip, op
            break
    cached = max(0, min(int(cached_prompt_tokens), int(prompt_tokens)))
    written = max(0, min(int(cache_write_tokens), max(0, int(prompt_tokens) - cached)))
    uncached = max(0, int(prompt_tokens) - cached - written)
    cache_discount = 0.1 if ("deepseek" in low or "claude" in low) else 0.5
    write_mult = 1.25 if "claude" in low else 1.0
    in_cost = (
        uncached * in_price
        + cached * in_price * cache_discount
        + written * in_price * write_mult
    ) / 1_000_000.0
    out_cost = (completion_tokens * out_price) / 1_000_000.0
    return round(in_cost + out_cost, 6)


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, int(ascii_chars / 4.0 + non_ascii * 0.7))


def _extract_think_tags(text: str) -> tuple[str, str]:
    if "<think>" not in text.lower():
        return text, ""
    matches = THINK_RE.findall(text)
    thinking = "\n".join(m.strip() for m in matches if m.strip())
    clean = THINK_RE.sub("", text).strip()
    return clean, thinking


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"raw_arguments": raw}


def _env_or_settings_key(env_name: str, settings: Settings | None = None) -> str:
    if not env_name:
        return ""
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    cfg = settings or _safe_settings()
    if cfg is None:
        return ""
    attr_map = {
        "API_KEY": cfg.api_key,
        "DEEPSEEK_API_KEY": cfg.deepseek_api_key or cfg.api_key,
        "OPENAI_API_KEY": cfg.openai_api_key or cfg.api_key,
        "ANTHROPIC_API_KEY": cfg.anthropic_api_key,
        "GEMINI_API_KEY": cfg.gemini_api_key,
    }
    return str(attr_map.get(env_name, "") or "").strip()


def _safe_settings() -> Settings | None:
    try:
        return Settings()
    except Exception:
        return None


class BrainConfig(BaseModel):
    provider: str = "deepseek"
    protocol: Literal["openai_compat", "anthropic", "gemini"] = "openai_compat"
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-chat"
    api_key: str = ""
    api_key_env: str = "DEEPSEEK_API_KEY"
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=128, le=32768)
    timeout_sec: float = Field(default=120.0, ge=5.0, le=300.0)

    def resolved_api_key(self) -> str:
        if self.api_key.strip():
            return self.api_key.strip()
        if self.api_key_env.strip():
            return _env_or_settings_key(self.api_key_env.strip())
        return ""

    def is_local_endpoint(self) -> bool:
        return is_loopback_url(self.base_url)

    def is_configured(self) -> bool:
        if not self.base_url.strip() or not self.model.strip():
            return False
        if self.provider == "ollama" or self.is_local_endpoint():
            return True
        return bool(self.resolved_api_key())

    def masked_view(self) -> dict[str, Any]:
        key = self.resolved_api_key()
        if len(key) >= 10:
            masked = f"{key[:4]}••••{key[-4:]}"
        elif key:
            masked = "••••"
        else:
            masked = ""
        return {
            "provider": self.provider,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "model": self.model,
            "api_key_env": self.api_key_env,
            "has_api_key": bool(key),
            "api_key_masked": masked,
            "key_source": "saved" if self.api_key.strip() else ("env" if key else "none"),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "configured": self.is_configured(),
        }


class LLMToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMResponse(BaseModel):
    content: str = ""
    thinking: str = ""
    tool_calls: list[LLMToolCall] = Field(default_factory=list)
    finish_reason: str = "stop"
    usage: dict[str, Any] = Field(default_factory=dict)
    latency_ms: float = 0.0
    raw_error: str | None = None
    vision_dropped: bool = False


def _default_brain_from_ctf_env() -> BrainConfig:
    """Auto-detect credentials already configured in ctf-agent's .env or environment."""
    cfg = _safe_settings()
    if cfg is not None:
        if cfg.base_url and (cfg.api_key or cfg.openai_api_key or cfg.deepseek_api_key):
            raw_model = (cfg.model_name or "deepseek-chat").strip()
            model_id = raw_model.split("/", 1)[1] if "/" in raw_model else raw_model
            provider = "deepseek" if "deepseek" in (cfg.base_url + raw_model).lower() else "custom"
            env_name = "API_KEY" if cfg.api_key else ("DEEPSEEK_API_KEY" if cfg.deepseek_api_key else "OPENAI_API_KEY")
            return BrainConfig(
                provider=provider,
                protocol="openai_compat",
                base_url=cfg.base_url.rstrip("/"),
                model=model_id,
                api_key_env=env_name,
            )
        if cfg.deepseek_api_key:
            base = (cfg.deepseek_base_url or "https://api.deepseek.com").rstrip("/")
            if not base.endswith("/v1"):
                base = f"{base}/v1"
            return BrainConfig(
                provider="deepseek",
                protocol="openai_compat",
                base_url=base,
                model="deepseek-chat",
                api_key_env="DEEPSEEK_API_KEY",
            )
        if cfg.openai_api_key:
            return BrainConfig(
                provider="openai",
                protocol="openai_compat",
                base_url="https://api.openai.com/v1",
                model="gpt-4o",
                api_key_env="OPENAI_API_KEY",
            )
        if cfg.anthropic_api_key:
            return BrainConfig(
                provider="anthropic",
                protocol="anthropic",
                base_url="https://api.anthropic.com/v1",
                model="claude-sonnet-4-20250514",
                api_key_env="ANTHROPIC_API_KEY",
            )
        if cfg.gemini_api_key:
            return BrainConfig(
                provider="gemini",
                protocol="gemini",
                base_url="https://generativelanguage.googleapis.com/v1beta",
                model="gemini-2.5-flash",
                api_key_env="GEMINI_API_KEY",
            )
    for preset in BRAIN_PRESETS:
        env_name = str(preset.get("api_key_env") or "")
        if env_name and os.environ.get(env_name):
            return BrainConfig(
                provider=str(preset["id"]),
                protocol=preset["protocol"],
                base_url=str(preset["base_url"]),
                model=str(preset["default_model"]),
                api_key_env=env_name,
            )
    return BrainConfig()


def load_brain_config(store: WebUIStore) -> BrainConfig:
    raw = store.get_setting(BRAIN_SETTING_KEY)
    if raw:
        try:
            return BrainConfig.model_validate(raw)
        except Exception:
            pass
    return _default_brain_from_ctf_env()


def save_brain_config(store: WebUIStore, payload: dict[str, Any]) -> BrainConfig:
    current = load_brain_config(store)
    merged = current.model_dump()
    new_provider = str(payload.get("provider") or merged.get("provider") or "")
    new_base = str(payload.get("base_url") or merged.get("base_url") or "")
    provider_changed = (
        new_provider != current.provider
        or new_base.rstrip("/") != current.base_url.rstrip("/")
    )
    explicit_key = payload.get("api_key")
    has_explicit_key = (
        explicit_key is not None
        and str(explicit_key).strip() != ""
        and "••••" not in str(explicit_key)
    )
    if provider_changed and not has_explicit_key:
        # Never leak the previous provider's saved key onto a newly selected provider/endpoint
        merged["api_key"] = ""
    for k, v in payload.items():
        if k == "api_key":
            if has_explicit_key:
                merged["api_key"] = str(v).strip()
        elif k == "clear_api_key" and v:
            merged["api_key"] = ""
        elif k in merged and v is not None:
            merged[k] = v
    cfg = BrainConfig.model_validate(merged)
    store.set_setting(BRAIN_SETTING_KEY, cfg.model_dump())
    return cfg


async def detect_local_ollama_models(base_url: str = "http://127.0.0.1:11434") -> dict[str, Any]:
    origin = base_url.rstrip("/")
    if origin.endswith("/v1"):
        origin = origin[:-3]
    try:
        async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
            resp = await client.get(f"{origin}/api/tags")
        if resp.status_code != 200:
            return {"available": False, "models": [], "error": f"HTTP {resp.status_code}"}
        data = resp.json()
        models = [str(m.get("name")) for m in (data.get("models") or []) if m.get("name")]
        return {"available": True, "models": models}
    except Exception as exc:
        return {"available": False, "models": [], "error": str(exc)}


class LLMBrainClient:
    """Async tool-calling client across OpenAI-compatible, Anthropic, and Gemini APIs."""

    def __init__(
        self,
        config: BrainConfig,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.transport = transport

    def _client(self, timeout: float | None = None) -> httpx.AsyncClient:
        trust_env = not self.config.is_local_endpoint()
        return httpx.AsyncClient(
            timeout=timeout or self.config.timeout_sec,
            trust_env=trust_env,
            transport=self.transport,
        )

    async def test_connection(self) -> dict[str, Any]:
        if not self.config.is_configured():
            return {"ok": False, "message": "未配置 Base URL、模型名或 API Key。"}
        resp = await self.complete(
            system_prompt="You are a connectivity test responder.",
            messages=[{"role": "user", "content": "Reply with exactly: CTF_BRAIN_OK"}],
            tools=[],
            reasoning_effort="off",
        )
        if resp.raw_error:
            return {"ok": False, "message": resp.raw_error, "latency_ms": resp.latency_ms}
        return {
            "ok": True,
            "message": f"大脑 {self.config.provider} / {self.config.model} 连通正常 ({resp.latency_ms} ms)",
            "reply_preview": resp.content[:120],
            "latency_ms": resp.latency_ms,
        }

    async def complete(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        reasoning_effort: str = "medium",
        on_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        if not self.config.is_configured():
            return LLMResponse(
                raw_error="尚未配置 LLM 大脑模型（请点击右上角「配置大脑模型」填入 API Key 或选择本机 Ollama）。"
            )
        if self.config.protocol == "anthropic":
            return await self._complete_anthropic(
                system_prompt, messages, tools or [], reasoning_effort, on_delta=on_delta
            )
        if self.config.protocol == "gemini":
            return await self._complete_gemini(
                system_prompt, messages, tools or [], reasoning_effort, on_delta=on_delta
            )
        return await self._complete_openai_compat(
            system_prompt, messages, tools or [], reasoning_effort, on_delta=on_delta
        )

    def _finalize_usage(
        self,
        raw_usage: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        content_str: str,
        think_str: str,
    ) -> dict[str, Any]:
        is_anthropic_usage = "input_tokens" in raw_usage and "prompt_tokens" not in raw_usage
        raw_in = int(raw_usage.get("prompt_tokens") or raw_usage.get("input_tokens") or 0)
        ct = int(raw_usage.get("completion_tokens") or raw_usage.get("output_tokens") or 0)
        details = raw_usage.get("prompt_tokens_details")
        cached_pt = int(
            raw_usage.get("prompt_cache_hit_tokens")
            or raw_usage.get("cache_read_input_tokens")
            or (details.get("cached_tokens") if isinstance(details, dict) else 0)
            or 0
        )
        cache_write_pt = int(raw_usage.get("cache_creation_input_tokens") or 0)
        # Anthropic's `input_tokens` excludes cache_read and cache_creation tokens; sum for true context size
        pt = (raw_in + cached_pt + cache_write_pt) if is_anthropic_usage else raw_in
        if pt == 0:
            pt = estimate_text_tokens(system_prompt) + sum(
                estimate_text_tokens(str(m.get("content") or "")) for m in messages
            )
        if ct == 0:
            ct = estimate_text_tokens(content_str) + estimate_text_tokens(think_str)
        tot = int(raw_usage.get("total_tokens") or (pt + ct))
        local = self.config.is_local_endpoint()
        hit_pct = round(min(100.0, (cached_pt / max(pt, 1)) * 100.0), 1) if pt > 0 else 0.0
        return {
            "prompt_tokens": pt,
            "cached_prompt_tokens": min(cached_pt, pt),
            "cache_write_tokens": cache_write_pt,
            "cache_hit_pct": hit_pct,
            "completion_tokens": ct,
            "total_tokens": max(tot, pt + ct),
            "context_window": get_context_window(self.config.model, local),
            "estimated_cost_usd": estimate_cost_usd(
                self.config.model,
                pt,
                ct,
                local,
                cached_prompt_tokens=min(cached_pt, pt),
                cache_write_tokens=cache_write_pt,
            ),
        }

    async def _complete_openai_compat(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        reasoning_effort: str = "medium",
        on_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        t0 = time.perf_counter()
        base = self.config.base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        headers = {"Content-Type": "application/json"}
        key = self.config.resolved_api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"

        def _build_msgs(include_images: bool) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
            last_user_idx = max(
                (i for i, msg in enumerate(messages) if msg.get("role") == "user"),
                default=-1,
            )
            for idx, m in enumerate(messages):
                role = m["role"]
                if role == "assistant" and m.get("tool_calls"):
                    entry: dict[str, Any] = {
                        "role": "assistant",
                        "content": m.get("content") or "",
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc.get("arguments", {}), ensure_ascii=False),
                                },
                            }
                            for tc in m["tool_calls"]
                        ],
                    }
                    # Per DeepSeek reasoning-with-tools spec: preserve reasoning_content within the active turn,
                    # omit from prior turns before the latest user message.
                    if m.get("reasoning_content") and idx > last_user_idx:
                        entry["reasoning_content"] = m["reasoning_content"]
                    out.append(entry)
                elif role == "tool":
                    out.append(
                        {
                            "role": "tool",
                            "tool_call_id": m["tool_call_id"],
                            "name": m.get("name", "tool"),
                            "content": m["content"],
                        }
                    )
                else:
                    imgs = m.get("images") or []
                    if imgs and role == "user" and include_images:
                        parts: list[dict[str, Any]] = [
                            {"type": "text", "text": m.get("content") or "请分析我上传的图片。"}
                        ]
                        for img in imgs:
                            if img.get("data_url"):
                                parts.append({"type": "image_url", "image_url": {"url": img["data_url"]}})
                        out.append({"role": role, "content": parts})
                    elif imgs and role == "user":
                        names = ", ".join(str(i.get("name") or "image") for i in imgs)
                        out.append(
                            {
                                "role": role,
                                "content": f"{m.get('content') or ''}\n\n[附带图片: {names}]",
                            }
                        )
                    else:
                        out.append({"role": role, "content": m.get("content") or ""})
            return out

        has_images = any(bool(m.get("images")) for m in messages if m.get("role") == "user")
        low_model = self.config.model.lower()
        want_stream = on_delta is not None

        eff_norm = str(reasoning_effort or "").strip().lower()
        openai_effort = (
            "high"
            if eff_norm == "max"
            else (eff_norm if eff_norm in {"low", "medium", "high"} else "")
        )

        def _build_body(
            include_images: bool,
            stream_mode: bool,
            include_effort: bool = True,
        ) -> dict[str, Any]:
            uses_completion_tokens = any(
                low_model.startswith(p) for p in ("o1", "o3", "o4", "gpt-5")
            )
            b: dict[str, Any] = {
                "model": self.config.model,
                "messages": _build_msgs(include_images),
            }
            if uses_completion_tokens:
                b["max_completion_tokens"] = self.config.max_tokens
                if include_effort and openai_effort:
                    b["reasoning_effort"] = openai_effort
            else:
                b["max_tokens"] = self.config.max_tokens
            if stream_mode:
                b["stream"] = True
                b["stream_options"] = {"include_usage": True}
            if "deepseek-reasoner" not in low_model and not uses_completion_tokens:
                b["temperature"] = self.config.temperature
            if tools:
                b["tools"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": t["parameters"],
                        },
                    }
                    for t in tools
                ]
                b["tool_choice"] = "auto"
            return b

        try:
            vision_dropped = False
            async with self._client() as client:
                resp: httpx.Response | None = None
                if want_stream:
                    body = _build_body(include_images=has_images, stream_mode=True)
                    async with client.stream("POST", url, headers=headers, json=body) as sresp:
                        if sresp.status_code == 400:
                            await sresp.aread()
                            # First retry non-streaming WITH images (many relays reject stream_options or reasoning_effort)
                            body = _build_body(include_images=has_images, stream_mode=False, include_effort=False)
                            resp = await client.post(url, headers=headers, json=body)
                            if resp.status_code == 400 and has_images:
                                vision_dropped = True
                                body = _build_body(include_images=False, stream_mode=False, include_effort=False)
                                resp = await client.post(url, headers=headers, json=body)
                        elif sresp.status_code >= 400:
                            err_txt = (await sresp.aread()).decode("utf-8", errors="replace")
                            return LLMResponse(
                                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                                raw_error=f"LLM 接口错误 HTTP {sresp.status_code}: {err_txt[:360]}",
                            )
                        else:
                            ctype = (sresp.headers.get("content-type") or "").lower()
                            if "event-stream" in ctype:
                                content_chunks: list[str] = []
                                think_chunks: list[str] = []
                                tc_acc: dict[int, dict[str, str]] = {}
                                finish_reason = "stop"
                                usage_obj: dict[str, Any] = {}
                                stream_error = ""
                                async for line in sresp.aiter_lines():
                                    if not line or not line.startswith("data:"):
                                        continue
                                    payload = line[5:].strip()
                                    if payload == "[DONE]":
                                        break
                                    try:
                                        chunk = json.loads(payload)
                                    except json.JSONDecodeError:
                                        continue
                                    if isinstance(chunk, dict) and chunk.get("error"):
                                        err_obj = chunk["error"]
                                        stream_error = (
                                            str(err_obj.get("message") or err_obj)
                                            if isinstance(err_obj, dict)
                                            else str(err_obj)
                                        )
                                        break
                                    if chunk.get("usage"):
                                        usage_obj = chunk["usage"]
                                    choices = chunk.get("choices") or []
                                    if not choices:
                                        continue
                                    ch0 = choices[0]
                                    if ch0.get("finish_reason"):
                                        finish_reason = str(ch0["finish_reason"])
                                    delta = ch0.get("delta") or {}
                                    rc = delta.get("reasoning_content") or ""
                                    if rc:
                                        think_chunks.append(rc)
                                        if on_delta:
                                            await on_delta("thinking_delta", rc)
                                    ct_delta = delta.get("content") or ""
                                    if ct_delta:
                                        content_chunks.append(ct_delta)
                                        if on_delta:
                                            await on_delta("content_delta", ct_delta)
                                    for tc in delta.get("tool_calls") or []:
                                        raw_idx = tc.get("index")
                                        tc_id = str(tc.get("id") or "")
                                        if raw_idx is None:
                                            idx = len(tc_acc) if tc_id else max(0, len(tc_acc) - 1)
                                        else:
                                            idx = int(raw_idx)
                                            if tc_id and idx in tc_acc and tc_acc[idx]["id"] and tc_acc[idx]["id"] != tc_id:
                                                idx = max(tc_acc.keys()) + 1
                                        slot = tc_acc.setdefault(
                                            idx, {"id": "", "name": "", "arguments": ""}
                                        )
                                        if tc_id:
                                            slot["id"] = tc_id
                                        fn = tc.get("function") or {}
                                        if fn.get("name"):
                                            slot["name"] += str(fn["name"])
                                        if fn.get("arguments"):
                                            slot["arguments"] += str(fn["arguments"])

                                if stream_error:
                                    return LLMResponse(
                                        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                                        raw_error=f"LLM 流式接口错误: {stream_error[:360]}",
                                    )
                                raw_content = "".join(content_chunks)
                                thinking = "".join(think_chunks)
                                clean_content, tag_think = _extract_think_tags(raw_content)
                                if tag_think and not thinking:
                                    thinking = tag_think
                                tcalls = [
                                    LLMToolCall(
                                        id=slot["id"] or _new_call_id(),
                                        name=slot["name"],
                                        arguments=_safe_json_loads(slot["arguments"]),
                                    )
                                    for idx, slot in sorted(tc_acc.items())
                                    if slot["name"]
                                ]
                                return LLMResponse(
                                    content=clean_content,
                                    thinking=thinking,
                                    tool_calls=tcalls,
                                    finish_reason=finish_reason,
                                    usage=self._finalize_usage(
                                        usage_obj, system_prompt, messages, clean_content, thinking
                                    ),
                                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                                )
                            raw_bytes = await sresp.aread()
                            resp = httpx.Response(sresp.status_code, content=raw_bytes)
                else:
                    body = _build_body(include_images=has_images, stream_mode=False)
                    resp = await client.post(url, headers=headers, json=body)
                    if resp.status_code == 400 and "reasoning_effort" in body:
                        body = _build_body(include_images=has_images, stream_mode=False, include_effort=False)
                        resp = await client.post(url, headers=headers, json=body)
                    if resp.status_code == 400 and has_images:
                        vision_dropped = True
                        body = _build_body(include_images=False, stream_mode=False, include_effort=False)
                        resp = await client.post(url, headers=headers, json=body)

            assert resp is not None
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            if resp.status_code >= 400:
                return LLMResponse(
                    latency_ms=elapsed,
                    raw_error=f"LLM 接口错误 HTTP {resp.status_code}: {resp.text[:360]}",
                )
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            raw_content = msg.get("content") or ""
            thinking = msg.get("reasoning_content") or ""
            clean_content, tag_think = _extract_think_tags(raw_content)
            if tag_think and not thinking:
                thinking = tag_think
            if on_delta:
                if thinking:
                    await on_delta("thinking_delta", thinking)
                if clean_content:
                    await on_delta("content_delta", clean_content)
            tcalls = [
                LLMToolCall(
                    id=str(tc.get("id") or _new_call_id()),
                    name=str((tc.get("function") or {}).get("name") or ""),
                    arguments=_safe_json_loads((tc.get("function") or {}).get("arguments")),
                )
                for tc in msg.get("tool_calls") or []
                if (tc.get("function") or {}).get("name")
            ]
            return LLMResponse(
                content=clean_content,
                thinking=thinking,
                tool_calls=tcalls,
                finish_reason=str(choice.get("finish_reason") or "stop"),
                usage=self._finalize_usage(
                    data.get("usage") or {}, system_prompt, messages, clean_content, thinking
                ),
                latency_ms=elapsed,
                vision_dropped=vision_dropped,
            )
        except Exception as exc:
            return LLMResponse(
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                raw_error=f"请求 LLM 大脑失败: {exc}",
            )

    async def _complete_anthropic(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        reasoning_effort: str = "medium",
        on_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        t0 = time.perf_counter()
        base = self.config.base_url.rstrip("/")
        url = base if base.endswith("/messages") else f"{base}/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.config.resolved_api_key(),
            "anthropic-version": "2023-06-01",
        }
        ant_msgs: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "assistant" and m.get("tool_calls"):
                blocks: list[dict[str, Any]] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for tc in m["tool_calls"]:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc["id"],
                            "name": tc["name"],
                            "input": tc.get("arguments", {}),
                        }
                    )
                ant_msgs.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                tool_block = {
                    "type": "tool_result",
                    "tool_use_id": m["tool_call_id"],
                    "content": m["content"],
                }
                if ant_msgs and ant_msgs[-1]["role"] == "user" and isinstance(ant_msgs[-1]["content"], list):
                    ant_msgs[-1]["content"].append(tool_block)
                else:
                    ant_msgs.append({"role": "user", "content": [tool_block]})
            else:
                text_str = str(m.get("content") or "")
                imgs = m.get("images") or []
                if role == "user" and imgs:
                    user_blocks: list[dict[str, Any]] = []
                    for img in imgs:
                        du = str(img.get("data_url") or "")
                        if ";base64," in du:
                            header, b64_data = du.split(";base64,", 1)
                            media_type = header.replace("data:", "") or str(img.get("mime_type") or "image/png")
                            user_blocks.append(
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": media_type, "data": b64_data},
                                }
                            )
                    if text_str:
                        user_blocks.append({"type": "text", "text": text_str})
                    if ant_msgs and ant_msgs[-1]["role"] == "user":
                        prev_c = ant_msgs[-1]["content"]
                        prev_blocks = prev_c if isinstance(prev_c, list) else [{"type": "text", "text": str(prev_c)}]
                        ant_msgs[-1]["content"] = [*prev_blocks, *user_blocks]
                    else:
                        ant_msgs.append({"role": "user", "content": user_blocks or text_str})
                elif role == "user" and ant_msgs and ant_msgs[-1]["role"] == "user":
                    prev_c = ant_msgs[-1]["content"]
                    if isinstance(prev_c, list):
                        prev_c.append({"type": "text", "text": text_str})
                    else:
                        ant_msgs[-1]["content"] = f"{prev_c}\n\n{text_str}".strip()
                elif role == "assistant" and ant_msgs and ant_msgs[-1]["role"] == "assistant":
                    prev_c = ant_msgs[-1]["content"]
                    if isinstance(prev_c, list):
                        if text_str:
                            prev_c.append({"type": "text", "text": text_str})
                    else:
                        ant_msgs[-1]["content"] = f"{prev_c}\n\n{text_str}".strip() or "(continue)"
                else:
                    ant_msgs.append({"role": role, "content": text_str or ("(continue)" if role == "assistant" else "")})

        # Explicit Anthropic Prompt Caching breakpoints (system + trailing tool + historical checkpoint)
        if len(ant_msgs) >= 2:
            ckpt = ant_msgs[-2]
            cval = ckpt.get("content")
            if isinstance(cval, list) and cval:
                if isinstance(cval[-1], dict):
                    cval[-1] = {**cval[-1], "cache_control": {"type": "ephemeral"}}
            elif isinstance(cval, str) and cval:
                ckpt["content"] = [
                    {"type": "text", "text": cval, "cache_control": {"type": "ephemeral"}}
                ]

        body: dict[str, Any] = {
            "model": self.config.model,
            "system": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": ant_msgs,
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
        }
        if tools:
            ant_tools: list[dict[str, Any]] = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t["parameters"],
                }
                for t in tools
            ]
            ant_tools[-1]["cache_control"] = {"type": "ephemeral"}
            body["tools"] = ant_tools
        try:
            async with self._client() as client:
                resp = await client.post(url, headers=headers, json=body)
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            if resp.status_code >= 400:
                return LLMResponse(
                    latency_ms=elapsed,
                    raw_error=f"Anthropic 接口错误 HTTP {resp.status_code}: {resp.text[:360]}",
                )
            data = resp.json()
            text_parts: list[str] = []
            think_parts: list[str] = []
            tcalls: list[LLMToolCall] = []
            for blk in data.get("content") or []:
                btype = blk.get("type")
                if btype == "text":
                    text_parts.append(str(blk.get("text") or ""))
                elif btype == "thinking":
                    think_parts.append(str(blk.get("thinking") or ""))
                elif btype == "tool_use":
                    tcalls.append(
                        LLMToolCall(
                            id=str(blk.get("id") or _new_call_id()),
                            name=str(blk.get("name") or ""),
                            arguments=blk.get("input") or {},
                        )
                    )
            content_out = "\n".join(text_parts).strip()
            think_out = "\n".join(think_parts).strip()
            if on_delta:
                if think_out:
                    await on_delta("thinking_delta", think_out)
                if content_out:
                    await on_delta("content_delta", content_out)
            return LLMResponse(
                content=content_out,
                thinking=think_out,
                tool_calls=tcalls,
                finish_reason=str(data.get("stop_reason") or "end_turn"),
                usage=self._finalize_usage(
                    data.get("usage") or {}, system_prompt, messages, content_out, think_out
                ),
                latency_ms=elapsed,
            )
        except Exception as exc:
            return LLMResponse(
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                raw_error=f"请求 Anthropic 大脑失败: {exc}",
            )

    async def _complete_gemini(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        reasoning_effort: str = "medium",
        on_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        t0 = time.perf_counter()
        base = self.config.base_url.rstrip("/")
        key = self.config.resolved_api_key()
        url = f"{base}/models/{self.config.model}:generateContent"
        headers = {"Content-Type": "application/json"}
        if key:
            headers["x-goog-api-key"] = key

        contents: list[dict[str, Any]] = []

        def _append_gemini(g_role: str, new_parts: list[dict[str, Any]]) -> None:
            if contents and contents[-1]["role"] == g_role:
                contents[-1]["parts"].extend(new_parts)
            else:
                contents.append({"role": g_role, "parts": list(new_parts)})

        for m in messages:
            role = m["role"]
            if role == "assistant" and m.get("tool_calls"):
                parts: list[dict[str, Any]] = []
                if m.get("content"):
                    parts.append({"text": m["content"]})
                for tc in m["tool_calls"]:
                    parts.append({"functionCall": {"name": tc["name"], "args": tc.get("arguments", {})}})
                _append_gemini("model", parts)
            elif role == "tool":
                _append_gemini(
                    "user",
                    [
                        {
                            "functionResponse": {
                                "name": m.get("name", "tool"),
                                "response": {"result": m["content"]},
                            }
                        }
                    ],
                )
            else:
                g_role = "model" if role == "assistant" else "user"
                user_parts: list[dict[str, Any]] = []
                if role == "user":
                    for img in m.get("images") or []:
                        du = str(img.get("data_url") or "")
                        if ";base64," in du:
                            header, b64_data = du.split(";base64,", 1)
                            mime = header.replace("data:", "") or str(img.get("mime_type") or "image/png")
                            user_parts.append({"inlineData": {"mimeType": mime, "data": b64_data}})
                user_parts.append({"text": m.get("content") or ""})
                _append_gemini(g_role, user_parts)

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {
                "temperature": self.config.temperature,
                "maxOutputTokens": self.config.max_tokens,
            },
        }
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": _sanitize_gemini_schema(t["parameters"]),
                        }
                        for t in tools
                    ]
                }
            ]
        try:
            async with self._client() as client:
                resp = await client.post(url, headers=headers, json=body)
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            if resp.status_code >= 400:
                return LLMResponse(
                    latency_ms=elapsed,
                    raw_error=f"Gemini 接口错误 HTTP {resp.status_code}: {resp.text[:360]}",
                )
            data = resp.json()
            cand = (data.get("candidates") or [{}])[0]
            parts_out = (cand.get("content") or {}).get("parts") or []
            texts: list[str] = []
            thinks: list[str] = []
            tcalls: list[LLMToolCall] = []
            for p in parts_out:
                if "text" in p:
                    if p.get("thought"):
                        thinks.append(str(p["text"]))
                    else:
                        texts.append(str(p["text"]))
                elif "functionCall" in p:
                    fc = p["functionCall"]
                    tcalls.append(
                        LLMToolCall(
                            id=_new_call_id(),
                            name=str(fc.get("name") or ""),
                            arguments=fc.get("args") or {},
                        )
                    )
            content_out = "\n".join(texts).strip()
            think_out = "\n".join(thinks).strip()
            if on_delta:
                if think_out:
                    await on_delta("thinking_delta", think_out)
                if content_out:
                    await on_delta("content_delta", content_out)
            um = data.get("usageMetadata") or {}
            raw_u = {
                "prompt_tokens": int(um.get("promptTokenCount") or 0),
                "completion_tokens": int(um.get("candidatesTokenCount") or 0),
                "total_tokens": int(um.get("totalTokenCount") or 0),
                "prompt_cache_hit_tokens": int(um.get("cachedContentTokenCount") or 0),
            }
            return LLMResponse(
                content=content_out,
                thinking=think_out,
                tool_calls=tcalls,
                finish_reason=str(cand.get("finishReason") or "STOP"),
                usage=self._finalize_usage(raw_u, system_prompt, messages, content_out, think_out),
                latency_ms=elapsed,
            )
        except Exception as exc:
            return LLMResponse(
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                raw_error=f"请求 Gemini 大脑失败: {exc}",
            )
