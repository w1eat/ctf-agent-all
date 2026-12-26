import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Ban,
  Bot,
  Brain,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ClipboardCheck,
  Copy,
  Flag,
  GitBranch,
  Image as ImageIcon,
  Loader2,
  Minimize2,
  PanelRight,
  Pencil,
  Send,
  Settings,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Square,
  Terminal,
  Unlock,
  Wrench,
  X,
  XCircle,
} from 'lucide-react';
import { api, attachChatStream, streamChatTurn } from '../api';
import { AgentProfile, ChallengeSummary, SolveJob } from '../types';
import {
  AgentInspectorDrawer,
  InspectorOperation,
  classifyOp,
} from '../components/AgentInspectorDrawer';

interface Props {
  isVisible?: boolean;
  threadId: string | null;
  brainConfig: any;
  settings: any;
  agents: AgentProfile[];
  activeAgentId: string;
  onChangeActiveAgent: (agentId: string) => void;
  challenges: ChallengeSummary[];
  jobs: SolveJob[];
  externalDraftPrompt: string;
  onConsumeExternalDraft: () => void;
  onPatchSettings: (patch: Record<string, any>) => Promise<void>;
  onOpenBrainModal: () => void;
  onOpenSettings: (subTab?: string) => void;
  onNavigateTab: (tab: string) => void;
  onSelectThread: (threadId: string) => void;
  onNewChat: () => Promise<void>;
  onThreadMutated: () => void;
  onRefreshJobs: () => void;
  onRunningThreadsChange?: (ids: string[]) => void;
  onEnsureThread: (challengeName?: string | null, agentId?: string) => Promise<string>;
}

const ROLE_BADGE_MAP: Record<string, { label: string; cls: string }> = {
  recon_analyst: { label: '🔎 侦察官', cls: 'badge-cyan' },
  exploit_dev: { label: '⚔️ 求解编排', cls: 'badge-rose' },
  verifier_writer: { label: '✅ 复验题解', cls: 'badge-emerald' },
  parallel_1: { label: '⚡ 并发 #1', cls: 'badge-amber' },
  parallel_2: { label: '⚡ 并发 #2', cls: 'badge-cyan' },
  parallel_3: { label: '⚡ 并发 #3', cls: 'badge-violet' },
};

const SLASH_COMMANDS = [
  { cmd: '/auto', desc: '切换为「自主指挥官模式」（长时未解自动升级规划审阅+多路攻坚）', badge: '主战' },
  { cmd: '/swarm', desc: '切换为「难题多路攻坚模式」（多模型 Swarm Race 并发解题）', badge: '多路' },
  { cmd: '/plan', desc: '切换为「规划审阅模式」（只读侦察、知识检索与计划审阅，不执行攻击）', badge: '规划' },
  { cmd: '/doctor', desc: '0 Token 一键本机环境体检（大脑 / Docker / 题库 / 知识库 / MCP）', badge: '0 Token' },
  { cmd: '/compact', desc: '调用大脑压缩本会话上下文，释放 Token 窗口', badge: '压缩' },
  { cmd: '/agents', desc: '打开 CTCO Agent 中心（创建/管理自定义协调器与专项 Agent）', badge: 'CTCO' },
  { cmd: '/jobs', desc: '打开右侧实时求解日志流与 Solver 实时纠偏指导面板', badge: '求解流' },
  { cmd: '/review', desc: '打开右侧操作轨迹与人工审查面板', badge: '审查' },
  { cmd: '/challenges', desc: '跳转到本地题目包与中文题解库页面', badge: '题库' },
  { cmd: '/knowledge', desc: '跳转到离线知识库与 Inbox 草稿审阅页面', badge: '知识库' },
  { cmd: '/export', desc: '立即导出本会话完整 Markdown 作战报告 (.md)', badge: '导出' },
  { cmd: '/clear', desc: '开启一条全新干净的 CTCO 协调对话', badge: '新建' },
];

const STARTER_TASKS = [
  {
    title: '直接对接任意靶场 API / 网址开打',
    tag: 'HTTP + Shell + Swarm',
    prompt:
      '你可以直接把任何 CTF 靶场网址、API 文档、Token 或题目描述贴给我，我会先用 `http_request` / `run_shell` 测试连通与拉取题目，再自动建题并调度多模型 Docker Swarm 求解与提交 Flag。现在请先帮我巡检一下本机题库、Docker 沙箱与全部可用 Agent 状态。',
  },
  {
    title: '深度检视本地题目并启动多模型 Swarm',
    tag: '侦察 + 知识库',
    prompt:
      '请列出当前尚未解出或待复核的题目，挑一道最有把握的题目深度检查 metadata.yml、附件与已有日志，检索离线知识库中对应的解题套路，制定求解方案并直接推进。',
  },
  {
    title: '审阅 knowledge/inbox 解题经验草稿',
    tag: '知识沉淀',
    prompt:
      '请查看 knowledge/inbox/ 中目前有哪些待审阅的 CTF 解题草稿，汇总每篇的核心技术价值，挑选质量最高、值得入库的草稿推荐给我批准。',
  },
  {
    title: '排查最近 Trace 日志与补全中文题解',
    tag: 'Writeup 流水线',
    prompt:
      '请检查 logs/ 下最近的 Solver Trace 和历史运行状态，再审计现有 writeup.md 的证据链与配图问题，告诉我哪些题目已经拿到 Flag 但还需要补全或升级中文题解。',
  },
];

function fmtTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return '0';
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(Math.round(n));
}

function renderInline(text: string) {
  const parts = text.split(/(`[^`]+`|\*\*[^*]+\*\*)/g);
  return parts.map((part, idx) => {
    if (part.startsWith('`') && part.endsWith('`') && part.length >= 2) {
      return (
        <code key={idx} className="inline-code">
          {part.slice(1, -1)}
        </code>
      );
    }
    if (part.startsWith('**') && part.endsWith('**') && part.length >= 4) {
      return <strong key={idx}>{part.slice(2, -2)}</strong>;
    }
    return <span key={idx}>{part}</span>;
  });
}

function splitTableRow(line: string): string[] {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((cell) => cell.trim());
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes('|') || !trimmed.includes('-')) return false;
  const cells = splitTableRow(trimmed);
  return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
}

export function SimpleMarkdown({ text }: { text: string }) {
  const segments = text.split(/(```[\s\S]*?```)/g);
  return (
    <div className="md-body">
      {segments.map((seg, i) => {
        if (seg.startsWith('```') && seg.endsWith('```')) {
          const inner = seg.slice(3, -3).replace(/^[a-zA-Z0-9_-]*\n/, '');
          return (
            <pre key={i} className="code-block" style={{ margin: '8px 0' }}>
              {inner}
            </pre>
          );
        }
        const lines = seg.split('\n');
        const nodes: any[] = [];
        let li = 0;
        while (li < lines.length) {
          const line = lines[li];
          const trimmed = line.trim();
          // GFM table detection: header row + separator row
          if (
            trimmed.includes('|') &&
            li + 1 < lines.length &&
            isTableSeparator(lines[li + 1])
          ) {
            const headers = splitTableRow(trimmed);
            const bodyRows: string[][] = [];
            li += 2;
            while (li < lines.length) {
              const rowTrimmed = lines[li].trim();
              if (!rowTrimmed || !rowTrimmed.includes('|')) break;
              bodyRows.push(splitTableRow(rowTrimmed));
              li += 1;
            }
            nodes.push(
              <div key={`tbl-${li}`} style={{ overflowX: 'auto', margin: '8px 0' }}>
                <table className="table">
                  <thead>
                    <tr>
                      {headers.map((h, hi) => (
                        <th key={hi}>{renderInline(h)}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {bodyRows.map((row, ri) => (
                      <tr key={ri}>
                        {headers.map((_, ci) => (
                          <td key={ci}>{renderInline(row[ci] ?? '')}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>,
            );
            continue;
          }
          if (!trimmed) {
            nodes.push(<div key={li} style={{ height: 6 }} />);
          } else if (trimmed.startsWith('### ')) {
            nodes.push(<h4 key={li} className="md-h">{renderInline(trimmed.slice(4))}</h4>);
          } else if (trimmed.startsWith('## ')) {
            nodes.push(<h3 key={li} className="md-h">{renderInline(trimmed.slice(3))}</h3>);
          } else if (trimmed.startsWith('# ')) {
            nodes.push(<h2 key={li} className="md-h">{renderInline(trimmed.slice(2))}</h2>);
          } else if (trimmed.startsWith('> ')) {
            nodes.push(<blockquote key={li} className="md-quote">{renderInline(trimmed.slice(2))}</blockquote>);
          } else if (trimmed.startsWith('- ') || trimmed.startsWith('* ')) {
            nodes.push(
              <div key={li} className="md-li">
                <span>•</span>
                <div>{renderInline(trimmed.slice(2))}</div>
              </div>,
            );
          } else {
            nodes.push(<p key={li} className="md-p">{renderInline(line)}</p>);
          }
          li += 1;
        }
        return <div key={i}>{nodes}</div>;
      })}
    </div>
  );
}

function ToolEventCard({ ev }: { ev: any }) {
  const [expanded, setExpanded] = useState(false);
  const running = ev.running === true;
  return (
    <div className={`tool-card ${running ? 'running' : ev.ok === false ? 'failed' : ''}`}>
      <button className="tool-card-head" onClick={() => setExpanded((v) => !v)}>
        <div className="row-flex" style={{ gap: 8, flex: 1, minWidth: 0 }}>
          {running ? (
            <Loader2 size={14} className="spin" color="#38bdf8" />
          ) : ev.ok === false ? (
            <XCircle size={14} color="#f43f5e" />
          ) : (
            <CheckCircle2 size={14} color="#10b981" />
          )}
          <Wrench size={13} color="#94a3b8" />
          {ev.agent_role && ROLE_BADGE_MAP[ev.agent_role] && (
            <span className={`badge ${ROLE_BADGE_MAP[ev.agent_role].cls}`}>
              {ROLE_BADGE_MAP[ev.agent_role].label}
            </span>
          )}
          <strong style={{ fontSize: '0.83rem', color: '#e2e8f0' }}>{ev.label || ev.name}</strong>
          {ev.summary && (
            <span
              style={{
                fontSize: '0.78rem',
                color: '#94a3b8',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {ev.summary}
            </span>
          )}
        </div>
        <div className="row-flex" style={{ gap: 6 }}>
          {typeof ev.duration_ms === 'number' && !running && (
            <span style={{ fontSize: '0.73rem', color: '#64748b' }}>{ev.duration_ms} ms</span>
          )}
          {expanded ? <ChevronDown size={14} color="#94a3b8" /> : <ChevronRight size={14} color="#94a3b8" />}
        </div>
      </button>
      {expanded && (
        <div className="tool-card-body">
          <div style={{ fontSize: '0.74rem', color: '#94a3b8', marginBottom: 4 }}>调用参数 ({ev.name}):</div>
          <pre className="code-block" style={{ maxHeight: 160, marginBottom: 8 }}>
            {JSON.stringify(ev.arguments || {}, null, 2)}
          </pre>
          {!running && (
            <>
              <div style={{ fontSize: '0.74rem', color: '#94a3b8', marginBottom: 4 }}>工具返回结果:</div>
              <pre className="code-block" style={{ maxHeight: 240 }}>
                {JSON.stringify(ev.result || {}, null, 2)}
              </pre>
            </>
          )}
        </div>
      )}
    </div>
  );
}

function ThinkingBlock({
  text,
  defaultOpen = false,
  label = '大脑推理过程（Thinking）',
}: {
  text: string;
  defaultOpen?: boolean;
  label?: string;
}) {
  const [open, setOpen] = useState(defaultOpen);
  if (!text) return null;
  return (
    <div className="think-box">
      <button className="think-toggle" onClick={() => setOpen((v) => !v)}>
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
        <span>{label}</span>
      </button>
      {open && <pre className="think-content">{text}</pre>}
    </div>
  );
}

function StepNoteBlock({ note }: { note: any }) {
  if (!note?.text) return null;
  if (note.kind === 'thinking') {
    return (
      <ThinkingBlock
        text={note.text}
        label={`第 ${note.step || '?'} 步 · 推理思路`}
      />
    );
  }
  return (
    <div
      style={{
        margin: '6px 0',
        padding: '8px 12px',
        borderLeft: '2px solid rgba(56, 189, 248, 0.55)',
        borderRadius: '0 8px 8px 0',
        background: 'rgba(15, 23, 42, 0.55)',
        fontSize: '0.86rem',
      }}
    >
      <div className="row-flex" style={{ gap: 6, marginBottom: 4, fontSize: '0.73rem', color: '#7dd3fc' }}>
        {note.agent_role && ROLE_BADGE_MAP[note.agent_role] && (
          <span className={`badge ${ROLE_BADGE_MAP[note.agent_role].cls}`}>
            {ROLE_BADGE_MAP[note.agent_role].label}
          </span>
        )}
        <span>第 {note.step || '?'} 步 · 模型分析与行动说明</span>
      </div>
      <SimpleMarkdown text={note.text} />
    </div>
  );
}

function InterleavedToolStream({ tools, notes }: { tools: any[]; notes: any[] }) {
  if (tools.length === 0 && notes.length === 0) return null;
  const byIndex = new Map<number, any[]>();
  const trailingNotes: any[] = [];
  for (const n of notes) {
    if (n?.before_call_id) {
      // Match first tool card with this call_id (and same role/step when duplicates exist) to avoid N² duplication
      let idx = tools.findIndex(
        (t) =>
          t.call_id === n.before_call_id &&
          (n.step == null || t.step == null || t.step === n.step) &&
          (!n.agent_role || !t.agent_role || t.agent_role === n.agent_role),
      );
      if (idx < 0) {
        idx = tools.findIndex((t) => t.call_id === n.before_call_id);
      }
      if (idx >= 0) {
        const list = byIndex.get(idx) || [];
        list.push(n);
        byIndex.set(idx, list);
        continue;
      }
    }
    if (typeof n?.step === 'number' && tools.length > 0) {
      // Anchor unlinked notes chronologically by (agent_role, step) instead of piling at bottom
      const anchorIdx = tools.findIndex(
        (t) =>
          typeof t?.step === 'number' &&
          t.step >= n.step &&
          (!n.agent_role || !t.agent_role || t.agent_role === n.agent_role),
      );
      if (anchorIdx >= 0) {
        const list = byIndex.get(anchorIdx) || [];
        list.push(n);
        byIndex.set(anchorIdx, list);
        continue;
      }
    }
    trailingNotes.push(n);
  }
  return (
    <div className="tool-list">
      {tools.map((ev: any, idx: number) => {
        const preNotes = byIndex.get(idx) || [];
        return (
          <div key={`${ev.call_id || 'tool'}_${idx}`}>
            {preNotes.map((n: any, ni: number) => (
              <StepNoteBlock key={n.id || `pn-${idx}-${ni}`} note={n} />
            ))}
            <ToolEventCard ev={ev} />
          </div>
        );
      })}
      {trailingNotes.map((n: any, ni: number) => (
        <StepNoteBlock key={n.id || `tn-${ni}`} note={n} />
      ))}
    </div>
  );
}

function CompactionCheckpointCard({ msg }: { msg: any }) {
  const [open, setOpen] = useState(false);
  const meta = msg.metadata || {};
  return (
    <div className="compaction-card">
      <div className="row-flex" style={{ justifyContent: 'space-between' }}>
        <button
          onClick={() => setOpen((v) => !v)}
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            background: 'transparent',
            border: 'none',
            color: '#ddd6fe',
            cursor: 'pointer',
            padding: 0,
            fontSize: '0.84rem',
            fontWeight: 600,
          }}
        >
          {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          <Minimize2 size={14} color="#a78bfa" />
          <span>/compact 智能上下文压缩检查点</span>
        </button>
        <div className="row-flex" style={{ gap: 6 }}>
          {typeof meta.compacted_messages === 'number' && (
            <span className="badge badge-violet">已摘要 {meta.compacted_messages} 条历史</span>
          )}
          {typeof meta.saved_pct === 'number' && (
            <span className="badge badge-emerald">节省 {meta.saved_pct}%</span>
          )}
        </div>
      </div>
      {open && (
        <div style={{ marginTop: 10, paddingTop: 8, borderTop: '1px solid rgba(167,139,250,0.25)' }}>
          <SimpleMarkdown text={msg.content || ''} />
        </div>
      )}
    </div>
  );
}

function ApprovalCard({
  approval,
  onDecide,
}: {
  approval: any;
  onDecide: (decision: 'allow_once' | 'allow_tool' | 'deny', reason: string) => Promise<void>;
}) {
  const [denyReason, setDenyReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState('');

  const run = async (decision: 'allow_once' | 'allow_tool' | 'deny') => {
    setBusy(true);
    setErrMsg('');
    try {
      await onDecide(decision, denyReason.trim());
    } catch (err: any) {
      setErrMsg(err?.message || String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="approval-card">
      <div className="approval-card-title">
        <ShieldAlert size={16} color="#f59e0b" />
        <span>等待人工确认（Ask-Before-Run）· {approval.label || approval.tool_name}</span>
      </div>
      <div style={{ fontSize: '0.81rem', color: '#e2e8f0', marginBottom: 8 }}>{approval.reason}</div>
      <pre className="code-block" style={{ maxHeight: 150, marginBottom: 10, fontSize: '0.76rem' }}>
        {JSON.stringify(approval.arguments || {}, null, 2)}
      </pre>
      <input
        className="input"
        style={{ fontSize: '0.78rem', padding: '5px 9px', marginBottom: 10 }}
        placeholder="可选：如果拒绝，可写一句原因告诉 Agent（例如：先只跑单题不要全量启动）..."
        value={denyReason}
        onChange={(e) => setDenyReason(e.target.value)}
      />
      {errMsg && (
        <div style={{ fontSize: '0.76rem', color: '#fda4af', marginBottom: 8 }}>⚠️ {errMsg}</div>
      )}
      <div className="row-flex" style={{ gap: 8 }}>
        <button className="btn btn-primary" disabled={busy} onClick={() => run('allow_once')}>
          <Check size={14} /> 允许本次
        </button>
        <button
          className="btn"
          style={{ borderColor: '#10b98188', color: '#6ee7b7' }}
          disabled={busy}
          onClick={() => run('allow_tool')}
        >
          <Unlock size={14} /> 本会话始终允许 `{approval.tool_name}`
        </button>
        <button className="btn btn-danger" disabled={busy} onClick={() => run('deny')}>
          <Ban size={14} /> 拒绝执行
        </button>
      </div>
    </div>
  );
}

interface ThreadStreamState {
  streaming: boolean;
  status: string;
  tools: any[];
  notes: any[];
  completedThinking: string;
  streamThinking: string;
  streamContent: string;
  pendingApproval: any | null;
  usage: any | null;
}

const EMPTY_STREAM: ThreadStreamState = {
  streaming: false,
  status: '',
  tools: [],
  notes: [],
  completedThinking: '',
  streamThinking: '',
  streamContent: '',
  pendingApproval: null,
  usage: null,
};

export function ChatWorkbenchPage({
  isVisible = true,
  threadId,
  brainConfig,
  settings,
  agents,
  activeAgentId,
  onChangeActiveAgent,
  challenges,
  jobs,
  externalDraftPrompt,
  onConsumeExternalDraft,
  onPatchSettings,
  onOpenBrainModal,
  onOpenSettings,
  onNavigateTab,
  onSelectThread,
  onNewChat,
  onThreadMutated,
  onRefreshJobs,
  onRunningThreadsChange,
  onEnsureThread,
}: Props) {
  const [messages, setMessages] = useState<any[]>([]);
  const [selectedChallenge, setSelectedChallenge] = useState<string>('');
  const [input, setInput] = useState('');
  const [attachedImages, setAttachedImages] = useState<
    Array<{ name: string; mime_type: string; data_url: string }>
  >([]);
  const [streamsByThread, setStreamsByThread] = useState<Record<string, ThreadStreamState>>({});
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [inspectorTab, setInspectorTab] = useState<'jobs' | 'board' | 'timeline' | 'review' | 'export'>('timeline');
  const [inspectorTabNonce, setInspectorTabNonce] = useState(0);
  const [boardRefreshKey, setBoardRefreshKey] = useState(0);
  const [doctorReport, setDoctorReport] = useState<any | null>(null);
  const [compacting, setCompacting] = useState(false);
  const [toastMsg, setToastMsg] = useState('');
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [popupIdx, setPopupIdx] = useState(0);

  const openInspectorTab = (t: 'jobs' | 'board' | 'timeline' | 'review' | 'export') => {
    setInspectorTab(t);
    setInspectorTabNonce((n) => n + 1);
    setInspectorOpen(true);
  };

  const abortMapRef = useRef<Record<string, AbortController>>({});
  const feedRef = useRef<HTMLDivElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const currentThreadRef = useRef<string | null>(threadId);
  currentThreadRef.current = threadId;
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const showToast = (msg: string) => {
    setToastMsg(msg);
    setTimeout(() => setToastMsg((prev) => (prev === msg ? '' : prev)), 2600);
  };

  useEffect(() => {
    if (externalDraftPrompt) {
      setInput(externalDraftPrompt);
      onConsumeExternalDraft();
    }
  }, [externalDraftPrompt]);

  const activeStream = threadId ? streamsByThread[threadId] : undefined;
  const streaming = Boolean(activeStream?.streaming);
  const liveStatus = activeStream?.status || '';
  const liveTools = activeStream?.tools || [];
  const liveNotes = activeStream?.notes || [];
  const liveThinking = [activeStream?.completedThinking, activeStream?.streamThinking]
    .filter(Boolean)
    .join('\n\n---\n\n');
  const liveContent = activeStream?.streamContent || '';
  const pendingApproval = activeStream?.pendingApproval || null;

  const allOperations: InspectorOperation[] = [
    ...messages.flatMap((m) => (m.role === 'assistant' ? m.tool_events || [] : [])),
    ...liveTools,
  ];
  const opStats = allOperations.reduce(
    (acc, op) => {
      const c = classifyOp(op);
      if (c === 'flag') acc.flag++;
      else if (c === 'error') acc.error++;
      else if (c === 'running') acc.running++;
      if (op.review_status && op.review_status !== 'pending') acc.reviewed++;
      return acc;
    },
    { flag: 0, error: 0, running: 0, reviewed: 0 },
  );

  const displayUsage = useMemo(() => {
    // Only use live stream usage while streaming or when no newer compaction checkpoint follows it
    const lastMsg = messages[messages.length - 1];
    const lastIsCompaction = Boolean(
      lastMsg && (lastMsg.role === 'system_summary' || lastMsg.metadata?.is_compaction),
    );
    const hasValidLiveUsage = Boolean(
      activeStream?.usage &&
        (Number(activeStream.usage.latest_context_tokens || 0) > 0 ||
          Number(activeStream.usage.total_tokens || 0) > 0),
    );
    if (streaming && hasValidLiveUsage) return activeStream!.usage;
    if (!lastIsCompaction && hasValidLiveUsage) return activeStream!.usage;

    // Locate the most recent /compact checkpoint so pre-compaction usage is never reused
    let compactIdx = -1;
    let knownWindow = 128000;
    for (let i = messages.length - 1; i >= 0; i--) {
      const m = messages[i];
      if (m?.metadata?.usage?.context_window) {
        knownWindow = Number(m.metadata.usage.context_window) || knownWindow;
      } else if (m?.metadata?.context_window) {
        knownWindow = Number(m.metadata.context_window) || knownWindow;
      }
      if (compactIdx < 0 && (m?.role === 'system_summary' || m?.metadata?.is_compaction)) {
        compactIdx = i;
      }
    }

    const startIdx = compactIdx >= 0 ? compactIdx : 0;
    // If there's an assistant message AFTER the latest compaction checkpoint with real token usage, use it
    for (let i = messages.length - 1; i > compactIdx; i--) {
      if (messages[i]?.metadata?.usage?.total_tokens > 0) {
        return messages[i].metadata.usage;
      }
    }
    // Otherwise, if the latest message IS the compaction checkpoint, report its exact post-compaction token estimate
    if (compactIdx >= 0 && compactIdx === messages.length - 1) {
      const cm = messages[compactIdx];
      const afterEst = Number(cm?.metadata?.after_tokens_est ?? 0) || Math.round(String(cm?.content || '').length / 2.2);
      return {
        latest_context_tokens: afterEst,
        total_tokens: afterEst,
        context_window: Number(cm?.metadata?.context_window || knownWindow),
        estimated_cost_usd: 0,
      };
    }

    const activeSlice = messages.slice(startIdx);
    const chars = activeSlice.reduce(
      (sum, m) => sum + String(m.content || '').length + JSON.stringify(m.tool_events || []).length * 0.25,
      0,
    );
    const est = Math.max(0, Math.round(chars / 2.2));
    return {
      latest_context_tokens: est,
      total_tokens: est,
      context_window: knownWindow,
      estimated_cost_usd: 0,
    };
  }, [streaming, activeStream?.usage, messages]);

  const contextPct = Math.min(
    100,
    Math.round(((displayUsage.latest_context_tokens || 0) / Math.max(1, displayUsage.context_window || 128000)) * 100),
  );

  // Slash & @ Mention Popups
  const slashMatches = useMemo(() => {
    if (!input.startsWith('/') || input.includes('\n') || input.includes(' ')) return [];
    const q = input.toLowerCase();
    return SLASH_COMMANDS.filter((c) => c.cmd.startsWith(q) || c.desc.toLowerCase().includes(q.slice(1)));
  }, [input]);

  const atMatch = useMemo(() => {
    if (slashMatches.length > 0) return null;
    const m = input.match(/(?:^|\s)@([^\s@]*)$/);
    return m ? m[1] : null;
  }, [input, slashMatches.length]);

  const mentionItems = useMemo(() => {
    if (atMatch === null) return [];
    const q = atMatch.toLowerCase();
    const out: Array<{ label: string; insert: string; desc: string; badge: string }> = [];
    for (const c of challenges) {
      if (!q || c.name.toLowerCase().includes(q) || c.dir_name.toLowerCase().includes(q) || c.category.toLowerCase().includes(q)) {
        out.push({
          label: `@challenge:${c.dir_name}`,
          insert: `@challenge:${c.dir_name}`,
          desc: `[${c.category}] ${c.state} ${c.has_writeup ? '· 有题解' : ''}`,
          badge: '题目',
        });
      }
    }
    for (const j of jobs.slice(0, 6)) {
      if (!q || j.run_id.toLowerCase().includes(q) || 'run'.includes(q)) {
        out.push({
          label: `@run:${j.run_id}`,
          insert: `@run:${j.run_id}`,
          desc: `[${j.mode}] ${j.challenge || j.platform} (${j.status})`,
          badge: '任务',
        });
      }
    }
    return out.slice(0, 12);
  }, [atMatch, challenges, jobs]);

  const activePopupMode: 'slash' | 'mention' | null =
    slashMatches.length > 0 ? 'slash' : mentionItems.length > 0 ? 'mention' : null;
  const activePopupLen = activePopupMode === 'slash' ? slashMatches.length : mentionItems.length;

  useEffect(() => setPopupIdx(0), [input]);

  useEffect(() => {
    if (!onRunningThreadsChange) return;
    const ids = Object.entries(streamsByThread)
      .filter(([, s]) => s.streaming)
      .map(([id]) => id);
    onRunningThreadsChange(ids);
  }, [streamsByThread, onRunningThreadsChange]);

  const updateStream = (tid: string, updater: (prev: ThreadStreamState) => ThreadStreamState) => {
    setStreamsByThread((prev) => {
      const cur = prev[tid] || { ...EMPTY_STREAM };
      return { ...prev, [tid]: updater(cur) };
    });
  };

  const applyStreamEvent = (boundTid: string, ev: string, data: any) => {
    if (ev === 'state_sync') {
      updateStream(boundTid, () => ({
        streaming: Boolean(data.running),
        status: data.status || '后台恢复执行中...',
        tools: data.tools || [],
        notes: data.notes || [],
        completedThinking: data.thinking || '',
        streamThinking: data.stream_thinking || '',
        streamContent: data.content || '',
        pendingApproval: data.pending_approval || null,
        usage: data.usage || null,
      }));
    } else if (ev === 'user_message' || ev === 'user_steered') {
      if (currentThreadRef.current === boundTid) {
        setMessages((prev) => (prev.some((m) => m.id === data.id) ? prev : [...prev, data]));
      }
    } else if (ev === 'team_role') {
      updateStream(boundTid, (s) => ({ ...s, status: `切换协同角色 → ${data.title}...` }));
    } else if (ev === 'status') {
      updateStream(boundTid, (s) => ({ ...s, status: data.message || '思考中...' }));
    } else if (ev === 'thinking_delta') {
      updateStream(boundTid, (s) => ({ ...s, streamThinking: s.streamThinking + String(data.delta || '') }));
    } else if (ev === 'content_delta') {
      updateStream(boundTid, (s) => ({ ...s, streamContent: s.streamContent + String(data.delta || '') }));
    } else if (ev === 'assistant_note') {
      updateStream(boundTid, (s) => ({
        ...s,
        notes: s.notes.some((n) => n.id === data.id) ? s.notes : [...s.notes, data],
        streamContent: '',
      }));
    } else if (ev === 'content_reset') {
      updateStream(boundTid, (s) => ({ ...s, streamContent: '' }));
    } else if (ev === 'thinking') {
      updateStream(boundTid, (s) => ({
        ...s,
        completedThinking: s.completedThinking
          ? `${s.completedThinking}\n\n---\n\n${data.thinking}`
          : data.thinking,
        streamThinking: '',
      }));
    } else if (ev === 'usage_update') {
      updateStream(boundTid, (s) => ({ ...s, usage: data }));
    } else if (ev === 'approval_required') {
      updateStream(boundTid, (s) => ({
        ...s,
        pendingApproval: data,
        status: `⏳ 等待人工确认：${data.label || data.tool_name}`,
      }));
    } else if (ev === 'approval_resolved') {
      updateStream(boundTid, (s) => ({ ...s, pendingApproval: null }));
    } else if (ev === 'tool_start') {
      updateStream(boundTid, (s) => ({
        ...s,
        tools: s.tools.some((t) => t.call_id === data.call_id)
          ? s.tools
          : [...s.tools, { ...data, running: true }],
      }));
      if (currentThreadRef.current === boundTid && settings?.auto_open_inspector) {
        setInspectorOpen(true);
      }
    } else if (ev === 'tool_end') {
      updateStream(boundTid, (s) => {
        let matchedIdx = -1;
        for (let i = s.tools.length - 1; i >= 0; i--) {
          if (s.tools[i].call_id === data.call_id) {
            matchedIdx = i;
            break;
          }
        }
        const nextTools =
          matchedIdx >= 0
            ? s.tools.map((item, i) => (i === matchedIdx ? { ...data, running: false } : item))
            : [...s.tools, { ...data, running: false }];
        return { ...s, tools: nextTools };
      });
      if (data.name === 'start_solve_job' && data.ok) {
        onRefreshJobs();
        if (currentThreadRef.current === boundTid) {
          openInspectorTab('jobs');
        }
      }
      if (['create_local_challenge', 'approve_knowledge_draft', 'backfill_writeups'].includes(data.name)) {
        onThreadMutated();
      }
    } else if (ev === 'board_updated') {
      setBoardRefreshKey((k) => k + 1);
    } else if (ev === 'error') {
      const msg = String(data?.message || '后台执行出现异常');
      updateStream(boundTid, (s) => ({
        ...s,
        streaming: false,
        status: '',
        pendingApproval: null,
      }));
      if (currentThreadRef.current === boundTid) {
        showToast(`❌ ${msg.slice(0, 120)}`);
      }
      onThreadMutated();
    } else if (ev === 'assistant_message') {
      if (currentThreadRef.current === boundTid) {
        setMessages((prev) => (prev.some((m) => m.id === data.id) ? prev : [...prev, data]));
      }
      const nextUsage =
        data?.metadata?.usage &&
        (Number(data.metadata.usage.latest_context_tokens || 0) > 0 ||
          Number(data.metadata.usage.total_tokens || 0) > 0)
          ? data.metadata.usage
          : null;
      updateStream(boundTid, (s) => ({ ...EMPTY_STREAM, usage: nextUsage || s.usage }));
    } else if (ev === 'done' || ev === 'idle') {
      updateStream(boundTid, (s) => ({ ...s, streaming: false, status: '', pendingApproval: null }));
      onThreadMutated();
    }
  };

  // Abort detached SSE streams for non-active threads so we NEVER exhaust browser HTTP/1.1 6-connection pool!
  // Backend runs remain alive detached in ChatRunManager and seamlessly re-attach via GET /stream when selected.
  const detachOtherStreams = (keepTid: string | null) => {
    for (const [tid, ctrl] of Object.entries(abortMapRef.current)) {
      if (tid !== keepTid) {
        ctrl.abort();
        delete abortMapRef.current[tid];
      }
    }
  };

  useEffect(() => {
    return () => {
      for (const ctrl of Object.values(abortMapRef.current)) {
        ctrl.abort();
      }
      abortMapRef.current = {};
    };
  }, []);

  const attachToBackgroundRun = async (tid: string) => {
    if (abortMapRef.current[tid]) return;
    detachOtherStreams(tid);
    const ctrl = new AbortController();
    abortMapRef.current[tid] = ctrl;
    try {
      await attachChatStream(tid, (ev, data) => applyStreamEvent(tid, ev, data), ctrl.signal);
    } catch {
      // ignore abort on thread switch
    } finally {
      const wasAborted = ctrl.signal.aborted;
      if (abortMapRef.current[tid] === ctrl) {
        delete abortMapRef.current[tid];
      }
      if (!wasAborted) {
        api
          .getChatThread(tid)
          .then((res) => {
            if (currentThreadRef.current === tid) {
              setMessages(res.messages || []);
            }
            if (res.active_run?.running) {
              if (currentThreadRef.current === tid) {
                setTimeout(() => attachToBackgroundRun(tid), 600);
              }
            } else {
              updateStream(tid, (s) => ({ ...s, streaming: false, status: '', pendingApproval: null }));
            }
          })
          .catch(() => {
            updateStream(tid, (s) => ({ ...s, streaming: false, status: '', pendingApproval: null }));
          });
      }
    }
  };

  useEffect(() => {
    let cancelled = false;
    detachOtherStreams(threadId);
    if (!threadId) {
      setMessages([]);
      return;
    }
    const alreadyStreamingHere = Boolean(abortMapRef.current[threadId]);
    if (!alreadyStreamingHere) {
      setMessages([]);
    }
    api
      .getChatThread(threadId)
      .then((res) => {
        if (cancelled) return;
        const fetched = res.messages || [];
        setMessages((prev) => (alreadyStreamingHere && prev.length > fetched.length ? prev : fetched));
        setSelectedChallenge(res.thread?.challenge_name || '');
        if (res.thread?.agent_id) {
          onChangeActiveAgent(res.thread.agent_id);
        }
        if (res.active_run?.running) {
          if (!abortMapRef.current[threadId]) {
            applyStreamEvent(threadId, 'state_sync', res.active_run);
            void attachToBackgroundRun(threadId);
          }
        } else if (!abortMapRef.current[threadId]) {
          updateStream(threadId, (s) => ({ ...s, streaming: false, status: '', pendingApproval: null }));
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [threadId]);

  useEffect(() => {
    // Only auto-scroll when the user is already near the bottom of the chat feed (never fight manual scroll-up)
    const el = feedRef.current;
    if (!el) return;
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distFromBottom < 140) {
      bottomRef.current?.scrollIntoView({ behavior: 'auto' });
    }
  }, [messages.length, liveTools.length, liveNotes.length, liveContent.length]);

  const readImageFiles = (files: FileList | File[]) => {
    Array.from(files).forEach((file) => {
      if (!file.type.startsWith('image/')) return;
      const reader = new FileReader();
      reader.onload = () => {
        const data_url = String(reader.result || '');
        if (data_url) {
          setAttachedImages((prev) => [...prev, { name: file.name, mime_type: file.type, data_url }]);
        }
      };
      reader.readAsDataURL(file);
    });
  };

  const handleCompact = async () => {
    if (!threadId || compacting || streaming) return;
    const targetTid = threadId;
    setCompacting(true);
    try {
      const res = await api.compactChatThread(targetTid);
      if (res.ok && res.message) {
        if (currentThreadRef.current === targetTid) {
          setMessages((prev) => [...prev, res.message]);
        }
        updateStream(targetTid, (s) => ({
          ...s,
          usage: {
            latest_context_tokens: Number(res.after_tokens ?? res.message?.metadata?.after_tokens_est ?? 0),
            total_tokens: Number(res.after_tokens ?? res.message?.metadata?.after_tokens_est ?? 0),
            context_window: Number(
              res.message?.metadata?.context_window || s.usage?.context_window || 128000,
            ),
            estimated_cost_usd: 0,
          },
        }));
        showToast(
          `已完成 /compact 压缩（节省 ${res.message?.metadata?.saved_pct ?? 0}%，当前上下文约 ${fmtTokens(Number(res.after_tokens ?? 0))}）`,
        );
      } else {
        showToast(res.error || '压缩失败');
      }
    } catch (err: any) {
      showToast(`压缩失败: ${err?.message || String(err)}`);
    } finally {
      setCompacting(false);
    }
  };

  const runDoctor = async () => {
    try {
      const rep = await api.doctor();
      setDoctorReport(rep);
      showToast(rep.ok ? '🩺 0-Token 本机体检全部核心项通过' : '🩺 体检完成：发现待配置项，请查看上方体检卡片');
    } catch (err: any) {
      showToast(`体检失败: ${err?.message || String(err)}`);
    }
  };

  const executeSlashCommand = async (raw: string) => {
    const [cmd, ...restParts] = raw.trim().split(/\s+/);
    const rest = restParts.join(' ').trim();
    if (cmd === '/doctor') {
      setInput('');
      await runDoctor();
      return;
    }
    if (cmd === '/plan') {
      await onPatchSettings({ agent_mode: 'plan' });
      showToast('已切换为「规划审阅模式（只读规划，不执行攻击）」');
      setInput('');
      if (rest) await handleSend(rest);
      return;
    }
    if (cmd === '/auto' || cmd === '/standard') {
      await onPatchSettings({ agent_mode: 'auto' });
      showToast('已切换为「自主指挥官模式（长时未解自动升级规划+多路攻坚）」');
      setInput('');
      if (rest) await handleSend(rest);
      return;
    }
    if (cmd === '/swarm' || cmd === '/parallel') {
      await onPatchSettings({ agent_mode: 'swarm_race' });
      showToast('已切换为「难题多路攻坚模式（Swarm Race）」');
      setInput('');
      if (rest) await handleSend(rest);
      return;
    }
    if (cmd === '/compact') {
      setInput('');
      await handleCompact();
      return;
    }
    if (cmd === '/agents') {
      setInput('');
      onNavigateTab('agents');
      return;
    }
    if (cmd === '/jobs') {
      setInput('');
      openInspectorTab('jobs');
      return;
    }
    if (cmd === '/review') {
      setInput('');
      openInspectorTab('review');
      return;
    }
    if (cmd === '/challenges') {
      setInput('');
      onNavigateTab('challenges');
      return;
    }
    if (cmd === '/knowledge') {
      setInput('');
      onNavigateTab('knowledge');
      return;
    }
    if (cmd === '/export' && threadId) {
      setInput('');
      try {
        const res = await api.exportChatMarkdown(threadId);
        const blob = new Blob([res.markdown], { type: 'text/markdown;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = res.filename || 'ctf_agent_report.md';
        a.click();
        URL.revokeObjectURL(url);
        showToast('已导出 Markdown 报告');
      } catch (err: any) {
        showToast(`导出失败: ${err?.message || String(err)}`);
      }
      return;
    }
    if (cmd === '/clear') {
      setInput('');
      await onNewChat();
    }
  };

  const applyMentionInsert = (insertText: string) => {
    setInput((prev) => prev.replace(/(^|\s)@([^\s@]*)$/, `$1${insertText} `));
  };

  const handleSend = async (overrideText?: string) => {
    const text = (overrideText !== undefined ? overrideText : input).trim();
    if (!text && attachedImages.length === 0) return;

    if (text.startsWith('/') && SLASH_COMMANDS.some((c) => text === c.cmd || text.startsWith(`${c.cmd} `))) {
      await executeSlashCommand(text);
      return;
    }

    const boundTid = await onEnsureThread(selectedChallenge || null, activeAgentId || 'ctco');
    const imagesToSend = attachedImages;

    if (streamsByThread[boundTid]?.streaming) {
      if (!text) {
        showToast('运行中追加提示不支持纯图片，请附带文字说明或等本轮结束再发截图');
        return;
      }
      try {
        const sr = await api.steerChatTurn(boundTid, { message: text });
        if (sr?.ok) {
          if (overrideText === undefined) setInput('');
          showToast('⚡ 已把追加提示实时注入运行中的协调器');
          return;
        }
        // Backend run already finished right before click: clear stale streaming flag and send as new turn!
        updateStream(boundTid, (s) => ({ ...s, streaming: false, status: '' }));
      } catch (err: any) {
        showToast(`追加提示失败: ${err?.message || String(err)}`);
        return;
      }
    }

    if (overrideText === undefined) {
      setInput('');
      setAttachedImages([]);
    }

    detachOtherStreams(boundTid);
    updateStream(boundTid, () => ({
      ...EMPTY_STREAM,
      streaming: true,
      status: '正在连接 CTCO 协调器...',
    }));
    const ctrl = new AbortController();
    abortMapRef.current[boundTid] = ctrl;
    try {
      await streamChatTurn(
        boundTid,
        {
          message: text,
          challenge_name: selectedChallenge || null,
          agent_id: activeAgentId || 'ctco',
          images: imagesToSend,
        },
        (ev, data) => applyStreamEvent(boundTid, ev, data),
        ctrl.signal,
      );
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        showToast(`流式连接异常: ${err?.message || String(err)}`);
      }
    } finally {
      const wasAborted = ctrl.signal.aborted;
      if (abortMapRef.current[boundTid] === ctrl) {
        delete abortMapRef.current[boundTid];
      }
      if (!wasAborted) {
        updateStream(boundTid, (s) => ({ ...s, streaming: false, status: '', pendingApproval: null }));
        if (currentThreadRef.current === boundTid) {
          // Ensure final persisted assistant_message is always synchronized even if SSE closed rapidly
          api
            .getChatThread(boundTid)
            .then((res) => {
              if (currentThreadRef.current === boundTid) {
                setMessages(res.messages || []);
              }
            })
            .catch(() => {});
        }
        onThreadMutated();
      }
    }
  };

  const handleStop = async () => {
    if (!threadId) return;
    const tid = threadId;
    updateStream(tid, (s) => ({ ...s, status: '⏹️ 正在停止协调器与关联求解器...' }));
    const res = await api.stopChatTurn(tid).catch(() => null);
    if (res?.stopped_jobs?.length) {
      showToast(`已停止当前对话及 ${res.stopped_jobs.length} 个关联求解器`);
    }
    if (!res || !res.was_running) {
      // Backend already stopped or unreachable: immediately unlock frontend state
      abortMapRef.current[tid]?.abort();
      delete abortMapRef.current[tid];
      updateStream(tid, (s) => ({ ...s, streaming: false, status: '', pendingApproval: null }));
      api
        .getChatThread(tid)
        .then((r) => {
          if (currentThreadRef.current === tid) setMessages(r.messages || []);
        })
        .catch(() => {});
    }
    onRefreshJobs();
  };

  const handleCopyText = (id: string, text: string) => {
    navigator.clipboard.writeText(text);
    setCopiedId(id);
    setTimeout(() => setCopiedId((prev) => (prev === id ? null : prev)), 1500);
  };

  const handleForkMessage = async (msgId: string) => {
    if (!threadId) return;
    try {
      const forked = await api.forkChatThread(threadId, msgId);
      onSelectThread(forked.id);
      showToast('已分叉创建新分支对话');
    } catch (err: any) {
      showToast(`分叉失败: ${err?.message || String(err)}`);
    }
  };

  const handleEditRewind = async (msg: any) => {
    if (!threadId) return;
    const tid = threadId;
    try {
      await api.rewindChatThread(tid, msg.id);
      const res = await api.getChatThread(tid);
      if (currentThreadRef.current === tid) {
        setMessages(res.messages || []);
        setInput(msg.content || '');
      }
      // Clear stale pre-rewind cached usage so context pill recalculates accurately
      updateStream(tid, (s) => ({ ...s, usage: null }));
      showToast('已回退至此消息，可直接修改重发');
    } catch (err: any) {
      showToast(`回退失败: ${err?.message || String(err)}`);
    }
  };

  const handleReviewedLocal = (
    callId: string,
    status: 'pending' | 'approved_flag' | 'marked_false_positive' | 'dismissed',
    note: string,
  ) => {
    setMessages((prev) =>
      prev.map((m) =>
        m.role !== 'assistant'
          ? m
          : {
              ...m,
              tool_events: (m.tool_events || []).map((ev: any) =>
                ev.call_id === callId ? { ...ev, review_status: status, review_note: note } : ev,
              ),
            },
      ),
    );
    if (threadId) {
      updateStream(threadId, (s) => ({
        ...s,
        tools: s.tools.map((ev: any) =>
          ev.call_id === callId ? { ...ev, review_status: status, review_note: note } : ev,
        ),
      }));
    }
  };

  const brainReady = Boolean(brainConfig?.configured);
  const activeJobsCount = jobs.filter((j) => j.running).length;
  const activeAgent = agents.find((a) => a.id === activeAgentId) || agents[0] || null;

  return (
    <div className="chat-shell">
      {/* Top Bar */}
      <div className="chat-topbar">
        <div className="row-flex" style={{ gap: 10 }}>
          <div className="target-picker" title="选择当前对话使用的协调器 / 自定义 Agent">
            <Bot size={14} color="#a78bfa" />
            <select
              className="target-select"
              value={activeAgentId || 'ctco'}
              onChange={(e) => {
                const aid = e.target.value;
                onChangeActiveAgent(aid);
                if (threadId) {
                  api.updateChatThread(threadId, { agent_id: aid }).catch(() => {});
                }
              }}
            >
              {agents.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name} ({a.id})
                </option>
              ))}
            </select>
          </div>
          <div className="target-picker" title="可选：为当前对话绑定聚焦题目">
            <Flag size={14} color="#38bdf8" />
            <select
              className="target-select"
              value={selectedChallenge}
              onChange={(e) => {
                const v = e.target.value;
                setSelectedChallenge(v);
                if (threadId) {
                  api.updateChatThread(threadId, { challenge_name: v || null }).catch(() => {});
                }
              }}
            >
              <option value="">全局视角（{challenges.length} 道题）</option>
              {challenges.map((c) => (
                <option key={c.dir_name} value={c.dir_name}>
                  [{c.category}] {c.name} {c.state === 'solved' ? '✓' : ''}
                </option>
              ))}
            </select>
          </div>
          {activeJobsCount > 0 && (
            <button
              className="chip-btn active"
              onClick={() => openInspectorTab('jobs')}
            >
              <Loader2 size={12} className="spin" /> {activeJobsCount} 个求解任务运行中
            </button>
          )}
        </div>

        <div className="row-flex" style={{ gap: 8 }}>
          <button
            className={`brain-pill ${brainReady ? 'ready' : 'unconfigured'}`}
            onClick={onOpenBrainModal}
          >
            <Brain size={14} />
            <span>
              {brainReady
                ? `${brainConfig.provider} · ${brainConfig.model}`
                : '未配置大脑模型 · 点击接入'}
            </span>
          </button>
          <button className="icon-btn" onClick={() => onOpenSettings()} title="系统设置">
            <Settings size={16} />
          </button>
          <button
            className={`icon-btn ${inspectorOpen && inspectorTab === 'jobs' ? 'active-panel-btn' : ''}`}
            onClick={() => openInspectorTab('jobs')}
            title="打开右侧实时求解日志流"
          >
            <Terminal size={16} />
          </button>
          <button
            className={`icon-btn ${inspectorOpen && inspectorTab !== 'jobs' ? 'active-panel-btn' : ''}`}
            onClick={() => {
              if (inspectorOpen) {
                setInspectorOpen(false);
              } else {
                openInspectorTab('timeline');
              }
            }}
            title="展开/收起右侧 Agent 操作轨迹与审查栏"
          >
            <PanelRight size={16} />
          </button>
        </div>
      </div>

      {/* Main Split Workspace */}
      <div className="chat-workspace-split">
        <div className="chat-main-col">
          <div className="chat-feed" ref={feedRef}>
            {doctorReport && (
              <div
                className="card"
                style={{
                  marginBottom: 14,
                  borderColor: doctorReport.ok ? 'rgba(16, 185, 129, 0.35)' : 'rgba(245, 158, 11, 0.45)',
                  background: 'rgba(15, 23, 42, 0.85)',
                }}
              >
                <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 8 }}>
                  <div className="row-flex" style={{ gap: 8 }}>
                    <strong style={{ color: '#e2e8f0', fontSize: '0.88rem' }}>
                      🩺 本机环境一键体检（0 Token 消耗）
                    </strong>
                    <span className={`badge ${doctorReport.ok ? 'badge-emerald' : 'badge-amber'}`}>
                      {doctorReport.ok ? '核心就绪' : '存在待配置项'}
                    </span>
                  </div>
                  <div className="row-flex" style={{ gap: 6 }}>
                    <button className="chip-btn" onClick={() => void runDoctor()}>
                      重新体检
                    </button>
                    <button className="chip-btn" onClick={() => setDoctorReport(null)}>
                      关闭
                    </button>
                  </div>
                </div>
                <div className="grid-2" style={{ gap: 6 }}>
                  {(doctorReport.checks || []).map((c: any) => (
                    <div
                      key={c.id}
                      style={{
                        padding: '6px 9px',
                        borderRadius: 7,
                        background: 'rgba(30, 41, 59, 0.72)',
                        border: `1px solid ${c.ok ? 'rgba(16,185,129,0.22)' : 'rgba(245,158,11,0.3)'}`,
                        fontSize: '0.78rem',
                      }}
                    >
                      <div style={{ fontWeight: 600, color: c.ok ? '#6ee7b7' : '#fcd34d' }}>
                        {c.ok ? '✅' : '⚠️'} {c.name}
                      </div>
                      <div style={{ color: '#cbd5e1', marginTop: 2 }}>{c.detail}</div>
                    </div>
                  ))}
                </div>
              </div>
            )}
            {messages.length === 0 && !streaming && (
              <div className="chat-empty">
                <div className="empty-icon">
                  <Bot size={34} color="#38bdf8" />
                </div>
                <h2 style={{ margin: '10px 0 6px', fontSize: '1.35rem' }}>
                  你好，我是 {activeAgent?.name || 'CTCO 主协调器'}
                </h2>
                <p style={{ color: '#94a3b8', fontSize: '0.9rem', maxWidth: 680, margin: '0 auto 16px' }}>
                  对话框本身就是你的 CTF 协调器：内置 <strong>HTTP 请求、本机 Shell、文件读写、多模型 Docker Swarm 调度与子 Agent 委派</strong>。
                  直接粘贴任意靶场 API 文档、网址或题目，我就能直接动手分析并执行；也可前往「CTCO Agent 中心」创建任意自定义 Agent。
                </p>

                {!brainReady ? (
                  <div className="brain-alert">
                    <ShieldAlert size={18} color="#f59e0b" />
                    <div style={{ textAlign: 'left', flex: 1 }}>
                      <strong style={{ color: '#fcd34d' }}>第一步：为指挥官接入一个“大脑模型”</strong>
                      <div style={{ fontSize: '0.82rem', color: '#cbd5e1', marginTop: 2 }}>
                        支持 DeepSeek / OpenAI / Claude / Gemini / 硅基流动 / 阿里云百炼 / 本机 Ollama（若项目 .env 已配置会自动识别）。
                      </div>
                    </div>
                    <button className="btn btn-primary" onClick={onOpenBrainModal}>
                      <Brain size={15} /> 立即配置大脑
                    </button>
                  </div>
                ) : (
                  <div className="brain-ready-banner">
                    <ShieldCheck size={16} color="#10b981" />
                    <span>
                      当前驱动大脑：<strong>{brainConfig.provider} / {brainConfig.model}</strong> · 已连接{' '}
                      <strong>{challenges.length}</strong> 道本地题目与全套 CTF 工具链
                    </span>
                  </div>
                )}

                <div className="starter-grid">
                  {STARTER_TASKS.map((task) => (
                    <button
                      key={task.title}
                      className="starter-card"
                      onClick={() => setInput(task.prompt)}
                    >
                      <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 6 }}>
                        <strong style={{ fontSize: '0.88rem', color: '#f1f5f9' }}>{task.title}</strong>
                        <span className="badge badge-cyan">{task.tag}</span>
                      </div>
                      <div style={{ fontSize: '0.78rem', color: '#94a3b8', textAlign: 'left', lineHeight: 1.45 }}>
                        {task.prompt.slice(0, 86)}...
                      </div>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((m) => {
              if (m.role === 'system_summary') {
                return <CompactionCheckpointCard key={m.id} msg={m} />;
              }
              return (
                <div key={m.id} className={`msg-row ${m.role === 'user' ? 'user' : 'assistant'}`}>
                  {m.role === 'user' ? (
                    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', maxWidth: '80%' }}>
                      <div className="msg-user-bubble" style={{ maxWidth: '100%' }}>
                        {m.metadata?.steered_mid_run && (
                          <div style={{ fontSize: '0.72rem', color: '#7dd3fc', marginBottom: 4 }}>
                            ⚡ 运行中实时追加指令
                          </div>
                        )}
                        {(m.metadata?.images || []).length > 0 && (
                          <div className="msg-img-grid">
                            {m.metadata.images.map((im: any, i: number) => (
                              <img key={i} src={im.data_url} alt={im.name} className="msg-img-thumb" />
                            ))}
                          </div>
                        )}
                        <SimpleMarkdown text={m.content} />
                      </div>
                      {!streaming && threadId && (
                        <div className="msg-actions">
                          <button className="msg-act-btn" onClick={() => handleCopyText(m.id, m.content)}>
                            <Copy size={11} /> {copiedId === m.id ? '已复制' : '复制'}
                          </button>
                          <button className="msg-act-btn" onClick={() => handleEditRewind(m)}>
                            <Pencil size={11} /> 编辑重跑
                          </button>
                          <button className="msg-act-btn" onClick={() => handleForkMessage(m.id)}>
                            <GitBranch size={11} /> 分叉
                          </button>
                        </div>
                      )}
                    </div>
                  ) : (
                    <div className="msg-asst-wrap">
                      <div className="msg-avatar">
                        <Bot size={16} color="#38bdf8" />
                      </div>
                      <div className="msg-asst-body">
                        {m.thinking && !(m.metadata?.step_notes || []).some((n: any) => n.kind === 'thinking') && (
                          <ThinkingBlock text={m.thinking} />
                        )}
                        <InterleavedToolStream
                          tools={m.tool_events || []}
                          notes={m.metadata?.step_notes || []}
                        />
                        <SimpleMarkdown text={m.content} />
                        <div className="row-flex" style={{ justifyContent: 'space-between', marginTop: 8 }}>
                          {m.metadata?.model ? (
                            <div className="msg-meta" style={{ marginTop: 0, paddingTop: 6, flex: 1 }}>
                              {m.metadata.agent_name && (
                                <span className="badge badge-violet" style={{ fontSize: '0.68rem' }}>
                                  {m.metadata.agent_name}
                                </span>
                              )}
                              <span>大脑: {m.metadata.provider} / {m.metadata.model}</span>
                              {m.metadata.agent_mode && <span>· 模式: {m.metadata.agent_mode}</span>}
                              <span>· 推理 {m.metadata.steps || 1} 步</span>
                              {(m.tool_events || []).length > 0 && (
                                <span>· 调用 {m.tool_events.length} 次工具</span>
                              )}
                              {m.metadata.usage?.total_tokens > 0 && (
                                <span>
                                  · {fmtTokens(m.metadata.usage.total_tokens)} tok
                                  {m.metadata.usage.estimated_cost_usd > 0
                                    ? ` ($${Number(m.metadata.usage.estimated_cost_usd).toFixed(4)})`
                                    : ''}
                                </span>
                              )}
                            </div>
                          ) : (
                            <div />
                          )}
                          {!streaming && threadId && (
                            <div className="msg-actions" style={{ marginTop: 0 }}>
                              <button className="msg-act-btn" onClick={() => handleCopyText(m.id, m.content)}>
                                <Copy size={11} /> {copiedId === m.id ? '已复制' : '复制'}
                              </button>
                              <button className="msg-act-btn" onClick={() => handleForkMessage(m.id)}>
                                <GitBranch size={11} /> 分叉
                              </button>
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  )}
                </div>
              );
            })}

            {streaming && (
              <div className="msg-row assistant">
                <div className="msg-asst-wrap">
                  <div className="msg-avatar">
                    <Loader2 size={16} className="spin" color="#38bdf8" />
                  </div>
                  <div className="msg-asst-body">
                    {liveThinking && !liveNotes.some((n: any) => n.kind === 'thinking') && (
                      <ThinkingBlock text={liveThinking} defaultOpen={Boolean(activeStream?.streamThinking)} />
                    )}
                    <InterleavedToolStream tools={liveTools} notes={liveNotes} />
                    {pendingApproval && threadId && (
                      <ApprovalCard
                        key={pendingApproval.approval_id}
                        approval={pendingApproval}
                        onDecide={async (decision, reason) => {
                          try {
                            await api.approveChatTool(threadId, {
                              approval_id: pendingApproval.approval_id,
                              decision,
                              reason,
                            });
                          } catch (err: any) {
                            // Clear expired/404 approval card so UI never locks up
                            updateStream(threadId, (s) => ({ ...s, pendingApproval: null }));
                            throw err;
                          }
                        }}
                      />
                    )}
                    {liveContent && (
                      <div style={{ marginBottom: 8 }}>
                        <SimpleMarkdown text={liveContent} />
                        <span className="stream-cursor" />
                      </div>
                    )}
                    <div className="row-flex" style={{ color: '#7dd3fc', fontSize: '0.85rem' }}>
                      <Sparkles size={14} />
                      <span>{liveStatus || 'CTCO 协调器正在思考并调度工具链...'}</span>
                    </div>
                  </div>
                </div>
              </div>
            )}
            <div ref={bottomRef} />
          </div>

          {/* Bottom Review Bar + Popups + Composer */}
          <div className="chat-composer-wrap">
            {toastMsg && (
              <div
                style={{
                  maxWidth: 960,
                  margin: '0 auto 6px',
                  padding: '6px 12px',
                  borderRadius: 8,
                  background: 'rgba(56, 189, 248, 0.14)',
                  border: '1px solid rgba(56, 189, 248, 0.35)',
                  color: '#e0f2fe',
                  fontSize: '0.8rem',
                }}
              >
                {toastMsg}
              </div>
            )}

            {(allOperations.length > 0 || streaming) && (
              <div className="review-summary-bar">
                <div
                  className="review-summary-left"
                  onClick={() => {
                    setInspectorTab('timeline');
                    setInspectorOpen(true);
                  }}
                >
                  <span style={{ fontWeight: 600, color: '#e2e8f0' }}>
                    已执行 {allOperations.length} 次工具操作
                  </span>
                  {opStats.flag > 0 && (
                    <span style={{ color: '#6ee7b7', fontWeight: 600 }}>🏁 {opStats.flag} 含 Flag</span>
                  )}
                  {opStats.error > 0 && (
                    <span style={{ color: '#fda4af', fontWeight: 600 }}>!{opStats.error} 异常</span>
                  )}
                  {opStats.reviewed > 0 && (
                    <span className="badge badge-cyan" style={{ fontSize: '0.68rem' }}>
                      已审查 {opStats.reviewed}
                    </span>
                  )}
                  <ChevronRight size={14} color="#94a3b8" />
                </div>
                <div className="row-flex" style={{ gap: 8 }}>
                  {streaming && (
                    <span className="row-flex" style={{ gap: 5, fontSize: '0.75rem', color: '#7dd3fc' }}>
                      <Loader2 size={12} className="spin" />
                      {pendingApproval ? '等待确认...' : '执行中...'}
                    </span>
                  )}
                  <button
                    className="review-action-btn"
                    onClick={() => openInspectorTab('review')}
                  >
                    <ClipboardCheck size={14} /> 审查
                  </button>
                </div>
              </div>
            )}

            <div className="composer-anchor">
              {activePopupMode === 'slash' && (
                <div className="cmd-popup">
                  <div className="cmd-popup-head">⚡ 斜杠快捷命令（↑↓ 选择，Tab/Enter 执行）</div>
                  {slashMatches.map((c, idx) => (
                    <button
                      key={c.cmd}
                      className={`cmd-item ${idx === popupIdx ? 'active' : ''}`}
                      onMouseDown={(e) => {
                        e.preventDefault();
                        executeSlashCommand(c.cmd);
                      }}
                    >
                      <div>
                        <strong style={{ color: '#7dd3fc', marginRight: 8 }}>{c.cmd}</strong>
                        <span style={{ color: '#94a3b8', fontSize: '0.78rem' }}>{c.desc}</span>
                      </div>
                      <span className="badge badge-slate">{c.badge}</span>
                    </button>
                  ))}
                </div>
              )}

              {activePopupMode === 'mention' && (
                <div className="cmd-popup">
                  <div className="cmd-popup-head">@ 引用本地题目 / 运行任务（↑↓ 选择，Tab/Enter 插入）</div>
                  {mentionItems.map((it, idx) => (
                    <button
                      key={`${it.label}_${idx}`}
                      className={`cmd-item ${idx === popupIdx ? 'active' : ''}`}
                      onMouseDown={(e) => {
                        e.preventDefault();
                        applyMentionInsert(it.insert);
                      }}
                    >
                      <div>
                        <strong style={{ color: '#e0f2fe', marginRight: 8 }}>{it.label}</strong>
                        <span style={{ color: '#94a3b8', fontSize: '0.77rem' }}>{it.desc}</span>
                      </div>
                      <span className="badge badge-cyan">{it.badge}</span>
                    </button>
                  ))}
                </div>
              )}

              <div className="chat-composer">
                {attachedImages.length > 0 && (
                  <div className="attached-preview-row">
                    {attachedImages.map((img, idx) => (
                      <div key={idx} className="attached-thumb-wrap">
                        <img src={img.data_url} alt={img.name} className="attached-thumb" />
                        <button
                          className="attached-remove"
                          onClick={() => setAttachedImages((prev) => prev.filter((_, i) => i !== idx))}
                        >
                          <X size={11} />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/*"
                  multiple
                  style={{ display: 'none' }}
                  onChange={(e) => {
                    if (e.target.files) readImageFiles(e.target.files);
                    e.target.value = '';
                  }}
                />
                <textarea
                  className="composer-input"
                  rows={3}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onPaste={(e) => {
                    const items = e.clipboardData?.files;
                    if (items && items.length > 0) {
                      const imgs = Array.from(items).filter((f) => f.type.startsWith('image/'));
                      if (imgs.length > 0) {
                        e.preventDefault();
                        readImageFiles(imgs);
                      }
                    }
                  }}
                  onKeyDown={(e) => {
                    if (activePopupMode && activePopupLen > 0) {
                      if (e.key === 'ArrowDown') {
                        e.preventDefault();
                        setPopupIdx((i) => (i + 1) % activePopupLen);
                        return;
                      }
                      if (e.key === 'ArrowUp') {
                        e.preventDefault();
                        setPopupIdx((i) => (i - 1 + activePopupLen) % activePopupLen);
                        return;
                      }
                      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
                        e.preventDefault();
                        if (activePopupMode === 'slash') {
                          const chosen = slashMatches[popupIdx];
                          if (chosen) executeSlashCommand(chosen.cmd);
                        } else {
                          const chosen = mentionItems[popupIdx];
                          if (chosen) applyMentionInsert(chosen.insert);
                        }
                        return;
                      }
                    }
                    if (e.key === 'Enter' && !e.shiftKey) {
                      e.preventDefault();
                      handleSend();
                    }
                  }}
                  placeholder={
                    streaming
                      ? '运行中也可直接输入追加提示（Enter 立即注入正在思考的指挥官）...'
                      : '告诉 Agent 你想做什么：例如「查看题库并启动某题求解」、「搜一下 PostgreSQL 提权知识」、「审计题解」，或输入 / 与 @ ...'
                  }
                />
                <div className="composer-bar">
                  <div className="row-flex" style={{ gap: 6 }}>
                    <button
                      className="chip-btn"
                      onClick={() => fileInputRef.current?.click()}
                      title="上传截图（支持 Ctrl+V 粘贴）"
                    >
                      <ImageIcon size={12} /> 截图
                    </button>
                    <select
                      className="chip-select"
                      value={settings?.reasoning_effort || 'medium'}
                      onChange={(e) => onPatchSettings({ reasoning_effort: e.target.value })}
                    >
                      <option value="off">思考: Off</option>
                      <option value="low">思考: Low</option>
                      <option value="medium">思考: Medium</option>
                      <option value="high">思考: High</option>
                      <option value="max">思考: Max</option>
                    </select>
                    <select
                      className="chip-select"
                      value={
                        settings?.agent_mode === 'swarm_race' || settings?.agent_mode === 'parallel'
                          ? 'swarm_race'
                          : settings?.agent_mode === 'plan'
                            ? 'plan'
                            : 'auto'
                      }
                      onChange={(e) => onPatchSettings({ agent_mode: e.target.value })}
                      title="自主指挥官模式在单题长时未解时会自动触发规划审阅+难题多路攻坚"
                    >
                      <option value="auto">模式: 自主指挥官 (自动升级)</option>
                      <option value="swarm_race">模式: 难题多路攻坚</option>
                      <option value="plan">模式: 规划审阅 (只读)</option>
                    </select>
                    <button
                      className="chip-btn"
                      onClick={() => void runDoctor()}
                      title="0 Token 一键体检：大脑 / Docker / 题库 / 离线知识库 / MCP"
                    >
                      🩺 体检
                    </button>
                    <button className="chip-btn" onClick={() => onOpenSettings('solver')}>
                      审批:{' '}
                      {settings?.approval_policy === 'ask_all'
                        ? '全问'
                        : settings?.approval_policy === 'confirm_launch'
                          ? '启动确认'
                          : settings?.approval_policy === 'readonly'
                            ? '只读'
                            : '自动'}
                    </button>
                    <span className={`context-pill ${contextPct >= 70 ? 'warn' : ''}`}>
                      {fmtTokens(displayUsage.latest_context_tokens || 0)} /{' '}
                      {fmtTokens(displayUsage.context_window || 128000)} ({contextPct}%)
                    </span>
                    {Number(displayUsage.cache_hit_pct || 0) > 0 && (
                      <span
                        className="context-pill"
                        style={{ color: '#4ade80', borderColor: 'rgba(74, 222, 128, 0.35)' }}
                        title={`Prompt Cache 命中 ${fmtTokens(displayUsage.cached_prompt_tokens || 0)} tokens`}
                      >
                        ⚡ Cache {Number(displayUsage.cache_hit_pct).toFixed(0)}%
                      </span>
                    )}
                    {Number(displayUsage.estimated_cost_usd || 0) > 0 && (
                      <span className="context-pill" title="本轮累计估算费用">
                        ${Number(displayUsage.estimated_cost_usd).toFixed(4)}
                      </span>
                    )}
                    <button
                      className="chip-btn"
                      disabled={!threadId || compacting || streaming || messages.length < 2}
                      onClick={handleCompact}
                    >
                      {compacting ? <Loader2 size={11} className="spin" /> : <Minimize2 size={11} />} /compact
                    </button>
                  </div>

                  <div className="row-flex" style={{ gap: 6 }}>
                    {streaming && (
                      <button className="btn btn-danger" onClick={handleStop}>
                        <Square size={14} /> 停止
                      </button>
                    )}
                    <button
                      className="btn btn-primary"
                      disabled={!input.trim() && attachedImages.length === 0}
                      onClick={() => handleSend()}
                    >
                      <Send size={14} /> {streaming ? '⚡ 追加提示' : '发送指令'}
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <AgentInspectorDrawer
          open={inspectorOpen && isVisible}
          initialTab={inspectorTab}
          tabNonce={inspectorTabNonce}
          threadId={threadId}
          boardRefreshKey={boardRefreshKey}
          operations={allOperations}
          jobs={jobs}
          verboseDefault={Boolean(settings?.verbose_inspector)}
          onClose={() => setInspectorOpen(false)}
          onRefreshJobs={onRefreshJobs}
          onReviewed={handleReviewedLocal}
          onSendReviewFollowup={(prompt) => {
            setInspectorOpen(false);
            handleSend(prompt);
          }}
        />
      </div>
    </div>
  );
}
