import { useEffect, useState } from 'react';
import { Bot, CheckCircle2, Copy, Play, Plus, Save, Sparkles, Trash2 } from 'lucide-react';
import { api } from '../api';
import { AgentProfile } from '../types';

interface Props {
  agents: AgentProfile[];
  toolGroups: Record<string, { label: string; desc: string; tools: string[] }>;
  templates: any[];
  onRefresh: () => void;
  onUseInChat: (agentId: string) => void;
}

const EMPTY_FORM = {
  id: '',
  name: '',
  description: '',
  engine: 'ctco' as 'ctco' | 'claude' | 'codex',
  can_coordinate: true,
  protocol_override: '',
  model_override: '',
  base_url_override: '',
  api_key_override: '',
  api_key_env_override: '',
  reasoning_effort: '',
  system_prompt: '',
  tool_groups: ['http', 'shell', 'files', 'swarm', 'knowledge', 'writeups', 'infra', 'subagents'],
};

export function AgentsPage({ agents, toolGroups, templates, onRefresh, onUseInChat }: Props) {
  const [selectedId, setSelectedId] = useState<string>('ctco');
  const [creatingNew, setCreatingNew] = useState(false);
  const [form, setForm] = useState({ ...EMPTY_FORM });
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null);

  const selectedAgent = creatingNew ? null : agents.find((a) => a.id === selectedId) || agents[0] || null;

  useEffect(() => {
    if (!creatingNew && selectedAgent) {
      setForm({
        id: selectedAgent.id,
        name: selectedAgent.name,
        description: selectedAgent.description || '',
        engine: selectedAgent.engine || 'ctco',
        can_coordinate: Boolean(selectedAgent.can_coordinate),
        protocol_override: selectedAgent.protocol_override || '',
        model_override: selectedAgent.model_override || '',
        base_url_override: selectedAgent.base_url_override || '',
        api_key_override: '',
        api_key_env_override: selectedAgent.api_key_env_override || '',
        reasoning_effort: selectedAgent.reasoning_effort || '',
        system_prompt: selectedAgent.system_prompt || '',
        tool_groups: [...(selectedAgent.tool_groups || [])],
      });
    }
  }, [selectedId, creatingNew, agents.length, selectedAgent?.updated_at, selectedAgent?.has_api_key_override]);

  const startNewFromTemplate = (tpl?: any) => {
    setCreatingNew(true);
    setFeedback(null);
    if (tpl) {
      const suffix = agents.some((a) => a.id === tpl.id) ? `-${Math.floor(Math.random() * 90 + 10)}` : '';
      setForm({
        id: `${tpl.id}${suffix}`,
        name: tpl.name,
        description: tpl.description || '',
        engine: tpl.engine || 'ctco',
        can_coordinate: tpl.can_coordinate !== false,
        protocol_override: '',
        model_override: '',
        base_url_override: '',
        api_key_override: '',
        api_key_env_override: '',
        reasoning_effort: tpl.reasoning_effort || 'medium',
        system_prompt: tpl.system_prompt || '',
        tool_groups: [...(tpl.tool_groups || Object.keys(toolGroups))],
      });
    } else {
      setForm({
        ...EMPTY_FORM,
        id: `ctco-custom-${Math.floor(Math.random() * 900 + 100)}`,
        name: '我的自定义 CTCO Agent',
        tool_groups: Object.keys(toolGroups),
      });
    }
  };

  const cloneSelected = () => {
    if (!selectedAgent) return;
    setCreatingNew(true);
    setFeedback(null);
    setForm({
      ...form,
      id: `${selectedAgent.id}-copy-${Math.floor(Math.random() * 90 + 10)}`,
      name: `${selectedAgent.name} (副本)`,
    });
  };

  const toggleGroup = (g: string) => {
    setForm((prev) => ({
      ...prev,
      tool_groups: prev.tool_groups.includes(g)
        ? prev.tool_groups.filter((x) => x !== g)
        : [...prev.tool_groups, g],
    }));
  };

  const handleSave = async () => {
    setSaving(true);
    setFeedback(null);
    try {
      const res = creatingNew
        ? await api.createAgent(form)
        : await api.updateAgent(form.id, form);
      const saved = res.agent;
      setCreatingNew(false);
      setSelectedId(saved.id);
      setForm((prev) => ({ ...prev, api_key_override: '' }));
      onRefresh();
      setFeedback({ ok: true, text: `已保存 Agent「${saved.name}」(${saved.id})，现可在对话框与协调器下拉框中直接使用！` });
    } catch (err: any) {
      setFeedback({ ok: false, text: err.message || String(err) });
    } finally {
      setSaving(false);
    }
  };

  const handleClearKeyOverride = async () => {
    if (!selectedAgent || creatingNew) return;
    setSaving(true);
    try {
      await api.updateAgent(selectedAgent.id, { ...form, api_key_override: '', clear_api_key_override: true });
      onRefresh();
      setFeedback({ ok: true, text: `已清除「${selectedAgent.name}」的独立 API Key 覆盖` });
    } catch (err: any) {
      setFeedback({ ok: false, text: err.message || String(err) });
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!selectedAgent || selectedAgent.is_builtin) return;
    if (!window.confirm(`确认删除自定义 Agent「${selectedAgent.name}」吗？`)) return;
    await api.deleteAgent(selectedAgent.id);
    setSelectedId('ctco');
    onRefresh();
    setFeedback({ ok: true, text: `已删除 ${selectedAgent.name}` });
  };

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>CTCO Agent 中心（自定义协调器与专项智能体工坊）</h1>
          <p>
            内置 <code>ctco</code>、<code>claude</code>、<code>codex</code> 协调器，并支持自由创建任意数量的自定义 Agent（配置专属系统提示词、工具权限组与模型覆盖）
          </p>
        </div>
        <button className="btn btn-primary" onClick={() => startNewFromTemplate()}>
          <Plus size={15} /> 新建自定义 Agent
        </button>
      </div>

      {/* Quick Templates */}
      {templates.length > 0 && (
        <div className="card" style={{ padding: 14 }}>
          <div style={{ fontSize: '0.82rem', color: '#94a3b8', marginBottom: 8, display: 'flex', alignItems: 'center', gap: 6 }}>
            <Sparkles size={14} color="#38bdf8" /> 快速从模板一键创建专项 Agent：
          </div>
          <div className="row-flex" style={{ gap: 8 }}>
            {templates.map((tpl) => (
              <button key={tpl.id} className="btn" style={{ fontSize: '0.8rem', padding: '6px 11px' }} onClick={() => startNewFromTemplate(tpl)}>
                <Plus size={13} /> {tpl.name}
              </button>
            ))}
          </div>
        </div>
      )}

      {feedback && (
        <div
          className="card"
          style={{
            padding: 12,
            borderColor: feedback.ok ? '#10b981' : '#f43f5e',
            color: feedback.ok ? '#6ee7b7' : '#fda4af',
          }}
        >
          {feedback.text}
        </div>
      )}

      <div className="split-pane">
        {/* Left Roster */}
        <div className="card" style={{ padding: 12 }}>
          <div className="card-title">
            <Bot size={16} color="#38bdf8" /> 全部协调器与 Agent ({agents.length})
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {agents.map((a) => (
              <button
                key={a.id}
                className={`list-item-btn ${!creatingNew && selectedId === a.id ? 'active' : ''}`}
                onClick={() => {
                  setCreatingNew(false);
                  setSelectedId(a.id);
                  setFeedback(null);
                }}
              >
                <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                  <strong style={{ fontSize: '0.86rem' }}>{a.name}</strong>
                  <span className={`badge ${a.is_builtin ? 'badge-cyan' : 'badge-violet'}`}>
                    {a.is_builtin ? '内置' : '自定义'}
                  </span>
                </div>
                <div className="row-flex" style={{ gap: 5, marginBottom: 3 }}>
                  <code style={{ fontSize: '0.74rem', color: '#7dd3fc' }}>{a.id}</code>
                  <span className="badge badge-slate">引擎: {a.engine}</span>
                  {a.can_coordinate && <span className="badge badge-emerald">可任协调器</span>}
                </div>
                <div style={{ fontSize: '0.75rem', color: '#94a3b8' }}>
                  {(a.description || '').slice(0, 72)}
                </div>
              </button>
            ))}
          </div>
        </div>

        {/* Right Editor */}
        <div className="card">
          <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 14 }}>
            <div className="card-title" style={{ margin: 0 }}>
              <Bot size={17} color="#38bdf8" />{' '}
              {creatingNew ? '创建新自定义 Agent' : `编辑 Agent · ${selectedAgent?.name || ''}`}
            </div>
            <div className="row-flex" style={{ gap: 8 }}>
              {!creatingNew && selectedAgent && (
                <>
                  <button className="btn" onClick={cloneSelected}>
                    <Copy size={14} /> 克隆为新 Agent
                  </button>
                  <button className="btn btn-primary" onClick={() => onUseInChat(selectedAgent.id)}>
                    <Play size={14} /> 在对话框立即启用
                  </button>
                  {!selectedAgent.is_builtin && (
                    <button className="btn btn-danger" onClick={handleDelete}>
                      <Trash2 size={14} />
                    </button>
                  )}
                </>
              )}
            </div>
          </div>

          <div className="grid-3" style={{ marginBottom: 12 }}>
            <div>
              <label className="field-label">Agent ID（唯一标识，如 ctco-web）*</label>
              <input
                className="input"
                disabled={!creatingNew}
                value={form.id}
                onChange={(e) => setForm((f) => ({ ...f, id: e.target.value.toLowerCase() }))}
                placeholder="ctco-my-agent"
              />
            </div>
            <div>
              <label className="field-label">显示名称 *</label>
              <input
                className="input"
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                placeholder="我的 Web 渗透专家"
              />
            </div>
            <div>
              <label className="field-label">底层调度引擎</label>
              <select
                className="select"
                value={form.engine}
                onChange={(e) => setForm((f) => ({ ...f, engine: e.target.value as any }))}
              >
                <option value="ctco">ctco (CTCO 原生全能引擎 · 支持任意模型)</option>
                <option value="claude">claude (Claude Agent SDK 兼容)</option>
                <option value="codex">codex (Codex App-Server 兼容)</option>
              </select>
            </div>
          </div>

          <div style={{ marginBottom: 12 }}>
            <label className="field-label">简介与定位</label>
            <input
              className="input"
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
              placeholder="描述此 Agent 擅长的场景，供主协调器委派任务时参考..."
            />
          </div>

          <div className="grid-3" style={{ marginBottom: 12 }}>
            <div>
              <label className="field-label">模型覆盖（可选，留空继承大脑）</label>
              <input
                className="input"
                value={form.model_override}
                onChange={(e) => setForm((f) => ({ ...f, model_override: e.target.value }))}
                placeholder="例如 deepseek-reasoner / claude-sonnet-4-5"
              />
            </div>
            <div>
              <label className="field-label">Base URL 覆盖（可选）</label>
              <input
                className="input"
                value={form.base_url_override}
                onChange={(e) => setForm((f) => ({ ...f, base_url_override: e.target.value }))}
                placeholder="留空继承当前大脑"
              />
            </div>
            <div>
              <label className="field-label">协议覆盖（跨厂商切换时填写）</label>
              <select
                className="select"
                value={form.protocol_override}
                onChange={(e) => setForm((f) => ({ ...f, protocol_override: e.target.value }))}
              >
                <option value="">跟随全局大脑</option>
                <option value="openai_compat">openai_compat (OpenAI / DeepSeek / 中转)</option>
                <option value="anthropic">anthropic (Anthropic Claude)</option>
                <option value="gemini">gemini (Google Gemini)</option>
              </select>
            </div>
          </div>

          <div className="grid-3" style={{ marginBottom: 12 }}>
            <div>
              <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                <label className="field-label" style={{ margin: 0 }}>独立 API Key 覆盖（可选）</label>
                {!creatingNew && selectedAgent?.has_api_key_override && (
                  <span className="badge badge-emerald" style={{ fontSize: '0.67rem' }}>
                    已保存: {selectedAgent.api_key_override_masked}
                  </span>
                )}
              </div>
              <div className="row-flex" style={{ gap: 6 }}>
                <input
                  className="input"
                  style={{ flex: 1 }}
                  type="password"
                  value={form.api_key_override}
                  onChange={(e) => setForm((f) => ({ ...f, api_key_override: e.target.value }))}
                  placeholder={
                    !creatingNew && selectedAgent?.has_api_key_override
                      ? '留空保持已存密钥，或输入新值'
                      : '留空继承全局大脑 / 厂商密钥'
                  }
                />
                {!creatingNew && selectedAgent?.has_api_key_override && (
                  <button
                    className="icon-btn"
                    title="清除独立 API Key"
                    type="button"
                    onClick={handleClearKeyOverride}
                  >
                    <Trash2 size={14} />
                  </button>
                )}
              </div>
            </div>
            <div>
              <label className="field-label">或引用环境变量名（可选）</label>
              <input
                className="input"
                value={form.api_key_env_override}
                onChange={(e) => setForm((f) => ({ ...f, api_key_env_override: e.target.value }))}
                placeholder="例如 ANTHROPIC_API_KEY / OPENAI_API_KEY"
              />
            </div>
            <div>
              <label className="field-label">默认思考深度（可选）</label>
              <select
                className="select"
                value={form.reasoning_effort}
                onChange={(e) => setForm((f) => ({ ...f, reasoning_effort: e.target.value }))}
              >
                <option value="">跟随全局设置</option>
                <option value="off">Off</option>
                <option value="low">Low</option>
                <option value="medium">Medium</option>
                <option value="high">High</option>
                <option value="max">Max</option>
              </select>
            </div>
          </div>

          <div style={{ marginBottom: 14 }}>
            <label className="row-flex" style={{ gap: 8, fontSize: '0.84rem', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={form.can_coordinate}
                onChange={(e) => setForm((f) => ({ ...f, can_coordinate: e.target.checked }))}
              />
              <span>允许作为协调器（勾选后将出现在「系统设置」和「求解任务」的 Coordinator 下拉列表中）</span>
            </label>
          </div>

          {/* Tool Groups Checkboxes */}
          <div style={{ marginBottom: 14 }}>
            <label className="field-label">赋予此 Agent 的工具能力组（勾选即刻可用）</label>
            <div className="grid-2" style={{ gap: 8 }}>
              {Object.entries(toolGroups).map(([key, meta]) => {
                const checked = form.tool_groups.includes(key);
                return (
                  <button
                    key={key}
                    type="button"
                    className={`mode-card ${checked ? 'active' : ''}`}
                    style={{ padding: 10 }}
                    onClick={() => toggleGroup(key)}
                  >
                    <div className="row-flex" style={{ justifyContent: 'space-between', width: '100%' }}>
                      <strong style={{ fontSize: '0.83rem' }}>{meta.label}</strong>
                      {checked && <CheckCircle2 size={14} color="#38bdf8" />}
                    </div>
                    <div style={{ fontSize: '0.73rem', color: '#94a3b8', marginTop: 3, textAlign: 'left' }}>
                      {meta.desc}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>

          <div style={{ marginBottom: 14 }}>
            <label className="field-label">自定义系统提示词（Persona / 方法论 / 规则）</label>
            <textarea
              className="textarea"
              rows={6}
              value={form.system_prompt}
              onChange={(e) => setForm((f) => ({ ...f, system_prompt: e.target.value }))}
              placeholder="定义此 Agent 的身份、分析方法论、输出规范与决策约束..."
            />
          </div>

          <div className="row-flex" style={{ justifyContent: 'flex-end' }}>
            <button
              className="btn btn-primary"
              disabled={saving || !form.id.trim() || !form.name.trim()}
              onClick={handleSave}
            >
              <Save size={14} /> {saving ? '保存中...' : creatingNew ? '创建并启用 Agent' : '保存修改'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
