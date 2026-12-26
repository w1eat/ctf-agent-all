"""Harness runtime settings for the CTF-Agent conversational operator."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.config import Settings
from backend.models import DEFAULT_MODELS
from backend.web.store import WebUIStore

RUNTIME_SETTINGS_KEY = "ctf_agent_runtime_settings"

ReasoningEffort = Literal["off", "low", "medium", "high", "max"]
AgentMode = Literal["auto", "swarm_race", "plan", "standard", "expert", "team", "parallel"]
ExpertDomain = Literal["all", "pwn", "web", "reverse", "crypto", "misc", "ai_security"]
ApprovalPolicy = Literal["auto_safe", "confirm_launch", "ask_all", "readonly"]

CANONICAL_MODE_MAP: dict[str, str] = {
    "auto": "auto",
    "standard": "auto",
    "expert": "auto",
    "team": "auto",
    "swarm_race": "swarm_race",
    "parallel": "swarm_race",
    "plan": "plan",
}

COLLABORATION_MODES: list[dict[str, str]] = [
    {
        "id": "auto",
        "title": "自主指挥官模式（默认主战）",
        "short": "自主指挥官",
        "desc": "CTCO 总协调器全权统筹整场赛事：多题并发派发 Docker UnifiedSolver、事件驱动监听、收到卡点/跑偏预警时实时 `guide_solve_job` 纠偏；若某题长时未解，自动触发【规划审阅 + 难题多路攻坚】升级闭环。",
    },
    {
        "id": "swarm_race",
        "title": "难题多路攻坚模式（Swarm Race）",
        "short": "难题多路攻坚",
        "desc": "针对单道高难/卡壳题，先快速做【规划审阅】梳理攻击面，再同时派发 2~3 个不同模型或切入点的 Solver 协同竞速（共享线索），首家验证 Flag 立即止损释放资源。",
    },
    {
        "id": "plan",
        "title": "规划审阅模式（Plan & Review）",
        "short": "规划审阅",
        "desc": "仅执行只读分析、查离线知识库与日志复盘，输出结构化攻击面清单与多路攻坚计划；绝不启动攻击、不修改文件、不提交 Flag，待你审阅拍板后再转入实战。",
    },
]

EFFORT_PRESETS: dict[str, dict[str, Any]] = {
    "off": {
        "label": "Off · 极速",
        "directive": "【思考深度: OFF】极速直答，仅调用最直接必要的工具完成操作并精炼反馈。",
    },
    "low": {
        "label": "Low · 低",
        "directive": "【思考深度: LOW】快速定位题目或状态，高效完成操作并返回结构化结果。",
    },
    "medium": {
        "label": "Medium · 中",
        "directive": "【思考深度: MEDIUM】先检查题目包、历史进度与知识库，再合理编排求解、复验或题解操作。",
    },
    "high": {
        "label": "High · 高",
        "directive": "【思考深度: HIGH】深入研判题面、附件、历史日志与知识库技巧，给出多模型策略与风险核查。",
    },
    "max": {
        "label": "Max · 极限",
        "directive": "【思考深度: MAX】全局深度研判：交叉核对题库状态、历史 trace、知识库方法、MCP 逆向工具与题解证据，形成完整作战闭环。",
    },
}

EXPERT_DOMAIN_PROMPTS: dict[str, str] = {
    "all": "全栈 CTF 队长视角：覆盖 Pwn / Reverse / Web / Crypto / Misc / AI Security，统筹多模型 Swarm 与 Coordinator 调度。",
    "pwn": "二进制漏洞利用专家视角：聚焦栈/堆利用、内核提权、沙箱逃逸、QEMU/WASM/JS 引擎漏洞、GDB 与 ROP 链编排。",
    "web": "Web 与云安全专家视角：聚焦反序列化、认证绕过、SSRF/SQLi、白盒代码审计、浏览器风控与完整利用链。",
    "reverse": "逆向与移动端专家视角：聚焦 IDA Pro、JADX、Frida、REA MCP 联动、JNI/SO 动态注册、VM/白盒密码还原。",
    "crypto": "密码学专家视角：聚焦格密码 LLL/BKZ、PRNG 状态恢复、哈希长度扩展、曲线/签名缺陷与 Z3/SymPy 自动化求解。",
    "misc": "杂项与取证专家视角：聚焦流量 PCAP 解密、磁盘/NTFS/内存取证、隐写术、编码协议与自动化脚本。",
    "ai_security": "AI 安全与验证码对抗专家视角：聚焦提示词提取、间接注入、Agent 工具链渗透、验证码视觉/轨迹自动化 Skill 构建。",
}


def normalize_solver_model_spec(spec: str, cfg: Any = None) -> str:
    """Normalize bare or mismatched model specs so DeepSeek never crashes on missing generic BASE_URL."""
    raw = spec.strip()
    if not raw:
        return ""
    known = (
        "openai/",
        "deepseek/",
        "google/",
        "anthropic/",
        "bedrock/",
        "azure/",
        "codex/",
        "claude-sdk/",
        "zen/",
    )
    has_base_url = bool(getattr(cfg, "base_url", ""))
    has_ds_key = bool(getattr(cfg, "deepseek_api_key", ""))
    has_openai_key = bool(getattr(cfg, "openai_api_key", "") or getattr(cfg, "api_key", ""))
    if not has_base_url and not has_ds_key:
        try:
            env_settings = Settings()
            has_base_url = bool(env_settings.base_url)
            has_ds_key = bool(env_settings.deepseek_api_key)
            has_openai_key = has_openai_key or bool(env_settings.openai_api_key or env_settings.api_key)
        except Exception:
            pass
    if raw.startswith("openai/"):
        model_id = raw.split("/", 1)[1]
        if not has_base_url and model_id.lower().startswith("deepseek") and (has_ds_key or not has_openai_key):
            return f"deepseek/{model_id}"
        return raw
    if raw.startswith(known):
        return raw
    low = raw.lower()
    if low.startswith("deepseek"):
        return f"deepseek/{raw}"
    if low.startswith("gemini"):
        return f"google/{raw}"
    if low.startswith("claude"):
        if getattr(cfg, "anthropic_api_key", "") or bool(os.environ.get("ANTHROPIC_API_KEY")):
            return f"anthropic/{raw}"
        return f"claude-sdk/{raw}"
    if has_base_url:
        return f"openai/{raw}"
    if has_ds_key:
        return f"deepseek/{raw}"
    return f"openai/{raw}"


def _default_solver_models(store: WebUIStore | None = None) -> list[str]:
    if store is not None:
        try:
            from backend.web.llm_brain import load_brain_config

            brain = load_brain_config(store)
            if brain.is_configured() and brain.model:
                if brain.provider == "deepseek":
                    return [f"deepseek/{brain.model}" if "/" not in brain.model else brain.model]
                if brain.protocol == "anthropic":
                    return [f"anthropic/{brain.model}" if "/" not in brain.model else brain.model]
                if brain.protocol == "gemini":
                    return [f"google/{brain.model}" if "/" not in brain.model else brain.model]
                if brain.provider == "ollama":
                    return [f"ollama/{brain.model}" if "/" not in brain.model else brain.model]
                return [f"openai/{brain.model}" if "/" not in brain.model else brain.model]
        except Exception:
            pass
    try:
        cfg = Settings()
        if cfg.model_name:
            return [normalize_solver_model_spec(cfg.model_name, cfg)]
        if cfg.deepseek_api_key:
            return ["deepseek/deepseek-chat"]
    except Exception:
        pass
    return list(DEFAULT_MODELS[:2])


def _default_mcp_config_path() -> str:
    try:
        cfg = Settings()
        if cfg.solver_mcp_config:
            return cfg.solver_mcp_config
    except Exception:
        pass
    local_cfg = Path("solver-mcp.local.json")
    if local_cfg.is_file():
        return "solver-mcp.local.json"
    return ""


class AgentRuntimeSettings(BaseModel):
    # 1. Reasoning & Harness
    reasoning_effort: ReasoningEffort = "medium"
    show_thinking_trace: bool = True
    plan_before_execute: bool = False
    auto_compaction: bool = True
    context_window_turns: int = Field(default=24, ge=4, le=200)
    custom_instructions: str = ""

    # 2. Execution / Collaboration Mode & Step Budgets
    agent_mode: AgentMode = "auto"
    expert_domain: ExpertDomain = "all"
    auto_escalate_stall_steps: int = Field(default=30, ge=8, le=200)
    auto_escalate_stall_seconds: int = Field(default=240, ge=30, le=3600)
    max_steps_standard: int = Field(default=200, ge=5, le=1000)
    max_steps_team_recon: int = Field(default=10, ge=2, le=100)
    max_steps_team_exploit: int = Field(default=200, ge=5, le=1000)
    max_steps_team_verifier: int = Field(default=20, ge=2, le=100)
    max_steps_parallel: int = Field(default=12, ge=2, le=100)
    max_steps_subagent: int = Field(default=40, ge=3, le=300)
    auto_compact_threshold_pct: int = Field(default=72, ge=40, le=95)

    # 3. Approval & Operation Safety
    approval_policy: ApprovalPolicy = "confirm_launch"
    allow_submit_by_default: bool = False

    # 4. CTF Solver Defaults
    challenges_dir: str = "challenges"
    default_platform: Literal["local", "auto", "ctfd"] = "local"
    default_coordinator: str = "ctco"
    default_models: list[str] = Field(default_factory=_default_solver_models)
    default_solver_mcp_config: str = Field(default_factory=_default_mcp_config_path)
    default_max_challenges: int = Field(default=4, ge=1, le=32)

    # 5. Memory, Multimodal & Inspector
    memory_enabled: bool = True
    enable_image_upload: bool = True
    image_send_to_brain: bool = True
    auto_open_inspector: bool = True
    verbose_inspector: bool = False
    auto_retry_on_error: bool = True
    response_language: Literal["zh", "en", "bilingual"] = "zh"


def canonical_agent_mode(mode: str) -> str:
    return CANONICAL_MODE_MAP.get(str(mode or "auto").strip().lower(), "auto")


def load_runtime_settings(store: WebUIStore) -> AgentRuntimeSettings:
    raw = store.get_setting(RUNTIME_SETTINGS_KEY)
    if raw:
        try:
            data = dict(raw)
            if "agent_mode" in data:
                data["agent_mode"] = canonical_agent_mode(str(data["agent_mode"]))
            return AgentRuntimeSettings.model_validate(data)
        except Exception:
            pass
    return AgentRuntimeSettings(default_models=_default_solver_models(store))


def save_runtime_settings(store: WebUIStore, patch: dict[str, Any]) -> AgentRuntimeSettings:
    current = load_runtime_settings(store).model_dump()
    for k, v in patch.items():
        if k == "agent_mode" and v is not None:
            current["agent_mode"] = canonical_agent_mode(str(v))
        elif k in current and v is not None:
            current[k] = v
    cfg = AgentRuntimeSettings.model_validate(current)
    store.set_setting(RUNTIME_SETTINGS_KEY, cfg.model_dump())
    return cfg


def reset_runtime_settings(store: WebUIStore) -> AgentRuntimeSettings:
    cfg = AgentRuntimeSettings(default_models=_default_solver_models(store))
    store.set_setting(RUNTIME_SETTINGS_KEY, cfg.model_dump())
    return cfg
