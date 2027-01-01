"""Real CTF-Agent tools exposed to the conversational operator agent and REST endpoints."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yaml

from backend.config import Settings
from backend.external_knowledge import ExternalKnowledge
from backend.knowledge import KnowledgeStore
from backend.knowledge_service import KnowledgeService
from backend.local_knowledge import (
    KNOWLEDGE_INBOX_DIR,
    LOCAL_KNOWLEDGE_DIR,
    LocalKnowledge,
    approve_draft,
)
from backend.prompts import ChallengeMeta
from backend.skills_catalog import load_skill_playbook
from backend.web.agent_registry import ensure_builtin_agents
from backend.web.env_config import build_subprocess_env
from backend.web.job_manager import SolveJobManager
from backend.web.runtime_settings import AgentRuntimeSettings
from backend.web.store import WebUIStore, new_id
from backend.writeup_cli import audit_writeups, run_backfill

_SECRET_KEY_RE = re.compile(r"(?i)(key|token|secret|password|passwd|cookie|auth|bearer)")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_\-\u4e00-\u9fff·.]+")

TOOL_LABELS: dict[str, str] = {
    "http_request": "发送通用 HTTP / API 请求",
    "run_shell": "执行本机终端命令 / 脚本",
    "list_workspace_files": "列出工作区文件",
    "read_workspace_file": "读取工作区文件",
    "write_workspace_file": "写入工作区文件",
    "patch_workspace_file": "局部修改工作区文件",
    "list_agents": "查看可用 Agent / 协调器列表",
    "delegate_to_agent": "委派子任务给专项 Agent",
    "get_system_overview": "全局状态巡检",
    "list_challenges": "扫描题库列表",
    "inspect_challenge": "深度检视题目详情",
    "read_challenge_file": "读取题目/EXP/题解文件",
    "create_local_challenge": "创建本地题目包",
    "start_solve_job": "启动 CTF-Solve 求解任务",
    "list_solve_jobs": "查看求解任务列表",
    "wait_for_solve_jobs": "响应式等待求解器子代理事件",
    "get_solve_job_logs": "读取实时求解日志",
    "inspect_solver_transcript": "读取求解器结构化步骤与完整工具输出",
    "guide_solve_job": "向运行中求解器注入实时纠偏指导",
    "send_coordinator_message": "向 Coordinator 注入实时指令",
    "confirm_platform_login": "确认浏览器登录完成并继续",
    "stop_solve_job": "停止运行中的求解任务",
    "search_knowledge": "检索离线 CTF 知识库",
    "read_knowledge_doc": "阅读知识库原文档",
    "list_knowledge_inbox": "查看知识库待审草稿",
    "approve_knowledge_draft": "审阅并入库知识草稿",
    "sync_external_knowledge": "同步外部 CTF 知识库快照",
    "audit_writeups": "审计题解与复现证据",
    "backfill_writeups": "补全/重生成中文题解",
    "inspect_solver_mcp": "检查 Solver MCP 逆向工具链",
    "build_or_verify_sandbox": "构建或校验 Docker 沙箱镜像",
    "inspect_recent_traces": "分析最近 Trace 运行日志",
    "save_operator_memory": "写入长期作战记忆",
    "list_operator_memories": "读取长期作战记忆",
    "update_task_board": "更新结构化作战看板",
    "get_task_board": "读取结构化作战看板",
    "load_ctf_skill": "按需加载领域分析方法论",
}

APPROVAL_GATED_TOOLS = {
    "run_shell",
    "write_workspace_file",
    "patch_workspace_file",
    "start_solve_job",
    "stop_solve_job",
    "send_coordinator_message",
    "approve_knowledge_draft",
    "sync_external_knowledge",
    "backfill_writeups",
    "create_local_challenge",
    "build_or_verify_sandbox",
}


def redact_mapping(obj: Any) -> Any:
    """Recursively mask any field whose name looks like a credential or secret."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if _SECRET_KEY_RE.search(str(k)) and isinstance(v, str) and v:
                out[k] = f"{v[:3]}••••" if len(v) > 6 else "••••"
            else:
                out[k] = redact_mapping(v)
        return out
    if isinstance(obj, list):
        return [redact_mapping(x) for x in obj]
    return obj


def _safe_challenge_dir(challenges_root: Path, challenge_name: str) -> Path:
    root = challenges_root.resolve()
    raw = challenge_name.strip().replace("\\", "/")
    if raw.startswith(f"{challenges_root.name}/"):
        raw = raw[len(challenges_root.name) + 1 :]
    if not raw or ".." in Path(raw).parts or Path(raw).is_absolute():
        raise ValueError(f"非法题目路径: {challenge_name!r}")
    direct = (root / raw).resolve()
    if direct.is_relative_to(root) and direct.is_dir():
        return direct
    # Match by metadata.yml `name` or directory basename
    if root.is_dir():
        for meta_file in root.rglob("metadata.yml"):
            try:
                meta = ChallengeMeta.from_yaml(meta_file)
            except Exception:
                continue
            if meta.name == challenge_name or meta_file.parent.name == challenge_name:
                return meta_file.parent.resolve()
    raise FileNotFoundError(f"未找到题目目录: {challenge_name}")


def scan_challenges(challenges_root: Path) -> list[dict[str, Any]]:
    root = challenges_root.resolve()
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for meta_path in sorted(root.rglob("metadata.yml")):
        ch_dir = meta_path.parent
        try:
            raw_yml = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
            meta = ChallengeMeta.from_yaml(meta_path)
        except Exception as exc:
            items.append(
                {
                    "dir_name": ch_dir.name,
                    "rel_path": str(ch_dir.relative_to(root)).replace("\\", "/"),
                    "name": ch_dir.name,
                    "category": "unknown",
                    "value": 0,
                    "state": "invalid",
                    "error": str(exc),
                    "has_writeup": (ch_dir / "writeup.md").is_file(),
                    "has_exp": (ch_dir / "exp").is_dir(),
                }
            )
            continue

        manifest_path = ch_dir / "solution" / "manifest.json"
        manifest_status = ""
        flag_preview = ""
        confirmation_source = ""
        records_count = 0
        if manifest_path.is_file():
            try:
                man = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest_status = str(man.get("status") or "")
                recs = man.get("records") or []
                records_count = len(recs) if isinstance(recs, list) else 0
                if isinstance(recs, list) and recs:
                    cur_key = man.get("current_key")
                    chosen = next((r for r in recs if r.get("key") == cur_key), recs[-1])
                    flag_preview = str(chosen.get("flag") or "")[:120]
                    confirmation_source = str(chosen.get("confirmation_source") or "")
            except Exception:
                pass

        exp_dir = ch_dir / "exp"
        exp_files = (
            [str(p.relative_to(ch_dir)).replace("\\", "/") for p in sorted(exp_dir.rglob("*")) if p.is_file()]
            if exp_dir.is_dir()
            else []
        )
        state = str(raw_yml.get("state") or ("solved" if confirmation_source in {"platform_confirmed", "independent_quorum"} else "ready"))
        items.append(
            {
                "dir_name": ch_dir.name,
                "rel_path": str(ch_dir.relative_to(root)).replace("\\", "/"),
                "name": meta.name,
                "native_id": meta.native_id,
                "category": meta.category or "misc",
                "value": meta.value,
                "state": state,
                "challenge_mode": meta.challenge_mode,
                "connection_info": meta.connection_info,
                "description_preview": (meta.description or "")[:240],
                "files": list(raw_yml.get("files") or []),
                "has_writeup": (ch_dir / "writeup.md").is_file(),
                "has_exp": bool(exp_files),
                "exp_count": len(exp_files),
                "manifest_status": manifest_status,
                "confirmation_source": confirmation_source,
                "flag_preview": flag_preview,
                "records_count": records_count,
            }
        )
    return items


def inspect_challenge_detail(challenges_root: Path, challenge_name: str) -> dict[str, Any]:
    ch_dir = _safe_challenge_dir(challenges_root, challenge_name)
    meta_path = ch_dir / "metadata.yml"
    raw_yml = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
    meta = ChallengeMeta.from_yaml(meta_path)

    writeup_path = ch_dir / "writeup.md"
    writeup_text = writeup_path.read_text(encoding="utf-8", errors="replace") if writeup_path.is_file() else ""

    manifest_path = ch_dir / "solution" / "manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}

    files_tree: list[dict[str, Any]] = []
    for p in sorted(ch_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(ch_dir)).replace("\\", "/")
        if rel.startswith(".writeup-drafts/"):
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        files_tree.append({"path": rel, "bytes": size})
        if len(files_tree) >= 120:
            break

    return {
        "dir_name": ch_dir.name,
        "rel_path": str(ch_dir.relative_to(challenges_root.resolve())).replace("\\", "/"),
        "name": meta.name,
        "native_id": meta.native_id,
        "category": meta.category,
        "value": meta.value,
        "state": str(raw_yml.get("state") or "ready"),
        "challenge_mode": meta.challenge_mode,
        "description": meta.description,
        "connection_info": meta.connection_info,
        "environment": redact_mapping(meta.environment),
        "hints": list(meta.hints or []),
        "tags": list(meta.tags or []),
        "has_writeup": bool(writeup_text),
        "writeup_markdown": writeup_text[:60000],
        "manifest": redact_mapping(manifest),
        "files": files_tree,
    }


def read_safe_challenge_file(
    challenges_root: Path, challenge_name: str, rel_file_path: str, max_chars: int = 24000
) -> dict[str, Any]:
    ch_dir = _safe_challenge_dir(challenges_root, challenge_name)
    norm = rel_file_path.strip().replace("\\", "/").lstrip("/")
    if not norm or ".." in Path(norm).parts:
        raise ValueError("非法相对文件路径")
    target = (ch_dir / norm).resolve()
    if not target.is_relative_to(ch_dir) or not target.is_file():
        raise FileNotFoundError(f"文件不存在: {norm}")
    raw = target.read_bytes()
    if b"\0" in raw[:2048]:
        return {
            "path": norm,
            "binary": True,
            "bytes": len(raw),
            "preview": f"[二进制文件，共 {len(raw)} 字节，不支持文本直读]",
        }
    text = raw.decode("utf-8", errors="replace")
    truncated = len(text) > max_chars
    return {
        "path": norm,
        "binary": False,
        "bytes": len(raw),
        "truncated": truncated,
        "content": text[:max_chars],
    }


def create_challenge_package(
    challenges_root: Path,
    *,
    name: str,
    category: str = "misc",
    description: str = "",
    connection_info: str = "",
    value: int = 100,
    challenge_mode: str = "local",
    files_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("题目名称不能为空")
    slug = _SAFE_SLUG_RE.sub("-", clean_name).strip("-.") or f"challenge-{int(time.time())}"
    root = challenges_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    ch_dir = (root / slug).resolve()
    if not ch_dir.is_relative_to(root):
        raise ValueError("非法题目目录名")
    ch_dir.mkdir(parents=True, exist_ok=True)

    saved_files: list[str] = []
    dist_dir = ch_dir / "distfiles"
    if files_map:
        dist_dir.mkdir(parents=True, exist_ok=True)
        for fname, content in files_map.items():
            safe_name = Path(fname).name
            if not safe_name or safe_name in {".", ".."}:
                continue
            out = (dist_dir / safe_name).resolve()
            if not out.is_relative_to(dist_dir.resolve()):
                continue
            out.write_bytes(str(content).replace("\r\n", "\n").encode("utf-8"))
    # Preserve and auto-register any files already present in distfiles/ (e.g. downloaded via run_shell)
    if dist_dir.is_dir():
        for existing in sorted(dist_dir.rglob("*")):
            if existing.is_file() and not existing.is_symlink():
                rel_entry = str(existing.relative_to(ch_dir)).replace("\\", "/")
                if rel_entry not in saved_files:
                    saved_files.append(rel_entry)

    inferred_mode = challenge_mode
    if not inferred_mode or inferred_mode == "local":
        if connection_info and saved_files:
            inferred_mode = "hybrid"
        elif connection_info:
            inferred_mode = "remote"
        elif saved_files:
            inferred_mode = "attachment"
        else:
            inferred_mode = "local"

    meta_doc: dict[str, Any] = {
        "version": "beta2",
        "platform": "local",
        "name": clean_name,
        "category": category or "misc",
        "description": description or "",
        "value": int(value),
        "challenge_mode": inferred_mode,
        "connection_info": connection_info or "",
        "files": saved_files,
        "state": "ready",
    }
    (ch_dir / "metadata.yml").write_text(
        yaml.safe_dump(meta_doc, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return {
        "ok": True,
        "dir_name": ch_dir.name,
        "rel_path": str(ch_dir.relative_to(root)).replace("\\", "/"),
        "name": clean_name,
        "files": saved_files,
    }


def save_challenge_attachment(
    challenges_root: Path,
    *,
    challenge_name: str,
    filename: str,
    raw_bytes: bytes,
) -> dict[str, Any]:
    """Save an uploaded attachment into challenges/<dir>/distfiles/ and register it in metadata.yml."""
    max_bytes = 100 * 1024 * 1024
    if len(raw_bytes) > max_bytes:
        raise ValueError("单个附件不能超过 100 MB")
    ch_dir = _safe_challenge_dir(challenges_root, challenge_name)
    safe_name = Path(filename).name.strip()
    if not safe_name or safe_name in {".", ".."} or "/" in safe_name or "\\" in safe_name:
        raise ValueError("非法附件文件名")
    dist_dir = ch_dir / "distfiles"
    dist_dir.mkdir(parents=True, exist_ok=True)
    target = (dist_dir / safe_name).resolve()
    if not target.is_relative_to(dist_dir.resolve()):
        raise ValueError("附件路径越界")
    target.write_bytes(raw_bytes)

    rel_entry = f"distfiles/{safe_name}"
    meta_path = ch_dir / "metadata.yml"
    raw_yml = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
    files_list = list(raw_yml.get("files") or [])
    changed = False
    if rel_entry not in files_list:
        files_list.append(rel_entry)
        raw_yml["files"] = files_list
        changed = True
    cur_mode = str(raw_yml.get("challenge_mode") or "").lower()
    has_conn = bool(str(raw_yml.get("connection_info") or "").strip())
    next_mode = "hybrid" if has_conn else "attachment"
    if cur_mode != next_mode:
        raw_yml["challenge_mode"] = next_mode
        changed = True
    if changed:
        meta_path.write_text(
            yaml.safe_dump(raw_yml, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    return {
        "ok": True,
        "challenge": ch_dir.name,
        "path": rel_entry,
        "bytes": len(raw_bytes),
    }


def _handle_rmtree_readonly(func: Callable[[str], Any], path: str, exc: BaseException) -> None:
    """Clear Windows read-only bits before retrying rmtree removal."""
    if isinstance(exc, PermissionError):
        try:
            Path(path).chmod(stat.S_IWRITE | stat.S_IREAD)
            func(path)
            return
        except OSError:
            pass
    raise exc


def delete_challenge_package(challenges_root: Path, challenge_name: str) -> dict[str, Any]:
    root = challenges_root.resolve()
    ch_dir = _safe_challenge_dir(root, challenge_name)
    if ch_dir == root or not ch_dir.is_relative_to(root):
        raise ValueError("禁止删除题库根目录")
    shutil.rmtree(ch_dir, onexc=_handle_rmtree_readonly)
    return {"ok": True, "deleted": ch_dir.name}


def upsert_solver_mcp_server(
    repo_root: Path,
    *,
    config_path: str,
    server_name: str,
    spec: dict[str, Any],
) -> dict[str, Any]:
    clean_name = server_name.strip()
    if not clean_name or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", clean_name):
        raise ValueError("服务名称只能包含字母、数字、下划线和连字符")
    target = Path(config_path).expanduser() if config_path.strip() else (repo_root / "solver-mcp.local.json")
    if not target.is_absolute():
        target = (repo_root / target).resolve()
    if not target.is_relative_to(repo_root.resolve()):
        raise ValueError("MCP 配置文件必须位于当前工作区内")
    data: dict[str, Any] = {"servers": {}}
    if target.is_file():
        loaded = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    servers = data.setdefault("servers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["servers"] = servers
    clean_spec: dict[str, Any] = {}
    if spec.get("url"):
        clean_spec["url"] = str(spec["url"]).strip()
    else:
        cmd = str(spec.get("command") or "").strip()
        if not cmd:
            raise ValueError("stdio 服务必须填写 command，HTTP 服务必须填写 url")
        clean_spec["command"] = cmd
        args = spec.get("args") or []
        clean_spec["args"] = [str(a) for a in args] if isinstance(args, list) else []
    if isinstance(spec.get("env"), dict) and spec["env"]:
        clean_spec["env"] = {str(k): str(v) for k, v in spec["env"].items() if str(k).strip()}
    servers[clean_name] = clean_spec
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return inspect_solver_mcp_config(repo_root, str(target))


def delete_solver_mcp_server(
    repo_root: Path,
    *,
    config_path: str,
    server_name: str,
) -> dict[str, Any]:
    target = Path(config_path).expanduser() if config_path.strip() else (repo_root / "solver-mcp.local.json")
    if not target.is_absolute():
        target = (repo_root / target).resolve()
    if not target.is_relative_to(repo_root.resolve()) or not target.is_file():
        raise FileNotFoundError("MCP 配置文件不存在")
    data = json.loads(target.read_text(encoding="utf-8"))
    servers = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(servers, dict) or server_name not in servers:
        raise FileNotFoundError(f"未找到服务 {server_name}")
    del servers[server_name]
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return inspect_solver_mcp_config(repo_root, str(target))


def inspect_sandbox_status(repo_root: Path, image_name: str = "ctf-sandbox") -> dict[str, Any]:
    docker_bin = shutil.which("docker") or ""
    engine_ok = False
    engine_version = ""
    image_present = False
    image_size_bytes = 0
    error = ""
    if docker_bin:
        try:
            res = subprocess.run(
                [docker_bin, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if res.returncode == 0:
                engine_ok = True
                engine_version = res.stdout.strip()
                img_res = subprocess.run(
                    [docker_bin, "image", "inspect", "--format", "{{.Size}}", image_name],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                if img_res.returncode == 0 and img_res.stdout.strip().isdigit():
                    image_present = True
                    image_size_bytes = int(img_res.stdout.strip())
            else:
                error = (res.stderr or res.stdout or "Docker Engine 未启动").strip()[:240]
        except Exception as exc:
            error = str(exc)
    else:
        error = "未在 PATH 中找到 docker 命令"

    report_path = repo_root / "logs" / "sandbox-build-report.json"
    last_report: dict[str, Any] | None = None
    if report_path.is_file():
        try:
            last_report = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception:
            last_report = None

    return {
        "docker_cli": bool(docker_bin),
        "engine_running": engine_ok,
        "engine_version": engine_version,
        "image_name": image_name,
        "image_present": image_present,
        "image_size_gib": round(image_size_bytes / (1024**3), 2) if image_size_bytes else 0.0,
        "error": error,
        "last_report": last_report,
    }


def decode_base64_attachment(raw_b64: str) -> bytes:
    cleaned = raw_b64.split(",", 1)[1] if "," in raw_b64 and raw_b64.startswith("data:") else raw_b64
    return base64.b64decode(cleaned)


def read_solver_transcript(
    repo_root: Path,
    *,
    run_id: str,
    agent: str = "",
    last_n: int = 8,
    max_chars_per_entry: int = 1600,
) -> dict[str, Any]:
    """Read structured step-by-step tool calls and outputs from live solver transcripts, events, or traces."""
    clean_rid = re.sub(r"[^A-Za-z0-9._-]+", "_", (run_id or "").strip()).strip("_")
    if not clean_rid:
        raise ValueError("run_id 不能为空")
    cap_n = max(1, min(int(last_n or 8), 30))
    cap_chars = max(200, min(int(max_chars_per_entry or 1600), 6000))
    agent_low = (agent or "").strip().lower()
    agent_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", agent_low).strip("_")
    rid_low = clean_rid.lower()
    short_rid = rid_low[:8]

    def _matches_agent(text: str) -> bool:
        if not agent_low:
            return True
        low = text.lower()
        return agent_low in low or (bool(agent_slug) and agent_slug in low)

    transcripts_dir = repo_root / ".runtime" / "transcripts"
    candidates: list[Path] = []
    source_kind = "transcript"
    if transcripts_dir.is_dir():
        # Prefer real-time per-step live transcripts; fall back to compacted solver archives
        for pattern in ("live_*.jsonl", "solver_*.jsonl"):
            for p in sorted(transcripts_dir.glob(pattern), key=lambda x: x.stat().st_mtime, reverse=True):
                pname_low = p.name.lower()
                if rid_low in pname_low and _matches_agent(pname_low):
                    candidates.append(p)
            if candidates:
                break

    if not candidates:
        events_dir = repo_root / ".runtime" / "solver_events"
        exact_ev = events_dir / f"{clean_rid}.jsonl"
        if exact_ev.is_file():
            candidates.append(exact_ev)
            source_kind = "solver_events"
        elif events_dir.is_dir():
            for p in sorted(events_dir.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True):
                if rid_low in p.name.lower():
                    candidates.append(p)
            if candidates:
                source_kind = "solver_events"

    if not candidates:
        source_kind = "trace"
        logs_dir = repo_root / "logs"
        if logs_dir.is_dir():
            trace_files = sorted(logs_dir.glob("trace-*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)
            for p in trace_files[:80]:
                name_low = p.name.lower()
                matched_rid = rid_low in name_low or (len(short_rid) >= 6 and short_rid in name_low)
                header_agent_blob = name_low
                if not matched_rid:
                    # SolverTracer filenames are trace-{challenge}-{model}-{ts}-{uuid8}.jsonl;
                    # run_id is recorded inside the leading start/finish events.
                    try:
                        with p.open("r", encoding="utf-8", errors="replace") as fh:
                            for _ in range(5):
                                head_ln = fh.readline()
                                if not head_ln:
                                    break
                                try:
                                    head_obj = json.loads(head_ln)
                                except json.JSONDecodeError:
                                    continue
                                if not isinstance(head_obj, dict):
                                    continue
                                h_rid = str(head_obj.get("run_id") or "").strip().lower()
                                if h_rid and (h_rid == rid_low or (len(short_rid) >= 6 and h_rid.startswith(short_rid))):
                                    matched_rid = True
                                    header_agent_blob += " " + str(head_obj.get("model") or "")
                                    break
                    except OSError:
                        continue
                if matched_rid and _matches_agent(header_agent_blob):
                    candidates.append(p)

    def _clip_str(val: Any) -> str:
        s = str(val or "")
        if _SECRET_KEY_RE.search(s):
            s = re.sub(
                r"(?i)((?:api[_-]?key|token|secret|password|authorization|bearer)\s*[:=]\s*(?:(?:bearer|token|basic)\s+)?)([^\s,\"']+)",
                r"\1[REDACTED]",
                s,
            )
        return s if len(s) <= cap_chars else f"{s[:cap_chars]}... [truncated {len(s) - cap_chars} chars]"

    def _redact_nested(val: Any) -> Any:
        val = redact_mapping(val)
        if isinstance(val, dict):
            return {k: _redact_nested(v) for k, v in val.items()}
        if isinstance(val, list):
            return [_redact_nested(x) for x in val]
        if isinstance(val, str):
            return _clip_str(val)
        return val

    files_out: list[str] = []
    entries: list[dict[str, Any]] = []
    for fpath in candidates[:4]:
        rel_name = str(fpath.relative_to(repo_root)).replace("\\", "/")
        files_out.append(rel_name)
        try:
            lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        parsed_rows: list[dict[str, Any]] = []
        for raw_ln in lines:
            ln = raw_ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if source_kind == "transcript":
                role = str(obj.get("role") or "")
                if role == "system":
                    continue
                item: dict[str, Any] = {"file": rel_name, "role": role}
                if obj.get("step") is not None:
                    item["step"] = obj["step"]
                if obj.get("agent"):
                    item["agent"] = str(obj["agent"])
                if obj.get("challenge"):
                    item["challenge"] = str(obj["challenge"])
                tool_name = obj.get("tool") or obj.get("name")
                if tool_name:
                    item["tool"] = str(tool_name)
                if obj.get("args") is not None:
                    item["args"] = _redact_nested(obj["args"])
                if obj.get("tool_calls"):
                    item["tool_calls"] = _redact_nested(obj["tool_calls"])
                if obj.get("content"):
                    item["content"] = _clip_str(obj["content"])
                parsed_rows.append(item)
            elif source_kind == "solver_events":
                ev_agent = str(obj.get("agent") or obj.get("model") or "")
                if agent_low and not _matches_agent(ev_agent):
                    continue
                ev_kind = str(obj.get("event") or "")
                if ev_kind not in {"tool_end", "solver_alert", "flag_confirmed", "solver_finish", "compacted"}:
                    continue
                ev_data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                parsed_rows.append(
                    {
                        "file": rel_name,
                        "type": ev_kind,
                        "challenge": str(obj.get("challenge") or ""),
                        "agent": ev_agent,
                        "step": ev_data.get("step"),
                        "tool": ev_data.get("name") or ev_data.get("tool"),
                        "detail": _clip_str(
                            ev_data.get("preview")
                            or ev_data.get("detail")
                            or ev_data.get("flag")
                            or ev_data
                        ),
                    }
                )
            else:
                ev_type = str(obj.get("type") or obj.get("event") or "")
                if ev_type not in {"tool_call", "tool_result", "assigned_hypothesis", "coordinator_guidance_received", "blocked"}:
                    continue
                parsed_rows.append(
                    {
                        "file": rel_name,
                        "type": ev_type,
                        "step": obj.get("step"),
                        "tool": obj.get("tool"),
                        "detail": _clip_str(obj.get("args") or obj.get("result") or obj.get("hypothesis") or obj),
                    }
                )
        entries.extend(parsed_rows[-cap_n:])

    return {
        "ok": True,
        "run_id": run_id,
        "source_kind": source_kind if files_out else "none",
        "matched_files": files_out,
        "entries": entries[-(cap_n * max(1, len(files_out))):],
    }


def _is_private_or_loopback_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def _safe_workspace_path(repo_root: Path, rel_path: str, *, allow_env: bool = False) -> Path:
    root = repo_root.resolve()
    norm = rel_path.strip().replace("\\", "/").lstrip("/")
    if not norm or ".." in Path(norm).parts or Path(norm).is_absolute():
        raise ValueError(f"非法工作区路径: {rel_path!r}")
    target = (root / norm).resolve()
    if not target.is_relative_to(root):
        raise ValueError("路径不能超出当前工作区")
    low_name = target.name.lower()
    if not allow_env and (low_name == ".env" or low_name.startswith(".env.")):
        raise ValueError("出于安全保护，禁止直接读取或覆盖 .env 凭据文件")
    return target


async def execute_http_request(args: dict[str, Any]) -> dict[str, Any]:
    method = str(args.get("method") or "GET").strip().upper()
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
        raise ValueError(f"不支持的 HTTP 方法: {method}")
    url = str(args.get("url") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        raise ValueError("url 必须以 http:// 或 https:// 开头")
    headers = {str(k): str(v) for k, v in (args.get("headers") or {}).items()} if isinstance(args.get("headers"), dict) else {}
    params = args.get("params") if isinstance(args.get("params"), dict) else None
    json_body = args.get("json_body") if "json_body" in args and args.get("json_body") is not None else None
    text_body = args.get("text_body") if "text_body" in args and args.get("text_body") is not None else None
    timeout_sec = max(2.0, min(float(args.get("timeout_sec") or 25.0), 120.0))
    follow_redirects = bool(args.get("follow_redirects", True))
    verify_ssl = bool(args.get("verify_ssl", True))
    bypass_proxy = bool(args.get("bypass_proxy", False)) or _is_private_or_loopback_host(url)

    max_read_bytes = 512 * 1024  # Cap RAM read to 512 KiB
    t0 = time.perf_counter()
    raw_chunks: list[bytes] = []
    total_read = 0
    body_truncated = False
    async with httpx.AsyncClient(
        timeout=timeout_sec,
        follow_redirects=follow_redirects,
        verify=verify_ssl,
        trust_env=not bypass_proxy,
    ) as client:
        req_kwargs: dict[str, Any] = {"headers": headers, "params": params}
        if json_body is not None:
            req_kwargs["json"] = json_body
        elif text_body is not None:
            req_kwargs["content"] = str(text_body).encode("utf-8")
        async with client.stream(method, url, **req_kwargs) as resp:
            status_code = resp.status_code
            final_url = str(resp.url)
            resp_headers_raw = resp.headers
            async for chunk in resp.aiter_bytes(chunk_size=16384):
                if total_read + len(chunk) > max_read_bytes:
                    remain = max_read_bytes - total_read
                    if remain > 0:
                        raw_chunks.append(chunk[:remain])
                        total_read += remain
                    body_truncated = True
                    break
                raw_chunks.append(chunk)
                total_read += len(chunk)
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    raw_bytes = b"".join(raw_chunks)

    ctype = resp_headers_raw.get("content-type", "")
    ctype_low = ctype.lower()
    is_binary = (
        any(ctype_low.startswith(p) for p in ("image/", "audio/", "video/", "application/octet-stream", "application/zip", "application/pdf", "application/gzip"))
        or (b"\x00" in raw_bytes[:2048])
    )
    parsed_json: Any = None
    body_text = ""
    if not is_binary:
        decoded_text = raw_bytes.decode("utf-8", errors="replace")
        if "json" in ctype_low and not body_truncated and len(decoded_text) <= 64000:
            try:
                parsed_json = json.loads(decoded_text)
            except Exception:
                body_text = decoded_text[:16000]
                if len(decoded_text) > 16000:
                    body_truncated = True
        else:
            body_text = decoded_text[:16000]
            if len(decoded_text) > 16000:
                body_truncated = True

    resp_headers = {
        k: v
        for k, v in list(resp_headers_raw.items())[:24]
        if k.lower() not in {"set-cookie"}
    }
    if "set-cookie" in resp_headers_raw:
        resp_headers["set-cookie"] = resp_headers_raw.get("set-cookie", "")[:500]

    result: dict[str, Any] = {
        "status_code": status_code,
        "ok": 200 <= status_code < 400,
        "url": final_url,
        "latency_ms": latency_ms,
        "content_type": ctype,
        "bytes": total_read,
        "headers": resp_headers,
    }
    if is_binary:
        result["binary"] = True
        result["text"] = f"[二进制响应 {ctype or 'application/octet-stream'}，已读取 {total_read} 字节，已跳过文本解码；如需保存请用 run_shell 下载]"
    elif parsed_json is not None:
        result["json"] = parsed_json
    else:
        result["text"] = body_text
    if body_truncated:
        result["truncated"] = True
    return result


async def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Force-terminate a subprocess and its full child tree without hanging on open pipes."""
    pid = proc.pid
    if os.name == "nt" and pid:
        # Run taskkill /F /T BEFORE proc.kill() so Windows can walk the live parent->child tree.
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=3.0)
        except Exception:
            pass
    elif os.name != "nt" and pid:
        import signal as _sig

        with contextlib.suppress(ProcessLookupError, PermissionError, Exception):
            os.killpg(pid, _sig.SIGKILL)
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    except Exception:
        pass


async def execute_shell_command(
    store: WebUIStore,
    repo_root: Path,
    args: dict[str, Any],
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    command = str(args.get("command") or "").strip()
    if not command:
        raise ValueError("command 不能为空")
    timeout_sec = max(2, min(int(args.get("timeout_sec") or 60), 300))
    cwd_arg = str(args.get("cwd") or "").strip()
    workdir = repo_root.resolve()
    if cwd_arg:
        candidate = (workdir / cwd_arg).resolve()
        if not candidate.is_relative_to(workdir) or not candidate.is_dir():
            raise ValueError(f"非法工作目录: {cwd_arg}")
        workdir = candidate

    extra_env = {str(k): str(v) for k, v in (args.get("env") or {}).items()} if isinstance(args.get("env"), dict) else {}
    env = build_subprocess_env(store, extra_overrides=extra_env)

    if os.name == "nt":
        shell_bin = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$OutputEncoding = [Console]::OutputEncoding\n"
            "$global:LASTEXITCODE = 0\n"
            f"{command}\n"
            "if (-not $?) {\n"
            "  if ($LASTEXITCODE -is [int] -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
            "  exit 1\n"
            "}\n"
            "exit 0\n"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        argv = [shell_bin, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    else:
        argv = ["/bin/sh", "-lc", command]

    t0 = time.perf_counter()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(workdir),
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": env,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(*argv, **popen_kwargs)
    timed_out = False
    cancelled = False
    comm_task = asyncio.create_task(proc.communicate())
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
    stdout_b = b""
    stderr_b = b""
    try:
        wait_set: set[asyncio.Task[Any]] = {comm_task}
        if cancel_task is not None:
            wait_set.add(cancel_task)
        done, pending = await asyncio.wait(
            wait_set,
            timeout=float(timeout_sec),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            timed_out = True
            if cancel_task is not None:
                cancel_task.cancel()
            await _kill_process_tree(proc)
            # Keep comm_task running briefly AFTER killing the tree so partial stdout/stderr flushes cleanly
            try:
                stdout_b, stderr_b = await asyncio.wait_for(comm_task, timeout=1.5)
            except BaseException:
                comm_task.cancel()
                stdout_b, stderr_b = b"", b""
        elif cancel_task is not None and cancel_task in done:
            cancelled = True
            await _kill_process_tree(proc)
            comm_task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(comm_task, timeout=1.0)
        else:
            if cancel_task is not None:
                cancel_task.cancel()
            stdout_b, stderr_b = comm_task.result()
    except asyncio.CancelledError:
        await _kill_process_tree(proc)
        comm_task.cancel()
        if cancel_task is not None:
            cancel_task.cancel()
        raise

    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    return {
        "exit_code": proc.returncode if not (timed_out or cancelled) else -1,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "cwd": str(workdir.relative_to(repo_root.resolve())).replace("\\", "/") if workdir != repo_root.resolve() else ".",
        "stdout": stdout[:16000],
        "stderr": stderr[:8000] if not cancelled else "命令已随停止信号立即中断。",
        "stdout_truncated": len(stdout) > 16000,
    }


def inspect_solver_mcp_config(repo_root: Path, config_path: str = "") -> dict[str, Any]:
    path_str = config_path.strip()
    if not path_str:
        try:
            path_str = Settings().solver_mcp_config
        except Exception:
            path_str = ""
    if not path_str and (repo_root / "solver-mcp.local.json").is_file():
        path_str = str((repo_root / "solver-mcp.local.json").resolve())
    if not path_str:
        return {"configured": False, "path": "", "servers": {}, "android_runtime": None}
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        p = (repo_root / p).resolve()
    if not p.is_file():
        return {"configured": False, "path": str(p), "error": "配置文件不存在", "servers": {}}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"configured": False, "path": str(p), "error": str(exc), "servers": {}}
    servers_raw = raw.get("servers", raw) if isinstance(raw, dict) else {}
    servers_view: dict[str, Any] = {}
    if isinstance(servers_raw, dict):
        for name, spec in servers_raw.items():
            if not isinstance(spec, dict) or name == "android_runtime":
                continue
            servers_view[name] = {
                "transport": "streamable-http" if spec.get("url") else "stdio",
                "command": spec.get("command", ""),
                "args": spec.get("args", []),
                "url": spec.get("url", ""),
                "env_keys": sorted((spec.get("env") or {}).keys()) if isinstance(spec.get("env"), dict) else [],
            }
    return {
        "configured": True,
        "path": str(p),
        "servers": servers_view,
        "android_runtime": redact_mapping(raw.get("android_runtime")) if isinstance(raw, dict) else None,
    }


def inspect_recent_traces(repo_root: Path, limit: int = 15) -> list[dict[str, Any]]:
    logs_dir = repo_root / "logs"
    if not logs_dir.is_dir():
        return []
    files = sorted(
        list(logs_dir.glob("trace-*.jsonl")) + list(logs_dir.glob("coordinator-*.jsonl")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:limit]
    out: list[dict[str, Any]] = []
    for fp in files:
        kind = "coordinator" if fp.name.startswith("coordinator-") else "solver_trace"
        info: dict[str, Any] = {
            "file": fp.name,
            "kind": kind,
            "bytes": fp.stat().st_size,
            "mtime": fp.stat().st_mtime,
            "challenge": "",
            "model": "",
            "run_id": "",
            "status": "",
            "flag": "",
            "cost_usd": 0.0,
            "events": 0,
        }
        try:
            with fp.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    info["events"] += 1
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    et = ev.get("type")
                    if et == "start":
                        info["challenge"] = str(ev.get("challenge") or info["challenge"])
                        info["model"] = str(ev.get("model") or info["model"])
                        info["run_id"] = str(ev.get("run_id") or info["run_id"])
                    elif et == "finish":
                        info["status"] = str(ev.get("status") or info["status"])
                        info["flag"] = str(ev.get("flag") or info["flag"])
                        info["run_id"] = str(ev.get("run_id") or info["run_id"])
                        if ev.get("cost_usd") is not None:
                            info["cost_usd"] = float(ev.get("cost_usd") or 0.0)
        except OSError:
            pass
        out.append(info)
    return out


def build_knowledge_service() -> KnowledgeService:
    settings = Settings()
    memory = KnowledgeStore(settings.knowledge_db_path, enabled=settings.knowledge_enabled)
    svc = KnowledgeService(settings, memory)
    svc.external = ExternalKnowledge(settings.external_knowledge_dir)
    svc.local = LocalKnowledge()
    return svc


def list_inbox_drafts() -> list[dict[str, Any]]:
    if not KNOWLEDGE_INBOX_DIR.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(KNOWLEDGE_INBOX_DIR.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
            norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
            verification_status = "unknown"
            confirmation_source = ""
            if norm_text.startswith("---\n") and "\n---\n" in norm_text[4:]:
                try:
                    fm = yaml.safe_load(norm_text.split("\n---\n", 1)[0].removeprefix("---\n"))
                    if isinstance(fm, dict):
                        verification_status = str(fm.get("verification_status") or "unknown")
                        confirmation_source = str(fm.get("confirmation_source") or "")
                except yaml.YAMLError:
                    pass
            first_heading = next(
                (ln.lstrip("# ").strip() for ln in text.splitlines() if ln.strip().startswith("#")),
                p.stem,
            )
            out.append(
                {
                    "filename": p.name,
                    "title": first_heading,
                    "bytes": p.stat().st_size,
                    "mtime": p.stat().st_mtime,
                    "verification_status": verification_status,
                    "confirmation_source": confirmation_source,
                    "preview": text[:400],
                }
            )
        except OSError:
            continue
    return out


def list_curated_local_docs() -> list[dict[str, Any]]:
    if not LOCAL_KNOWLEDGE_DIR.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(LOCAL_KNOWLEDGE_DIR.rglob("*.md")):
        try:
            rel = str(p.relative_to(LOCAL_KNOWLEDGE_DIR)).replace("\\", "/")
            text = p.read_text(encoding="utf-8", errors="replace")
            first_heading = next(
                (ln.lstrip("# ").strip() for ln in text.splitlines() if ln.strip().startswith("#")),
                p.stem,
            )
            out.append({"path": rel, "title": first_heading, "bytes": p.stat().st_size})
        except OSError:
            continue
    return out


class CtfAgentToolRegistry:
    """Tool schema registry and executor for the CTF-Agent conversational operator."""

    def __init__(
        self,
        *,
        store: WebUIStore,
        job_manager: SolveJobManager,
        repo_root: Path | None = None,
        delegate_handler: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        thread_id_getter: Callable[[], str] | None = None,
        cancel_event_getter: Callable[[], asyncio.Event | None] | None = None,
        steer_event_getter: Callable[[], asyncio.Event | None] | None = None,
        allow_local_exec: bool = True,
    ) -> None:
        self.store = store
        self.job_manager = job_manager
        self.repo_root = (repo_root or Path.cwd()).resolve()
        self.delegate_handler = delegate_handler
        self.thread_id_getter = thread_id_getter
        self.cancel_event_getter = cancel_event_getter
        self.steer_event_getter = steer_event_getter
        self.allow_local_exec = allow_local_exec

    def _challenges_root(self, settings: AgentRuntimeSettings) -> Path:
        p = Path(settings.challenges_dir or "challenges")
        return p.resolve() if p.is_absolute() else (self.repo_root / p).resolve()

    def get_tool_schemas(
        self,
        *,
        settings: AgentRuntimeSettings,
        allowed_names: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        schemas: list[dict[str, Any]] = [
            {
                "name": "http_request",
                "description": "通用 HTTP/REST 请求工具：支持任意 URL、方法、自定义 Header（如 Token/Cookie/Authorization）、查询参数与 JSON/文本请求体；对内网/VPN/本机地址自动绕过系统代理。适合直接对接任意 CTF 平台 API、做 Web 探测或提交 Flag。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]},
                        "url": {"type": "string", "description": "完整 http:// 或 https:// 地址"},
                        "headers": {"type": "object", "description": "自定义 HTTP 请求头字典"},
                        "params": {"type": "object", "description": "URL 查询参数字典"},
                        "json_body": {"description": "JSON 请求体（对象或数组）"},
                        "text_body": {"type": "string", "description": "纯文本/表单请求体"},
                        "timeout_sec": {"type": "number", "description": "超时秒数，默认 25，最大 120"},
                        "follow_redirects": {"type": "boolean", "description": "是否自动跟随重定向，默认 true"},
                        "verify_ssl": {"type": "boolean", "description": "是否校验 TLS 证书，默认 true"},
                        "bypass_proxy": {"type": "boolean", "description": "强制直连绕过代理（内网/VPN IP 已自动直连）"},
                    },
                    "required": ["url"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "run_shell",
                "description": (
                    "在当前工作区执行本机终端命令或 Python/curl 脚本。"
                    + (
                        "【当前宿主机为 Windows PowerShell】：严禁使用 head / ls -la / 2>/dev/null 等 Linux 专有语法，复杂脚本请先用 write_workspace_file / patch_workspace_file 写入 work/<题号>/ 再用 python 运行。"
                        if os.name == "nt"
                        else "【当前宿主机为 POSIX sh/bash】。"
                    )
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "要执行的命令或脚本"},
                        "cwd": {"type": "string", "description": "可选：工作区内的子目录，例如 challenges/my-chal"},
                        "timeout_sec": {"type": "integer", "description": "超时秒数，默认 60，最大 300"},
                        "env": {"type": "object", "description": "可选：附加环境变量键值对"},
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_workspace_files",
                "description": "列出当前工作区或指定子目录下的文件列表。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "subpath": {"type": "string", "description": "可选：相对子目录路径"},
                        "limit": {"type": "integer", "description": "最大返回条数，默认 80"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "read_workspace_file",
                "description": "读取当前工作区内任意文本文件（禁止读取 .env）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "工作区相对路径"},
                        "max_chars": {"type": "integer", "description": "最多读取字符数，默认 20000"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "write_workspace_file",
                "description": "在当前工作区内新建或覆写文本文件（如 EXP 脚本、笔记、临时数据；建议按题号放 work/<slug>/xxx.py，禁止修改 .env）。局部改动优先用 patch_workspace_file。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "工作区相对路径，如 work/c08/solve.py"},
                        "content": {"type": "string", "description": "要写入的文本内容"},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "patch_workspace_file",
                "description": "局部精确替换工作区已有文本文件中的代码片段（无需重写整个文件，省 Token 且避免产生 probe2/probe3 垃圾文件；禁止修改 .env）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "工作区相对路径，如 work/c08/solve.py"},
                        "target": {"type": "string", "description": "文件中已存在的精确原文本片段"},
                        "replacement": {"type": "string", "description": "替换后的新文本片段"},
                        "replace_all": {"type": "boolean", "description": "是否替换所有匹配项，默认 false（仅替换首个）"},
                    },
                    "required": ["path", "target", "replacement"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_agents",
                "description": "列出所有可用的协调器与自定义 Agent（ctco、claude、codex 及用户创建的专项 Agent）及其能力。",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "delegate_to_agent",
                "description": "将专项子任务委派给指定 ID 的自定义 Agent 执行（例如把 Web 探测交给 ctco-web-hunter，或把二进制分析交给 ctco-pwn-rev），返回其工具证据与结论。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "agent_id": {"type": "string", "description": "目标 Agent ID（可先用 list_agents 查询）"},
                        "task": {"type": "string", "description": "清晰明确的子任务描述与上下文"},
                    },
                    "required": ["agent_id", "task"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_system_overview",
                "description": "巡检 CTF-Agent 全局运行状态：题库统计、已解题数、活动求解任务、Docker 与 Solver MCP 状态、知识库统计、默认模型。",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "list_challenges",
                "description": "列出本地 challenges/ 目录下的 CTF 题目包，可按分类、状态或关键词过滤。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "category": {"type": "string", "description": "题目分类过滤，如 pwn/web/reverse/crypto/misc/captcha"},
                        "state": {"type": "string", "description": "状态过滤，如 solved / ready"},
                        "keyword": {"type": "string", "description": "题名或描述关键词"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "inspect_challenge",
                "description": "深度读取指定题目的 metadata.yml、solution/manifest.json、文件清单与 writeup.md 摘要。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "challenge_name": {"type": "string", "description": "题目名称或目录名"},
                    },
                    "required": ["challenge_name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "read_challenge_file",
                "description": "安全读取指定题目目录内的文本文件（如 writeup.md、exp/solve.py、metadata.yml）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "challenge_name": {"type": "string", "description": "题目名称或目录名"},
                        "rel_path": {"type": "string", "description": "题目目录内的相对路径，例如 writeup.md 或 exp/solve.py"},
                    },
                    "required": ["challenge_name", "rel_path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "create_local_challenge",
                "description": "在本地 challenges/ 目录下创建一个新 CTF 题目包（自动生成 metadata.yml，保留 distfiles/ 中已下载附件并支持可选文本附件写入）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "题目名称"},
                        "category": {"type": "string", "description": "分类: pwn/web/reverse/crypto/misc/ai"},
                        "description": {"type": "string", "description": "题目描述"},
                        "connection_info": {"type": "string", "description": "远程地址，如 nc host port 或 http://..."},
                        "value": {"type": "integer", "description": "题目分值，默认 100"},
                        "files_map": {
                            "type": "object",
                            "description": "可选：写入 distfiles/ 的文本文件映射（文件名 -> 内容）",
                        },
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "start_solve_job",
                "description": "启动真实 ctf-solve 求解任务：支持单题多模型 Swarm（mode='single'）或全自动 Coordinator 协调者（mode='coordinator'）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["single", "coordinator"], "description": "single=单题Swarm求解，coordinator=整场协调者"},
                        "challenge": {"type": "string", "description": "mode='single' 时的题目目录名或名称"},
                        "platform": {"type": "string", "enum": ["local", "ctfd", "auto"], "description": "mode='coordinator' 时的平台类型"},
                        "platform_url": {"type": "string", "description": "平台 URL（ctfd/auto 模式可选）"},
                        "models": {"type": "array", "items": {"type": "string"}, "description": "求解模型列表，如 ['deepseek/deepseek-chat']；留空使用系统默认"},
                        "initial_hypotheses": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选（Swarm Race 强烈推荐）：与 models 列表按位置一一对应的第 0 步正交攻击假设，避免多路并发实例重复完全相同的初期侦察",
                        },
                        "coordinator": {"type": "string", "description": "Coordinator ID（ctco / claude / codex 或自定义 Agent ID）"},
                        "challenge_types": {"type": "array", "items": {"type": "string"}, "description": "优先求解题型列表"},
                        "login": {"type": "boolean", "description": "auto 模式下是否弹出有头浏览器等待人工完成一次平台登录（默认 false）"},
                        "resume_run": {"type": "string", "description": "可选：恢复指定历史 run_id 继续求解"},
                        "allow_submit": {"type": "boolean", "description": "是否允许向平台提交 Flag（默认 false 安全演练）"},
                    },
                    "required": ["mode"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "confirm_platform_login",
                "description": "当使用 login=true 启动的求解任务等待用户在 Playwright 浏览器完成登录时，发送确认信号让其继续抓取题目并求解。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "description": "等待登录确认的求解任务 run_id"},
                    },
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_solve_jobs",
                "description": "列出从 UI/Agent 启动的所有求解任务状态及历史平台运行记录。",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "wait_for_solve_jobs",
                "description": "事件驱动式等待后台求解器子代理（严禁使用 run_shell sleep 盲等！）：只要任意求解器拿到 Flag、结束、或用户追加指令/点停止，会 0ms 立即唤醒并返回所有任务的最新状态摘要。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "timeout_sec": {
                            "type": "number",
                            "description": "最长等待秒数（5~180，默认 60；有事件发生会立刻提前返回）",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_solve_job_logs",
                "description": "读取指定求解任务 run_id 的最新终端输出日志与 Flag 发现摘要。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "description": "求解任务 run_id"},
                        "tail_lines": {"type": "integer", "description": "返回最后多少行日志，默认 80"},
                    },
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "inspect_solver_transcript",
                "description": "深度读取指定求解任务 run_id 下底层 UnifiedSolver 的最近 N 步结构化工具调用参数与完整输出节选（不再受终端 stdout 160 字符截断限制，适合在 guide_solve_job 纠偏前精准诊断卡点）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "description": "求解任务 run_id"},
                        "agent": {"type": "string", "description": "可选：按模型名或子代理标识过滤"},
                        "last_n": {"type": "integer", "description": "每个子代理返回最近多少条结构化消息（1~30，默认 8）"},
                    },
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "guide_solve_job",
                "description": "向正在运行的 UnifiedSolver 求解器子代理实时注入纠偏指导/新线索/换向策略（无需杀进程重启，不丢失沙箱工作区现场；可通过 challenge 与 target_agent 定向投递给指定题目或 Swarm 竞速实例，避免多路串扰）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "description": "正在运行的求解任务 run_id"},
                        "guidance": {"type": "string", "description": "具体明确的纠偏建议、漏洞切入点、已排除方向或最新靶机地址"},
                        "challenge": {
                            "type": "string",
                            "description": "可选：仅向该题目名或题目目录对应的求解器投递（留空则对当前 run_id 下所有题目生效）",
                        },
                        "target_agent": {
                            "type": "string",
                            "description": "可选：仅向指定模型/Agent 实例（如 agent_id、model_spec 或 role）投递，避免干扰多路竞速中的其他假设分支",
                        },
                    },
                    "required": ["run_id", "guidance"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "send_coordinator_message",
                "description": "向正在运行的 Coordinator 求解任务实时发送 Operator 指导消息（等价于 ctf-msg）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "description": "运行中的 Coordinator 任务 run_id"},
                        "message": {"type": "string", "description": "要发送给 Coordinator 的指令或提示"},
                    },
                    "required": ["run_id", "message"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "stop_solve_job",
                "description": "安全停止正在运行的求解任务。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "description": "要停止的求解任务 run_id"},
                    },
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "search_knowledge",
                "description": "检索 CTF-Agent 离线知识库（本地精选方法论 + 外部 CTF 知识快照 + 历史解题记忆）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "检索关键词（中英文皆可）"},
                        "kind": {"type": "string", "description": "可选类型过滤: article/writeup/cheatsheet/tool/script"},
                        "limit": {"type": "integer", "description": "返回条数 (1-10)"},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "read_knowledge_doc",
                "description": "按 document_id 读取知识库文档正文片段。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "document_id": {"type": "string", "description": "search_knowledge 返回的 document_id"},
                        "start_line": {"type": "integer", "description": "起始行号，默认 1"},
                        "line_count": {"type": "integer", "description": "读取行数，默认 100"},
                    },
                    "required": ["document_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_knowledge_inbox",
                "description": "列出 knowledge/inbox/ 中等待人工/Agent 审阅入库的解题经验草稿。",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "approve_knowledge_draft",
                "description": "审阅批准 knowledge/inbox/ 中的指定草稿文件并写入精选本地知识库及重建索引。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "draft_filename": {"type": "string", "description": "knowledge/inbox/ 下的文件名，例如 foo.md"},
                    },
                    "required": ["draft_filename"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "sync_external_knowledge",
                "description": "从上游 CTF 知识仓库拉取并原子发布离线可检索知识快照（等价于 ctf-knowledge sync）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string", "description": "Git 分支、Tag 或完整 Commit SHA，默认 main"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "build_or_verify_sandbox",
                "description": "检查 Docker 沙箱镜像状态，或启动 tools/build_sandbox.py 校验/构建 ctf-sandbox 镜像。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skip_build": {"type": "boolean", "description": "true=仅校验已有镜像（推荐先检）；false=完整构建镜像"},
                        "image": {"type": "string", "description": "镜像名，默认 ctf-sandbox"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "audit_writeups",
                "description": "审计本地 challenges/ 中已有 writeup.md 的证据链、配图路径、EXP 复现状态与格式版本。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "challenge_name": {"type": "string", "description": "可选：只审计单个题目"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "backfill_writeups",
                "description": "根据指定 run_id 的日志与 manifest 补全/重生成中文题解（writeup.md）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string", "description": "历史运行 run_id"},
                        "challenge_name": {"type": "string", "description": "可选：只补全单个题目"},
                        "force": {"type": "boolean", "description": "是否覆盖已有 writeup.md"},
                    },
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "inspect_solver_mcp",
                "description": "检查当前配置的 Solver MCP 工具链（IDA Pro、JADX、Kali、REA、Android Runtime）与 Docker 沙箱可用性。",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "inspect_recent_traces",
                "description": "查看 logs/ 下最近的 Solver Trace 与 Coordinator JSONL 日志摘要（题目、模型、Flag、耗时/成本）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "description": "返回最近多少条日志，默认 10"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "save_operator_memory",
                "description": "将重要的比赛策略、环境信息、偏好或解题线索写入跨对话长期记忆库。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "description": "简洁明确的记忆内容"},
                        "category": {"type": "string", "description": "分类: strategy / target / preference / finding"},
                    },
                    "required": ["content"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_operator_memories",
                "description": "查看当前已保存的长期作战记忆。",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "update_task_board",
                "description": "维护当前会话的结构化作战看板（逐题记录状态、靶机地址、求解器 run_id、候选 Flag 与提交状态），防止多题并发时遗忘。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "challenge_name": {"type": "string", "description": "题目名或题号"},
                        "category": {"type": "string", "description": "分类（web/pwn/reverse/crypto/misc/forensics）"},
                        "status": {
                            "type": "string",
                            "enum": ["queued", "recon", "solving", "candidate", "solved", "blocked", "skipped"],
                            "description": "当前进度状态",
                        },
                        "endpoint": {"type": "string", "description": "靶机连接地址（如 http://ip:port 或 nc ip port）"},
                        "solver_run_id": {"type": "string", "description": "关联的 start_solve_job run_id"},
                        "candidate_flag": {"type": "string", "description": "已获得或待提交的 Flag"},
                        "submitted": {"type": "boolean", "description": "是否已在平台确认提交成功"},
                        "notes": {"type": "string", "description": "简短技术备注或下一步动作"},
                    },
                    "required": ["challenge_name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_task_board",
                "description": "读取当前会话的结构化作战看板总览。",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "load_ctf_skill",
                "description": "按需加载某个 CTF 领域的精炼排查方法论（web / pwn / reverse / crypto / forensics / misc / mobile），避免首轮提示词膨胀。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "domain": {"type": "string", "description": "领域名：web / pwn / reverse / crypto / forensics / misc / mobile"},
                    },
                    "required": ["domain"],
                    "additionalProperties": False,
                },
            },
        ]
        if settings.approval_policy == "readonly":
            schemas = [s for s in schemas if s["name"] not in APPROVAL_GATED_TOOLS]
        if not self.allow_local_exec:
            schemas = [
                s
                for s in schemas
                if s["name"] not in {"run_shell", "write_workspace_file", "patch_workspace_file"}
            ]
        if allowed_names is not None:
            schemas = [s for s in schemas if s["name"] in allowed_names]
        return schemas

    async def execute(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        settings: AgentRuntimeSettings,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self.allow_local_exec and name in {
            "run_shell",
            "write_workspace_file",
            "patch_workspace_file",
        }:
            return {
                "ok": False,
                "error": f"当前服务以非本机地址监听且未开启 --allow-remote-exec，出于安全保护已禁用 `{name}`。",
                "duration_ms": 0.0,
            }
        if settings.approval_policy == "readonly" and name in APPROVAL_GATED_TOOLS:
            return {
                "ok": False,
                "error": f"当前策略为只读模式 (readonly)，已阻止变更类工具 `{name}`。",
                "duration_ms": 0.0,
            }
        try:
            result = await self._dispatch(name=name, args=arguments, settings=settings)
            return {
                "ok": True,
                "result": result,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc),
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

    async def _dispatch(
        self,
        *,
        name: str,
        args: dict[str, Any],
        settings: AgentRuntimeSettings,
    ) -> Any:
        ch_root = self._challenges_root(settings)

        if name == "http_request":
            return await execute_http_request(args)

        if name == "run_shell":
            cancel_ev = self.cancel_event_getter() if self.cancel_event_getter else None
            return await execute_shell_command(self.store, self.repo_root, args, cancel_event=cancel_ev)

        if name == "list_workspace_files":
            sub = str(args.get("subpath") or "").strip().replace("\\", "/").lstrip("/")
            base = self.repo_root.resolve()
            if sub:
                base = _safe_workspace_path(self.repo_root, sub)
            if not base.is_dir():
                raise FileNotFoundError(f"目录不存在: {sub or '.'}")
            limit = max(1, min(int(args.get("limit") or 80), 300))
            skip_dirs = {".git", ".venv", "node_modules", "__pycache__", ".ruff_cache"}
            out_files: list[str] = []
            for p in sorted(base.rglob("*")):
                if any(part in skip_dirs for part in p.parts):
                    continue
                if p.is_file():
                    out_files.append(str(p.relative_to(self.repo_root.resolve())).replace("\\", "/"))
                    if len(out_files) >= limit:
                        break
            return {"base": sub or ".", "count": len(out_files), "files": out_files}

        if name == "read_workspace_file":
            target = _safe_workspace_path(self.repo_root, str(args.get("path") or ""))
            if not target.is_file():
                raise FileNotFoundError(f"文件不存在: {args.get('path')}")
            raw = target.read_bytes()
            if b"\0" in raw[:2048]:
                return {"path": str(args.get("path")), "binary": True, "bytes": len(raw)}
            max_c = max(500, min(int(args.get("max_chars") or 20000), 60000))
            txt = raw.decode("utf-8", errors="replace")
            return {
                "path": str(args.get("path")),
                "bytes": len(raw),
                "truncated": len(txt) > max_c,
                "content": txt[:max_c],
            }

        if name == "write_workspace_file":
            target = _safe_workspace_path(self.repo_root, str(args.get("path") or ""))
            target.parent.mkdir(parents=True, exist_ok=True)
            content = str(args.get("content") or "")
            target.write_text(content, encoding="utf-8")
            return {
                "ok": True,
                "path": str(target.relative_to(self.repo_root.resolve())).replace("\\", "/"),
                "bytes": len(content.encode("utf-8")),
            }

        if name == "patch_workspace_file":
            target_path = _safe_workspace_path(self.repo_root, str(args.get("path") or ""))
            if not target_path.is_file():
                raise FileNotFoundError(f"文件不存在: {args.get('path')}")
            raw_bytes = target_path.read_bytes()
            if b"\x00" in raw_bytes[:2048]:
                raise ValueError("不支持对二进制文件执行 patch_workspace_file")
            old_text = str(args.get("target") or "")
            new_text = str(args.get("replacement") or "")
            if not old_text:
                raise ValueError("target 不能为空")
            cur = raw_bytes.decode("utf-8", errors="replace")
            count = cur.count(old_text)
            if count == 0:
                raise ValueError("未在文件中找到完全匹配的 target 片段，请先 read_workspace_file 核对内容")
            replace_all = bool(args.get("replace_all", False))
            if count > 1 and not replace_all:
                raise ValueError(
                    f"target 在文件中匹配到 {count} 处，请提供更多上下文行使其唯一，或显式设置 replace_all=true"
                )
            updated = cur.replace(old_text, new_text) if replace_all else cur.replace(old_text, new_text, 1)
            target_path.write_text(updated, encoding="utf-8")
            return {
                "ok": True,
                "path": str(target_path.relative_to(self.repo_root.resolve())).replace("\\", "/"),
                "occurrences": count if replace_all else 1,
                "bytes": len(updated.encode("utf-8")),
            }

        if name == "list_agents":
            agents = ensure_builtin_agents(self.store)
            return {
                "count": len(agents),
                "agents": [
                    {
                        "id": a["id"],
                        "name": a["name"],
                        "engine": a["engine"],
                        "description": a["description"],
                        "tool_groups": a["tool_groups"],
                        "can_coordinate": a["can_coordinate"],
                    }
                    for a in agents
                ],
            }

        if name == "delegate_to_agent":
            if self.delegate_handler is None:
                raise RuntimeError("当前嵌套子 Agent 层级不支持再次递归委派")
            aid = str(args.get("agent_id") or "").strip()
            task = str(args.get("task") or "").strip()
            if not aid or not task:
                raise ValueError("agent_id 和 task 均不能为空")
            return await self.delegate_handler(aid, task)

        if name == "get_system_overview":
            challenges = await asyncio.to_thread(scan_challenges, ch_root)
            jobs = self.job_manager.list_jobs(limit=20)
            mcp_info = await asyncio.to_thread(
                inspect_solver_mcp_config, self.repo_root, settings.default_solver_mcp_config
            )
            docker_bin = shutil.which("docker")
            local_kb = await asyncio.to_thread(lambda: LocalKnowledge().status())
            inbox = await asyncio.to_thread(list_inbox_drafts)
            return {
                "challenges_total": len(challenges),
                "challenges_solved": sum(1 for c in challenges if c.get("state") == "solved"),
                "writeups_count": sum(1 for c in challenges if c.get("has_writeup")),
                "active_solve_jobs": sum(1 for j in jobs if j.get("running")),
                "recent_jobs_count": len(jobs),
                "docker_cli_present": bool(docker_bin),
                "solver_mcp_configured": bool(mcp_info.get("configured")),
                "solver_mcp_servers": list((mcp_info.get("servers") or {}).keys()),
                "local_knowledge_docs": int(local_kb.get("documents") or local_kb.get("document_count") or 0),
                "knowledge_inbox_pending": len(inbox),
                "default_models": settings.default_models,
            }

        if name == "list_challenges":
            items = await asyncio.to_thread(scan_challenges, ch_root)
            cat = str(args.get("category") or "").strip().lower()
            st = str(args.get("state") or "").strip().lower()
            kw = str(args.get("keyword") or "").strip().lower()
            filtered = []
            for it in items:
                if cat and str(it.get("category", "")).lower() != cat:
                    continue
                if st and str(it.get("state", "")).lower() != st:
                    continue
                if kw and kw not in (
                    f"{it.get('name', '')} {it.get('dir_name', '')} {it.get('description_preview', '')}"
                ).lower():
                    continue
                filtered.append(it)
            return {"total": len(filtered), "challenges": filtered[:80]}

        if name == "inspect_challenge":
            detail = await asyncio.to_thread(
                inspect_challenge_detail, ch_root, str(args.get("challenge_name") or "")
            )
            # Keep LLM tool payload crisp while preserving full details
            summary_detail = dict(detail)
            wu = str(summary_detail.get("writeup_markdown") or "")
            if len(wu) > 4000:
                summary_detail["writeup_markdown"] = wu[:4000] + f"\n... [truncated, total {len(wu)} chars]"
            return summary_detail

        if name == "read_challenge_file":
            return await asyncio.to_thread(
                read_safe_challenge_file,
                ch_root,
                str(args.get("challenge_name") or ""),
                str(args.get("rel_path") or ""),
            )

        if name == "create_local_challenge":
            raw_files_map = args.get("files_map")
            files_map = (
                {str(k): str(v) for k, v in raw_files_map.items()}
                if isinstance(raw_files_map, dict)
                else None
            )
            return await asyncio.to_thread(
                create_challenge_package,
                ch_root,
                name=str(args.get("name") or ""),
                category=str(args.get("category") or "misc"),
                description=str(args.get("description") or ""),
                connection_info=str(args.get("connection_info") or ""),
                value=int(args.get("value") or 100),
                files_map=files_map,
            )

        if name == "start_solve_job":
            mode = str(args.get("mode") or "single")
            challenge_arg = str(args.get("challenge") or "")
            if mode == "single" and challenge_arg:
                ch_dir = _safe_challenge_dir(ch_root, challenge_arg)
                challenge_arg = str(ch_dir.relative_to(self.repo_root)).replace("\\", "/")
            models = args.get("models") or settings.default_models
            return await self.job_manager.start_job(
                mode=mode,
                thread_id=self.thread_id_getter() if self.thread_id_getter else "",
                challenge=challenge_arg,
                challenges_dir=settings.challenges_dir,
                platform=str(args.get("platform") or settings.default_platform),
                platform_url=str(args.get("platform_url") or ""),
                models=[str(m) for m in models],
                initial_hypotheses=[
                    str(h).strip() for h in (args.get("initial_hypotheses") or []) if str(h).strip()
                ],
                coordinator=str(args.get("coordinator") or settings.default_coordinator),
                challenge_types=[str(x) for x in (args.get("challenge_types") or [])],
                solver_mcp_config=settings.default_solver_mcp_config,
                max_challenges=settings.default_max_challenges,
                login=bool(args.get("login", False)),
                resume_run=str(args.get("resume_run") or ""),
                allow_submit=bool(
                    args.get("allow_submit")
                    if args.get("allow_submit") is not None
                    else settings.allow_submit_by_default
                ),
            )

        if name == "confirm_platform_login":
            return await self.job_manager.confirm_login(str(args.get("run_id") or ""))

        if name == "list_solve_jobs":
            return {
                "jobs": self.job_manager.list_jobs(limit=25),
                "historical_state_runs": self.job_manager.list_historical_state_runs(limit=15),
            }

        if name == "wait_for_solve_jobs":
            tid = self.thread_id_getter() if self.thread_id_getter else ""
            cancel_ev = self.cancel_event_getter() if self.cancel_event_getter else None
            steer_ev = self.steer_event_getter() if self.steer_event_getter else None
            return await self.job_manager.wait_for_jobs(
                thread_id=tid,
                timeout_sec=float(args.get("timeout_sec") or 60.0),
                cancel_event=cancel_ev,
                steer_event=steer_ev,
            )

        if name == "get_solve_job_logs":
            run_id = str(args.get("run_id") or "")
            tail = max(10, min(int(args.get("tail_lines") or 80), 400))
            job = self.job_manager.get_job(run_id)
            if not job:
                raise FileNotFoundError(f"未找到求解任务 {run_id}")
            logs = job.get("recent_logs") or []
            trace_progress = await asyncio.to_thread(
                self.job_manager.read_trace_progress,
                challenge=str(job.get("challenge") or ""),
                run_id=run_id,
                limit_steps=12,
            )
            return {
                "run_id": run_id,
                "status": job.get("status"),
                "running": job.get("running"),
                "mode": job.get("mode"),
                "challenge": job.get("challenge"),
                "flags_detected": job.get("flags_detected", []),
                "trace_progress": trace_progress,
                "logs": logs[-tail:],
            }

        if name == "inspect_solver_transcript":
            return await asyncio.to_thread(
                read_solver_transcript,
                self.repo_root,
                run_id=str(args.get("run_id") or ""),
                agent=str(args.get("agent") or ""),
                last_n=int(args.get("last_n") or 8),
            )

        if name == "guide_solve_job":
            return self.job_manager.send_solver_guidance(
                str(args.get("run_id") or ""),
                str(args.get("guidance") or ""),
                sender="coordinator",
                challenge=str(args.get("challenge") or ""),
                target_agent=str(args.get("target_agent") or ""),
            )

        if name == "send_coordinator_message":
            return await self.job_manager.send_operator_message(
                str(args.get("run_id") or ""),
                str(args.get("message") or ""),
            )

        if name == "stop_solve_job":
            return await self.job_manager.stop_job(str(args.get("run_id") or ""))

        if name == "search_knowledge":
            svc = build_knowledge_service()
            limit = max(1, min(int(args.get("limit") or 5), 10))
            return await asyncio.to_thread(
                svc.search,
                str(args.get("query") or ""),
                kind=str(args.get("kind") or ""),
                limit=limit,
            )

        if name == "read_knowledge_doc":
            svc = build_knowledge_service()
            return await svc.read_async(
                str(args.get("document_id") or ""),
                start_line=max(1, int(args.get("start_line") or 1)),
                line_count=max(1, min(int(args.get("line_count") or 100), 300)),
            )

        if name == "list_knowledge_inbox":
            return {"drafts": list_inbox_drafts(), "local_docs_count": len(list_curated_local_docs())}

        if name == "approve_knowledge_draft":
            draft = str(args.get("draft_filename") or "").strip()
            if not draft or "/" in draft or "\\" in draft or ".." in draft:
                raise ValueError("draft_filename 必须是 knowledge/inbox/ 下的单个文件名")
            return await asyncio.to_thread(approve_draft, draft, allow_operator_review=True)

        if name == "sync_external_knowledge":
            ref = str(args.get("ref") or "main").strip() or "main"
            return await asyncio.to_thread(ExternalKnowledge.sync, Settings().external_knowledge_dir, ref=ref)

        if name == "build_or_verify_sandbox":
            return await self.job_manager.start_sandbox_build(
                image=str(args.get("image") or ""),
                skip_build=bool(args.get("skip_build", True)),
            )

        if name == "audit_writeups":
            ch_arg = str(args.get("challenge_name") or "").strip()
            names = (ch_arg,) if ch_arg else ()
            rows = await asyncio.to_thread(audit_writeups, ch_root, names)
            return {
                "total": len(rows),
                "with_issues": sum(1 for r in rows if r.get("issues")),
                "rows": rows,
            }

        if name == "backfill_writeups":
            run_id = str(args.get("run_id") or "").strip()
            ch_arg = str(args.get("challenge_name") or "").strip()
            names = (ch_arg,) if ch_arg else ()
            scheduled, messages = await run_backfill(
                run_id,
                ch_root,
                self.repo_root / "logs",
                force=bool(args.get("force", False)),
                challenge_names=names,
            )
            return {"scheduled": scheduled, "messages": messages}

        if name == "inspect_solver_mcp":
            mcp_info = await asyncio.to_thread(
                inspect_solver_mcp_config, self.repo_root, settings.default_solver_mcp_config
            )
            return {
                "docker_cli": shutil.which("docker") or "",
                "mcp": mcp_info,
            }

        if name == "inspect_recent_traces":
            limit = max(1, min(int(args.get("limit") or 10), 40))
            return {"traces": await asyncio.to_thread(inspect_recent_traces, self.repo_root, limit)}

        if name == "save_operator_memory":
            content = str(args.get("content") or "").strip()
            if not content:
                raise ValueError("记忆内容不能为空")
            return self.store.save_memory(
                memory_id=new_id("mem"),
                content=content,
                category=str(args.get("category") or "strategy"),
                source="agent_tool",
            )

        if name == "list_operator_memories":
            return {"memories": self.store.list_memories(limit=30)}

        if name == "update_task_board":
            tid = self.thread_id_getter() if self.thread_id_getter else ""
            if not tid:
                raise ValueError("当前工具调用未绑定会话 thread_id，无法更新作战看板")
            item = self.store.upsert_board_item(
                thread_id=tid,
                challenge_name=str(args.get("challenge_name") or ""),
                category=str(args["category"]) if args.get("category") is not None else None,
                status=str(args["status"]) if args.get("status") is not None else None,
                endpoint=str(args["endpoint"]) if args.get("endpoint") is not None else None,
                solver_run_id=str(args["solver_run_id"]) if args.get("solver_run_id") is not None else None,
                candidate_flag=str(args["candidate_flag"]) if args.get("candidate_flag") is not None else None,
                submitted=bool(args["submitted"]) if args.get("submitted") is not None else None,
                notes=str(args["notes"]) if args.get("notes") is not None else None,
            )
            return {"updated": item, "total": len(self.store.list_board_items(tid))}

        if name == "get_task_board":
            tid = self.thread_id_getter() if self.thread_id_getter else ""
            items = self.store.list_board_items(tid) if tid else []
            return {"thread_id": tid, "total": len(items), "items": items}

        if name == "load_ctf_skill":
            return load_skill_playbook(str(args.get("domain") or ""))

        raise ValueError(f"未知工具: {name}")
