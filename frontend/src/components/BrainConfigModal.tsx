import { useEffect, useState } from 'react';
import { AlertTriangle, Brain, CheckCircle2, Loader2, RefreshCw, X } from 'lucide-react';
import { api } from '../api';

interface Props {
  open: boolean;
  onClose: () => void;
  onSaved: (config: any) => void;
}

export function BrainConfigModal({ open, onClose, onSaved }: Props) {
  const [presets, setPresets] = useState<any[]>([]);
  const [provider, setProvider] = useState('deepseek');
  const [protocol, setProtocol] = useState<'openai_compat' | 'anthropic' | 'gemini'>('openai_compat');
  const [baseUrl, setBaseUrl] = useState('https://api.deepseek.com/v1');
  const [model, setModel] = useState('deepseek-chat');
  const [apiKey, setApiKey] = useState('');
  const [apiKeyMasked, setApiKeyMasked] = useState('');
  const [apiKeyEnv, setApiKeyEnv] = useState('DEEPSEEK_API_KEY');
  const [temperature, setTemperature] = useState(0.2);
  const [ollamaList, setOllamaList] = useState<string[]>([]);
  const [ollamaChecked, setOllamaChecked] = useState(false);

  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testResult, setTestResult] = useState<any>(null);

  useEffect(() => {
    if (!open) return;
    setTestResult(null);
    setApiKey('');
    api
      .getBrain()
      .then((res) => {
        setPresets(res.presets || []);
        const c = res.config;
        if (c) {
          setProvider(c.provider || 'deepseek');
          setProtocol(c.protocol || 'openai_compat');
          setBaseUrl(c.base_url || '');
          setModel(c.model || '');
          setApiKeyMasked(c.api_key_masked || '');
          setApiKeyEnv(c.api_key_env || '');
          setTemperature(c.temperature ?? 0.2);
        }
      })
      .catch(() => {});
  }, [open]);

  const checkOllama = async () => {
    setOllamaChecked(false);
    try {
      const origin = baseUrl.replace(/\/v1\/?$/, '') || 'http://127.0.0.1:11434';
      const r = await api.ollamaModels(origin);
      setOllamaList(r.models || []);
    } catch {
      setOllamaList([]);
    } finally {
      setOllamaChecked(true);
    }
  };

  useEffect(() => {
    if (open && provider === 'ollama') {
      checkOllama();
    }
  }, [open, provider]);

  if (!open) return null;

  const activePreset = presets.find((p) => p.id === provider);

  const selectPreset = (p: any) => {
    setProvider(p.id);
    setProtocol(p.protocol);
    setBaseUrl(p.base_url);
    setModel(p.default_model);
    setApiKeyEnv(p.api_key_env || '');
    setTestResult(null);
  };

  const buildPayload = () => ({
    provider,
    protocol,
    base_url: baseUrl.trim(),
    model: model.trim(),
    api_key: apiKey.trim() || undefined,
    api_key_env: apiKeyEnv.trim(),
    temperature: Number(temperature),
  });

  const handleTest = async () => {
    setTesting(true);
    setTestResult(null);
    try {
      const res = await api.testBrain(buildPayload());
      setTestResult(res);
    } catch (err: any) {
      setTestResult({ ok: false, message: err.message || String(err) });
    } finally {
      setTesting(false);
    }
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      const res = await api.updateBrain(buildPayload());
      onSaved(res.config);
      onClose();
    } catch (err: any) {
      setTestResult({ ok: false, message: err.message || String(err) });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
        <div
          className="row-flex"
          style={{ justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'nowrap', marginBottom: 12 }}
        >
          <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, minWidth: 0 }}>
            <Brain size={20} color="#38bdf8" style={{ flexShrink: 0, marginTop: 2 }} />
            <div style={{ minWidth: 0 }}>
              <div style={{ fontWeight: 700, fontSize: '1.02rem' }}>配置 CTF-Agent 指挥大脑模型（LLM Brain）</div>
              <div style={{ fontSize: '0.77rem', color: '#94a3b8' }}>
                驱动对话式指挥官自主巡检题库、调度 Swarm / Coordinator、检索知识库与审计题解（自动兼容 `.env`）
              </div>
            </div>
          </div>
          <button className="icon-btn" style={{ flexShrink: 0 }} onClick={onClose} title="关闭">
            <X size={18} />
          </button>
        </div>

        <div style={{ marginBottom: 14 }}>
          <div style={{ fontSize: '0.8rem', color: '#94a3b8', marginBottom: 6 }}>
            1. 选择模型提供方预设（支持 OpenAI 兼容 / DeepSeek / Claude / Gemini / 本机 Ollama）
          </div>
          <div className="row-flex" style={{ gap: 6 }}>
            {presets.map((p) => (
              <button
                key={p.id}
                className={`btn ${provider === p.id ? 'btn-primary' : ''}`}
                style={{ padding: '5px 10px', fontSize: '0.8rem' }}
                onClick={() => selectPreset(p)}
              >
                {p.label}
              </button>
            ))}
          </div>
        </div>

        <div className="grid-2" style={{ gap: 12, marginBottom: 12 }}>
          <div>
            <label className="field-label">协议类型</label>
            <select
              className="select"
              value={protocol}
              onChange={(e) => setProtocol(e.target.value as any)}
            >
              <option value="openai_compat">OpenAI 兼容协议 (/v1/chat/completions)</option>
              <option value="anthropic">Anthropic Claude 原生协议 (/v1/messages)</option>
              <option value="gemini">Google Gemini 原生协议 (generateContent)</option>
            </select>
          </div>
          <div>
            <label className="field-label">Base URL</label>
            <input
              className="input"
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              placeholder="https://api.deepseek.com/v1"
            />
          </div>
        </div>

        <div className="grid-2" style={{ gap: 12, marginBottom: 12 }}>
          <div>
            <label className="field-label">模型名称 (Model)</label>
            <input
              className="input"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder="deepseek-chat / gpt-5.4 / claude-sonnet-4"
            />
            {activePreset?.suggested_models?.length > 0 && (
              <div className="row-flex" style={{ marginTop: 6, gap: 5 }}>
                {activePreset.suggested_models.map((m: string) => (
                  <button key={m} className="chip-btn" onClick={() => setModel(m)}>
                    {m}
                  </button>
                ))}
              </div>
            )}
          </div>
          <div>
            <label className="field-label">
              API Key{' '}
              {provider === 'ollama'
                ? '（本机 Ollama 留空即可）'
                : apiKeyMasked
                  ? `（当前可用: ${apiKeyMasked}）`
                  : ''}
            </label>
            <input
              className="input"
              type="password"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder={apiKeyMasked ? '留空沿用当前密钥 / .env，或输入新 Key 覆盖' : 'sk-...'}
            />
            <div style={{ fontSize: '0.73rem', color: '#64748b', marginTop: 4 }}>
              密钥仅保存在本机 <code>.runtime/web_ui.sqlite3</code>；留空时自动读取环境变量 / <code>.env</code> 中的{' '}
              <code>{apiKeyEnv || 'API_KEY'}</code>
            </div>
          </div>
        </div>

        {provider === 'ollama' && (
          <div
            style={{
              background: '#0f172a',
              border: '1px solid #26334d',
              borderRadius: 8,
              padding: 10,
              marginBottom: 12,
            }}
          >
            <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 6 }}>
              <span style={{ fontSize: '0.8rem', color: '#cbd5e1' }}>本机 Ollama 模型自动探测：</span>
              <button className="chip-btn" onClick={checkOllama}>
                <RefreshCw size={12} /> 重新扫描
              </button>
            </div>
            {ollamaList.length > 0 ? (
              <div className="row-flex" style={{ gap: 6 }}>
                {ollamaList.map((m) => (
                  <button
                    key={m}
                    className={`chip-btn ${model === m ? 'active' : ''}`}
                    onClick={() => setModel(m)}
                  >
                    {m}
                  </button>
                ))}
              </div>
            ) : (
              <div style={{ fontSize: '0.76rem', color: '#94a3b8' }}>
                {ollamaChecked
                  ? '未检测到运行中的本机 Ollama（127.0.0.1:11434）。'
                  : '正在探测本机 Ollama...'}
              </div>
            )}
          </div>
        )}

        <div className="grid-2" style={{ gap: 12, marginBottom: 14 }}>
          <div>
            <label className="field-label">环境变量 / .env 字段兜底</label>
            <input
              className="input"
              value={apiKeyEnv}
              onChange={(e) => setApiKeyEnv(e.target.value)}
              placeholder="DEEPSEEK_API_KEY / API_KEY"
            />
          </div>
          <div>
            <label className="field-label">Temperature</label>
            <input
              className="input"
              type="number"
              step={0.1}
              min={0}
              max={2}
              value={temperature}
              onChange={(e) => setTemperature(Number(e.target.value))}
            />
          </div>
        </div>

        {testResult && (
          <div
            style={{
              padding: '10px 12px',
              borderRadius: 8,
              marginBottom: 14,
              background: testResult.ok ? 'rgba(16,185,129,0.12)' : 'rgba(244,63,94,0.12)',
              border: `1px solid ${testResult.ok ? '#059669' : '#e11d48'}`,
              fontSize: '0.84rem',
              color: testResult.ok ? '#6ee7b7' : '#fda4af',
              display: 'flex',
              alignItems: 'center',
              gap: 8,
            }}
          >
            {testResult.ok ? <CheckCircle2 size={16} /> : <AlertTriangle size={16} />}
            <div>
              <div>{testResult.message}</div>
              {testResult.reply_preview && (
                <div style={{ fontSize: '0.76rem', color: '#cbd5e1', marginTop: 2 }}>
                  模型回执: <code>{testResult.reply_preview}</code>
                </div>
              )}
            </div>
          </div>
        )}

        <div className="row-flex" style={{ justifyContent: 'flex-end' }}>
          <button className="btn" onClick={handleTest} disabled={testing}>
            {testing && <Loader2 size={14} className="spin" />} 测试连通性
          </button>
          <button className="btn btn-primary" onClick={handleSave} disabled={saving}>
            {saving && <Loader2 size={14} className="spin" />} 保存并启用大脑
          </button>
        </div>
      </div>
    </div>
  );
}
