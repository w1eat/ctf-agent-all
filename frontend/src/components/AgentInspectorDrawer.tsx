import { useEffect, useMemo, useState } from 'react';
import {
  Activity,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ClipboardCheck,
  Download,
  FileText,
  Flag,
  LayoutList,
  Loader2,
  Send,
  Square,
  Terminal,
  Trash2,
  X,
  XCircle,
} from 'lucide-react';
import { api, buildAuthedUrl } from '../api';
import { SolveJob } from '../types';

export interface InspectorOperation {
  call_id: string;
  step?: number;
  agent_role?: string | null;
  name: string;
  label?: string;
  ok?: boolean;
  running?: boolean;
  duration_ms?: number;
  arguments?: Record<string, any>;
  summary?: string;
  result?: any;
  review_status?: 'pending' | 'approved_flag' | 'marked_false_positive' | 'dismissed';
  review_note?: string;
}

interface Props {
  open: boolean;
  initialTab: 'jobs' | 'board' | 'timeline' | 'review' | 'export';
  tabNonce?: number;
  threadId: string | null;
  boardRefreshKey?: number;
  operations: InspectorOperation[];
  jobs: SolveJob[];
  verboseDefault: boolean;
  onClose: () => void;
  onRefreshJobs: () => void;
  onReviewed: (
    callId: string,
    status: 'pending' | 'approved_flag' | 'marked_false_positive' | 'dismissed',
    note: string,
  ) => void;
  onSendReviewFollowup: (prompt: string) => void;
}

export function classifyOp(op: InspectorOperation): 'running' | 'flag' | 'error' | 'info' {
  if (op.running) return 'running';
  if (op.ok === false) return 'error';
  const s = `${op.summary || ''} ${JSON.stringify(op.result || {})}`.toLowerCase();
  if (s.includes('flag{') || s.includes('platform_confirmed') || s.includes('flags_detected')) {
    return 'flag';
  }
  return 'info';
}

const REVIEW_BADGE: Record<string, { label: string; cls: string }> = {
  approved_flag: { label: '已确认有效', cls: 'badge-emerald' },
  marked_false_positive: { label: '已标误判/无效', cls: 'badge-rose' },
  dismissed: { label: '已忽略', cls: 'badge-slate' },
  pending: { label: '待审查', cls: 'badge-amber' },
};

export function AgentInspectorDrawer({
  open,
  initialTab,
  tabNonce = 0,
  threadId,
  boardRefreshKey = 0,
  operations,
  jobs,
  verboseDefault,
  onClose,
  onRefreshJobs,
  onReviewed,
  onSendReviewFollowup,
}: Props) {
  const [tab, setTab] = useState<'jobs' | 'board' | 'timeline' | 'review' | 'export'>(initialTab);
  const [filter, setFilter] = useState<'all' | 'flag' | 'error'>('all');
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [noteDrafts, setNoteDrafts] = useState<Record<string, string>>({});
  const [exporting, setExporting] = useState(false);

  // Competition Task Board state
  const [boardItems, setBoardItems] = useState<any[]>([]);
  const [boardLoading, setBoardLoading] = useState(false);

  // Live Solve Job tail state inside drawer
  const [jobScope, setJobScope] = useState<'thread' | 'all'>('all');
  const [selectedRunId, setSelectedRunId] = useState<string>('');
  const [jobLogs, setJobLogs] = useState<string[]>([]);
  const [solverEvents, setSolverEvents] = useState<any[]>([]);
  const [waitingLogin, setWaitingLogin] = useState(false);
  const [coordMsg, setCoordMsg] = useState('');
  const [targetChallenge, setTargetChallenge] = useState('');
  const [targetAgent, setTargetAgent] = useState('');
  const [coordFeedback, setCoordFeedback] = useState('');
  const [jobActionMsg, setJobActionMsg] = useState('');

  const threadJobs = useMemo(() => {
    if (!threadId) return jobs;
    const boardRunIds = new Set(boardItems.map((b) => String(b.solver_run_id || '')).filter(Boolean));
    return jobs.filter((j) => j.thread_id === threadId || boardRunIds.has(j.run_id));
  }, [jobs, threadId, boardItems]);

  const visibleJobs = jobScope === 'thread' && threadId ? threadJobs : jobs;

  useEffect(() => {
    if (open) setTab(initialTab);
  }, [initialTab, open, tabNonce]);

  const loadBoard = async (targetTid: string | null = threadId) => {
    if (!targetTid) {
      setBoardItems([]);
      return;
    }
    setBoardLoading(true);
    try {
      const res = await api.getThreadBoard(targetTid);
      if (targetTid === threadId) {
        setBoardItems(res.items || []);
      }
    } catch {
      // ignore transient error
    } finally {
      setBoardLoading(false);
    }
  };

  useEffect(() => {
    if (!threadId) {
      setBoardItems([]);
      return;
    }
    if (open) {
      void loadBoard(threadId);
    }
  }, [open, threadId, boardRefreshKey, tab, jobs.length]);

  useEffect(() => {
    if (visibleJobs.length === 0) {
      if (selectedRunId) setSelectedRunId('');
      return;
    }
    if (!selectedRunId || !visibleJobs.some((j) => j.run_id === selectedRunId)) {
      const running = visibleJobs.find((j) => j.running) || visibleJobs[0];
      setSelectedRunId(running.run_id);
    }
  }, [visibleJobs, selectedRunId]);

  useEffect(() => {
    if (!open || tab !== 'jobs' || !selectedRunId) return;
    let cancelled = false;
    const boundTid = threadId;
    const isRunningNow = Boolean(jobs.find((j) => j.run_id === selectedRunId)?.running);
    setJobLogs([]);
    setSolverEvents([]);
    setWaitingLogin(false);
    setTargetChallenge('');
    setTargetAgent('');
    const mergeSolverEvents = (incoming: any[]) => {
      setSolverEvents((prev) => {
        const seen = new Set(prev.map((e) => `${e.ts || ''}_${e.event || ''}_${e.data?.step || ''}_${e.data?.name || ''}`));
        const next = [...prev];
        for (const ev of incoming) {
          const k = `${ev.ts || ''}_${ev.event || ''}_${ev.data?.step || ''}_${ev.data?.name || ''}`;
          if (!seen.has(k)) {
            seen.add(k);
            next.push(ev);
          }
        }
        return next.slice(-140);
      });
    };
    if (!isRunningNow) {
      api
        .getJobStructured(selectedRunId, 80)
        .then((res) => {
          if (!cancelled) mergeSolverEvents(res.events || []);
        })
        .catch(() => {});
    }
    const es = new EventSource(buildAuthedUrl(`/api/jobs/${encodeURIComponent(selectedRunId)}/events`));
    es.addEventListener('job_snapshot', (ev: MessageEvent) => {
      try {
        const d = JSON.parse(ev.data);
        setWaitingLogin(Boolean(d.waiting_for_login));
      } catch {
        // ignore
      }
    });
    es.addEventListener('login_required', () => {
      setWaitingLogin(true);
    });
    es.addEventListener('solver_event', (ev: MessageEvent) => {
      try {
        const d = JSON.parse(ev.data);
        mergeSolverEvents([d]);
      } catch {
        // ignore
      }
    });
    es.addEventListener('log', (ev: MessageEvent) => {
      try {
        const d = JSON.parse(ev.data);
        if (d.line !== undefined) {
          setJobLogs((prev) => [...prev.slice(-300), String(d.line)]);
        }
      } catch {
        // ignore
      }
    });
    es.addEventListener('job_finished', () => {
      setWaitingLogin(false);
      onRefreshJobs();
      if (boundTid) void loadBoard(boundTid);
      es.close();
    });
    es.onerror = () => es.close();
    return () => {
      cancelled = true;
      es.close();
    };
  }, [open, tab, selectedRunId, threadId]);

  const selectedJob = jobs.find((j) => j.run_id === selectedRunId) || null;

  const stats = useMemo(() => {
    let flag = 0;
    let error = 0;
    let running = 0;
    let reviewed = 0;
    for (const op of operations) {
      const cls = classifyOp(op);
      if (cls === 'flag') flag++;
      else if (cls === 'error') error++;
      else if (cls === 'running') running++;
      if (op.review_status && op.review_status !== 'pending') reviewed++;
    }
    return { total: operations.length, flag, error, running, reviewed };
  }, [operations]);

  const filteredOps = useMemo(() => {
    if (filter === 'all') return operations;
    return operations.filter((op) => classifyOp(op) === filter);
  }, [operations, filter]);

  const reviewQueue = useMemo(() => operations.filter((o) => !o.running), [operations]);

  if (!open) return null;

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => ({ ...prev, [id]: !(prev[id] ?? verboseDefault) }));
  };

  const applyReview = async (
    op: InspectorOperation,
    status: 'approved_flag' | 'marked_false_positive' | 'dismissed',
  ) => {
    const note = noteDrafts[op.call_id] ?? op.review_note ?? '';
    onReviewed(op.call_id, status, note);
    if (threadId) {
      try {
        await api.reviewChatTool(threadId, {
          call_id: op.call_id,
          review_status: status,
          review_note: note,
        });
      } catch {
        // keep optimistic state
      }
    }
  };

  const handleContinueWithReviews = () => {
    const confirmed = operations.filter((o) => o.review_status === 'approved_flag');
    const rejected = operations.filter((o) => o.review_status === 'marked_false_positive');
    const lines = ['我已经完成上述操作的人工审查，请基于我的审查意见继续推进：'];
    if (confirmed.length > 0) {
      lines.push(
        `- **人工确认有效（${confirmed.length} 项）**：` +
          confirmed.map((o) => `${o.label || o.name}${o.review_note ? `（${o.review_note}）` : ''}`).join('；'),
      );
    }
    if (rejected.length > 0) {
      lines.push(
        `- **人工标为无效/误判（${rejected.length} 项）**：` +
          rejected.map((o) => `${o.label || o.name}${o.review_note ? `（${o.review_note}）` : ''}`).join('；'),
      );
    }
    lines.push('请据此调整下一步解题、复验或中文题解计划。');
    onSendReviewFollowup(lines.join('\n'));
  };

  const handleExportMd = async () => {
    if (!threadId) return;
    setExporting(true);
    try {
      const res = await api.exportChatMarkdown(threadId);
      const blob = new Blob([res.markdown], { type: 'text/markdown;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = res.filename || 'ctf_agent_report.md';
      a.click();
      URL.revokeObjectURL(url);
    } finally {
      setExporting(false);
    }
  };

  const runningJobsCount = jobs.filter((j) => j.running).length;

  return (
    <aside className="inspector-drawer">
      <div className="inspector-head">
        <div className="row-flex" style={{ gap: 8 }}>
          <Activity size={16} color="#38bdf8" />
          <strong style={{ fontSize: '0.9rem' }}>实时执行与人工审查</strong>
          <span className="badge badge-cyan">{stats.total} 项</span>
        </div>
        <button className="icon-btn" onClick={onClose} title="收起右侧栏">
          <X size={16} />
        </button>
      </div>

      <div className="inspector-tabs">
        <button className={`inspector-tab ${tab === 'jobs' ? 'active' : ''}`} onClick={() => setTab('jobs')}>
          <Terminal size={13} /> 求解流{runningJobsCount > 0 ? ` (${runningJobsCount})` : ''}
        </button>
        <button className={`inspector-tab ${tab === 'board' ? 'active' : ''}`} onClick={() => setTab('board')}>
          <LayoutList size={13} /> 看板{boardItems.length > 0 ? ` (${boardItems.length})` : ''}
        </button>
        <button className={`inspector-tab ${tab === 'timeline' ? 'active' : ''}`} onClick={() => setTab('timeline')}>
          <Activity size={13} /> 轨迹 ({stats.total})
        </button>
        <button className={`inspector-tab ${tab === 'review' ? 'active' : ''}`} onClick={() => setTab('review')}>
          <ClipboardCheck size={13} /> 审查 ({stats.reviewed}/{reviewQueue.length})
        </button>
        <button className={`inspector-tab ${tab === 'export' ? 'active' : ''}`} onClick={() => setTab('export')}>
          <FileText size={13} /> 导出
        </button>
      </div>

      {/* Tab 0: Live Solve Job Monitor */}
      {tab === 'jobs' && (
        <div className="inspector-body">
          <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 8, flexWrap: 'wrap', gap: 6 }}>
            <div className="row-flex" style={{ gap: 4 }}>
              <button
                className={`chip-btn ${jobScope === 'thread' ? 'active' : ''}`}
                disabled={!threadId}
                onClick={() => setJobScope('thread')}
              >
                本对话 ({threadJobs.length})
              </button>
              <button
                className={`chip-btn ${jobScope === 'all' ? 'active' : ''}`}
                onClick={() => setJobScope('all')}
              >
                全部 ({jobs.length})
              </button>
            </div>
            <div className="row-flex" style={{ gap: 4 }}>
              <button
                className="chip-btn"
                title="清理所有已结束/停止/失败的旧任务记录及日志文件"
                onClick={async () => {
                  setJobActionMsg('');
                  try {
                    const r = await api.pruneFinishedJobs(jobScope === 'thread' ? threadId : null);
                    setJobActionMsg(`已清理 ${r.deleted_count ?? 0} 条已结束任务记录`);
                    onRefreshJobs();
                    void loadBoard();
                  } catch (err: any) {
                    setJobActionMsg(`清理失败：${err?.message || '请重启后端服务使新接口生效'}`);
                  }
                }}
              >
                <Trash2 size={11} /> 清理已结束
              </button>
              <button className="chip-btn" onClick={onRefreshJobs}>
                刷新
              </button>
            </div>
          </div>

          {jobActionMsg && (
            <div style={{ fontSize: '0.74rem', color: jobActionMsg.startsWith('清理失败') || jobActionMsg.startsWith('删除失败') ? '#fda4af' : '#7dd3fc', marginBottom: 8 }}>
              {jobActionMsg}
            </div>
          )}

          {visibleJobs.length === 0 ? (
            <div style={{ fontSize: '0.82rem', color: '#64748b', textAlign: 'center', padding: 20 }}>
              {jobScope === 'thread'
                ? '当前对话暂无求解器任务。可切换「全部」或直接让协调器启动求解。'
                : '暂无求解任务记录。可在左侧直接对 Agent 说「启动某题求解」，或前往「求解任务」页发起。'}
            </div>
          ) : (
            <>
              <select
                className="select"
                style={{ marginBottom: 8, fontSize: '0.8rem' }}
                value={selectedRunId}
                onChange={(e) => setSelectedRunId(e.target.value)}
              >
                {visibleJobs.map((j) => (
                  <option key={j.run_id} value={j.run_id}>
                    {j.running ? '🟢 ' : j.status === 'failed' ? '🔴 ' : '⚪ '}
                    [{j.mode}] {j.challenge || j.platform} ({j.run_id.slice(0, 8)} · {j.running ? 'running' : j.status})
                  </option>
                ))}
              </select>

              {selectedJob && (
                <>
                  <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 8 }}>
                    <span
                      className={`badge ${
                        selectedJob.running
                          ? 'badge-emerald'
                          : selectedJob.status === 'failed'
                            ? 'badge-rose'
                            : 'badge-slate'
                      }`}
                    >
                      {selectedJob.running ? 'running' : selectedJob.status}
                    </span>
                    <div className="row-flex" style={{ gap: 6 }}>
                      {selectedJob.running && (
                        <button
                          className="btn btn-danger"
                          style={{ padding: '4px 10px', fontSize: '0.76rem' }}
                          onClick={async () => {
                            await api.stopJob(selectedJob.run_id);
                            onRefreshJobs();
                            void loadBoard();
                          }}
                        >
                          <Square size={12} /> 停止任务
                        </button>
                      )}
                      {!selectedJob.running && (
                        <button
                          className="chip-btn"
                          style={{ color: '#fda4af' }}
                          title="删除该条任务记录及对应的日志文件"
                          onClick={async () => {
                            setJobActionMsg('');
                            try {
                              await api.deleteJob(selectedJob.run_id);
                              setJobActionMsg(`已删除任务 ${selectedJob.run_id.slice(0, 8)}`);
                              setSelectedRunId('');
                              onRefreshJobs();
                              void loadBoard();
                            } catch (err: any) {
                              setJobActionMsg(`删除失败：${err?.message || '请重启后端服务使新接口生效'}`);
                            }
                          }}
                        >
                          <Trash2 size={12} /> 删除记录
                        </button>
                      )}
                    </div>
                  </div>
                  {selectedJob.summary?.fatal_error && (
                    <div
                      style={{
                        marginBottom: 8,
                        padding: '6px 9px',
                        borderRadius: 6,
                        background: 'rgba(244, 63, 94, 0.14)',
                        border: '1px solid rgba(244, 63, 94, 0.35)',
                        color: '#fda4af',
                        fontSize: '0.74rem',
                        wordBreak: 'break-all',
                      }}
                    >
                      ❌ 异常退出：{String(selectedJob.summary.fatal_error)}
                    </div>
                  )}
                </>
              )}

              {waitingLogin && selectedJob?.running && (
                <div className="approval-card" style={{ marginBottom: 10 }}>
                  <div style={{ fontSize: '0.8rem', color: '#fcd34d', fontWeight: 600, marginBottom: 6 }}>
                    🔑 浏览器已弹出，请完成平台登录后点击下方按钮继续：
                  </div>
                  <button
                    className="btn btn-primary"
                    style={{ width: '100%', justifyContent: 'center' }}
                    onClick={async () => {
                      await api.confirmJobLogin(selectedJob.run_id);
                      setWaitingLogin(false);
                    }}
                  >
                    ✅ 我已完成浏览器登录，继续求解
                  </button>
                </div>
              )}

              {solverEvents.length > 0 && (
                <div style={{ marginBottom: 10 }}>
                  <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                    <span style={{ fontSize: '0.74rem', color: '#7dd3fc', fontWeight: 600 }}>
                      ⚡ UnifiedSolver 结构化进度（{solverEvents.filter((e) => e.event === 'tool_end').length} 步）
                    </span>
                    {(() => {
                      const lastU = [...solverEvents].reverse().find((e) => e.event === 'usage_update')?.data;
                      if (!lastU) return null;
                      return (
                        <span className="badge badge-cyan" style={{ fontSize: '0.68rem' }}>
                          Cache {lastU.cache_hit_pct ?? 0}% · ${Number(lastU.estimated_cost_usd || 0).toFixed(4)}
                        </span>
                      );
                    })()}
                  </div>
                  <div style={{ maxHeight: 150, overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: 4 }}>
                    {solverEvents
                      .filter((e) =>
                        ['tool_end', 'flag_confirmed', 'compacted', 'solver_finish', 'solver_alert', 'coordinator_guidance'].includes(
                          e.event,
                        ),
                      )
                      .slice(-14)
                      .map((ev, idx) => (
                        <div
                          key={idx}
                          style={{
                            padding: '5px 8px',
                            borderRadius: 6,
                            background:
                              ev.event === 'solver_alert'
                                ? 'rgba(245, 158, 11, 0.14)'
                                : ev.event === 'coordinator_guidance'
                                  ? 'rgba(56, 189, 248, 0.14)'
                                  : 'rgba(15, 23, 42, 0.7)',
                            border: `1px solid ${
                              ev.event === 'solver_alert'
                                ? 'rgba(245, 158, 11, 0.4)'
                                : ev.event === 'coordinator_guidance'
                                  ? 'rgba(56, 189, 248, 0.45)'
                                  : 'rgba(56, 189, 248, 0.16)'
                            }`,
                            fontSize: '0.73rem',
                          }}
                        >
                          <div className="row-flex" style={{ justifyContent: 'space-between', gap: 6 }}>
                            <strong
                              style={{
                                color:
                                  ev.event === 'flag_confirmed'
                                    ? '#4ade80'
                                    : ev.event === 'solver_alert'
                                      ? '#fcd34d'
                                      : ev.event === 'coordinator_guidance'
                                        ? '#7dd3fc'
                                        : '#e2e8f0',
                              }}
                            >
                              {ev.event === 'tool_end'
                                ? `#${ev.data?.step ?? '?'} ${ev.data?.name || 'tool'}`
                                : ev.event === 'flag_confirmed'
                                  ? `🏁 Flag 已确认: ${ev.data?.flag}`
                                  : ev.event === 'solver_alert'
                                    ? `⚠️ 卡点/跑偏预警 (step ${ev.data?.step ?? '?'})`
                                    : ev.event === 'coordinator_guidance'
                                      ? `🧭 收到实时纠偏指导 (${ev.data?.sender || 'coordinator'})`
                                      : ev.event === 'compacted'
                                        ? `🗜️ 上下文已压缩 (step ${ev.data?.step})`
                                        : `✅ 结束 (${ev.data?.status})`}
                            </strong>
                            <span style={{ color: '#64748b', fontSize: '0.68rem' }}>{ev.model}</span>
                          </div>
                          {(ev.data?.reason || ev.data?.message || ev.data?.preview) && (
                            <div style={{ color: '#cbd5e1', marginTop: 2, wordBreak: 'break-all' }}>
                              {String(ev.data?.reason || ev.data?.message || ev.data?.preview).slice(0, 180)}
                            </div>
                          )}
                        </div>
                      ))}
                  </div>
                </div>
              )}

              <div className="terminal-box" style={{ maxHeight: 340, marginBottom: 10 }}>
                {jobLogs.length === 0 ? '等待日志输出...' : jobLogs.join('\n')}
              </div>

              {selectedJob && selectedJob.running && (
                <div>
                  <div style={{ fontSize: '0.76rem', color: '#94a3b8', marginBottom: 4 }}>
                    {selectedJob.mode === 'single' || targetChallenge.trim() || targetAgent.trim()
                      ? '🧭 实时向运行中目标 Solver 注入纠偏指导（不杀进程，定向隔离防串扰）：'
                      : '实时向 Coordinator 注入 Operator 提示（或填写下方定向字段直达具体题目/模型）：'}
                  </div>
                  <div className="row-flex" style={{ gap: 6, marginBottom: 6, flexWrap: 'wrap' }}>
                    {selectedJob.mode !== 'single' && (
                      <input
                        className="input"
                        style={{ flex: 1, minWidth: 120, fontSize: '0.75rem', padding: '4px 7px' }}
                        value={targetChallenge}
                        onChange={(e) => setTargetChallenge(e.target.value)}
                        placeholder="定向题目名（可选）"
                      />
                    )}
                    <input
                      className="input"
                      list={`drawer-agent-opts-${selectedJob.run_id}`}
                      style={{ flex: 1, minWidth: 140, fontSize: '0.75rem', padding: '4px 7px' }}
                      value={targetAgent}
                      onChange={(e) => setTargetAgent(e.target.value)}
                      placeholder="定向模型/Agent（留空全部）"
                    />
                    <datalist id={`drawer-agent-opts-${selectedJob.run_id}`}>
                      {(() => {
                        const rawModels: string[] = selectedJob.models || [];
                        const counts: Record<string, number> = {};
                        for (const m of rawModels) counts[m] = (counts[m] || 0) + 1;
                        return rawModels.map((m, idx) => {
                          const aid = counts[m] > 1 ? `${m}#solver-${idx + 1}` : m;
                          return <option key={aid} value={aid} />;
                        });
                      })()}
                    </datalist>
                  </div>
                  <div className="row-flex" style={{ gap: 6 }}>
                    <input
                      className="input"
                      style={{ flex: 1, fontSize: '0.78rem', padding: '5px 8px' }}
                      value={coordMsg}
                      onChange={(e) => setCoordMsg(e.target.value)}
                      placeholder={
                        selectedJob.mode === 'single' || targetChallenge.trim() || targetAgent.trim()
                          ? '例如：别再扫目录了，重点测 /api/import 的 XXE 或查源码里的 admin_token...'
                          : '例如：优先尝试 Pwn 题目，先忽略 misc...'
                      }
                    />
                    <button
                      className="btn btn-primary"
                      style={{ padding: '5px 10px', fontSize: '0.76rem' }}
                      disabled={!coordMsg.trim()}
                      onClick={async () => {
                        try {
                          const scopeOpts = {
                            challenge: targetChallenge.trim(),
                            target_agent: targetAgent.trim(),
                          };
                          const isDirectSolverGuide =
                            selectedJob.mode === 'single' || Boolean(scopeOpts.challenge || scopeOpts.target_agent);
                          const r = isDirectSolverGuide
                            ? await api.guideJob(selectedJob.run_id, coordMsg.trim(), scopeOpts)
                            : await api.messageJob(selectedJob.run_id, coordMsg.trim());
                          const scopeLabel = [scopeOpts.challenge, scopeOpts.target_agent]
                            .filter(Boolean)
                            .join(' / ');
                          setCoordFeedback(
                            r.ok
                              ? isDirectSolverGuide
                                ? `✅ 已实时注入目标 Solver 下一步上下文${scopeLabel ? ` (${scopeLabel})` : ''}`
                                : '已投递给 Coordinator'
                              : r.message || '投递失败',
                          );
                          if (r.ok) setCoordMsg('');
                        } catch (err: any) {
                          setCoordFeedback(`发送失败: ${err?.message || String(err)}`);
                        }
                      }}
                    >
                      <Send size={12} /> 注入
                    </button>
                  </div>
                  {coordFeedback && (
                    <div style={{ fontSize: '0.74rem', color: '#7dd3fc', marginTop: 4 }}>{coordFeedback}</div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      )}

      {/* Tab 0.5: Structured Competition Task Board */}
      {tab === 'board' && (
        <div className="inspector-body">
          <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 10 }}>
            <span style={{ fontSize: '0.78rem', color: '#94a3b8' }}>
              会话级结构化作战看板（自动注入每轮上下文）
            </span>
            <button className="chip-btn" onClick={() => void loadBoard()} disabled={boardLoading}>
              {boardLoading ? '刷新中...' : '刷新'}
            </button>
          </div>
          {boardItems.length === 0 ? (
            <div style={{ fontSize: '0.82rem', color: '#64748b', textAlign: 'center', padding: 20 }}>
              当前对话暂无作战看板记录。Agent 调用 <code>update_task_board</code> 后会实时同步显示在此。
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {boardItems.map((b) => {
                const stCls =
                  b.status === 'solved'
                    ? 'badge-emerald'
                    : b.status === 'solving' || b.status === 'candidate'
                      ? 'badge-cyan'
                      : b.status === 'blocked'
                        ? 'badge-rose'
                        : 'badge-slate';
                return (
                  <div
                    key={b.challenge_name}
                    style={{
                      padding: '8px 10px',
                      borderRadius: 8,
                      background: 'rgba(15, 23, 42, 0.72)',
                      border: '1px solid rgba(148, 163, 184, 0.16)',
                      fontSize: '0.78rem',
                    }}
                  >
                    <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                      <div className="row-flex" style={{ gap: 6 }}>
                        <strong style={{ color: '#f1f5f9' }}>{b.challenge_name}</strong>
                        <span className="badge badge-slate">{b.category}</span>
                        <span className={`badge ${stCls}`}>{b.status}</span>
                        {b.submitted && <span className="badge badge-emerald">已提交</span>}
                      </div>
                      {threadId && (
                        <button
                          className="icon-btn"
                          title="从看板移除"
                          onClick={async () => {
                            const r = await api.deleteThreadBoard(threadId, b.challenge_name);
                            setBoardItems(r.items || []);
                          }}
                        >
                          <Trash2 size={12} />
                        </button>
                      )}
                    </div>
                    {b.endpoint && (
                      <div style={{ color: '#7dd3fc', fontSize: '0.73rem' }}>靶机: {b.endpoint}</div>
                    )}
                    {b.solver_run_id && (
                      <div className="row-flex" style={{ gap: 6, marginTop: 2, flexWrap: 'wrap' }}>
                        <button
                          className="chip-btn"
                          style={{ padding: '2px 7px', fontSize: '0.71rem', color: '#a5b4fc' }}
                          title="点击跳转到求解流查看此任务日志"
                          onClick={() => {
                            setSelectedRunId(b.solver_run_id);
                            setTab('jobs');
                          }}
                        >
                          ▶ Solver {String(b.solver_run_id).slice(0, 10)}
                        </button>
                        {(() => {
                          const linked = jobs.find((j) => j.run_id === b.solver_run_id);
                          const st = linked ? linked.status : b.solver_job_status;
                          const isRun = linked ? linked.running : b.solver_job_running;
                          if (!st) return null;
                          const cls = isRun
                            ? 'badge-emerald'
                            : st === 'failed'
                              ? 'badge-rose'
                              : 'badge-slate';
                          return <span className={`badge ${cls}`}>任务: {isRun ? 'running' : st}</span>;
                        })()}
                      </div>
                    )}
                    {b.solver_fatal_error && (
                      <div style={{ color: '#fda4af', fontSize: '0.72rem', marginTop: 2, wordBreak: 'break-all' }}>
                        ⚠️ {String(b.solver_fatal_error).slice(0, 140)}
                      </div>
                    )}
                    {b.candidate_flag && (
                      <div style={{ color: '#4ade80', fontSize: '0.74rem', wordBreak: 'break-all' }}>
                        🏁 {b.candidate_flag}
                      </div>
                    )}
                    {b.notes && (
                      <div style={{ color: '#94a3b8', fontSize: '0.73rem', marginTop: 3 }}>{b.notes}</div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* Tab 1: Tool Timeline */}
      {tab === 'timeline' && (
        <div className="inspector-body">
          <div className="row-flex" style={{ gap: 5, marginBottom: 10 }}>
            <button className={`chip-btn ${filter === 'all' ? 'active' : ''}`} onClick={() => setFilter('all')}>
              全部 ({stats.total})
            </button>
            <button className={`chip-btn ${filter === 'flag' ? 'active' : ''}`} onClick={() => setFilter('flag')}>
              🏁 含 Flag ({stats.flag})
            </button>
            <button className={`chip-btn ${filter === 'error' ? 'active' : ''}`} onClick={() => setFilter('error')}>
              ⚠️ 失败 ({stats.error})
            </button>
          </div>

          {filteredOps.length === 0 ? (
            <div style={{ fontSize: '0.82rem', color: '#64748b', padding: 12, textAlign: 'center' }}>
              当前暂无操作记录
            </div>
          ) : (
            <div className="inspector-list">
              {filteredOps.map((op, idx) => {
                const cls = classifyOp(op);
                const isOpen = expandedIds[op.call_id] ?? verboseDefault;
                const rev = REVIEW_BADGE[op.review_status || 'pending'];
                return (
                  <div key={`${op.call_id}_${idx}`} className={`op-item op-${cls}`}>
                    <button className="op-item-head" onClick={() => toggleExpand(op.call_id)}>
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div className="row-flex" style={{ gap: 5, marginBottom: 3 }}>
                          {cls === 'running' ? (
                            <Loader2 size={13} className="spin" color="#38bdf8" />
                          ) : cls === 'flag' ? (
                            <Flag size={13} color="#10b981" />
                          ) : cls === 'error' ? (
                            <XCircle size={13} color="#f43f5e" />
                          ) : (
                            <CheckCircle2 size={13} color="#38bdf8" />
                          )}
                          <strong style={{ fontSize: '0.8rem', color: '#f1f5f9' }}>{op.label || op.name}</strong>
                        </div>
                        <div style={{ fontSize: '0.75rem', color: '#94a3b8' }}>
                          {op.summary || (op.running ? '正在执行...' : op.name)}
                        </div>
                      </div>
                      <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 3 }}>
                        {op.review_status && op.review_status !== 'pending' && (
                          <span className={`badge ${rev.cls}`} style={{ fontSize: '0.66rem' }}>
                            {rev.label}
                          </span>
                        )}
                        <div className="row-flex" style={{ gap: 4 }}>
                          {typeof op.duration_ms === 'number' && !op.running && (
                            <span style={{ fontSize: '0.7rem', color: '#64748b' }}>{op.duration_ms}ms</span>
                          )}
                          {isOpen ? <ChevronDown size={13} color="#94a3b8" /> : <ChevronRight size={13} color="#94a3b8" />}
                        </div>
                      </div>
                    </button>
                    {isOpen && (
                      <div className="op-item-body">
                        <div className="op-sublabel">入参 ({op.name})：</div>
                        <pre className="code-block op-code" style={{ marginBottom: 6 }}>
                          {JSON.stringify(op.arguments || {}, null, 2)}
                        </pre>
                        {!op.running && (
                          <>
                            <div className="op-sublabel">返回数据：</div>
                            <pre className="code-block op-code">{JSON.stringify(op.result || {}, null, 2)}</pre>
                          </>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* Tab 2: Human Review */}
      {tab === 'review' && (
        <div className="inspector-body">
          <div style={{ fontSize: '0.78rem', color: '#94a3b8', marginBottom: 10 }}>
            逐条核验 Agent 操作结果与 Flag 线索并记录备注，审查完成后可一键交回 Agent 继续执行。
          </div>

          {reviewQueue.length === 0 ? (
            <div style={{ fontSize: '0.82rem', color: '#64748b', padding: 14, textAlign: 'center' }}>
              尚无已完成的可审查操作
            </div>
          ) : (
            <div className="inspector-list">
              {reviewQueue.map((op, idx) => {
                const cls = classifyOp(op);
                const rev = REVIEW_BADGE[op.review_status || 'pending'];
                return (
                  <div key={`${op.call_id}_rev_${idx}`} className={`op-item op-${cls}`} style={{ padding: 10 }}>
                    <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 6 }}>
                      <strong style={{ fontSize: '0.82rem' }}>{op.label || op.name}</strong>
                      <span className={`badge ${rev.cls}`}>{rev.label}</span>
                    </div>
                    <div style={{ fontSize: '0.77rem', color: '#cbd5e1', marginBottom: 6 }}>{op.summary}</div>
                    <input
                      className="input"
                      style={{ fontSize: '0.76rem', padding: '5px 8px', marginBottom: 8 }}
                      placeholder="可选：填写人工备注（例如：这个 Flag 已在平台验收）..."
                      value={noteDrafts[op.call_id] ?? op.review_note ?? ''}
                      onChange={(e) =>
                        setNoteDrafts((prev) => ({ ...prev, [op.call_id]: e.target.value }))
                      }
                    />
                    <div className="row-flex" style={{ gap: 6 }}>
                      <button
                        className="chip-btn"
                        style={{ borderColor: '#10b98188', color: '#6ee7b7' }}
                        onClick={() => applyReview(op, 'approved_flag')}
                      >
                        ✅ 确认有效
                      </button>
                      <button
                        className="chip-btn"
                        style={{ borderColor: '#f43f5e88', color: '#fda4af' }}
                        onClick={() => applyReview(op, 'marked_false_positive')}
                      >
                        ❌ 误判/无效
                      </button>
                      <button className="chip-btn" onClick={() => applyReview(op, 'dismissed')}>
                        忽略
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {reviewQueue.length > 0 && (
            <div style={{ marginTop: 12, paddingTop: 10, borderTop: '1px solid #26334d' }}>
              <button
                className="btn btn-primary"
                style={{ width: '100%', justifyContent: 'center' }}
                onClick={handleContinueWithReviews}
              >
                <Send size={14} /> 让 Agent 按我的审查意见继续
              </button>
            </div>
          )}
        </div>
      )}

      {/* Tab 3: Export */}
      {tab === 'export' && (
        <div className="inspector-body">
          <div className="grid-2" style={{ gap: 8, marginBottom: 14 }}>
            <div className="kpi">
              <div className="kpi-label">累计操作数</div>
              <div className="kpi-val">{stats.total}</div>
            </div>
            <div className="kpi">
              <div className="kpi-label">含 Flag 信号</div>
              <div className="kpi-val" style={{ color: '#6ee7b7' }}>{stats.flag}</div>
            </div>
            <div className="kpi">
              <div className="kpi-label">失败 / 阻塞</div>
              <div className="kpi-val" style={{ color: '#fda4af' }}>{stats.error}</div>
            </div>
            <div className="kpi">
              <div className="kpi-label">已人工审查</div>
              <div className="kpi-val" style={{ color: '#7dd3fc' }}>{stats.reviewed}</div>
            </div>
          </div>

          <button
            className="btn btn-primary"
            style={{ width: '100%', justifyContent: 'center', marginBottom: 12 }}
            disabled={!threadId || exporting}
            onClick={handleExportMd}
          >
            <Download size={15} /> {exporting ? '正在生成...' : '导出完整 Markdown 作战报告 (.md)'}
          </button>

          <div style={{ fontSize: '0.78rem', color: '#94a3b8', lineHeight: 1.6 }}>
            导出文件包含本会话全部多轮对话、Agent 调用 `ctf-agent` 各工具的耗时与摘要，以及你标记的人工审查意见。
          </div>
        </div>
      )}
    </aside>
  );
}
