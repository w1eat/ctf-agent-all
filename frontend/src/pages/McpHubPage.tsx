import { useEffect, useState } from 'react';
import {
  Bot,
  CheckCircle2,
  Container,
  FileCheck2,
  Hammer,
  Plug,
  Plus,
  RefreshCw,
  ShieldAlert,
  Trash2,
} from 'lucide-react';
import { api } from '../api';

interface Props {
  historicalRuns: any[];
  onAskAgent: (prompt: string) => void;
  onOpenJobLog: (runId: string) => void;
}

/**
 * Parse stdio MCP command arguments while preserving quoted paths with spaces
 * and Windows backslashes (e.g. "E:\\MCP\\IDA Professional 9.3\\ida_mcp.py" --port 8744),
 * as well as optional JSON array input.
 */
export function parseMcpArgs(raw: string): string[] {
  const trimmed = raw.trim();
  if (!trimmed) return [];
  if (trimmed.startsWith('[') && trimmed.endsWith(']')) {
    try {
      const parsed = JSON.parse(trimmed);
      if (Array.isArray(parsed)) {
        return parsed.map((v) => String(v)).filter((s) => s.length > 0);
      }
    } catch {
      // Fall through to quote-aware tokenizer
    }
  }
  const tokens: string[] = [];
  let cur = '';
  let quote: '"' | "'" | null = null;
  let tokenStarted = false;
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i];
    if (quote) {
      if (ch === '\\' && i + 1 < trimmed.length && trimmed[i + 1] === quote) {
        cur += quote;
        i += 1;
      } else if (ch === quote) {
        quote = null;
      } else {
        cur += ch;
      }
      tokenStarted = true;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      tokenStarted = true;
    } else if (/\s/.test(ch)) {
      if (tokenStarted) {
        tokens.push(cur);
        cur = '';
        tokenStarted = false;
      }
    } else {
      cur += ch;
      tokenStarted = true;
    }
  }
  if (tokenStarted) {
    tokens.push(cur);
  }
  return tokens;
}

function formatMcpArgs(args: string[]): string {
  return (args || [])
    .map((arg) => (/\s/.test(arg) ? `"${arg.replace(/"/g, '\\"')}"` : arg))
    .join(' ');
}

export function McpHubPage({ historicalRuns, onAskAgent, onOpenJobLog }: Props) {
  const [mcpData, setMcpData] = useState<any>(null);
  const [auditRows, setAuditRows] = useState<any[]>([]);

  // Backfill state
  const [backfillRunId, setBackfillRunId] = useState('');
  const [backfillChallenge, setBackfillChallenge] = useState('');
  const [backfillModel, setBackfillModel] = useState('');
  const [backfillForce, setBackfillForce] = useState(false);
  const [backfillUpgrade, setBackfillUpgrade] = useState(false);
  const [backfillRes, setBackfillRes] = useState<any>(null);
  const [busy, setBusy] = useState(false);

  // MCP visual editor state
  const [srvName, setSrvName] = useState('');
  const [srvTransport, setSrvTransport] = useState<'stdio' | 'http'>('stdio');
  const [srvCmd, setSrvCmd] = useState('');
  const [srvArgs, setSrvArgs] = useState('');
  const [srvUrl, setSrvUrl] = useState('');
  const [mcpFeedback, setMcpFeedback] = useState<{ ok: boolean; text: string } | null>(null);

  const loadAll = () => {
    api.mcpStatus().then(setMcpData).catch(() => {});
    api.writeupsAudit().then((r) => setAuditRows(r.rows || [])).catch(() => {});
  };

  useEffect(() => {
    loadAll();
  }, []);

  const handleBackfill = async () => {
    if (!backfillRunId.trim()) return;
    setBusy(true);
    setBackfillRes(null);
    try {
      const res = await api.writeupsBackfill({
        run_id: backfillRunId.trim(),
        challenge: backfillChallenge.trim(),
        model_spec: backfillModel.trim(),
        force: backfillForce,
        upgrade_format: backfillUpgrade,
      });
      setBackfillRes(res);
      loadAll();
    } catch (err: any) {
      setBackfillRes({ ok: false, error: err.message });
    } finally {
      setBusy(false);
    }
  };

  const handleSaveServer = async () => {
    setMcpFeedback(null);
    try {
      const spec =
        srvTransport === 'http'
          ? { url: srvUrl.trim() }
          : {
              command: srvCmd.trim(),
              args: parseMcpArgs(srvArgs),
            };
      await api.upsertMcpServer(srvName.trim(), spec);
      setMcpFeedback({ ok: true, text: `已保存 MCP 服务「${srvName.trim()}」` });
      setSrvName('');
      setSrvCmd('');
      setSrvArgs('');
      setSrvUrl('');
      loadAll();
    } catch (err: any) {
      setMcpFeedback({ ok: false, text: `保存失败: ${err?.message || String(err)}` });
    }
  };

  const handleDeleteServer = async (name: string) => {
    if (!window.confirm(`确认移除 Solver MCP 服务「${name}」吗？`)) return;
    setMcpFeedback(null);
    try {
      await api.deleteMcpServer(name);
      setMcpFeedback({ ok: true, text: `已移除 MCP 服务「${name}」` });
      loadAll();
    } catch (err: any) {
      setMcpFeedback({ ok: false, text: `移除失败: ${err?.message || String(err)}` });
    }
  };

  const handleSandboxAction = async (skipBuild: boolean) => {
    setMcpFeedback(null);
    try {
      const job = await api.sandboxBuild({ skip_build: skipBuild });
      onOpenJobLog(job.run_id);
    } catch (err: any) {
      setMcpFeedback({ ok: false, text: `启动沙箱任务失败: ${err?.message || String(err)}` });
    }
  };

  const servers = mcpData?.mcp?.servers || {};
  const serverEntries = Object.entries(servers);
  const sb = mcpData?.sandbox || {};

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Docker 沙箱、Solver MCP 工具链与中文题解审计</h1>
          <p>无需手改 JSON 或运行脚本：在线构建/校验 Docker 沙箱、增删改 MCP 工具链、审计与补全中文题解</p>
        </div>
        <button className="btn" onClick={loadAll}>
          <RefreshCw size={14} /> 重新检测
        </button>
      </div>

      {/* Docker Sandbox Console */}
      <div className="card">
        <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 10 }}>
          <div className="card-title" style={{ margin: 0 }}>
            <Container size={16} color="#38bdf8" /> Docker 求解沙箱镜像控制台（替代 <code>tools/build_sandbox.py</code>）
          </div>
          <div className="row-flex" style={{ gap: 8 }}>
            <button className="btn" disabled={!sb.engine_running} onClick={() => handleSandboxAction(true)}>
              <CheckCircle2 size={14} /> 校验已有镜像 (--skip-build)
            </button>
            <button
              className="btn btn-primary"
              disabled={!sb.engine_running}
              onClick={() => handleSandboxAction(false)}
            >
              <Hammer size={14} /> 构建并验收 {sb.image_name || 'ctf-sandbox'}
            </button>
          </div>
        </div>
        <div className="row-flex" style={{ gap: 8 }}>
          <span className={`badge ${sb.engine_running ? 'badge-emerald' : 'badge-rose'}`}>
            Docker Engine: {sb.engine_running ? `运行中 (v${sb.engine_version})` : '未运行'}
          </span>
          <span className={`badge ${sb.image_present ? 'badge-emerald' : 'badge-amber'}`}>
            镜像 {sb.image_name || 'ctf-sandbox'}:{' '}
            {sb.image_present ? `已就绪 (${sb.image_size_gib} GiB)` : '尚未构建'}
          </span>
          {sb.last_report?.smoke?.ok && (
            <span className="badge badge-cyan">上次验收通过 ({sb.last_report.build_seconds}s)</span>
          )}
          {sb.error && <span style={{ fontSize: '0.8rem', color: '#fda4af' }}>{sb.error}</span>}
        </div>
      </div>

      <div className="grid-2" style={{ marginBottom: 16 }}>
        {/* Solver MCP Editor */}
        <div className="card">
          <div className="card-title">
            <Plug size={16} color="#38bdf8" /> Solver MCP 可视化管理（自动写入 solver-mcp.local.json）
          </div>
          {mcpData?.mcp?.path && (
            <div style={{ fontSize: '0.78rem', color: '#94a3b8', marginBottom: 10 }}>
              配置文件: <code>{mcpData.mcp.path}</code>
            </div>
          )}
          {serverEntries.length === 0 ? (
            <div style={{ color: '#94a3b8', fontSize: '0.84rem', marginBottom: 12 }}>
              暂无已配置 MCP 服务，可在下方直接添加 IDA / JADX / Kali / REA。
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginBottom: 14 }}>
              {serverEntries.map(([name, spec]: [string, any]) => (
                <div key={name} className="kpi" style={{ padding: 11 }}>
                  <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                    <div className="row-flex" style={{ gap: 6 }}>
                      <strong style={{ color: '#e2e8f0' }}>{name}</strong>
                      <span className="badge badge-cyan">{spec.transport}</span>
                    </div>
                    <button className="icon-btn" title="删除服务" onClick={() => handleDeleteServer(name)}>
                      <Trash2 size={13} />
                    </button>
                  </div>
                  <div style={{ fontSize: '0.78rem', color: '#94a3b8', fontFamily: 'monospace' }}>
                    {spec.url || `${spec.command} ${formatMcpArgs(spec.args || [])}`}
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Add / Update Server Form */}
          <div style={{ borderTop: '1px solid #26334d', paddingTop: 12 }}>
            <div style={{ fontSize: '0.82rem', fontWeight: 600, marginBottom: 8 }}>添加或更新 MCP 服务</div>
            <div className="grid-2" style={{ gap: 8, marginBottom: 8 }}>
              <input
                className="input"
                placeholder="服务名，如 ida / jadx / kali / rea"
                value={srvName}
                onChange={(e) => setSrvName(e.target.value)}
              />
              <select
                className="select"
                value={srvTransport}
                onChange={(e) => setSrvTransport(e.target.value as any)}
              >
                <option value="stdio">stdio 本地命令</option>
                <option value="http">streamable-http 远程 URL</option>
              </select>
            </div>
            {srvTransport === 'http' ? (
              <input
                className="input"
                style={{ marginBottom: 8 }}
                placeholder="http://127.0.0.1:8744/mcp"
                value={srvUrl}
                onChange={(e) => setSrvUrl(e.target.value)}
              />
            ) : (
              <div className="grid-2" style={{ gap: 8, marginBottom: 8 }}>
                <input
                  className="input"
                  placeholder="command，如 uv 或 python"
                  value={srvCmd}
                  onChange={(e) => setSrvCmd(e.target.value)}
                />
                <input
                  className="input"
                  placeholder="args（空格分隔）"
                  value={srvArgs}
                  onChange={(e) => setSrvArgs(e.target.value)}
                />
              </div>
            )}
            <div className="row-flex" style={{ justifyContent: 'space-between' }}>
              <span
                style={{
                  fontSize: '0.78rem',
                  color: mcpFeedback ? (mcpFeedback.ok ? '#6ee7b7' : '#fda4af') : '#7dd3fc',
                }}
              >
                {mcpFeedback?.text || ''}
              </span>
              <button
                className="btn btn-primary"
                disabled={!srvName.trim() || (srvTransport === 'http' ? !srvUrl.trim() : !srvCmd.trim())}
                onClick={handleSaveServer}
              >
                <Plus size={14} /> 保存服务
              </button>
            </div>
          </div>
        </div>

        {/* Full Writeup Backfill Console */}
        <div className="card">
          <div className="card-title">
            <FileCheck2 size={16} color="#10b981" /> 中文题解补全与格式升级（替代 <code>ctf-writeup backfill</code>）
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div>
              <label className="field-label">选择历史运行 Run ID（或手动输入）</label>
              <div className="row-flex" style={{ gap: 8 }}>
                <select
                  className="select"
                  style={{ width: 190 }}
                  value={backfillRunId}
                  onChange={(e) => setBackfillRunId(e.target.value)}
                >
                  <option value="">从历史运行选取...</option>
                  {historicalRuns.map((r) => (
                    <option key={r.run_id} value={r.run_id}>
                      {r.run_id.slice(0, 12)} ({r.solved_count}/{r.challenge_count})
                    </option>
                  ))}
                </select>
                <input
                  className="input"
                  style={{ flex: 1 }}
                  value={backfillRunId}
                  onChange={(e) => setBackfillRunId(e.target.value)}
                  placeholder="输入 run_id"
                />
              </div>
            </div>
            <div className="grid-2" style={{ gap: 8 }}>
              <div>
                <label className="field-label">限定单道题目（可选）</label>
                <input
                  className="input"
                  value={backfillChallenge}
                  onChange={(e) => setBackfillChallenge(e.target.value)}
                  placeholder="留空处理该运行全部题目"
                />
              </div>
              <div>
                <label className="field-label">覆盖写作模型（可选）</label>
                <input
                  className="input"
                  value={backfillModel}
                  onChange={(e) => setBackfillModel(e.target.value)}
                  placeholder="例如 deepseek/deepseek-chat"
                />
              </div>
            </div>
            <div className="row-flex" style={{ gap: 16 }}>
              <label className="row-flex" style={{ gap: 6, fontSize: '0.82rem', cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={backfillUpgrade}
                  onChange={(e) => setBackfillUpgrade(e.target.checked)}
                />
                升级旧版题解格式（保留手工修改）
              </label>
              <label className="row-flex" style={{ gap: 6, fontSize: '0.82rem', cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={backfillForce}
                  onChange={(e) => setBackfillForce(e.target.checked)}
                />
                强制覆盖已有 writeup.md
              </label>
            </div>
            <div>
              <button
                className="btn btn-primary"
                disabled={busy || !backfillRunId.trim()}
                onClick={handleBackfill}
              >
                {busy ? '正在生成题解...' : '开始补全中文题解'}
              </button>
            </div>
            {backfillRes && (
              <pre className="code-block" style={{ maxHeight: 180 }}>
                {JSON.stringify(backfillRes, null, 2)}
              </pre>
            )}
          </div>
        </div>
      </div>

      {/* Writeup Audit Table */}
      <div className="card">
        <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 12 }}>
          <div className="card-title" style={{ margin: 0 }}>
            <ShieldAlert size={16} color="#f59e0b" /> 题解证据与配图审计报告 ({auditRows.length} 篇)
          </div>
          <button
            className="btn"
            onClick={() =>
              onAskAgent('请帮我分析 audit_writeups 的审计结果，列出哪些题解缺少命令证据或配图，并给出修复计划。')
            }
          >
            <Bot size={14} /> 让 Agent 汇总修复计划
          </button>
        </div>
        <table className="table">
          <thead>
            <tr>
              <th>题目</th>
              <th>格式版本</th>
              <th>图片 / 命令证据</th>
              <th>复现状态</th>
              <th>来源</th>
              <th>审计结论</th>
            </tr>
          </thead>
          <tbody>
            {auditRows.length === 0 ? (
              <tr><td colSpan={6} style={{ color: '#64748b' }}>暂无可审计的 writeup.md</td></tr>
            ) : (
              auditRows.map((r) => (
                <tr key={r.name}>
                  <td><strong>{r.name}</strong></td>
                  <td>v{r.format_version}</td>
                  <td>{r.image_count} 图 / {r.command_count} 命令</td>
                  <td><span className="badge badge-slate">{r.replay_status}</span></td>
                  <td><span className="badge badge-cyan">{r.confirmation_source}</span></td>
                  <td>
                    {r.issues?.length ? (
                      <span style={{ color: '#fcd34d', fontSize: '0.8rem' }}>{r.issues.join('；')}</span>
                    ) : (
                      <span className="badge badge-emerald">
                        <CheckCircle2 size={12} /> 全部通过
                      </span>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
