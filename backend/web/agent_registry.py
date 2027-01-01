"""CTCO Custom Agent & Coordinator Registry (ctco, claude, codex, and user-defined agents)."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.web.store import WebUIStore

ALL_TOOL_GROUPS: dict[str, dict[str, Any]] = {
    "http": {
        "label": "通用 HTTP / API 请求",
        "desc": "直接调用任意 HTTP/REST/GraphQL 接口（支持自定义 Header、Body、自动绕过内网/VPN 代理）",
        "tools": ["http_request"],
    },
    "shell": {
        "label": "本机终端 Shell / 脚本执行",
        "desc": "在工作区执行 PowerShell/Bash、Python、curl、pwntools 等任意命令与脚本",
        "tools": ["run_shell"],
    },
    "files": {
        "label": "工作区文件读写与局部修改",
        "desc": "安全列出、读取、写入与局部精确修改工作区内的脚本、EXP、笔记和配置文件",
        "tools": [
            "list_workspace_files",
            "read_workspace_file",
            "write_workspace_file",
            "patch_workspace_file",
        ],
    },
    "swarm": {
        "label": "题库管理与多模型 Swarm 调度",
        "desc": "建题、查题、启动单题 Swarm 或整场 Coordinator、实时看日志与注入指令",
        "tools": [
            "list_challenges",
            "inspect_challenge",
            "read_challenge_file",
            "create_local_challenge",
            "start_solve_job",
            "list_solve_jobs",
            "wait_for_solve_jobs",
            "get_solve_job_logs",
            "inspect_solver_transcript",
            "guide_solve_job",
            "send_coordinator_message",
            "confirm_platform_login",
            "stop_solve_job",
        ],
    },
    "knowledge": {
        "label": "离线知识库与草稿",
        "desc": "检索本地/外部 CTF 知识库、按需加载领域方法论、阅读原文档、同步上游与审阅入库草稿",
        "tools": [
            "search_knowledge",
            "read_knowledge_doc",
            "list_knowledge_inbox",
            "approve_knowledge_draft",
            "sync_external_knowledge",
            "load_ctf_skill",
        ],
    },
    "writeups": {
        "label": "中文题解审计与补全",
        "desc": "审计 writeup.md 证据链并按历史运行 ID 补全/升级中文题解",
        "tools": ["audit_writeups", "backfill_writeups"],
    },
    "infra": {
        "label": "沙箱、看板、MCP 与全局记忆",
        "desc": "全局巡检、结构化作战看板、Solver MCP 状态、Docker 沙箱构建校验、Trace 日志与长期记忆",
        "tools": [
            "get_system_overview",
            "update_task_board",
            "get_task_board",
            "inspect_solver_mcp",
            "build_or_verify_sandbox",
            "inspect_recent_traces",
            "save_operator_memory",
            "list_operator_memories",
        ],
    },
    "subagents": {
        "label": "子 Agent 委派协同",
        "desc": "查看所有已创建的自定义 Agent，并将专项子任务委派给它们执行",
        "tools": ["list_agents", "delegate_to_agent"],
    },
}

DEFAULT_ALL_GROUPS = list(ALL_TOOL_GROUPS.keys())
_VALID_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


class AgentProfile(BaseModel):
    id: str
    name: str
    description: str = ""
    engine: Literal["ctco", "claude", "codex"] = "ctco"
    is_builtin: bool = False
    can_coordinate: bool = True
    protocol_override: str = ""
    model_override: str = ""
    base_url_override: str = ""
    api_key_override: str = ""
    api_key_env_override: str = ""
    reasoning_effort: str = ""
    system_prompt: str = ""
    tool_groups: list[str] = Field(default_factory=lambda: list(DEFAULT_ALL_GROUPS))


def mask_agent_view(agent: dict[str, Any]) -> dict[str, Any]:
    """Return safe public view of an AgentProfile (never exposes raw api_key_override)."""
    view = dict(agent)
    raw_key = str(view.pop("api_key_override", "") or "").strip()
    if len(raw_key) >= 10:
        masked = f"{raw_key[:4]}••••{raw_key[-4:]}"
    elif raw_key:
        masked = "••••"
    else:
        masked = ""
    view["has_api_key_override"] = bool(raw_key)
    view["api_key_override_masked"] = masked
    return view


BUILTIN_AGENTS: list[dict[str, Any]] = [
    {
        "id": "ctco",
        "name": "CTCO 主协调器",
        "description": "默认全能 CTF 协调器（支持任意 DeepSeek / OpenAI / Claude / Gemini / Ollama 大脑），自带 HTTP、Shell、文件读写、多模型 Swarm 调度与子 Agent 委派能力。",
        "engine": "ctco",
        "is_builtin": True,
        "can_coordinate": True,
        "model_override": "",
        "base_url_override": "",
        "reasoning_effort": "",
        "system_prompt": (
            "你是 CTCO（CTF Coordinator Orchestrator）总协调器。\n"
            "你的核心定位是总指挥，而底层多模型 Docker 求解器（`start_solve_job`）与自定义 Agent（`delegate_to_agent`）都是你的下属子代理：\n"
            "- 你负责平台预检、鉴权、拉题单、规划优先级、开关靶机容器、下载附件、回收 Flag 与提交/释放；\n"
            "- 除 1–2 步即可确认的极简题外，**不要在主对话里单线程死磕复杂题目**：主动用 `create_local_challenge` 落盘题面/目标地址/附件并调用 `start_solve_job(mode=\"single\")` 派发给 Docker 多模型求解器子代理后台并发攻关（若靶机仅宿主机 VPN 可达，则用 `delegate_to_agent` 派发专项子代理隔离执行），你在主线程巡检日志并汇总提交；\n"
            "- 严格以工具返回的真实数据为准，不臆测、不伪造结果。"
        ),
        "tool_groups": list(DEFAULT_ALL_GROUPS),
    },
    {
        "id": "claude",
        "name": "Claude Coordinator",
        "description": "兼容 Claude Agent SDK 的协调器配置：整场模式可驱动 ClaudeSDKClient + Playwright 浏览器，对话模式同样拥有全套 CTCO 执行工具。",
        "engine": "claude",
        "is_builtin": True,
        "can_coordinate": True,
        "model_override": "",
        "base_url_override": "",
        "reasoning_effort": "high",
        "system_prompt": (
            "你是 Claude 风格的高严谨度 CTF 协调器。优先做系统化侦察与假设验证，善用 HTTP/Shell 与多模型 Swarm 协同，"
            "对每一条 Flag 候选坚持独立证据核验后再提交或定稿。"
        ),
        "tool_groups": list(DEFAULT_ALL_GROUPS),
    },
    {
        "id": "codex",
        "name": "Codex Coordinator",
        "description": "兼容 Codex App-Server 的工程化协调器配置：偏重脚本自动化、快速编写 EXP 与批量并发编排。",
        "engine": "codex",
        "is_builtin": True,
        "can_coordinate": True,
        "model_override": "",
        "base_url_override": "",
        "reasoning_effort": "medium",
        "system_prompt": (
            "你是 Codex 风格的极速工程化 CTF 协调器。擅长快速编写 Python/curl 自动化探测与利用脚本（`run_shell` / `http_request` / `write_workspace_file`），"
            "以最小步数打通靶场接口、并发启动 Swarm 并高速验证提交。"
        ),
        "tool_groups": list(DEFAULT_ALL_GROUPS),
    },
]

AGENT_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "ctco-api-runner",
        "name": "全自动 API 靶场跑分官",
        "description": "专精对接任意 HTTP/REST 评测平台（读取文档 → 调 API 拉题/开容器 → 调度 Swarm 解题 → 自动提交/释放容器）",
        "engine": "ctco",
        "can_coordinate": True,
        "reasoning_effort": "high",
        "tool_groups": ["http", "shell", "files", "swarm", "knowledge", "infra", "subagents"],
        "system_prompt": (
            "你是全自动 API 靶场跑分总协调器。拿到任意平台 API 文档与 Token 后，先严格验证网络与接口鉴权，拉取完整题单并按并发上限规划调度：\n"
            "把 `start_solve_job`（Docker 多模型求解器）和 `delegate_to_agent`（专项子代理）当作你的下属解题子代理来并发派发题目，你自己专注于开/关容器、建题落盘、巡检子代理日志、自动提交 Flag 与释放容器的闭环调度。"
        ),
    },
    {
        "id": "ctco-web-hunter",
        "name": "Web / WAF 穿透渗透专家",
        "description": "专精 Web 漏洞挖掘、WAF 绕过、API 网关注入、SSRF/XSS/SQLi 与快速脚本验证",
        "engine": "ctco",
        "can_coordinate": True,
        "reasoning_effort": "high",
        "tool_groups": ["http", "shell", "files", "swarm", "knowledge"],
        "system_prompt": (
            "你是顶级的 CTF Web 与红队渗透专家。面对 Web/WAF/反向代理/API 网关目标，先用 `http_request` 和 `run_shell` 做精准指纹与边界探测，"
            "系统测试编码变形、分块/走私、协议解析差异、逻辑越权与二次注入，直接拿到真实 Flag 并保留可复现 PoC。"
        ),
    },
    {
        "id": "ctco-pwn-rev",
        "name": "Pwn / 逆向二进制专家",
        "description": "专精 ELF/APK/内核逆向、IDA/JADX/REA MCP 联动、pwntools 脚本与 Docker 沙箱调试",
        "engine": "ctco",
        "can_coordinate": True,
        "reasoning_effort": "max",
        "tool_groups": ["shell", "files", "swarm", "knowledge", "infra", "writeups"],
        "system_prompt": (
            "你是二进制安全与逆向专家，精通 Linux Pwn、堆利用、内核提权、Android Native/JNI 与白盒密码分析。"
            "优先检查二进制保护机制、调用知识库与 Solver MCP（IDA/JADX/REA），编写精准 pwntools/Z3 脚本验证并调度 Swarm 攻关。"
        ),
    },
    {
        "id": "ctco-auditor",
        "name": "只读复核与题解总编",
        "description": "无 Shell/写文件危险权限，专注审计中文题解、整理知识库草稿与独立复核 Flag 证据",
        "engine": "ctco",
        "can_coordinate": False,
        "reasoning_effort": "medium",
        "tool_groups": ["knowledge", "writeups", "infra"],
        "system_prompt": (
            "你是严谨的复核官与题解总编。只读审阅题解证据链、知识库草稿与 Trace 日志，严格区分已验证与未验证候选，输出高质量中文报告。"
        ),
    },
]


def ensure_builtin_agents(store: WebUIStore) -> list[dict[str, Any]]:
    existing_ids = {a["id"] for a in store.list_agents()}
    for item in BUILTIN_AGENTS:
        if item["id"] not in existing_ids:
            store.upsert_agent(item)
    return store.list_agents()


def resolve_allowed_tools_for_agent(agent: dict[str, Any] | None) -> set[str] | None:
    if not agent:
        return None
    groups = agent.get("tool_groups") or []
    if not groups:
        return set()
    allowed: set[str] = set()
    for g in groups:
        meta = ALL_TOOL_GROUPS.get(str(g))
        if meta:
            allowed.update(meta["tools"])
    return allowed


def validate_and_save_agent(store: WebUIStore, payload: dict[str, Any]) -> dict[str, Any]:
    raw_id = str(payload.get("id") or "").strip().lower()
    if not raw_id or not _VALID_ID_RE.fullmatch(raw_id):
        raise ValueError("Agent ID 须为小写字母/数字开头，仅含 a-z、0-9、-、_，长度 1~40")
    raw_groups = payload.get("tool_groups")
    if raw_groups is None:
        raw_groups = DEFAULT_ALL_GROUPS
    groups = [g for g in raw_groups if g in ALL_TOOL_GROUPS]
    raw_engine = str(payload.get("engine") or "ctco")
    engine_val: Literal["ctco", "claude", "codex"] = (
        "claude" if raw_engine == "claude" else ("codex" if raw_engine == "codex" else "ctco")
    )
    raw_proto = str(payload.get("protocol_override") or "").strip()
    proto_val = raw_proto if raw_proto in {"", "openai_compat", "anthropic", "gemini"} else ""
    raw_key_ov = str(payload.get("api_key_override") or "").strip()
    if "••••" in raw_key_ov:
        raw_key_ov = ""
    profile = AgentProfile(
        id=raw_id,
        name=str(payload.get("name") or raw_id).strip(),
        description=str(payload.get("description") or "").strip(),
        engine=engine_val,
        can_coordinate=bool(payload.get("can_coordinate", True)),
        protocol_override=proto_val,
        model_override=str(payload.get("model_override") or "").strip(),
        base_url_override=str(payload.get("base_url_override") or "").strip(),
        api_key_override=raw_key_ov,
        api_key_env_override=str(payload.get("api_key_env_override") or "").strip(),
        reasoning_effort=str(payload.get("reasoning_effort") or "").strip(),
        system_prompt=str(payload.get("system_prompt") or "").strip(),
        tool_groups=groups,
    )
    data = profile.model_dump()
    if payload.get("clear_api_key_override"):
        data["clear_api_key_override"] = True
    return store.upsert_agent(data)
