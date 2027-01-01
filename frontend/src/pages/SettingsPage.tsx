import { useEffect, useState } from 'react';
import {
  Brain,
  CheckCircle2,
  Container,
  Database,
  KeyRound,
  Plus,
  RotateCcw,
  Save,
  Shield,
  SlidersHorizontal,
  Trash2,
  Users,
} from 'lucide-react';
import { api } from '../api';

import { AgentProfile } from '../types';

interface Props {
  settings: any;
  brainConfig: any;
  agents: AgentProfile[];
  availableModels: string[];
  initialSubTab?: string;
  onPatchSettings: (patch: Record<string, any>) => Promise<void>;
  onResetSettings: () => Promise<void>;
  onOpenBrainModal: () => void;
}

type SettingsTab = 'credentials' | 'sandbox_budget' | 'reasoning' | 'mode' | 'solver' | 'memory' | 'harness';

const EFFORT_ITEMS = [
  { id: 'off', label: 'Off', sub: '极速直答' },
  { id: 'low', label: 'Low', sub: '轻度推理' },
  { id: 'medium', label: 'Medium', sub: '均衡默认' },
  { id: 'high', label: 'High', sub: '深度研判' },
  { id: 'max', label: 'Max', sub: '极限闭环' },
];

const SECRET_ROWS: Array<{ key: string; label: string; placeholder: string }> = [
  { key: 'deepseek_api_key', label: 'DeepSeek API Key', placeholder: 'sk-...' },
  { key: 'openai_api_key', label: 'OpenAI API Key', placeholder: 'sk-...' },
  { key: 'anthropic_api_key', label: 'Anthropic Claude API Key', placeholder: 'sk-ant-...' },
  { key: 'gemini_api_key', label: 'Google Gemini API Key', placeholder: 'AIza...' },
  { key: 'api_key', label: '通用 OpenAI 兼容 API Key', placeholder: '中转 / 自建接口 Key' },
  { key: 'ctfd_token', label: 'CTFd API Token', placeholder: 'ctfd_...' },
  { key: 'ctfd_pass', label: 'CTFd 登录密码（无 Token 时使用）', placeholder: '••••' },
];

export function SettingsPage({
  settings,
  brainConfig,
  agents,
  initialSubTab,
  onPatchSettings,
  onResetSettings,
  onOpenBrainModal,
}: Props) {
  const [sub, setSub] = useState<SettingsTab>((initialSubTab as SettingsTab) || 'credentials');
  const [savedToast, setSavedToast] = useState('');
  const [memories, setMemories] = useState<any[]>([]);
  const [memInput, setMemInput] = useState('');
  const [memCat, setMemCat] = useState('strategy');
  const [customInstrDraft, setCustomInstrDraft] = useState('');
  const [modelsDraft, setModelsDraft] = useState('');
  const [mcpDraft, setMcpDraft] = useState('');
  const [stepDraft, setStepDraft] = useState({
    max_steps_standard: 200,
    max_steps_subagent: 40,
    auto_compact_threshold_pct: 72,
    auto_escalate_stall_steps: 30,
    auto_escalate_stall_seconds: 240,
  });

  // UI-managed Solver Env Config (replaces .env)
  const [envCfg, setEnvCfg] = useState<any>(null);
  const [secretInputs, setSecretInputs] = useState<Record<string, string>>({});
  const [envForm, setEnvForm] = useState<Record<string, any>>({});
  const [newEnvKey, setNewEnvKey] = useState('');
  const [newEnvVal, setNewEnvVal] = useState('');
  const [envError, setEnvError] = useState('');
  const [settingsError, setSettingsError] = useState('');

  const loadMems = () => api.listMemories().then(setMemories).catch(() => {});
  const loadEnvCfg = () =>
    api
      .getEnvConfig()
      .then((r) => {
        setEnvCfg(r.config);
        setEnvForm(r.config || {});
      })
      .catch(() => {});

  useEffect(() => {
    if (initialSubTab) setSub(initialSubTab as SettingsTab);
  }, [initialSubTab]);

  useEffect(() => {
    loadMems();
    loadEnvCfg();
  }, []);

  useEffect(() => {
    if (settings) {
      setCustomInstrDraft(settings.custom_instructions || '');
      setModelsDraft((settings.default_models || []).join(', '));
      setMcpDraft(settings.default_solver_mcp_config || '');
      setStepDraft({
        max_steps_standard: settings.max_steps_standard ?? 200,
        max_steps_subagent: settings.max_steps_subagent ?? 40,
        auto_compact_threshold_pct: settings.auto_compact_threshold_pct ?? 72,
        auto_escalate_stall_steps: settings.auto_escalate_stall_steps ?? 30,
        auto_escalate_stall_seconds: settings.auto_escalate_stall_seconds ?? 240,
      });
    }
  }, [
    settings?.custom_instructions,
    settings?.default_models,
    settings?.default_solver_mcp_config,
    settings?.max_steps_standard,
    settings?.max_steps_subagent,
    settings?.auto_compact_threshold_pct,
    settings?.auto_escalate_stall_steps,
    settings?.auto_escalate_stall_seconds,
  ]);

  if (!settings) return <div className="card">正在加载系统设置...</div>;

  const showToast = (msg: string) => {
    setSavedToast(msg);
    setTimeout(() => setSavedToast(''), 2200);
  };

  const patch = async (p: Record<string, any>) => {
    setSettingsError('');
    try {
      await onPatchSettings(p);
      showToast('已保存并实时生效');
    } catch (err: any) {
      setSettingsError(err?.message || String(err));
    }
  };

  const saveEnvPatch = async (extra: Record<string, any> = {}): Promise<boolean> => {
    setEnvError('');
    const payload: Record<string, any> = { ...envForm, ...extra };
    delete payload.secrets;
    delete payload.custom_env_vars;
    for (const [k, v] of Object.entries(secretInputs)) {
      if (v.trim()) payload[k] = v.trim();
    }
    try {
      const res = await api.updateEnvConfig(payload);
      setEnvCfg(res.config);
      setEnvForm(res.config);
      setSecretInputs({});
      showToast('已保存并自动注入所有后续 Shell 与求解进程（无需编辑 .env）');
      return true;
    } catch (err: any) {
      setEnvError(err?.message || String(err));
      return false;
    }
  };

  const nav: Array<{ id: SettingsTab; label: string; icon: any }> = [
    { id: 'credentials', label: '模型凭据与平台（免 .env）', icon: KeyRound },
    { id: 'sandbox_budget', label: '沙箱 · 预算 · 并发', icon: Container },
    { id: 'reasoning', label: '大脑与思考深度', icon: Brain },
    { id: 'mode', label: '协作模式 · 自动升级', icon: Users },
    { id: 'solver', label: '默认求解与审批闸门', icon: Shield },
    { id: 'memory', label: '长期作战记忆库', icon: Database },
    { id: 'harness', label: '全局指令与偏好', icon: SlidersHorizontal },
  ];

  const secretsStatus = envCfg?.secrets || {};

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>全量控制中心（100% UI 配置 · 告别 .env 与 CLI）</h1>
          <p>所有模型密钥、平台地址、Docker 沙箱、美元预算、并发与 Agent 策略统一在此维护，自动透传给求解引擎</p>
        </div>
        <div className="row-flex">
          {savedToast && (
            <span className="badge badge-emerald">
              <CheckCircle2 size={13} /> {savedToast}
            </span>
          )}
          <button
            className="btn"
            onClick={async () => {
              await onResetSettings();
              showToast('已恢复默认推荐配置');
            }}
          >
            <RotateCcw size={14} /> 恢复 Agent 默认
          </button>
        </div>
      </div>

      <div className="settings-layout">
        <div className="settings-nav">
          {nav.map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                className={`nav-btn ${sub === item.id ? 'active' : ''}`}
                onClick={() => setSub(item.id)}
              >
                <Icon size={16} /> {item.label}
              </button>
            );
          })}
        </div>

        <div>
          {/* 1. Credentials & Platform (replaces .env) */}
          {sub === 'credentials' && envCfg && (
            <div className="card">
              <div className="card-title">
                <KeyRound size={17} color="#38bdf8" /> 求解模型密钥与平台凭据（替代 .env）
              </div>
              <div className="setting-banner" style={{ marginBottom: 14 }}>
                <div>
                  <strong>自动继承指挥官大脑凭据到 ctf-solve</strong>
                  <div className="setting-desc">
                    开启后，你在「配置大脑模型」中填写的 API Key / Base URL 会自动同步注入底层求解子进程
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(envForm.inherit_brain_credentials)}
                  onChange={(e) => saveEnvPatch({ inherit_brain_credentials: e.target.checked })}
                />
              </div>

              <div className="grid-2" style={{ marginBottom: 14 }}>
                {SECRET_ROWS.map((item) => {
                  const st = secretsStatus[item.key] || { configured: false, masked: '', source: 'none' };
                  return (
                    <div key={item.key}>
                      <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                        <label className="field-label" style={{ margin: 0 }}>{item.label}</label>
                        <span
                          className={`badge ${
                            st.source === 'ui'
                              ? 'badge-emerald'
                              : st.source === 'env'
                                ? 'badge-cyan'
                                : 'badge-slate'
                          }`}
                          style={{ fontSize: '0.67rem' }}
                        >
                          {st.source === 'ui'
                            ? `UI: ${st.masked}`
                            : st.source === 'env'
                              ? `.env: ${st.masked}`
                              : '未配置'}
                        </span>
                      </div>
                      <div className="row-flex" style={{ gap: 6 }}>
                        <input
                          className="input"
                          style={{ flex: 1 }}
                          type="password"
                          value={secretInputs[item.key] || ''}
                          onChange={(e) =>
                            setSecretInputs((prev) => ({ ...prev, [item.key]: e.target.value }))
                          }
                          placeholder={st.configured ? '留空保持不变，或输入新值覆盖' : item.placeholder}
                        />
                        {st.source === 'ui' && (
                          <button
                            className="icon-btn"
                            title="清除 UI 保存的密钥"
                            onClick={() => saveEnvPatch({ [`clear_${item.key}`]: true })}
                          >
                            <Trash2 size={14} />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>

              <div className="grid-3" style={{ marginBottom: 14 }}>
                <div>
                  <label className="field-label">通用 Base URL（OpenAI 兼容中转）</label>
                  <input
                    className="input"
                    value={envForm.base_url || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, base_url: e.target.value }))}
                    placeholder="https://api.deepseek.com/v1"
                  />
                </div>
                <div>
                  <label className="field-label">通用默认 Model Name</label>
                  <input
                    className="input"
                    value={envForm.model_name || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, model_name: e.target.value }))}
                    placeholder="deepseek/deepseek-chat"
                  />
                </div>
                <div>
                  <label className="field-label">DeepSeek Base URL</label>
                  <input
                    className="input"
                    value={envForm.deepseek_base_url || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, deepseek_base_url: e.target.value }))}
                  />
                </div>
              </div>

              <div className="grid-3" style={{ marginBottom: 14 }}>
                <div>
                  <label className="field-label">默认比赛平台 URL (auto)</label>
                  <input
                    className="input"
                    value={envForm.platform_url || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, platform_url: e.target.value }))}
                    placeholder="https://ctf.example.com"
                  />
                </div>
                <div>
                  <label className="field-label">CTFd 地址</label>
                  <input
                    className="input"
                    value={envForm.ctfd_url || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, ctfd_url: e.target.value }))}
                  />
                </div>
                <div>
                  <label className="field-label">Playwright 浏览器 / 会话目录</label>
                  <input
                    className="input"
                    value={envForm.browser_profile_dir || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, browser_profile_dir: e.target.value }))}
                  />
                </div>
              </div>

              <button className="btn btn-primary" onClick={() => saveEnvPatch()}>
                <Save size={14} /> 保存凭据与平台配置
              </button>

              {/* Generic Custom Environment Variables */}
              <div
                style={{
                  marginTop: 20,
                  paddingTop: 16,
                  borderTop: '1px solid rgba(148,163,184,0.18)',
                }}
              >
                <div className="card-title" style={{ marginBottom: 6 }}>
                  <KeyRound size={15} color="#a78bfa" /> 自定义环境变量（KEY = VALUE · 自动注入 Shell 与求解进程）
                </div>
                <p style={{ fontSize: '0.79rem', color: '#94a3b8', marginTop: 0, marginBottom: 10 }}>
                  用于任意比赛/靶场凭据或第三方 API 密钥（如 <code>BENCHMARK_TOKEN</code>、<code>BENCHMARK_BASE_URL</code>、<code>CUSTOM_API_KEY</code>）。
                  值仅保存在本地 SQLite 中且界面脱敏，自动作为环境变量注入 <code>run_shell</code> 与 <code>ctf-solve</code> 子进程，协调器提示词仅感知变量名不泄露明文。
                </p>

                {envError && (
                  <div
                    style={{
                      padding: '8px 10px',
                      marginBottom: 10,
                      borderRadius: 8,
                      background: 'rgba(244,63,94,0.12)',
                      border: '1px solid rgba(244,63,94,0.35)',
                      color: '#fda4af',
                      fontSize: '0.8rem',
                    }}
                  >
                    {envError}
                  </div>
                )}

                <div className="row-flex" style={{ gap: 8, marginBottom: 12 }}>
                  <input
                    className="input"
                    style={{ width: 230 }}
                    value={newEnvKey}
                    onChange={(e) => setNewEnvKey(e.target.value.toUpperCase())}
                    placeholder="变量名，如 BENCHMARK_TOKEN"
                  />
                  <input
                    className="input"
                    style={{ flex: 1 }}
                    type="password"
                    value={newEnvVal}
                    onChange={(e) => setNewEnvVal(e.target.value)}
                    placeholder="变量值（保存后自动脱敏）"
                  />
                  <button
                    className="btn btn-primary"
                    disabled={!newEnvKey.trim() || !newEnvVal.trim()}
                    onClick={async () => {
                      const k = newEnvKey.trim();
                      const v = newEnvVal.trim();
                      if (!k || !v) return;
                      const ok = await saveEnvPatch({ custom_env_upsert: { [k]: v } });
                      if (ok) {
                        setNewEnvKey('');
                        setNewEnvVal('');
                      }
                    }}
                  >
                    <Plus size={14} /> 添加 / 更新
                  </button>
                </div>

                {(envCfg.custom_env_vars || []).length === 0 ? (
                  <div style={{ color: '#64748b', fontSize: '0.8rem' }}>
                    尚未添加自定义环境变量
                  </div>
                ) : (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {(envCfg.custom_env_vars || []).map((item: any) => (
                      <div key={item.key} className="memory-item">
                        <code style={{ color: '#7dd3fc', fontWeight: 600, minWidth: 180 }}>{item.key}</code>
                        <span className="badge badge-emerald">{item.masked}</span>
                        <span style={{ fontSize: '0.75rem', color: '#64748b', flex: 1 }}>
                          {item.length} chars · 已自动注入运行环境
                        </span>
                        <button
                          className="icon-btn"
                          title={`删除 ${item.key}`}
                          onClick={() => saveEnvPatch({ custom_env_delete: [item.key] })}
                        >
                          <Trash2 size={14} />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}

          {/* 2. Sandbox, Budget & Concurrency */}
          {sub === 'sandbox_budget' && envCfg && (
            <div className="card">
              <div className="card-title">
                <Container size={17} color="#38bdf8" /> Docker 沙箱、费用预算与并发控制
              </div>
              <div className="grid-3" style={{ marginBottom: 14 }}>
                <div>
                  <label className="field-label">Docker 沙箱镜像名</label>
                  <input
                    className="input"
                    value={envForm.sandbox_image || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, sandbox_image: e.target.value }))}
                  />
                </div>
                <div>
                  <label className="field-label">单容器内存上限</label>
                  <input
                    className="input"
                    value={envForm.container_memory_limit || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, container_memory_limit: e.target.value }))}
                  />
                </div>
                <div>
                  <label className="field-label">单题成本上限 (USD)</label>
                  <input
                    className="input"
                    type="number"
                    step={0.5}
                    value={envForm.solver_max_cost_usd ?? 15}
                    onChange={(e) => setEnvForm((f) => ({ ...f, solver_max_cost_usd: Number(e.target.value) }))}
                  />
                </div>
                <div>
                  <label className="field-label">最大并发题数</label>
                  <input
                    className="input"
                    type="number"
                    value={envForm.max_concurrent_challenges ?? 10}
                    onChange={(e) =>
                      setEnvForm((f) => ({ ...f, max_concurrent_challenges: Number(e.target.value) }))
                    }
                  />
                </div>
                <div>
                  <label className="field-label">题包准备并发数</label>
                  <input
                    className="input"
                    type="number"
                    value={envForm.preparation_concurrency ?? 4}
                    onChange={(e) =>
                      setEnvForm((f) => ({ ...f, preparation_concurrency: Number(e.target.value) }))
                    }
                  />
                </div>
                <div>
                  <label className="field-label">Flag 独立复验法定人数 (Quorum)</label>
                  <input
                    className="input"
                    type="number"
                    value={envForm.flag_verification_quorum ?? 2}
                    onChange={(e) =>
                      setEnvForm((f) => ({ ...f, flag_verification_quorum: Number(e.target.value) }))
                    }
                  />
                </div>
                <div>
                  <label className="field-label">单次尝试最大工具步数</label>
                  <input
                    className="input"
                    type="number"
                    value={envForm.solver_max_tool_steps_per_attempt ?? 160}
                    onChange={(e) =>
                      setEnvForm((f) => ({ ...f, solver_max_tool_steps_per_attempt: Number(e.target.value) }))
                    }
                  />
                </div>
                <div>
                  <label className="field-label">单次尝试超时 (秒)</label>
                  <input
                    className="input"
                    type="number"
                    value={envForm.solver_attempt_timeout_seconds ?? 1800}
                    onChange={(e) =>
                      setEnvForm((f) => ({ ...f, solver_attempt_timeout_seconds: Number(e.target.value) }))
                    }
                  />
                </div>
                <div>
                  <label className="field-label">中文题解模型覆盖 (可选)</label>
                  <input
                    className="input"
                    value={envForm.writeup_model_spec || ''}
                    onChange={(e) => setEnvForm((f) => ({ ...f, writeup_model_spec: e.target.value }))}
                    placeholder="留空复用解题模型"
                  />
                </div>
              </div>

              <div className="setting-row">
                <div>
                  <strong>Coordinator 全权限模式（--coordinator-full-access）</strong>
                  <div className="setting-desc">谨慎开启：允许 Coordinator 直接使用宿主机原生工具</div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(envForm.coordinator_full_access)}
                  onChange={(e) => setEnvForm((f) => ({ ...f, coordinator_full_access: e.target.checked }))}
                />
              </div>
              <div className="setting-row">
                <div>
                  <strong>启用离线与外部 CTF 知识库注入</strong>
                  <div className="setting-desc">自动为每次求解固定知识快照并注入相关漏洞技巧</div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(envForm.knowledge_enabled)}
                  onChange={(e) =>
                    setEnvForm((f) => ({
                      ...f,
                      knowledge_enabled: e.target.checked,
                      external_knowledge_enabled: e.target.checked,
                    }))
                  }
                />
              </div>

              {envError && (
                <div
                  style={{
                    padding: '8px 10px',
                    marginTop: 10,
                    borderRadius: 8,
                    background: 'rgba(244,63,94,0.12)',
                    border: '1px solid rgba(244,63,94,0.35)',
                    color: '#fda4af',
                    fontSize: '0.8rem',
                  }}
                >
                  {envError}
                </div>
              )}

              <div style={{ marginTop: 12 }}>
                <button className="btn btn-primary" onClick={() => saveEnvPatch()}>
                  <Save size={14} /> 保存沙箱与预算配置
                </button>
              </div>
            </div>
          )}

          {sub === 'reasoning' && (
            <div className="card">
              <div className="card-title">
                <Brain size={17} color="#38bdf8" /> 指挥大脑与思考深度
              </div>
              <div className="setting-banner" style={{ marginBottom: 16 }}>
                <div>
                  <div style={{ fontSize: '0.78rem', color: '#94a3b8' }}>当前驱动大模型</div>
                  <strong style={{ fontSize: '0.96rem' }}>
                    {brainConfig?.configured
                      ? `${brainConfig.provider} · ${brainConfig.model} (${brainConfig.protocol})`
                      : '尚未配置大脑模型'}
                  </strong>
                </div>
                <button className="btn btn-primary" onClick={onOpenBrainModal}>
                  切换 / 配置大脑 API
                </button>
              </div>

              <label className="field-label">思考深度等级 (Reasoning Effort)</label>
              <div className="effort-grid" style={{ marginBottom: 16 }}>
                {EFFORT_ITEMS.map((it) => (
                  <button
                    key={it.id}
                    className={`effort-card ${settings.reasoning_effort === it.id ? 'active' : ''}`}
                    onClick={() => patch({ reasoning_effort: it.id })}
                  >
                    <div style={{ fontWeight: 700 }}>{it.label}</div>
                    <div style={{ fontSize: '0.75rem', color: '#94a3b8', marginTop: 4 }}>{it.sub}</div>
                  </button>
                ))}
              </div>

              <div className="setting-row">
                <div>
                  <strong>先规划再执行（Plan Mode）</strong>
                  <div className="setting-desc">执行变更类操作前先输出作战计划步骤</div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(settings.plan_before_execute)}
                  onChange={(e) => patch({ plan_before_execute: e.target.checked })}
                />
              </div>
              <div className="setting-row">
                <div>
                  <strong>展示大脑思维链（Thinking Trace）</strong>
                  <div className="setting-desc">在对话框中折叠展示模型的深度推理过程</div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(settings.show_thinking_trace)}
                  onChange={(e) => patch({ show_thinking_trace: e.target.checked })}
                />
              </div>
            </div>
          )}

          {sub === 'mode' && (
            <div className="card">
              <div className="card-title">
                <Users size={17} color="#38bdf8" /> 智能体协作模式（聚焦 CTF 实战闭环）
              </div>
              <p style={{ fontSize: '0.8rem', color: '#94a3b8', marginTop: 0, marginBottom: 14 }}>
                围绕「CTCO 总协调器 ↔ Docker UnifiedSolver 蜂群」收敛为 3 个差异化实战模式；各题域技巧已改为自动按需加载 <code>load_ctf_skill</code>，环境巡检已改为 0 Token 一键体检 <code>/doctor</code>。
              </p>
              <div className="grid-3" style={{ marginBottom: 18 }}>
                {[
                  {
                    id: 'auto',
                    title: '🧭 自主指挥官模式（默认主战）',
                    desc: '总协调器统筹整场：多题并发派发 Docker Solver、实时接收卡点/跑偏预警并用 guide_solve_job 中途纠偏；若某题长时未解，自动触发【规划审阅 + 难题多路攻坚】升级闭环。',
                  },
                  {
                    id: 'swarm_race',
                    title: '⚡ 难题多路攻坚模式（Swarm Race）',
                    desc: '针对单道硬骨头题，先快速做规划审阅梳理 2~3 条差异化攻击面，再同时派发多模型/多路 Solver 并发竞速，首家验证 Flag 立即止损释放资源。',
                  },
                  {
                    id: 'plan',
                    title: '📋 规划审阅模式（Plan & Review）',
                    desc: '严格只读：仅做题面侦察、查离线知识库与日志复盘，输出结构化攻击面与攻坚计划，不启动攻击、不改文件、不交 Flag，待你拍板后再切回实战。',
                  },
                ].map((m) => {
                  const curMode =
                    settings.agent_mode === 'swarm_race'
                      ? 'swarm_race'
                      : settings.agent_mode === 'plan' || settings.agent_mode === 'parallel'
                        ? 'plan'
                        : 'auto';
                  return (
                    <button
                      key={m.id}
                      className={`mode-card ${curMode === m.id ? 'active' : ''}`}
                      onClick={() => patch({ agent_mode: m.id })}
                    >
                      <strong>{m.title}</strong>
                      <div style={{ fontSize: '0.77rem', color: '#94a3b8', marginTop: 6, textAlign: 'left', lineHeight: 1.45 }}>
                        {m.desc}
                      </div>
                    </button>
                  );
                })}
              </div>

              <div
                style={{
                  paddingTop: 16,
                  borderTop: '1px solid rgba(148,163,184,0.18)',
                }}
              >
                <div className="card-title" style={{ marginBottom: 6 }}>
                  <SlidersHorizontal size={15} color="#38bdf8" /> 自动升级阈值、步数上限与上下文压缩（Step Budget）
                </div>
                <p style={{ fontSize: '0.79rem', color: '#94a3b8', marginTop: 0, marginBottom: 12 }}>
                  自主指挥官模式下，单个 Solver 达到下方长时未解阈值时会自动向协调器推送升级预警，触发【规划审阅 + 难题多路攻坚】。
                </p>

                {settingsError && (
                  <div
                    style={{
                      padding: '8px 10px',
                      marginBottom: 10,
                      borderRadius: 8,
                      background: 'rgba(244,63,94,0.12)',
                      border: '1px solid rgba(244,63,94,0.35)',
                      color: '#fda4af',
                      fontSize: '0.8rem',
                    }}
                  >
                    {settingsError}
                  </div>
                )}

                <div className="grid-3" style={{ marginBottom: 12 }}>
                  <div>
                    <label className="field-label">长时未解自动升级 · 步数阈值</label>
                    <input
                      className="input"
                      type="number"
                      min={8}
                      max={200}
                      value={stepDraft.auto_escalate_stall_steps}
                      onChange={(e) =>
                        setStepDraft((s) => ({ ...s, auto_escalate_stall_steps: Number(e.target.value) || 30 }))
                      }
                    />
                  </div>
                  <div>
                    <label className="field-label">长时未解自动升级 · 耗时阈值 (秒)</label>
                    <input
                      className="input"
                      type="number"
                      min={30}
                      max={3600}
                      value={stepDraft.auto_escalate_stall_seconds}
                      onChange={(e) =>
                        setStepDraft((s) => ({ ...s, auto_escalate_stall_seconds: Number(e.target.value) || 240 }))
                      }
                    />
                  </div>
                  <div>
                    <label className="field-label">协调器单轮最大步数</label>
                    <input
                      className="input"
                      type="number"
                      min={5}
                      max={1000}
                      value={stepDraft.max_steps_standard}
                      onChange={(e) =>
                        setStepDraft((s) => ({ ...s, max_steps_standard: Number(e.target.value) || 200 }))
                      }
                    />
                  </div>
                  <div>
                    <label className="field-label">委派子 Agent 最大步数</label>
                    <input
                      className="input"
                      type="number"
                      min={3}
                      max={300}
                      value={stepDraft.max_steps_subagent}
                      onChange={(e) =>
                        setStepDraft((s) => ({ ...s, max_steps_subagent: Number(e.target.value) || 40 }))
                      }
                    />
                  </div>
                  <div>
                    <label className="field-label">自动折叠上下文阈值 (%)</label>
                    <input
                      className="input"
                      type="number"
                      min={40}
                      max={95}
                      value={stepDraft.auto_compact_threshold_pct}
                      onChange={(e) =>
                        setStepDraft((s) => ({
                          ...s,
                          auto_compact_threshold_pct: Number(e.target.value) || 72,
                        }))
                      }
                    />
                  </div>
                </div>

                <div className="row-flex" style={{ justifyContent: 'flex-end' }}>
                  <button className="btn btn-primary" onClick={() => patch(stepDraft)}>
                    <Save size={14} /> 保存协作与步数配置
                  </button>
                </div>
              </div>
            </div>
          )}

          {sub === 'solver' && (
            <div className="card">
              <div className="card-title">
                <Shield size={17} color="#38bdf8" /> 求解默认配置与人工审批闸门
              </div>
              <div className="grid-2" style={{ marginBottom: 14 }}>
                <div>
                  <label className="field-label">审批策略 (Ask-Before-Run)</label>
                  <select
                    className="select"
                    value={settings.approval_policy}
                    onChange={(e) => patch({ approval_policy: e.target.value })}
                  >
                    <option value="confirm_launch">启动求解 / 修改操作前需人工确认（推荐）</option>
                    <option value="auto_safe">全自动放行（无需弹窗确认）</option>
                    <option value="ask_all">所有工具调用前均需人工确认</option>
                    <option value="readonly">严格只读模式（禁止启动求解或修改磁盘）</option>
                  </select>
                </div>
                <div>
                  <label className="field-label">默认平台与 Coordinator</label>
                  <div className="row-flex">
                    <select
                      className="select"
                      style={{ flex: 1 }}
                      value={settings.default_platform}
                      onChange={(e) => patch({ default_platform: e.target.value })}
                    >
                      <option value="local">local</option>
                      <option value="ctfd">ctfd</option>
                      <option value="auto">auto</option>
                    </select>
                    <select
                      className="select"
                      style={{ flex: 1 }}
                      value={settings.default_coordinator}
                      onChange={(e) => patch({ default_coordinator: e.target.value })}
                    >
                      {agents
                        .filter((a) => a.can_coordinate)
                        .map((a) => (
                          <option key={a.id} value={a.id}>
                            {a.id} · {a.name}
                          </option>
                        ))}
                    </select>
                  </div>
                </div>
              </div>

              <div style={{ marginBottom: 12 }}>
                <label className="field-label">默认 Solver 模型列表（逗号分隔）</label>
                <div className="row-flex">
                  <input
                    className="input"
                    style={{ flex: 1 }}
                    value={modelsDraft}
                    onChange={(e) => setModelsDraft(e.target.value)}
                  />
                  <button
                    className="btn btn-primary"
                    onClick={() =>
                      patch({
                        default_models: modelsDraft
                          .split(',')
                          .map((s) => s.trim())
                          .filter(Boolean),
                      })
                    }
                  >
                    保存模型
                  </button>
                </div>
              </div>

              <div>
                <label className="field-label">默认 Solver MCP 配置文件路径</label>
                <div className="row-flex">
                  <input
                    className="input"
                    style={{ flex: 1 }}
                    value={mcpDraft}
                    onChange={(e) => setMcpDraft(e.target.value)}
                    placeholder="solver-mcp.local.json"
                  />
                  <button className="btn" onClick={() => patch({ default_solver_mcp_config: mcpDraft.trim() })}>
                    保存路径
                  </button>
                </div>
              </div>
            </div>
          )}

          {sub === 'memory' && (
            <div className="card">
              <div className="card-title">
                <Database size={17} color="#38bdf8" /> 跨对话长期作战记忆库 ({memories.length})
              </div>
              <div className="row-flex" style={{ marginBottom: 12 }}>
                <select
                  className="select"
                  style={{ width: 140 }}
                  value={memCat}
                  onChange={(e) => setMemCat(e.target.value)}
                >
                  <option value="strategy">作战策略</option>
                  <option value="target">靶场环境</option>
                  <option value="preference">个人偏好</option>
                  <option value="finding">关键发现</option>
                </select>
                <input
                  className="input"
                  style={{ flex: 1 }}
                  value={memInput}
                  onChange={(e) => setMemInput(e.target.value)}
                  placeholder="例如：优先用 deepseek/deepseek-chat 试探，Pwn 题务必带 solver-mcp.local.json..."
                />
                <button
                  className="btn btn-primary"
                  disabled={!memInput.trim()}
                  onClick={async () => {
                    await api.addMemory({ content: memInput.trim(), category: memCat });
                    setMemInput('');
                    loadMems();
                  }}
                >
                  <Plus size={14} /> 添加
                </button>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {memories.length === 0 ? (
                  <div style={{ color: '#64748b', fontSize: '0.84rem' }}>暂无长期记忆</div>
                ) : (
                  memories.map((m) => (
                    <div key={m.id} className="memory-item">
                      <span className="badge badge-cyan">{m.category}</span>
                      <div style={{ flex: 1, fontSize: '0.84rem' }}>{m.content}</div>
                      <button
                        className="icon-btn"
                        onClick={async () => {
                          await api.deleteMemory(m.id);
                          loadMems();
                        }}
                      >
                        <Trash2 size={14} />
                      </button>
                    </div>
                  ))
                )}
              </div>
            </div>
          )}

          {sub === 'harness' && (
            <div className="card">
              <div className="card-title">
                <SlidersHorizontal size={17} color="#38bdf8" /> 全局自定义指令与界面偏好
              </div>
              <div style={{ marginBottom: 14 }}>
                <label className="field-label">自定义全局系统指令（每轮对话自动注入）</label>
                <textarea
                  className="textarea"
                  rows={5}
                  value={customInstrDraft}
                  onChange={(e) => setCustomInstrDraft(e.target.value)}
                  placeholder="例如：汇报一律先给结论再给证据；遇到需要启动大规模求解时先列出预计花费与模型选择..."
                />
                <div style={{ marginTop: 8 }}>
                  <button
                    className="btn btn-primary"
                    onClick={() => patch({ custom_instructions: customInstrDraft })}
                  >
                    保存自定义指令
                  </button>
                </div>
              </div>

              <div className="setting-row">
                <div>
                  <strong>执行工具时自动展开右侧 Inspector 抽屉</strong>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(settings.auto_open_inspector)}
                  onChange={(e) => patch({ auto_open_inspector: e.target.checked })}
                />
              </div>
              <div className="setting-row">
                <div>
                  <strong>汇报语言</strong>
                </div>
                <select
                  className="select"
                  style={{ width: 180 }}
                  value={settings.response_language}
                  onChange={(e) => patch({ response_language: e.target.value })}
                >
                  <option value="zh">中文（默认）</option>
                  <option value="en">English</option>
                  <option value="bilingual">中英双语</option>
                </select>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
