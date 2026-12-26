"""Unified Agent Runtime — shared LLM loop, context compaction, spill-to-disk, hooks, and loop guard.

Used by:
- UI conversational coordinator (`backend/web/chat_agent.py`)
- Background CTCO competition coordinator (`backend/agents/ctco_coordinator.py`)
- Unified Docker challenge solver (`backend/agents/unified_solver.py`)
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backend.loop_detect import LOOP_WARNING_MESSAGE, LoopDetector
from backend.web.llm_brain import (
    BrainConfig,
    LLMBrainClient,
    estimate_cost_usd,
    estimate_text_tokens,
    get_context_window,
    load_brain_config,
)
from backend.web.store import WebUIStore, new_id

if TYPE_CHECKING:
    from backend.config import Settings

_SAFE_FILE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_LOOP_VOLATILE_KEYS = frozenset({"duration_ms", "latency_ms", "timestamp", "checked_at", "updated_at"})

COMPACTION_SYSTEM_PROMPT = """你是 CTCO 的结构化上下文压缩引擎。
请将提供的历史对话与工具交互压缩为一份高密度、零遗漏的中文结构化状态卡，严格保留全部精确标识符（URL、IP:PORT、题目名、`run_id`、文件路径、验证线索与有效参数），必须按以下 6 个固定栏目输出：

1. **任务目标与平台规则**：总体目标、目标平台地址、工作约束与环境说明（不编造凭据）。
2. **已完成进度与验证记录**：逐题列出已完成、已验证或已提交的项目与结果。
3. **活跃资源与状态表**：已创建的题目目录、运行中/已结束的任务 `run_id`、靶机地址、关键脚本路径。
4. **关键技术发现与有效参数**：已确认的接口路径、程序逻辑、配置与有效命令特征。
5. **已排除假设与失败尝试**：已证实无效的思路、报错或限制（防止后续重复踩坑）。
6. **下一步最高优先级待办**：紧接当前状态最该立刻执行的 1–3 个动作。
"""


PreToolHook = Callable[
    [str, dict[str, Any]],
    Awaitable[tuple[bool, str | None, dict[str, Any] | None]],
]
PostToolHook = Callable[
    [str, dict[str, Any], Any, str, bool],
    Awaitable[str],
]
PreStopHook = Callable[
    [str, int, list[dict[str, Any]]],
    Awaitable[str | None],
]


@dataclass
class AgentHooks:
    """Deterministic lifecycle hooks for tool execution and stop verification."""

    pre_tool_use: PreToolHook | None = None
    post_tool_use: PostToolHook | None = None
    pre_stop: PreStopHook | None = None


def normalize_result_for_loop_detect(payload: Any) -> Any:
    """Strip volatile timing fields so identical repeated tool outcomes hash identically."""
    if not isinstance(payload, dict):
        return payload
    out: dict[str, Any] = {k: v for k, v in payload.items() if k not in _LOOP_VOLATILE_KEYS}
    raw_res = out.get("result")
    if isinstance(raw_res, dict):
        out["result"] = {k: v for k, v in raw_res.items() if k not in _LOOP_VOLATILE_KEYS}
    return out


def format_tool_output_with_spill(
    obj: Any,
    *,
    spill_dir: Path,
    spill_display_prefix: str = ".runtime/tool_outputs",
    call_id: str = "",
    max_inline_chars: int = 6000,
) -> str:
    """Spill oversized tool outputs to disk instead of losing tail details."""
    raw = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    if len(raw) <= max_inline_chars:
        return raw
    safe_id = _SAFE_FILE_ID_RE.sub("_", call_id or new_id("out"))[:64]
    rel_path = f"{spill_display_prefix.rstrip('/')}/{safe_id}.txt"
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        (spill_dir / f"{safe_id}.txt").write_text(raw, encoding="utf-8")
        spill_note = f"完整原文（共 {len(raw)} 字符）已落盘至 `{rel_path}`，可按需分页读取细节"
    except OSError:
        spill_note = f"共 {len(raw)} 字符，中间已省略"
    head_len = max(1000, int(max_inline_chars * 0.6))
    tail_len = max(600, int(max_inline_chars * 0.25))
    return f"{raw[:head_len]}\n\n... [{spill_note}] ...\n\n{raw[-tail_len:]}"


def sanitize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enforce strict tool_call_id pairing and merge consecutive user messages."""
    cleaned: list[dict[str, Any]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = dict(messages[i])
        msg.pop("_is_compaction", None)
        role = str(msg.get("role") or "")
        if role == "tool":
            i += 1
            continue
        if role == "assistant" and msg.get("tool_calls"):
            tcs = [tc for tc in (msg.get("tool_calls") or []) if isinstance(tc, dict) and tc.get("id")]
            expected_ids = {str(tc["id"]) for tc in tcs}
            j = i + 1
            tool_replies: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            while j < n and messages[j].get("role") == "tool":
                tm = dict(messages[j])
                tm.pop("_is_compaction", None)
                tid = str(tm.get("tool_call_id") or "")
                if tid in expected_ids and tid not in seen_ids:
                    tool_replies.append(tm)
                    seen_ids.add(tid)
                j += 1
            if expected_ids and expected_ids.issubset(seen_ids):
                msg["tool_calls"] = tcs
                cleaned.append(msg)
                cleaned.extend(tool_replies)
            elif str(msg.get("content") or "").strip():
                cleaned.append({"role": "assistant", "content": str(msg["content"]).strip()})
            i = j
            continue
        if role == "user":
            if cleaned and cleaned[-1].get("role") == "user":
                prev = cleaned[-1]
                prev_c = str(prev.get("content") or "").strip()
                cur_c = str(msg.get("content") or "").strip()
                prev["content"] = f"{prev_c}\n\n{cur_c}".strip() if prev_c and cur_c else (prev_c or cur_c)
                merged_imgs = list(prev.get("images") or []) + list(msg.get("images") or [])
                if merged_imgs:
                    prev["images"] = merged_imgs
            else:
                cleaned.append(msg)
            i += 1
            continue
        if role == "assistant":
            cleaned.append(msg)
        i += 1
    return cleaned


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        total += estimate_text_tokens(str(m.get("content") or ""))
        if m.get("tool_calls"):
            total += estimate_text_tokens(json.dumps(m["tool_calls"], ensure_ascii=False))
        if m.get("reasoning_content"):
            total += estimate_text_tokens(str(m["reasoning_content"]))
    return total


def find_compaction_split(messages: list[dict[str, Any]], keep_tail: int = 8) -> int:
    """Find a safe split index preserving at least `keep_tail` messages without splitting tool pairs."""
    if len(messages) <= keep_tail + 2:
        return 0
    split_idx = len(messages) - keep_tail
    while split_idx > 0 and messages[split_idx].get("role") == "tool":
        split_idx -= 1
    if split_idx <= 1:
        return 0
    return split_idx


def render_messages_for_compaction(messages: list[dict[str, Any]], max_chars: int = 28000) -> str:
    """Render structured LLM items into a dense transcript for the compaction summarizer."""
    parts: list[str] = []
    for m in messages:
        role = str(m.get("role") or "")
        if role == "user":
            imgs = m.get("images") or []
            img_tag = f" [附带图片: {', '.join(str(i.get('name') or 'img') for i in imgs)}]" if imgs else ""
            parts.append(f"[USER]{img_tag}\n{str(m.get('content') or '')[:3000]}")
        elif role == "assistant":
            c = str(m.get("content") or "").strip()
            tcs = m.get("tool_calls") or []
            tc_lines = []
            for tc in tcs:
                if isinstance(tc, dict):
                    args_s = json.dumps(tc.get("arguments") or {}, ensure_ascii=False)[:320]
                    tc_lines.append(f"  -> CALL {tc.get('name')}({args_s})")
            block = "[ASSISTANT]"
            if c:
                block += f"\n{c[:1800]}"
            if tc_lines:
                block += "\n" + "\n".join(tc_lines)
            parts.append(block)
        elif role == "tool":
            parts.append(f"[TOOL:{m.get('name', 'tool')}] {str(m.get('content') or '')[:900]}")
    joined = "\n\n".join(parts)
    if len(joined) > max_chars:
        return (
            joined[: max_chars // 3]
            + "\n\n... [中段已省略，完整记录见归档 JSONL] ...\n\n"
            + joined[-(max_chars * 2 // 3) :]
        )
    return joined


def archive_transcript_jsonl(
    archive_path: Path,
    messages: list[dict[str, Any]],
    *,
    reason: str = "compaction",
) -> bool:
    """Append pre-compaction messages to a JSONL archive file (stripping heavy base64 image payloads)."""
    try:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        for m in messages:
            rec = dict(m)
            if rec.get("images"):
                rec["images"] = [
                    {
                        "name": str(im.get("name") or "image"),
                        "mime_type": str(im.get("mime_type") or "image/png"),
                        "data_url": f"[base64 omitted, len={len(str(im.get('data_url') or ''))}]",
                    }
                    for im in (rec.get("images") or [])
                    if isinstance(im, dict)
                ]
            lines.append(json.dumps({"reason": reason, "message": rec}, ensure_ascii=False))
        if lines:
            with archive_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        return True
    except OSError:
        return False


def _deterministic_recap(dropped: list[dict[str, Any]]) -> str:
    recap_lines: list[str] = []
    for dm in dropped:
        if dm.get("role") == "user":
            txt = str(dm.get("content") or "").replace("\n", " ")[:220]
            if txt:
                recap_lines.append(f"- 用户: {txt}")
        elif dm.get("role") == "assistant" and dm.get("tool_calls"):
            calls = [
                f"{tc.get('name')}({json.dumps(tc.get('arguments') or {}, ensure_ascii=False)[:100]})"
                for tc in dm["tool_calls"]
                if isinstance(tc, dict)
            ]
            if calls:
                recap_lines.append("- 调用: " + "; ".join(calls))
        elif dm.get("role") == "tool":
            snippet = str(dm.get("content") or "").replace("\n", " ")[:160]
            if snippet:
                recap_lines.append(f"- 返回({dm.get('name', 'tool')}): {snippet}")
    return "\n".join(recap_lines[-32:])[:3500] or "（略）"


def compact_messages_sync(
    working_messages: list[dict[str, Any]],
    *,
    context_window: int,
    latest_prompt_tokens: int = 0,
    threshold_pct: int = 72,
    keep_tail: int = 8,
) -> bool:
    """Synchronous threshold compaction preserving Append-Only KV Prefix Cache until threshold is crossed."""
    if len(working_messages) <= keep_tail + 2:
        return False
    win = max(16_000, context_window)
    pct = max(40, min(95, int(threshold_pct))) / 100.0
    threshold = int(win * pct)
    est = max(estimate_messages_tokens(working_messages), latest_prompt_tokens)
    if est < threshold:
        return False

    split_idx = find_compaction_split(working_messages, keep_tail=keep_tail)
    if split_idx <= 1:
        return False

    dropped = working_messages[:split_idx]
    tail = working_messages[split_idx:]
    summary_msg = {
        "role": "user",
        "content": (
            f"【自动上下文压缩检查点：已归档前段 {len(dropped)} 条历史消息以保持在窗口阈值内】\n"
            f"{_deterministic_recap(dropped)}\n\n请基于以上关键记录与后续保留的原文消息继续推进。"
        ),
    }
    working_messages[:] = sanitize_messages([summary_msg, *tail])
    return True


async def compact_messages_llm(
    *,
    brain: LLMBrainClient,
    working_messages: list[dict[str, Any]],
    context_window: int,
    latest_prompt_tokens: int = 0,
    threshold_pct: int = 72,
    keep_tail: int = 8,
    archive_path: Path | None = None,
    archive_display_path: str = "",
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Threshold-triggered 6-slot LLM compaction with JSONL archival and verbatim tail preservation.

    Returns `(did_compact, summary_text, kept_tail_items)`.
    """
    if len(working_messages) <= keep_tail + 2:
        return False, "", []
    win = max(16_000, context_window)
    pct = max(40, min(95, int(threshold_pct))) / 100.0
    threshold = int(win * pct)
    est = max(estimate_messages_tokens(working_messages), latest_prompt_tokens)
    if est < threshold:
        return False, "", []

    split_idx = find_compaction_split(working_messages, keep_tail=keep_tail)
    if split_idx <= 1:
        return False, "", []

    dropped = working_messages[:split_idx]
    tail = working_messages[split_idx:]
    archived_ok = False
    if archive_path is not None:
        archived_ok = archive_transcript_jsonl(archive_path, dropped, reason="auto_compaction")
    transcript = render_messages_for_compaction(dropped, max_chars=26000)

    summary_text = ""
    try:
        resp = await brain.complete(
            system_prompt=COMPACTION_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": transcript}],
            tools=[],
            reasoning_effort="low",
        )
        if not resp.raw_error and resp.content.strip():
            summary_text = resp.content.strip()
    except Exception:
        summary_text = ""

    if not summary_text:
        summary_text = "### 自动上下文压缩摘要\n" + _deterministic_recap(dropped)

    if archived_ok and archive_display_path:
        summary_text += (
            f"\n\n> 完整历史归档：`{archive_display_path}`（已归档 {len(dropped)} 条原始消息，保留最近 {len(tail)} 条原文；"
            "如需查证早期参数或输出，可按需读取归档文件）。"
        )

    summary_msg = {
        "role": "user",
        "content": f"【此前对话的结构化上下文压缩摘要】\n{summary_text}",
    }
    working_messages[:] = sanitize_messages([summary_msg, *tail])
    return True, summary_text, tail


def brain_config_from_model_spec(
    model_spec: str,
    settings: Settings,
    *,
    store: WebUIStore | None = None,
) -> BrainConfig:
    """Resolve any solver `provider/model_id` spec into a unified `BrainConfig`."""
    spec = (model_spec or "").strip()
    if "/" in spec:
        provider, model_id = spec.split("/", 1)
    else:
        provider, model_id = "", spec

    # Load UI brain as sensible baseline for custom endpoints / API keys
    ui_brain = load_brain_config(store) if store is not None else None
    if not provider or provider == "ctco":
        if ui_brain and ui_brain.is_configured():
            merged = ui_brain.model_dump()
            if model_id:
                merged["model"] = model_id
            return BrainConfig.model_validate(merged)
        provider = "deepseek" if settings.deepseek_api_key else "openai"

    if provider == "deepseek":
        base = (settings.base_url or settings.deepseek_base_url or "https://api.deepseek.com").rstrip("/")
        if not base.endswith("/v1") and not base.endswith("/chat/completions"):
            base = f"{base}/v1"
        ui_key = ui_brain.resolved_api_key() if (ui_brain and ui_brain.provider == "deepseek") else ""
        key = settings.api_key or settings.deepseek_api_key or ui_key
        return BrainConfig(
            provider="deepseek",
            protocol="openai_compat",
            base_url=base,
            model=model_id or "deepseek-chat",
            api_key=key,
            api_key_env="DEEPSEEK_API_KEY",
            max_tokens=8192,
        )

    if provider == "openai":
        compat_ui = ui_brain if (ui_brain and ui_brain.provider in {"openai", "custom", "openrouter", "siliconflow", "dashscope"}) else None
        base = (settings.base_url or (compat_ui.base_url if compat_ui else "") or "https://api.openai.com/v1").rstrip("/")
        key = (
            settings.api_key
            or settings.openai_api_key
            or (compat_ui.resolved_api_key() if compat_ui else "")
        )
        return BrainConfig(
            provider="openai",
            protocol="openai_compat",
            base_url=base,
            model=model_id or "gpt-4o",
            api_key=key,
            api_key_env="OPENAI_API_KEY",
            max_tokens=8192,
        )

    if provider == "azure":
        base = (settings.azure_openai_endpoint or settings.base_url or "").rstrip("/")
        key = settings.azure_openai_api_key or settings.api_key
        return BrainConfig(
            provider="azure",
            protocol="openai_compat",
            base_url=base,
            model=model_id,
            api_key=key,
            api_key_env="AZURE_OPENAI_API_KEY",
            max_tokens=8192,
        )

    if provider == "zen":
        return BrainConfig(
            provider="zen",
            protocol="openai_compat",
            base_url="https://opencode.ai/zen/v1",
            model=model_id,
            api_key=settings.opencode_zen_api_key or settings.api_key,
            api_key_env="OPENCODE_ZEN_API_KEY",
            max_tokens=8192,
        )

    if provider == "anthropic":
        ui_key = ui_brain.resolved_api_key() if (ui_brain and ui_brain.provider == "anthropic") else ""
        key = settings.anthropic_api_key or ui_key
        return BrainConfig(
            provider="anthropic",
            protocol="anthropic",
            base_url="https://api.anthropic.com/v1",
            model=model_id or "claude-sonnet-4-20250514",
            api_key=key,
            api_key_env="ANTHROPIC_API_KEY",
            max_tokens=8192,
        )

    if provider in {"google", "gemini"}:
        ui_key = ui_brain.resolved_api_key() if (ui_brain and ui_brain.provider in {"google", "gemini"}) else ""
        key = settings.gemini_api_key or ui_key
        return BrainConfig(
            provider="gemini",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            model=model_id or "gemini-2.5-flash",
            api_key=key,
            api_key_env="GEMINI_API_KEY",
            max_tokens=8192,
        )

    if provider == "ollama":
        base = (settings.base_url or "http://127.0.0.1:11434/v1").rstrip("/")
        return BrainConfig(
            provider="ollama",
            protocol="openai_compat",
            base_url=base,
            model=model_id or "qwen2.5-coder:14b",
            api_key="",
            api_key_env="",
            max_tokens=8192,
        )

    # Generic fallback via UI brain or settings base_url
    if ui_brain and ui_brain.is_configured():
        merged = ui_brain.model_dump()
        if model_id:
            merged["model"] = model_id
        return BrainConfig.model_validate(merged)
    return BrainConfig(
        provider=provider or "custom",
        protocol="openai_compat",
        base_url=(settings.base_url or "https://api.openai.com/v1").rstrip("/"),
        model=model_id or spec or "deepseek-chat",
        api_key=settings.api_key or settings.openai_api_key or settings.deepseek_api_key,
        max_tokens=8192,
    )


@dataclass
class UnifiedRunResult:
    content: str = ""
    steps: int = 0
    stop_reason: str = "completed"
    raw_error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    tool_calls_count: int = 0
    compactions: int = 0


class UnifiedAgentRuntime:
    """Framework-agnostic ReAct execution kernel shared by Coordinators and Solvers."""

    def __init__(
        self,
        *,
        brain: LLMBrainClient,
        brain_cfg: BrainConfig,
        spill_dir: Path,
        spill_display_prefix: str = ".runtime/tool_outputs",
        archive_path: Path | None = None,
        archive_display_path: str = "",
        context_window: int | None = None,
        auto_compaction: bool = True,
        auto_compact_threshold_pct: int = 72,
        max_inline_chars: int = 6000,
        hooks: AgentHooks | None = None,
        loop_detector: LoopDetector | None = None,
        skip_loop_tools: set[str] | None = None,
    ) -> None:
        self.brain = brain
        self.brain_cfg = brain_cfg
        self.spill_dir = spill_dir
        self.spill_display_prefix = spill_display_prefix
        self.archive_path = archive_path
        self.archive_display_path = archive_display_path
        self.context_window = context_window or get_context_window(
            brain_cfg.model, brain_cfg.is_local_endpoint()
        )
        self.auto_compaction = auto_compaction
        self.auto_compact_threshold_pct = auto_compact_threshold_pct
        self.max_inline_chars = max_inline_chars
        self.hooks = hooks or AgentHooks()
        self.loop_detector = loop_detector or LoopDetector(window=12, warn_threshold=3)
        self.skip_loop_tools = set(skip_loop_tools or set())

    async def run_stream(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        execute_tool: Callable[[str, dict[str, Any], str], Awaitable[Any]],
        reasoning_effort: str = "medium",
        max_steps: int = 40,
        max_cost_usd: float = 0.0,
        cancel_event: asyncio.Event | None = None,
        stop_tool_names: set[str] | None = None,
        auto_retry_on_error: bool = True,
        wrap_up_prompt: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute a tool-calling loop, yielding structured runtime events."""
        messages[:] = sanitize_messages(messages)
        stop_tools = set(stop_tool_names or set())
        usage_acc: dict[str, Any] = {
            "prompt_tokens": 0,
            "cached_prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "latest_context_tokens": 0,
            "context_window": self.context_window,
            "cache_hit_pct": 0.0,
            "estimated_cost_usd": 0.0,
        }
        last_prompt_tokens = 0
        steps_used = 0
        tool_calls_count = 0
        compactions = 0
        final_text = ""
        stop_reason = "completed"
        raw_error: str | None = None
        tool_events_log: list[dict[str, Any]] = []

        async def _race_cancel(coro: Any) -> tuple[bool, Any]:
            if cancel_event is None:
                return False, await coro
            if cancel_event.is_set():
                close_fn = getattr(coro, "close", None)
                if callable(close_fn):
                    close_fn()
                return True, None
            work_task = asyncio.create_task(coro)
            stop_task = asyncio.create_task(cancel_event.wait())
            done, _ = await asyncio.wait(
                {work_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_task in done and work_task not in done:
                work_task.cancel()
                try:
                    await asyncio.wait_for(work_task, timeout=1.5)
                except BaseException:
                    pass
                return True, None
            stop_task.cancel()
            return False, work_task.result()

        for step in range(1, max_steps + 1):
            if cancel_event and cancel_event.is_set():
                stop_reason = "cancelled"
                break

            if max_cost_usd > 0 and float(usage_acc["estimated_cost_usd"]) >= max_cost_usd:
                stop_reason = "budget_exhausted"
                raw_error = f"cost budget exceeded (${usage_acc['estimated_cost_usd']:.4f} >= ${max_cost_usd:.4f})"
                break

            if self.auto_compaction:
                was_cancelled, comp_res = await _race_cancel(
                    compact_messages_llm(
                        brain=self.brain,
                        working_messages=messages,
                        context_window=self.context_window,
                        latest_prompt_tokens=last_prompt_tokens,
                        threshold_pct=self.auto_compact_threshold_pct,
                        archive_path=self.archive_path,
                        archive_display_path=self.archive_display_path,
                    )
                )
                if was_cancelled:
                    stop_reason = "cancelled"
                    break
                did_compact, summary_txt, kept_tail = comp_res
                if did_compact:
                    compactions += 1
                    last_prompt_tokens = 0
                    yield {
                        "event": "compacted",
                        "data": {
                            "step": step,
                            "summary_text": summary_txt,
                            "kept_tail": kept_tail,
                            "archive_path": self.archive_display_path,
                        },
                    }

            steps_used = step
            yield {"event": "step_start", "data": {"step": step, "model": self.brain_cfg.model}}

            was_cancelled, resp = await _race_cancel(
                self.brain.complete(
                    system_prompt=system_prompt,
                    messages=messages,
                    tools=tools,
                    reasoning_effort=reasoning_effort,
                )
            )
            if was_cancelled:
                stop_reason = "cancelled"
                break
            if resp.raw_error and auto_retry_on_error and any(
                k in resp.raw_error for k in ("429", "502", "503", "504", "timeout", "Connection")
            ):
                was_cancelled, _ = await _race_cancel(asyncio.sleep(1.0))
                if was_cancelled:
                    stop_reason = "cancelled"
                    break
                was_cancelled, resp = await _race_cancel(
                    self.brain.complete(
                        system_prompt=system_prompt,
                        messages=messages,
                        tools=tools,
                        reasoning_effort=reasoning_effort,
                    )
                )
                if was_cancelled:
                    stop_reason = "cancelled"
                    break

            if resp.usage:
                pt = int(resp.usage.get("prompt_tokens") or 0)
                cpt = int(resp.usage.get("cached_prompt_tokens") or 0)
                ct = int(resp.usage.get("completion_tokens") or 0)
                last_prompt_tokens = pt
                usage_acc["prompt_tokens"] += pt
                usage_acc["cached_prompt_tokens"] += cpt
                usage_acc["completion_tokens"] += ct
                usage_acc["total_tokens"] = usage_acc["prompt_tokens"] + usage_acc["completion_tokens"]
                usage_acc["latest_context_tokens"] = pt + ct
                usage_acc["cache_hit_pct"] = round(
                    (usage_acc["cached_prompt_tokens"] / max(usage_acc["prompt_tokens"], 1)) * 100.0,
                    1,
                )
                step_cost = float(
                    resp.usage.get("estimated_cost_usd")
                    or estimate_cost_usd(
                        self.brain_cfg.model,
                        pt,
                        ct,
                        self.brain_cfg.is_local_endpoint(),
                        cached_prompt_tokens=cpt,
                    )
                )
                usage_acc["estimated_cost_usd"] = round(usage_acc["estimated_cost_usd"] + step_cost, 6)
                yield {
                    "event": "usage_update",
                    "data": {
                        **usage_acc,
                        "step_prompt_tokens": pt,
                        "step_cached_prompt_tokens": cpt,
                        "step_completion_tokens": ct,
                        "step_cost_usd": step_cost,
                        "latency_ms": resp.latency_ms,
                    },
                }

            if resp.raw_error:
                raw_error = resp.raw_error
                stop_reason = "error"
                yield {"event": "error", "data": {"message": resp.raw_error, "step": step}}
                break

            if resp.tool_calls:
                asst_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": resp.content,
                    "tool_calls": [tc.model_dump() for tc in resp.tool_calls],
                }
                if resp.thinking:
                    asst_msg["reasoning_content"] = resp.thinking
                messages.append(asst_msg)
                batch_tool_msgs: list[dict[str, Any]] = []
                stopped_by_tool = False

                for tc in resp.tool_calls:
                    if cancel_event and cancel_event.is_set():
                        stop_reason = "cancelled"
                        break
                    args = dict(tc.arguments)
                    blocked_reason: str | None = None
                    if self.hooks.pre_tool_use is not None:
                        allowed, reason, rewritten_args = await self.hooks.pre_tool_use(tc.name, args)
                        if rewritten_args is not None:
                            args = rewritten_args
                        if not allowed:
                            blocked_reason = reason or f"Blocked by pre_tool_use hook ({tc.name})"

                    yield {
                        "event": "tool_start",
                        "data": {"step": step, "call_id": tc.id, "name": tc.name, "arguments": args},
                    }
                    tool_calls_count += 1
                    if blocked_reason is not None:
                        raw_out: Any = {"ok": False, "blocked_by_hook": True, "error": blocked_reason}
                        formatted = json.dumps(raw_out, ensure_ascii=False)
                        is_loop = False
                    else:
                        try:
                            was_cancelled, raw_out = await _race_cancel(execute_tool(tc.name, args, tc.id))
                            if was_cancelled:
                                stop_reason = "cancelled"
                                break
                        except Exception as exc:
                            raw_out = f"Tool error ({tc.name}): {exc}"
                        formatted = format_tool_output_with_spill(
                            raw_out,
                            spill_dir=self.spill_dir,
                            spill_display_prefix=self.spill_display_prefix,
                            call_id=tc.id,
                            max_inline_chars=self.max_inline_chars,
                        )
                        is_loop = False
                        if tc.name not in self.skip_loop_tools:
                            norm = normalize_result_for_loop_detect(raw_out)
                            if self.loop_detector.observe(tc.name, args, norm) == "warn":
                                is_loop = True
                                formatted += f"\n\n[Loop Detector Warning] {LOOP_WARNING_MESSAGE}"
                                yield {
                                    "event": "loop_warning",
                                    "data": {"step": step, "name": tc.name, "call_id": tc.id},
                                }
                        if self.hooks.post_tool_use is not None:
                            formatted = await self.hooks.post_tool_use(
                                tc.name, args, raw_out, formatted, is_loop
                            )

                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": formatted,
                    }
                    messages.append(tool_msg)
                    batch_tool_msgs.append(tool_msg)

                    ev_item = {
                        "step": step,
                        "call_id": tc.id,
                        "name": tc.name,
                        "arguments": args,
                        "output_preview": formatted[:400],
                        "raw_result": raw_out,
                        "loop_warn": is_loop,
                        "blocked": blocked_reason is not None,
                    }
                    tool_events_log.append(ev_item)
                    yield {"event": "tool_end", "data": ev_item}

                    if tc.name in stop_tools and blocked_reason is None:
                        stopped_by_tool = True
                        final_text = formatted
                        break

                if batch_tool_msgs:
                    done_ids = {str(m["tool_call_id"]) for m in batch_tool_msgs}
                    done_tcs = [
                        d for d in asst_msg["tool_calls"] if str(d.get("id") or "") in done_ids
                    ]
                    if done_tcs:
                        yield {
                            "event": "ledger_batch",
                            "data": {"items": [{**asst_msg, "tool_calls": done_tcs}, *batch_tool_msgs]},
                        }
                if stop_reason == "cancelled":
                    break
                if stopped_by_tool:
                    stop_reason = "stop_tool"
                    break
                continue

            final_text = resp.content.strip()
            if final_text:
                messages.append({"role": "assistant", "content": final_text})
            if self.hooks.pre_stop is not None:
                extra_note = await self.hooks.pre_stop(final_text, steps_used, tool_events_log)
                if extra_note:
                    final_text = f"{final_text}\n\n{extra_note}".strip()
            break
        else:
            if not (cancel_event and cancel_event.is_set()):
                stop_reason = "max_steps"
            else:
                stop_reason = "cancelled"
            if wrap_up_prompt and stop_reason == "max_steps":
                messages[:] = sanitize_messages(messages)
                messages.append({"role": "user", "content": wrap_up_prompt})
                was_cancelled, wrap_resp = await _race_cancel(
                    self.brain.complete(
                        system_prompt=system_prompt,
                        messages=messages,
                        tools=[],
                        reasoning_effort=reasoning_effort,
                    )
                )
                if was_cancelled:
                    stop_reason = "cancelled"
                elif not wrap_resp.raw_error and wrap_resp.content.strip():
                    final_text = wrap_resp.content.strip()
                    messages.append({"role": "assistant", "content": final_text})

        yield {
            "event": "_done",
            "data": UnifiedRunResult(
                content=final_text,
                steps=steps_used,
                stop_reason=stop_reason,
                raw_error=raw_error,
                usage=usage_acc,
                tool_calls_count=tool_calls_count,
                compactions=compactions,
            ),
        }
