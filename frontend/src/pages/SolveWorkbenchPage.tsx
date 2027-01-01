import { useEffect, useState } from 'react';
import { ChevronDown, ChevronRight, KeyRound, Play, Radio, RefreshCw, Send, Square, Terminal } from 'lucide-react';
import { api, buildAuthedUrl } from '../api';
import { AgentProfile, ChallengeSummary, SolveJob } from '../types';

interface Props {
  agents: AgentProfile[];
  challenges: ChallengeSummary[];
  jobs: SolveJob[];
  historicalRuns: any[];
  recentTraces: any[];
  availableModels: string[];
  settings: any;
  initialRunId: string | null;
  onRefresh: () => void;
}

export function SolveWorkbenchPage({
  agents,
  challenges,
  jobs,
  historicalRuns,
  recentTraces,
  availableModels,
  settings,
  initialRunId,
  onRefresh,
}: Props) {
  const [mode, setMode] = useState<'single' | 'coordinator'>('single');
  const [challenge, setChallenge] = useState(challenges[0]?.rel_path || challenges[0]?.dir_name || '');
  const [platform, setPlatform] = useState<'local' | 'ctfd' | 'auto'>(settings?.default_platform || 'local');
  const [platformUrl, setPlatformUrl] = useState('');
  const [coordinator, setCoordinator] = useState<string>(settings?.default_coordinator || 'ctco');
  const [modelsText, setModelsText] = useState(
    (settings?.default_models || availableModels.slice(0, 2)).join(', '),
  );
  const [hypothesesText, setHypothesesText] = useState('');
  const [typesText, setTypesText] = useState('');
  const [needLogin, setNeedLogin] = useState(false);
  const [allowSubmit, setAllowSubmit] = useState(false);

  // Advanced CLI-replacement flags
  const [showAdv, setShowAdv] = useState(false);
  const [resumeRun, setResumeRun] = useState('');
  const [coordModel, setCoordModel] = useState('');
  const [writeupModel, setWriteupModel] = useState('');
  const [maxChallenges, setMaxChallenges] = useState(settings?.default_max_challenges || 4);
  const [maxPreps, setMaxPreps] = useState(4);
  const [fullAccess, setFullAccess] = useState(false);
  const [verbose, setVerbose] = useState(false);

  const [launching, setLaunching] = useState(false);
  const [launchErr, setLaunchErr] = useState('');

  const [selectedRunId, setSelectedRunId] = useState<string>(initialRunId || '');
  const [liveLogs, setLiveLogs] = useState<string[]>([]);
  const [waitingLogin, setWaitingLogin] = useState(false);
  const [opMsg, setOpMsg] = useState('');
  const [targetChallenge, setTargetChallenge] = useState('');
  const [targetAgent, setTargetAgent] = useState('');
  const [opFeedback, setOpFeedback] = useState('');

  useEffect(() => {
    if (initialRunId) setSelectedRunId(initialRunId);
  }, [initialRunId]);

  useEffect(() => {
    if (!challenge && challenges.length > 0) setChallenge(challenges[0].rel_path || challenges[0].dir_name);
  }, [challenges, challenge]);

  useEffect(() => {
    if (!selectedRunId && jobs.length > 0) setSelectedRunId(jobs[0].run_id);
  }, [jobs, selectedRunId]);

  useEffect(() => {
    if (!selectedRunId) return;
    setLiveLogs([]);
    setWaitingLogin(false);
    setTargetChallenge('');
    setTargetAgent('');
    const es = new EventSource(buildAuthedUrl(`/api/jobs/${encodeURIComponent(selectedRunId)}/events`));
    es.addEventListener('job_snapshot', (ev: MessageEvent) => {
      try {
        const d = JSON.parse(ev.data);
        setWaitingLogin(Boolean(d.waiting_for_login));
      } catch {
        // ignore
      }
    });
    es.addEventListener('login_required', () => setWaitingLogin(true));
    es.addEventListener('log', (ev: MessageEvent) => {
      try {
        const d = JSON.parse(ev.data);
        if (d.line !== undefined) {
          setLiveLogs((prev) => [...prev.slice(-800), String(d.line)]);
        }
      } catch {
        // ignore
      }
    });
    es.addEventListener('job_finished', () => {
      setWaitingLogin(false);
      onRefresh();
      es.close();
    });
    es.onerror = () => es.close();
    return () => es.close();
  }, [selectedRunId]);

  const handleLaunch = async () => {
    setLaunching(true);
    setLaunchErr('');
    try {
      const models = modelsText
        .split(/[,\n]/)
        .map((s: string) => s.trim())
        .filter(Boolean);
      const challenge_types = typesText
        .split(/[,\s]/)
        .map((s: string) => s.trim())
        .filter(Boolean);
      const initial_hypotheses = hypothesesText
        .split(/\r?\n/)
        .map((s: string) => s.trim())
        .filter(Boolean);
      const res = await api.startJob({
        mode,
        challenge: mode === 'single' ? challenge : '',
        platform,
        platform_url: platformUrl.trim(),
        coordinator,
        coordinator_model: coordModel.trim(),
        coordinator_full_access: mode === 'coordinator' ? fullAccess : null,
        writeup_model: writeupModel.trim(),
        models,
        initial_hypotheses: mode === 'single' ? initial_hypotheses : [],
        challenge_types,
        max_challenges: Number(maxChallenges) || 4,
        max_preparations: Number(maxPreps) || 4,
        resume_run: mode === 'coordinator' ? resumeRun.trim() : '',
        login: (mode === 'coordinator' || allowSubmit) && platform === 'auto' ? needLogin : false,
        allow_submit: allowSubmit,
        verbose,
      });
      onRefresh();
      setSelectedRunId(res.run_id);
    } catch (err: any) {
      setLaunchErr(err.message || String(err));
    } finally {
      setLaunching(false);
    }
  };

  const selectedJob = jobs.find((j) => j.run_id === selectedRunId) || null;

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>求解任务编排与实时监控台</h1>
          <p>完整覆盖所有求解参数、历史运行断点续跑、浏览器登录确认与 Coordinator 实时指令注入</p>
        </div>
        <button className="btn" onClick={onRefresh}>
          <RefreshCw size={14} /> 刷新状态
        </button>
      </div>

      {/* Launch Wizard */}
      <div className="card">
        <div className="card-title">
          <Play size={16} color="#38bdf8" /> 启动新求解任务（自动注入 UI 配置的模型密钥与预算）
        </div>
        <div className="row-flex" style={{ marginBottom: 12 }}>
          <button
            className={`btn ${mode === 'single' ? 'btn-primary' : ''}`}
            onClick={() => setMode('single')}
          >
            单题 Swarm 求解
          </button>
          <button
            className={`btn ${mode === 'coordinator' ? 'btn-primary' : ''}`}
            onClick={() => setMode('coordinator')}
          >
            全自动 Coordinator 协调者模式（整场靶场）
          </button>
        </div>

        <div className="grid-3" style={{ marginBottom: 12 }}>
          {mode === 'single' ? (
            <>
              <div>
                <label className="field-label">目标题目</label>
                <select className="select" value={challenge} onChange={(e) => setChallenge(e.target.value)}>
                  {challenges.map((c) => {
                    const val = c.rel_path || c.dir_name;
                    return (
                      <option key={val} value={val}>
                        [{c.category}] {c.name} ({c.state})
                      </option>
                    );
                  })}
                </select>
              </div>
              {allowSubmit && (
                <>
                  <div>
                    <label className="field-label">提交平台模式</label>
                    <select className="select" value={platform} onChange={(e) => setPlatform(e.target.value as any)}>
                      <option value="auto">auto (Playwright 浏览器自动提交)</option>
                      <option value="local">local (仅本地复验不连平台)</option>
                    </select>
                  </div>
                  <div>
                    <label className="field-label">靶场 / 平台 URL</label>
                    <input
                      className="input"
                      value={platformUrl}
                      onChange={(e) => setPlatformUrl(e.target.value)}
                      placeholder="https://ctf.example.com"
                    />
                  </div>
                </>
              )}
            </>
          ) : (
            <>
              <div>
                <label className="field-label">平台模式</label>
                <select className="select" value={platform} onChange={(e) => setPlatform(e.target.value as any)}>
                  <option value="local">local (本地 challenges/ 题库)</option>
                  <option value="auto">auto (Playwright 浏览器自动适配任意靶场)</option>
                  <option value="ctfd">ctfd (CTFd API)</option>
                </select>
              </div>
              <div>
                <label className="field-label">Coordinator 协调器（内置 & 自定义）</label>
                <select className="select" value={coordinator} onChange={(e) => setCoordinator(e.target.value)}>
                  {agents
                    .filter((a) => a.can_coordinate)
                    .map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.id} · {a.name} [{a.engine}]
                      </option>
                    ))}
                </select>
              </div>
              <div>
                <label className="field-label">靶场 / 平台 URL</label>
                <input
                  className="input"
                  value={platformUrl}
                  onChange={(e) => setPlatformUrl(e.target.value)}
                  placeholder="https://ctf.example.com"
                />
              </div>
            </>
          )}

          <div>
            <label className="field-label">求解模型列表（逗号分隔）</label>
            <input
              className="input"
              value={modelsText}
              onChange={(e) => setModelsText(e.target.value)}
              placeholder="deepseek/deepseek-chat, codex/gpt-5.4"
            />
          </div>
          <div>
            <label className="field-label">优先题型过滤（可选，逗号分隔）</label>
            <input
              className="input"
              value={typesText}
              onChange={(e) => setTypesText(e.target.value)}
              placeholder="pwn, reverse, web"
            />
          </div>
          {mode === 'single' && (
            <div style={{ gridColumn: '1 / -1' }}>
              <label className="field-label">
                Swarm Race 第 0 步正交假设分流（可选，每行一条，按顺序分配给上方各并发模型实例）
              </label>
              <textarea
                className="textarea"
                rows={2}
                value={hypothesesText}
                onChange={(e) => setHypothesesText(e.target.value)}
                placeholder={"第 1 行分配给实例 #1：如重点审计 /api/import 反序列化与 XXE...\n第 2 行分配给实例 #2：如重点排查 JWT 密钥伪造与鉴权绕过..."}
              />
            </div>
          )}
        </div>

        {/* Collapsible Advanced Options */}
        <div style={{ marginBottom: 12 }}>
          <button
            className="chip-btn"
            onClick={() => setShowAdv((v) => !v)}
          >
            {showAdv ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
            高级运行参数（断点续跑 / 并发数 / 题解模型 / 详细日志）
          </button>
          {showAdv && (
            <div className="grid-3" style={{ marginTop: 10 }}>
              {mode === 'coordinator' && (
                <div>
                  <label className="field-label">断点恢复历史运行 (Resume Run)</label>
                  <select className="select" value={resumeRun} onChange={(e) => setResumeRun(e.target.value)}>
                    <option value="">新建全新运行</option>
                    {historicalRuns.map((r) => (
                      <option key={r.run_id} value={r.run_id}>
                        {r.run_id.slice(0, 12)} ({r.platform} · {r.solved_count}/{r.challenge_count})
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <div>
                <label className="field-label">Coordinator 模型覆盖（可选）</label>
                <input
                  className="input"
                  value={coordModel}
                  onChange={(e) => setCoordModel(e.target.value)}
                  placeholder="默认 claude-opus-4-6"
                />
              </div>
              <div>
                <label className="field-label">中文题解模型覆盖（可选）</label>
                <input
                  className="input"
                  value={writeupModel}
                  onChange={(e) => setWriteupModel(e.target.value)}
                  placeholder="留空复用解题模型"
                />
              </div>
              <div>
                <label className="field-label">最大并发解题数</label>
                <input
                  className="input"
                  type="number"
                  min={1}
                  value={maxChallenges}
                  onChange={(e) => setMaxChallenges(Number(e.target.value))}
                />
              </div>
              <div>
                <label className="field-label">题包并发准备数</label>
                <input
                  className="input"
                  type="number"
                  min={1}
                  value={maxPreps}
                  onChange={(e) => setMaxPreps(Number(e.target.value))}
                />
              </div>
              <div className="row-flex" style={{ paddingTop: 22, gap: 14 }}>
                <label className="row-flex" style={{ gap: 5, fontSize: '0.82rem', cursor: 'pointer' }}>
                  <input type="checkbox" checked={verbose} onChange={(e) => setVerbose(e.target.checked)} />
                  详细调试日志 (-v)
                </label>
                {mode === 'coordinator' && (
                  <label className="row-flex" style={{ gap: 5, fontSize: '0.82rem', cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={fullAccess}
                      onChange={(e) => setFullAccess(e.target.checked)}
                    />
                    Coordinator 全权限
                  </label>
                )}
              </div>
            </div>
          )}
        </div>

        <div className="row-flex" style={{ justifyContent: 'space-between' }}>
          <div className="row-flex" style={{ gap: 14 }}>
            {(mode === 'coordinator' || allowSubmit) && platform === 'auto' && (
              <label className="row-flex" style={{ gap: 6, fontSize: '0.84rem', cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={needLogin}
                  onChange={(e) => setNeedLogin(e.target.checked)}
                />
                首次浏览器登录弹窗（登录完可在下方一键点继续）
              </label>
            )}
            <label className="row-flex" style={{ gap: 6, fontSize: '0.84rem', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={allowSubmit}
                onChange={(e) => {
                  const checked = e.target.checked;
                  setAllowSubmit(checked);
                  if (checked && mode === 'single' && platform === 'local') {
                    setPlatform('auto');
                  }
                }}
              />
              允许向比赛平台自动提交 Flag（默认仅本地演练复验）
            </label>
          </div>
          <button className="btn btn-primary" disabled={launching} onClick={handleLaunch}>
            <Play size={14} /> {launching ? '启动中...' : '立即启动求解'}
          </button>
        </div>
        {launchErr && <div style={{ color: '#fda4af', fontSize: '0.82rem', marginTop: 8 }}>{launchErr}</div>}
      </div>

      {/* Live Jobs Split View */}
      <div className="split-pane" style={{ marginBottom: 16 }}>
        <div className="card" style={{ padding: 12 }}>
          <div className="card-title">
            <Radio size={15} color="#38bdf8" /> 任务队列 ({jobs.length})
          </div>
          {jobs.length === 0 ? (
            <div style={{ color: '#64748b', fontSize: '0.84rem', padding: 12 }}>暂无任务记录</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              {jobs.map((j) => (
                <button
                  key={j.run_id}
                  className={`list-item-btn ${selectedRunId === j.run_id ? 'active' : ''}`}
                  onClick={() => setSelectedRunId(j.run_id)}
                >
                  <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 3 }}>
                    <strong style={{ fontSize: '0.84rem' }}>{j.challenge || j.platform}</strong>
                    <span
                      className={`badge ${
                        j.running
                          ? 'badge-emerald'
                          : j.status === 'completed'
                            ? 'badge-cyan'
                            : j.status === 'failed'
                              ? 'badge-rose'
                              : 'badge-slate'
                      }`}
                    >
                      {j.status}
                    </span>
                  </div>
                  <div style={{ fontSize: '0.75rem', color: '#94a3b8' }}>
                    {j.mode} · <code>{j.run_id}</code>
                  </div>
                </button>
              ))}
            </div>
          )}
        </div>

        <div className="card">
          <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 10 }}>
            <div className="card-title" style={{ margin: 0 }}>
              <Terminal size={16} color="#38bdf8" /> 实时终端日志流
              {selectedJob && <code style={{ fontSize: '0.78rem', color: '#94a3b8' }}>{selectedJob.run_id}</code>}
            </div>
            {selectedJob?.running && (
              <button
                className="btn btn-danger"
                onClick={async () => {
                  try {
                    const r = await api.stopJob(selectedJob.run_id);
                    setOpFeedback(r.ok ? '已发送停止信号' : r.message || '停止失败');
                    onRefresh();
                  } catch (err: any) {
                    setOpFeedback(`停止失败: ${err?.message || String(err)}`);
                  }
                }}
              >
                <Square size={14} /> 停止运行
              </button>
            )}
          </div>

          {waitingLogin && selectedJob?.running && (
            <div className="approval-card" style={{ marginBottom: 12 }}>
              <div className="approval-card-title">
                <KeyRound size={16} color="#f59e0b" />
                <span>Playwright 浏览器已打开，等待你完成一次手动登录</span>
              </div>
              <div style={{ fontSize: '0.82rem', color: '#e2e8f0', marginBottom: 8 }}>
                在弹出的 Chrome/Edge 窗口中登录比赛靶场后，点击下方按钮立即继续自动抓题与求解（会话会自动持久保存）。
              </div>
              <button
                className="btn btn-primary"
                onClick={async () => {
                  try {
                    await api.confirmJobLogin(selectedJob.run_id);
                    setWaitingLogin(false);
                    setOpFeedback('已通知求解器登录完成，正在继续执行...');
                  } catch (err: any) {
                    setOpFeedback(`确认登录失败: ${err?.message || String(err)}`);
                  }
                }}
              >
                ✅ 我已完成浏览器登录，继续求解
              </button>
            </div>
          )}

          <div className="terminal-box" style={{ marginBottom: 12 }}>
            {liveLogs.length === 0 ? '选择任务后实时展示输出日志...' : liveLogs.join('\n')}
          </div>

          {selectedJob && selectedJob.running && (
            <div>
              <div className="row-flex" style={{ gap: 8, marginBottom: 6, flexWrap: 'wrap' }}>
                {selectedJob.mode !== 'single' && (
                  <input
                    className="input"
                    style={{ width: 210, fontSize: '0.8rem', padding: '5px 8px' }}
                    value={targetChallenge}
                    onChange={(e) => setTargetChallenge(e.target.value)}
                    placeholder="定向题目名（留空发给总协调器）"
                  />
                )}
                <input
                  className="input"
                  list={`solver-agent-opts-${selectedJob.run_id}`}
                  style={{ width: 240, fontSize: '0.8rem', padding: '5px 8px' }}
                  value={targetAgent}
                  onChange={(e) => setTargetAgent(e.target.value)}
                  placeholder="定向子代理/模型（留空广播全部）"
                />
                <datalist id={`solver-agent-opts-${selectedJob.run_id}`}>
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
              <div className="row-flex" style={{ gap: 8 }}>
                <input
                  className="input"
                  style={{ flex: 1 }}
                  value={opMsg}
                  onChange={(e) => setOpMsg(e.target.value)}
                  placeholder={
                    selectedJob.mode === 'single' || targetChallenge.trim() || targetAgent.trim()
                      ? '向运行中的目标 Solver 实时注入纠偏指导（不杀进程，不串扰其他并发分支）...'
                      : '向运行中的 Coordinator 实时注入 Operator 指令（例如：请优先攻克某题 / 跳过某题）...'
                  }
                />
                <button
                  className="btn btn-primary"
                  disabled={!opMsg.trim()}
                  onClick={async () => {
                    try {
                      const scopeOpts = {
                        challenge: targetChallenge.trim(),
                        target_agent: targetAgent.trim(),
                      };
                      const isDirectSolverGuide =
                        selectedJob.mode === 'single' || Boolean(scopeOpts.challenge || scopeOpts.target_agent);
                      const r = isDirectSolverGuide
                        ? await api.guideJob(selectedJob.run_id, opMsg.trim(), scopeOpts)
                        : await api.messageJob(selectedJob.run_id, opMsg.trim());
                      const scopeLabel = [scopeOpts.challenge, scopeOpts.target_agent].filter(Boolean).join(' / ');
                      setOpFeedback(
                        r.ok
                          ? isDirectSolverGuide
                            ? `✅ 已实时注入 Solver 下一步上下文${scopeLabel ? ` (${scopeLabel})` : ''}`
                            : '已成功投递至 Coordinator 收件箱'
                          : r.message || '投递失败',
                      );
                      if (r.ok) setOpMsg('');
                    } catch (err: any) {
                      setOpFeedback(`发送失败: ${err?.message || String(err)}`);
                    }
                  }}
                >
                  <Send size={14} />{' '}
                  {selectedJob.mode === 'single' || targetChallenge.trim() || targetAgent.trim()
                    ? '注入指导'
                    : '发送指令'}
                </button>
              </div>
            </div>
          )}
          {opFeedback && <div style={{ fontSize: '0.8rem', color: '#7dd3fc', marginTop: 6 }}>{opFeedback}</div>}
        </div>
      </div>

      {/* Historical State Runs & Recent Traces */}
      <div className="grid-2">
        <div className="card">
          <div className="card-title">历史平台运行记录（支持一键断点恢复）</div>
          <table className="table">
            <thead>
              <tr>
                <th>Run ID</th>
                <th>平台</th>
                <th>进度</th>
                <th>状态</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {historicalRuns.length === 0 ? (
                <tr><td colSpan={5} style={{ color: '#64748b' }}>暂无持久化平台运行记录</td></tr>
              ) : (
                historicalRuns.map((r) => (
                  <tr key={r.run_id}>
                    <td><code>{r.run_id.slice(0, 12)}</code></td>
                    <td>{r.platform || 'local'}</td>
                    <td>{r.solved_count}/{r.challenge_count}</td>
                    <td><span className="badge badge-slate">{r.status}</span></td>
                    <td>
                      <button
                        className="chip-btn"
                        onClick={() => {
                          setMode('coordinator');
                          setResumeRun(r.run_id);
                          setShowAdv(true);
                        }}
                      >
                        载入续跑
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="card">
          <div className="card-title">最近 Solver / Coordinator Trace 日志（logs/）</div>
          <table className="table">
            <thead>
              <tr>
                <th>文件</th>
                <th>题目 / 模型</th>
                <th>状态 / Flag</th>
                <th>事件数</th>
              </tr>
            </thead>
            <tbody>
              {recentTraces.length === 0 ? (
                <tr><td colSpan={4} style={{ color: '#64748b' }}>logs/ 目录暂无 trace 日志</td></tr>
              ) : (
                recentTraces.slice(0, 10).map((t) => (
                  <tr key={t.file}>
                    <td style={{ fontSize: '0.76rem' }}><code>{t.file}</code></td>
                    <td style={{ fontSize: '0.78rem' }}>{t.challenge || t.kind} {t.model ? `· ${t.model}` : ''}</td>
                    <td style={{ fontSize: '0.78rem' }}>
                      {t.status && <span className="badge badge-cyan">{t.status}</span>}{' '}
                      {t.flag && <code style={{ color: '#6ee7b7' }}>{String(t.flag).slice(0, 28)}</code>}
                    </td>
                    <td>{t.events}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
