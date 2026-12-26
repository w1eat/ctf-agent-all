# Changelog

All notable changes to **CTF Agent All (CTCO)** are documented in this file.

---

## [UI-1] - 2026-12-26

### 🎯 全量迁移至 CTCO 对话式 Web UI 控制台与统一 Agent 运行时

本次版本将项目从纯命令行工具全面升级为 **CTCO（CTF Coordinator Orchestrator）全功能 Web UI 工作台**，并完成了协调器与底层求解器的运行时框架统一、生产级上下文引擎重构及多项实战协同优化。

### ✨ 新增功能（Added）
- **CTCO 全功能 Web UI 控制台**（`backend/web/` + `frontend/`，一键启动 `start_ui.bat` / `start_ui.ps1` / `ctf-ui`）：
  - **对话式总协调器工作台**：支持多会话管理、流式思考与正文输出、工具调用实时卡片、模型中间分析播报（`assistant_note`）、多图上传（兼容多轮截图保留与纯文本模型降级告警）、运行中实时追加指令（`steer`）、人工审批闸门（`ask_all` / `confirm_launch` / `auto_safe` / `readonly`）、会话分叉（`fork`）、回退（`rewind`）、Markdown 战报导出与断线无缝重连。
  - **100% UI 配置中心（免手改 `.env`）**：在浏览器中统一配置大脑模型（DeepSeek / OpenAI / Anthropic / Gemini / Ollama / 自定义中转）、Solver 凭据与自定义环境变量透传、Docker 沙箱参数、并发与美元预算、各模式步数上限与自动压缩阈值，并内置凭据脱敏保护。
  - **Agent 中心（多 Agent / 协调器工坊）**：内置 `ctco`、`claude`、`codex` 与 4 套专家模板，支持自由新建自定义 Agent（独立协议/模型/API Key/提示词/工具组权限），支持 **标准 / 专家 Pro / Team 三角色接力 / 并发 3 路巡检** 4 种协同模式与 `delegate_to_agent` 子代理委派。
  - **题目与中文题解 / 求解任务监控 / 离线知识库 / MCP 工具链面板**：支持本地建题与附件上传、一键启动/停止/实时追踪求解流、Playwright 人工登录一键继续、Inbox 知识草稿人工审阅入库与本地重建索引、Solver MCP（IDA / JADX / Kali / REA / Android）可视化配置与 Docker 沙箱构建校验。
- **统一 Agent 运行时底座 (`UnifiedAgentRuntime`) & `UnifiedSolver`**（`backend/runtime.py`、`backend/agents/unified_solver.py`、`backend/agents/ctco_coordinator.py`）：
  - 协调器、后台比赛协调器与默认 Docker 求解器全面统一到同一套运行时内核，共享上下文压缩、Spill-to-Disk、循环检测、缓存感知计费与模型路由（支持 `deepseek/*`、`openai/*`、`anthropic/*`、`google/*`、`zen/*`、`azure/*`、`ollama/*`、`ctco/*`）。
  - 求解器运行期间实时写入 `.runtime/solver_events/<run_id>.jsonl` 遥测，前端右侧「求解流」实时渲染步骤卡片、Prompt Cache 命中率与累计费用。
- **生产级上下文引擎（Context Harness）**：
  - **双轨结构化 LLM 账本（`thread_llm_items`）**：增量持久化真实 `assistant(tool_calls)` + `tool(result)`，彻底消除跨轮与 Team 交棒失忆，支持与 `fork` / `rewind` 同步回溯。
  - **Append-Only KV Prefix Cache 优化**：System Prompt 全程静态化，动态工作区与看板快照改为 `<runtime_context>` 仅附着于当前轮用户消息；为 Anthropic 协议自动注入 `cache_control: {"type": "ephemeral"}` 显式缓存断点；前端状态栏实时展示 `⚡ Cache XX%` 与累计费用。
  - **6 栏结构化上下文压缩 + 尾部原文保留 + JSONL 无损归档**：支持手动 `/compact` 与阈值自动压缩，压缩前原文归档至 `.runtime/transcripts/<thread_id>.jsonl`。
  - **大输出落盘防截断（Spill-to-Disk）**：协调器与 Docker 沙箱 `bash` 超长输出自动落盘并保留头尾与可读路径。
- **Solver 沙箱硬实力升级**（`backend/tools/core.py`、`backend/tools/sandbox.py`、`backend/skills_catalog.py`）：
  - 新增容器内精确局部修改 **`patch_file`**、行号分页读取 **`read_file(start_line, end_line)`**、基于 `tmux` 的持久交互终端 **`pty_start` / `pty_write` / `pty_read` / `pty_close`**（适配 `gdb` / `nc` / REPL）、渐进式领域方法论 **`load_ctf_skill`** 及 MCP 延迟检索 **`search_analysis_tools`**。
- **结构化作战看板 + 确定性 Hooks + 子代理事件推送**（`backend/web/store.py`、`backend/web/hooks.py`、`backend/web/job_manager.py`）：
  - 新增会话级 `competition_board` 表、`update_task_board` / `get_task_board` 工具与右侧「看板」标签页，自动注入每轮上下文并随 `SolveJob` 结束/出 Flag 自动同步状态。
  - 新增 `PreToolUse` / `PostToolUse` / `PreStop` 确定性护栏（拦截 `.env` 密钥打印、Windows PowerShell 非法语法与重复提交已拒 Flag；自动正则捕获真实候选 Flag；`LoopDetector` 触发时自动检索离线知识库 Auto-RAG）。
  - `SolveJob` 检测到 Flag 或结束时自动向运行中主协调器推送 `<subagent_notification>` 并刷新前端看板；新增防重复做题调度提醒。
  - `solve_jobs` 绑定 `thread_id`：停止主对话时自动级联停止子代理求解任务；删除对话时自动级联停止并清理关联求解任务、日志文件与归档转录；「求解流」支持按当前对话筛选、单条删除与一键清理已结束任务。

### 🐛 修复与稳定性改进（Fixed）
- 修复 Windows 下 `run_shell` 引号与编码问题（切换 PowerShell UTF-16LE `-EncodedCommand` 执行）及含只读 `.git` 文件题目目录删除失败问题。
- 修复 `backend/web/__init__.py` 与 `backend/runtime.py` 在独立 CLI 子进程中的循环导入问题（改为 PEP 562 延迟导出）及 `backend/web/app.py` 导入副作用误标运行中任务为 `interrupted` 的问题。
- 修复 `SolveJob` 捕获致命异常后仍误报 `completed` 的问题及 `get_job()` 漏回填 `flags_detected` 的问题。
- 修复 `verify_candidate` 工具参数缺少 `data_flow_path` 精确 4 字段 JSON 说明导致的模型反复试错问题。
- 修复 `/compact` 压缩后底部 Token 计数器未同步刷新、Inbox 草稿人工审批按钮拦截以及历史运行僵尸状态清理问题。

### ✅ 质量保障（Testing）
- 新增覆盖 Web UI REST/SSE API、双轨账本、KV Cache、Spill-to-Disk、LoopDetector、Hooks、作战看板、UnifiedSolver、子代理自动推送、级联停止/清理与独立子进程导入的完整自动化测试套件（[tests/test_web_ui_api.py](tests/test_web_ui_api.py)），并通过 `ruff`、`ty` 与前端 `tsc && vite build` 零错误校验。

---

## [v4] - 2026-12-26

Baseline CLI & Swarm 里程碑版本（对应原 `main` 分支 `9a66e7da`，全量迁移 Web UI 前的稳定快照）。

### 核心变更（Highlights since v3）
- **安全与沙箱加固**：完善 `web_fetch` SSRF 防护（拦截 IPv4/IPv6/映射地址/整数与八进制混淆字面量及重定向二次校验）、Docker 容器进程级所有权锁与孤儿清理、Webhook UUID 校验与工作区安全路径边界。
- **并发与求解可靠性**：共享 Codex JSON-RPC 传输层、统一 Solver MCP 生命周期与 REA / IDA / JADX / Kali 网关隔离、假设追踪与预检执行（`bash_checked` / `report_experiment`）、交互式题目流程与 Android 运行时检查。
- **知识库、沙箱与工程化**：新增 GitHub Actions CI 工作流（`.github/workflows/ci.yml`）、本地精选 CTF 知识卡片库、扩展 Docker 沙箱工具集以及全量 `ruff` / `ty` / `pytest` 回归测试。

---

## [v3] - 2026-11-10
- 新增题目目录自动发现、题目专属提交流程（Recipe）与可恢复的 Coordinator 请求机制。

## [v2]
- 引入中文题解证据链追踪与模型成本/Token 统计。

## [v1]
- 首个多模型 Docker Solver Swarm 原型版本。
