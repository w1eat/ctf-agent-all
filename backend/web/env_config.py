"""UI-managed solver credentials, budgets, and runtime environment injection (replaces manual .env editing)."""

from __future__ import annotations

import os
import re
from typing import Any

from pydantic import BaseModel, Field

from backend.config import Settings
from backend.web.llm_brain import BrainConfig, load_brain_config
from backend.web.store import WebUIStore

SOLVER_ENV_KEY = "solver_env_config"
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

SECRET_FIELDS: tuple[str, ...] = (
    "api_key",
    "deepseek_api_key",
    "openai_api_key",
    "anthropic_api_key",
    "gemini_api_key",
    "azure_openai_api_key",
    "aws_bearer_token",
    "opencode_zen_api_key",
    "ctfd_token",
    "ctfd_pass",
)


def _mask_secret(value: str) -> str:
    v = value.strip()
    if len(v) >= 10:
        return f"{v[:4]}••••{v[-4:]}"
    if v:
        return "••••"
    return ""


class SolverEnvConfig(BaseModel):
    """Complete UI-managed configuration superseding manual `.env` editing."""

    # Auto-inherit UI Brain API key / endpoint into ctf-solve subprocesses
    inherit_brain_credentials: bool = True

    # Generic OpenAI-compatible solver override
    model_name: str = ""
    base_url: str = ""
    api_key: str = ""

    # Provider API keys
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    aws_region: str = "us-east-1"
    aws_bearer_token: str = ""
    opencode_zen_api_key: str = ""

    # CTFd & Browser platform
    platform_url: str = ""
    ctfd_url: str = "http://localhost:8000"
    ctfd_user: str = "admin"
    ctfd_pass: str = ""
    ctfd_token: str = ""
    browser_profile_dir: str = ".runtime/playwright-profile"
    playwright_browser: str = "chrome"
    playwright_headless: bool = False
    playwright_executable_path: str = ""

    # Sandbox & Infrastructure
    sandbox_image: str = "ctf-sandbox"
    container_memory_limit: str = "16g"
    max_concurrent_challenges: int = Field(default=10, ge=1, le=64)
    max_running_containers: int = Field(default=0, ge=0, le=128)
    max_attempts_per_challenge: int = Field(default=5, ge=1, le=30)
    preparation_concurrency: int = Field(default=4, ge=1, le=32)

    # Budgets, Timeouts & Verification
    solver_max_cost_usd: float = Field(default=15.0, ge=0.0, le=1000.0)
    solver_max_tool_steps_per_attempt: int = Field(default=160, ge=10, le=1000)
    solver_attempt_timeout_seconds: int = Field(default=1800, ge=60, le=14400)
    flag_verification_quorum: int = Field(default=2, ge=1, le=10)
    coordinator_model: str = ""
    coordinator_full_access: bool = False

    # Writeups & Knowledge
    writeup_model_spec: str = ""
    writeup_timeout_seconds: int = Field(default=180, ge=30, le=1200)
    writeup_replay_timeout_seconds: int = Field(default=120, ge=30, le=1200)
    knowledge_enabled: bool = True
    external_knowledge_enabled: bool = True

    # Generic user-defined KEY=VALUE environment variables injected into run_shell & ctf-solve
    custom_env_vars: dict[str, str] = Field(default_factory=dict)

    def masked_view(self, *, base_settings: Settings | None = None) -> dict[str, Any]:
        """Return safe JSON view for frontend; secrets are masked, never returned verbatim."""
        data = self.model_dump()
        env_fallback = base_settings
        if env_fallback is None:
            try:
                env_fallback = Settings()
            except Exception:
                env_fallback = None

        masked_secrets: dict[str, dict[str, Any]] = {}
        for field in SECRET_FIELDS:
            saved_val = str(data.pop(field, "") or "").strip()
            env_val = str(getattr(env_fallback, field, "") or "").strip() if env_fallback else ""
            # Settings.ctfd_pass defaults to "admin" even when no .env/CTFD_PASS is configured
            if field == "ctfd_pass" and env_val == "admin" and not os.environ.get("CTFD_PASS"):
                env_val = ""
            effective = saved_val or env_val
            masked_secrets[field] = {
                "configured": bool(effective),
                "masked": _mask_secret(effective),
                "source": "ui" if saved_val else ("env" if env_val else "none"),
            }
        data["secrets"] = masked_secrets
        raw_custom = data.pop("custom_env_vars", {}) or {}
        data["custom_env_vars"] = [
            {
                "key": k,
                "masked": _mask_secret(str(v)),
                "length": len(str(v)),
            }
            for k, v in sorted(raw_custom.items())
        ]
        return data


def _seed_non_secret_defaults() -> SolverEnvConfig:
    """Seed non-secret defaults from existing Settings if present (never imports raw secrets into DB)."""
    try:
        s = Settings()
    except Exception:
        return SolverEnvConfig()
    return SolverEnvConfig(
        model_name=s.model_name,
        base_url=s.base_url,
        deepseek_base_url=s.deepseek_base_url or "https://api.deepseek.com",
        azure_openai_endpoint=s.azure_openai_endpoint,
        aws_region=s.aws_region or "us-east-1",
        platform_url=s.platform_url,
        ctfd_url=s.ctfd_url or "http://localhost:8000",
        ctfd_user=s.ctfd_user or "admin",
        browser_profile_dir=s.browser_profile_dir or ".runtime/playwright-profile",
        playwright_browser=s.playwright_browser or "chrome",
        playwright_headless=bool(s.playwright_headless),
        playwright_executable_path=s.playwright_executable_path,
        sandbox_image=s.sandbox_image or "ctf-sandbox",
        container_memory_limit=s.container_memory_limit or "16g",
        max_concurrent_challenges=s.max_concurrent_challenges,
        max_running_containers=s.max_running_containers,
        max_attempts_per_challenge=s.max_attempts_per_challenge,
        preparation_concurrency=s.preparation_concurrency,
        solver_max_cost_usd=s.solver_max_cost_usd,
        solver_max_tool_steps_per_attempt=s.solver_max_tool_steps_per_attempt,
        solver_attempt_timeout_seconds=s.solver_attempt_timeout_seconds,
        flag_verification_quorum=s.flag_verification_quorum,
        coordinator_full_access=bool(s.coordinator_full_access),
        writeup_model_spec=s.writeup_model_spec,
        writeup_timeout_seconds=s.writeup_timeout_seconds,
        writeup_replay_timeout_seconds=s.writeup_replay_timeout_seconds,
        knowledge_enabled=bool(s.knowledge_enabled),
        external_knowledge_enabled=bool(s.external_knowledge_enabled),
    )


def load_solver_env_config(store: WebUIStore) -> SolverEnvConfig:
    raw = store.get_setting(SOLVER_ENV_KEY)
    if raw:
        try:
            return SolverEnvConfig.model_validate(raw)
        except Exception:
            pass
    return _seed_non_secret_defaults()


def save_solver_env_config(store: WebUIStore, patch: dict[str, Any]) -> SolverEnvConfig:
    current = load_solver_env_config(store).model_dump()
    custom_map: dict[str, str] = dict(current.get("custom_env_vars") or {})
    for k, v in patch.items():
        if k == "custom_env_upsert" and isinstance(v, dict):
            for ek, ev in v.items():
                key_s = str(ek).strip()
                val_s = str(ev).strip()
                if not key_s or not _ENV_KEY_RE.fullmatch(key_s):
                    raise ValueError(f"非法环境变量名: {ek!r}（仅允许字母、数字、下划线且不能以数字开头）")
                if val_s:
                    custom_map[key_s] = val_s
            continue
        if k == "custom_env_delete" and isinstance(v, list):
            for ek in v:
                custom_map.pop(str(ek).strip(), None)
            continue
        if k == "custom_env_vars":
            # Never overwrite raw secret map with frontend masked list
            continue
        if k.startswith("clear_"):
            target = k[len("clear_") :]
            if target in SECRET_FIELDS and v:
                current[target] = ""
            continue
        if k in SECRET_FIELDS:
            s_val = str(v).strip() if v is not None else ""
            if s_val and "••••" not in s_val:
                current[k] = s_val
        elif k in current and v is not None:
            current[k] = v
    current["custom_env_vars"] = custom_map
    cfg = SolverEnvConfig.model_validate(current)
    store.set_setting(SOLVER_ENV_KEY, cfg.model_dump())
    return cfg


def build_subprocess_env(
    store: WebUIStore,
    *,
    brain_cfg: BrainConfig | None = None,
    extra_overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct complete environment dict for ctf-solve / backfill / sandbox subprocesses from UI state."""
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    cfg = load_solver_env_config(store)
    brain = brain_cfg or load_brain_config(store)

    # 1. Auto-inherit UI Brain credentials so users who only configured the Brain Modal can solve immediately
    brain_set_ds_base = False
    if cfg.inherit_brain_credentials and brain.is_configured():
        bkey = brain.resolved_api_key()
        bbase = brain.base_url.rstrip("/")
        if brain.provider == "deepseek":
            if bkey and not cfg.deepseek_api_key:
                env["DEEPSEEK_API_KEY"] = bkey
            if bbase:
                ds_base = bbase[:-3] if bbase.endswith("/v1") else bbase
                env["DEEPSEEK_BASE_URL"] = ds_base
                brain_set_ds_base = True
            if brain.model and not cfg.model_name:
                env["MODEL_NAME"] = f"deepseek/{brain.model}" if "/" not in brain.model else brain.model
        elif brain.protocol == "anthropic":
            if bkey and not cfg.anthropic_api_key:
                env["ANTHROPIC_API_KEY"] = bkey
            if brain.model and not cfg.model_name:
                env["MODEL_NAME"] = f"anthropic/{brain.model}" if "/" not in brain.model else brain.model
        elif brain.protocol == "gemini":
            if bkey and not cfg.gemini_api_key:
                env["GEMINI_API_KEY"] = bkey
            if brain.model and not cfg.model_name:
                env["MODEL_NAME"] = f"google/{brain.model}" if "/" not in brain.model else brain.model
        else:
            if bkey and not cfg.openai_api_key:
                env["OPENAI_API_KEY"] = bkey
            if bkey and not cfg.api_key:
                env["API_KEY"] = bkey
            if bbase and not cfg.base_url:
                env["BASE_URL"] = bbase
            if brain.model and not cfg.model_name:
                env["MODEL_NAME"] = brain.model

    # 2. Apply explicit UI SolverEnvConfig fields (non-empty strings override .env cleanly)
    direct_str_map: dict[str, str] = {
        "MODEL_NAME": cfg.model_name,
        "BASE_URL": cfg.base_url,
        "API_KEY": cfg.api_key,
        "DEEPSEEK_API_KEY": cfg.deepseek_api_key,
        "DEEPSEEK_BASE_URL": (
            ""
            if (brain_set_ds_base and cfg.deepseek_base_url.rstrip("/") == "https://api.deepseek.com")
            else cfg.deepseek_base_url
        ),
        "OPENAI_API_KEY": cfg.openai_api_key,
        "ANTHROPIC_API_KEY": cfg.anthropic_api_key,
        "GEMINI_API_KEY": cfg.gemini_api_key,
        "AZURE_OPENAI_ENDPOINT": cfg.azure_openai_endpoint,
        "AZURE_OPENAI_API_KEY": cfg.azure_openai_api_key,
        "AWS_REGION": cfg.aws_region,
        "AWS_BEARER_TOKEN": cfg.aws_bearer_token,
        "OPENCODE_ZEN_API_KEY": cfg.opencode_zen_api_key,
        "PLATFORM_URL": cfg.platform_url,
        "CTFD_URL": cfg.ctfd_url,
        "CTFD_USER": cfg.ctfd_user,
        "CTFD_PASS": cfg.ctfd_pass,
        "CTFD_TOKEN": cfg.ctfd_token,
        "BROWSER_PROFILE_DIR": cfg.browser_profile_dir,
        "PLAYWRIGHT_BROWSER": cfg.playwright_browser,
        "PLAYWRIGHT_EXECUTABLE_PATH": cfg.playwright_executable_path,
        "SANDBOX_IMAGE": cfg.sandbox_image,
        "CONTAINER_MEMORY_LIMIT": cfg.container_memory_limit,
        "WRITEUP_MODEL_SPEC": cfg.writeup_model_spec,
    }
    for env_key, val in direct_str_map.items():
        if str(val).strip():
            env[env_key] = str(val).strip()

    # 3. Numeric & boolean knobs always synced from UI
    env["PYDANTIC_AI_NO_BANNER"] = "1"
    env["PLAYWRIGHT_HEADLESS"] = "true" if cfg.playwright_headless else "false"
    env["MAX_CONCURRENT_CHALLENGES"] = str(cfg.max_concurrent_challenges)
    env["MAX_RUNNING_CONTAINERS"] = str(cfg.max_running_containers)
    env["MAX_ATTEMPTS_PER_CHALLENGE"] = str(cfg.max_attempts_per_challenge)
    env["PREPARATION_CONCURRENCY"] = str(cfg.preparation_concurrency)
    env["SOLVER_MAX_COST_USD"] = str(cfg.solver_max_cost_usd)
    env["SOLVER_MAX_TOOL_STEPS_PER_ATTEMPT"] = str(cfg.solver_max_tool_steps_per_attempt)
    env["SOLVER_ATTEMPT_TIMEOUT_SECONDS"] = str(cfg.solver_attempt_timeout_seconds)
    env["FLAG_VERIFICATION_QUORUM"] = str(cfg.flag_verification_quorum)
    env["COORDINATOR_FULL_ACCESS"] = "true" if cfg.coordinator_full_access else "false"
    env["WRITEUP_TIMEOUT_SECONDS"] = str(cfg.writeup_timeout_seconds)
    env["WRITEUP_REPLAY_TIMEOUT_SECONDS"] = str(cfg.writeup_replay_timeout_seconds)
    env["KNOWLEDGE_ENABLED"] = "true" if cfg.knowledge_enabled else "false"
    env["EXTERNAL_KNOWLEDGE_ENABLED"] = "true" if cfg.external_knowledge_enabled else "false"

    # 4. Generic user-defined custom environment variables (KEY=VALUE)
    for ck, cv in (cfg.custom_env_vars or {}).items():
        if _ENV_KEY_RE.fullmatch(str(ck)) and str(cv).strip():
            env[str(ck)] = str(cv).strip()

    if extra_overrides:
        for k, v in extra_overrides.items():
            if v is not None:
                env[k] = str(v)

    return env
