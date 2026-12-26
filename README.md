# CTF Agent All (CTCO)

**本项目由 w1eat 参考 [verialabs/ctf-agent](https://github.com/verialabs/ctf-agent) 项目开发。** 现已全面升级为 **CTCO（CTF Coordinator Orchestrator）对话式自主攻防 Agent Web UI 控制台（`UI-1`）**，协调器与底层 Docker 求解器全面统一至同一套 `UnifiedAgentRuntime` 内核：所有配置、模型密钥、自定义 Agent、靶场接入、附件上传、Docker 沙箱构建、Solver MCP 管理、作战看板、离线知识库与中文题解流水线均可在浏览器中可视化或直接对话操作，**无需手改 `.env`，无需记忆命令行参数**。

> 📋 版本演进与详细更新日志见 [CHANGELOG.md](CHANGELOG.md)。

## 一键启动 Web UI

需要 Git、Git LFS、`uv`、Python 3.14+、Node.js（首次构建前端）以及可用的 Docker Linux 容器引擎。

- **Windows 双击启动**：直接双击仓库根目录的 [`start_ui.bat`](start_ui.bat)（或运行 `.\start_ui.ps1`），自动构建前端并在浏览器打开 `http://127.0.0.1:8787`。
- **单行启动**：
  ```powershell
  uv run --no-sync python -m backend.web --host 127.0.0.1 --port 8787 --open-browser
  ```

首次克隆后如尚未同步依赖与 LFS 资源，先准备一次本机环境：

```powershell
git lfs install
git clone https://github.com/w1eat/ctf-agent-all.git
cd ctf-agent-all
git lfs pull
uv venv --clear --python 3.14
uv sync --python 3.14
```

## 全部操作均在 Web UI 完成

| 页面 / 能力 | 说明 |
| --- | --- |
| **对话式作战工作台（默认首页）** | 直接粘贴 CTF 靶场网址、单题地址或描述，由自主指挥智能体自动建题、调度多模型 Swarm / Coordinator、查知识库与审计题解；支持 `/` 斜杠命令、`@` 引用题目与任务、截图粘贴、标准/专家/Team 三角色/3 路并发模式、人工审批闸门、运行中追加提示、`/compact` 压缩与 Markdown 导出。 |
| **配置大脑模型 + 系统设置（免 `.env`）** | 在 UI 中统一管理 DeepSeek / OpenAI / Claude / Gemini / Ollama / 中转接口密钥、CTFd Token、Docker 沙箱镜像、单题美元预算上限、并发数与长期作战记忆，自动脱敏落盘本地 SQLite 并实时透传给所有求解进程。 |
| **题目与中文题解库** | 浏览 `challenges/` 全部题目、在线阅读 `writeup.md` / `exp/` / `manifest.json`、创建本地题目包、直接上传任意二进制/压缩包附件到 `distfiles/`、一键交给 Agent 分析或启动单题 Swarm 求解。 |
| **求解任务与实时监控台** | 启动单题 Swarm 或整场 Coordinator（`local` / `auto` / `ctfd`），实时查看流式终端日志；支持 `--login` 浏览器首次登录的一键确认继续、运行中实时向 Coordinator 注入 Operator 指令，以及历史运行一键断点续跑。 |
| **离线知识库与草稿审阅** | 离线 FTS5 全文检索（本地精选方法卡 + 外部 CTF 知识快照 + 历史解题记忆）、一键同步上游知识仓库、重建本地索引，以及审阅/批准/丢弃 `knowledge/inbox/` 解题草稿。 |
| **Docker 沙箱、MCP 工具链与题解审计** | 一键校验或构建 `ctf-sandbox` Docker 镜像、可视化增删改 Solver MCP（IDA / JADX / Kali / REA / Android Runtime）、审计全部中文题解证据链并按历史运行 ID 补全/升级题解。 |

## 工作流程

```mermaid
flowchart TD
    U[Web UI 对话工作台 / 控制台] --> A[自主 CTF 指挥智能体]
    A --> B[题目登记 / 附件上传 / 平台自动适配]
    B --> C[Coordinator 调度 / 单题 Swarm]
    K[离线 + 外部知识快照] --> C
    C --> D[Docker 沙箱 + IDA / JADX / Kali / REA MCP]
    D --> E[候选 Flag 独立复验与实时流监控]
    E --> F[中文题解 writeup.md / EXP 归档与复现]
```

## 项目结构

```text
frontend/              React + TypeScript + Vite 对话式作战台前端
backend/web/           Starlette ASGI 控制面、对话指挥官 Agent、凭据透传与任务流管理
backend/               Coordinator、Solver Swarm、平台适配、知识库与中文题解核心引擎
sandbox/               Docker 镜像、工具清单、依赖锁定与离线验收
MCP/                   IDA / JADX 工具资源及 Kali MCP 服务源码
knowledge/             本地精选方法卡与待审核草稿 inbox
challenges/            题目包及解题产物（writeup.md / exp / solution）
start_ui.bat / .ps1    Windows 一键启动 Web UI 脚本
tests/                 自动化单元与端到端回归测试
```

## 使用范围与许可

项目仅用于 CTF 及获得合法授权的安全测试环境。真实 API 密钥与浏览器登录态保存在本地 `.runtime/` 中，不会上传外网。项目许可证见 [LICENSE](LICENSE)。
