import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Bot,
  FileCode2,
  FileText,
  Flag,
  FolderOpen,
  Play,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { api } from '../api';
import { ChallengeSummary } from '../types';
import { SimpleMarkdown } from './ChatWorkbenchPage';

interface Props {
  challenges: ChallengeSummary[];
  onRefresh: () => void;
  onAskAgent: (prompt: string) => void;
  onStartSingleSolve: (dirName: string) => Promise<void>;
}

export function ChallengesPage({ challenges, onRefresh, onAskAgent, onStartSingleSolve }: Props) {
  const [query, setQuery] = useState('');
  const [catFilter, setCatFilter] = useState('');
  const [stateFilter, setStateFilter] = useState('');
  const [selectedName, setSelectedName] = useState<string>('');
  const [detail, setDetail] = useState<any>(null);
  const [detailTab, setDetailTab] = useState<'writeup' | 'files' | 'manifest'>('writeup');
  const [activeFile, setActiveFile] = useState<any>(null);
  const [starting, setStarting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null);
  const uploadInputRef = useRef<HTMLInputElement | null>(null);

  // Create modal
  const [createOpen, setCreateOpen] = useState(false);
  const [newName, setNewName] = useState('');
  const [newCat, setNewCat] = useState('pwn');
  const [newDesc, setNewDesc] = useState('');
  const [newConn, setNewConn] = useState('');
  const [newValue, setNewValue] = useState(100);
  const [createErr, setCreateErr] = useState('');

  const categories = useMemo(() => {
    const s = new Set(challenges.map((c) => c.category || 'misc'));
    return Array.from(s).sort();
  }, [challenges]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return challenges.filter((c) => {
      if (catFilter && c.category !== catFilter) return false;
      if (stateFilter && c.state !== stateFilter) return false;
      if (q && !`${c.name} ${c.dir_name} ${c.category} ${c.description_preview || ''}`.toLowerCase().includes(q)) {
        return false;
      }
      return true;
    });
  }, [challenges, query, catFilter, stateFilter]);

  useEffect(() => {
    if (selectedName && challenges.length > 0 && !filtered.some((c) => c.dir_name === selectedName)) {
      setSelectedName(filtered[0]?.dir_name || '');
    } else if (!selectedName && filtered.length > 0) {
      setSelectedName(filtered[0].dir_name);
    }
  }, [filtered, selectedName, challenges.length]);

  useEffect(() => {
    if (!selectedName) {
      setDetail(null);
      return;
    }
    setActiveFile(null);
    api
      .getChallenge(selectedName)
      .then((d) => {
        setDetail(d);
        setDetailTab(d.has_writeup ? 'writeup' : 'files');
      })
      .catch(() => setDetail(null));
  }, [selectedName]);

  const openFile = async (relPath: string) => {
    if (!detail) return;
    try {
      const res = await api.readChallengeFile(detail.dir_name, relPath);
      setActiveFile(res);
    } catch (err: any) {
      setActiveFile({ path: relPath, content: `读取失败: ${err.message}` });
    }
  };

  const handleUploadAttachments = async (files: FileList | null) => {
    if (!detail || !files || files.length === 0) return;
    setUploading(true);
    setFeedback(null);
    try {
      for (const file of Array.from(files)) {
        const b64 = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ''));
          reader.onerror = () => reject(new Error('读取文件失败'));
          reader.readAsDataURL(file);
        });
        await api.uploadChallengeFile(detail.dir_name, file.name, b64);
      }
      setFeedback({ ok: true, text: `已上传 ${files.length} 个附件至 distfiles/ 并登记到 metadata.yml` });
      const fresh = await api.getChallenge(detail.dir_name);
      setDetail(fresh);
      onRefresh();
    } catch (err: any) {
      setFeedback({ ok: false, text: `上传失败: ${err?.message || String(err)}` });
    } finally {
      setUploading(false);
    }
  };

  const handleDeleteCurrent = async () => {
    if (!detail || deleting) return;
    if (!window.confirm(`确认删除本地题目包「${detail.name}」吗？此操作将移除 challenges/${detail.rel_path} 目录。`)) {
      return;
    }
    setDeleting(true);
    setFeedback(null);
    try {
      await api.deleteChallenge(detail.dir_name);
      const removedName = detail.name;
      setSelectedName('');
      setDetail(null);
      setFeedback({ ok: true, text: `已彻底删除题目包「${removedName}」` });
      onRefresh();
    } catch (err: any) {
      setFeedback({ ok: false, text: `删除题目失败: ${err?.message || String(err)}` });
    } finally {
      setDeleting(false);
    }
  };

  const handleCreate = async () => {
    setCreateErr('');
    try {
      const res = await api.createChallenge({
        name: newName.trim(),
        category: newCat,
        description: newDesc.trim(),
        connection_info: newConn.trim(),
        value: Number(newValue) || 100,
      });
      setCreateOpen(false);
      setNewName('');
      setNewDesc('');
      setNewConn('');
      onRefresh();
      setTimeout(() => setSelectedName(res.dir_name), 150);
    } catch (err: any) {
      setCreateErr(err.message || String(err));
    }
  };

  const solvedCount = challenges.filter((c) => c.state === 'solved').length;
  const writeupCount = challenges.filter((c) => c.has_writeup).length;

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>本地题目包与中文题解库</h1>
          <p>管理 <code>challenges/</code> 下的所有 CTF 题目、附件、EXP 脚本、验证清单与中文 Writeup</p>
        </div>
        <div className="row-flex">
          <button className="btn" onClick={onRefresh}>
            <RefreshCw size={14} /> 刷新扫描
          </button>
          <button className="btn btn-primary" onClick={() => setCreateOpen(true)}>
            <Plus size={14} /> 新建本地题目包
          </button>
        </div>
      </div>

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

      <div className="grid-4" style={{ marginBottom: 16 }}>
        <div className="kpi">
          <div className="kpi-label">本地题目总数</div>
          <div className="kpi-val">{challenges.length}</div>
        </div>
        <div className="kpi">
          <div className="kpi-label">已确认解出</div>
          <div className="kpi-val" style={{ color: '#6ee7b7' }}>{solvedCount}</div>
        </div>
        <div className="kpi">
          <div className="kpi-label">已生成中文题解</div>
          <div className="kpi-val" style={{ color: '#7dd3fc' }}>{writeupCount}</div>
        </div>
        <div className="kpi">
          <div className="kpi-label">包含 EXP 产物</div>
          <div className="kpi-val" style={{ color: '#ddd6fe' }}>
            {challenges.filter((c) => c.has_exp).length}
          </div>
        </div>
      </div>

      {/* Filters */}
      <div className="card" style={{ padding: 12 }}>
        <div className="row-flex">
          <div style={{ flex: 1, minWidth: 200, position: 'relative' }}>
            <input
              className="input"
              placeholder="搜索题目名称、目录或描述..."
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>
          <select
            className="select"
            style={{ width: 160 }}
            value={catFilter}
            onChange={(e) => setCatFilter(e.target.value)}
          >
            <option value="">全部分类</option>
            {categories.map((c) => (
              <option key={c} value={c}>{c}</option>
            ))}
          </select>
          <select
            className="select"
            style={{ width: 150 }}
            value={stateFilter}
            onChange={(e) => setStateFilter(e.target.value)}
          >
            <option value="">全部状态</option>
            <option value="solved">solved (已解)</option>
            <option value="ready">ready (待解)</option>
          </select>
        </div>
      </div>

      <div className="split-pane">
        {/* Left List */}
        <div className="card" style={{ padding: 12, maxHeight: '72vh', overflowY: 'auto' }}>
          <div className="card-title" style={{ marginBottom: 8 }}>
            <Search size={15} color="#38bdf8" /> 题目清单 ({filtered.length})
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {filtered.map((c) => (
              <button
                key={c.dir_name}
                className={`list-item-btn ${selectedName === c.dir_name ? 'active' : ''}`}
                onClick={() => setSelectedName(c.dir_name)}
              >
                <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                  <strong style={{ fontSize: '0.86rem' }}>{c.name}</strong>
                  <span className={`badge ${c.state === 'solved' ? 'badge-emerald' : 'badge-amber'}`}>
                    {c.state}
                  </span>
                </div>
                <div className="row-flex" style={{ gap: 5 }}>
                  <span className="badge badge-cyan">{c.category}</span>
                  <span className="badge badge-slate">{c.value} pts</span>
                  {c.has_writeup && <span className="badge badge-violet">Writeup</span>}
                  {c.has_exp && <span className="badge badge-emerald">EXP</span>}
                </div>
              </button>
            ))}
          </div>
        </div>

        {/* Right Detail */}
        <div className="card">
          {!detail ? (
            <div style={{ color: '#64748b', padding: 24, textAlign: 'center' }}>
              请在左侧选择一道题目查看详情、题解与文件
            </div>
          ) : (
            <>
              <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 12 }}>
                <div>
                  <h2 style={{ margin: 0, fontSize: '1.2rem', display: 'flex', alignItems: 'center', gap: 8 }}>
                    <Flag size={18} color="#38bdf8" /> {detail.name}
                  </h2>
                  <div className="row-flex" style={{ gap: 6, marginTop: 6 }}>
                    <span className="badge badge-cyan">{detail.category}</span>
                    <span className={`badge ${detail.state === 'solved' ? 'badge-emerald' : 'badge-amber'}`}>
                      {detail.state}
                    </span>
                    <span className="badge badge-slate">{detail.value} pts</span>
                    <span style={{ fontSize: '0.78rem', color: '#94a3b8' }}>
                      目录: <code>challenges/{detail.rel_path}</code>
                    </span>
                  </div>
                </div>
                <div className="row-flex" style={{ gap: 8 }}>
                  <input
                    ref={uploadInputRef}
                    type="file"
                    multiple
                    style={{ display: 'none' }}
                    onChange={(e) => {
                      handleUploadAttachments(e.target.files);
                      e.target.value = '';
                    }}
                  />
                  <button
                    className="btn"
                    disabled={uploading}
                    onClick={() => uploadInputRef.current?.click()}
                    title="上传任意题目压缩包、二进制、APK、PCAP 等附件到 distfiles/"
                  >
                    <Upload size={14} /> {uploading ? '上传中...' : '上传附件'}
                  </button>
                  <button
                    className="btn"
                    onClick={() =>
                      onAskAgent(
                        `请深度检视题目 @challenge:${detail.dir_name} 的 metadata、文件、历史证据与知识库思路，告诉我下一步求解或完善题解的最佳方案。`,
                      )
                    }
                  >
                    <Bot size={14} /> 交给 Agent
                  </button>
                  <button
                    className="btn btn-primary"
                    disabled={starting}
                    onClick={async () => {
                      setStarting(true);
                      setFeedback(null);
                      try {
                        await onStartSingleSolve(detail.rel_path || detail.dir_name);
                      } catch (err: any) {
                        setFeedback({ ok: false, text: `启动求解失败: ${err?.message || String(err)}` });
                      } finally {
                        setStarting(false);
                      }
                    }}
                  >
                    <Play size={14} /> 启动求解
                  </button>
                  <button
                    className="btn btn-danger"
                    disabled={deleting}
                    title="删除此本地题目包"
                    onClick={handleDeleteCurrent}
                  >
                    <Trash2 size={14} /> {deleting ? '删除中...' : ''}
                  </button>
                </div>
              </div>

              {detail.description && (
                <div className="code-block" style={{ marginBottom: 12, color: '#e2e8f0' }}>
                  {detail.description}
                </div>
              )}
              {detail.connection_info && (
                <div style={{ fontSize: '0.82rem', color: '#94a3b8', marginBottom: 12 }}>
                  连接目标: <code className="inline-code">{detail.connection_info}</code>
                </div>
              )}

              <div className="row-flex" style={{ gap: 6, marginBottom: 12 }}>
                <button
                  className={`btn ${detailTab === 'writeup' ? 'btn-primary' : ''}`}
                  onClick={() => setDetailTab('writeup')}
                >
                  <FileText size={14} /> 中文题解 (writeup.md)
                </button>
                <button
                  className={`btn ${detailTab === 'files' ? 'btn-primary' : ''}`}
                  onClick={() => setDetailTab('files')}
                >
                  <FolderOpen size={14} /> 文件与 EXP ({(detail.files || []).length})
                </button>
                <button
                  className={`btn ${detailTab === 'manifest' ? 'btn-primary' : ''}`}
                  onClick={() => setDetailTab('manifest')}
                >
                  <FileCode2 size={14} /> Manifest 证据清单
                </button>
              </div>

              {detailTab === 'writeup' && (
                detail.has_writeup ? (
                  <div
                    style={{
                      background: '#0b1120',
                      border: '1px solid #26334d',
                      borderRadius: 10,
                      padding: 16,
                      maxHeight: '55vh',
                      overflowY: 'auto',
                    }}
                  >
                    <SimpleMarkdown text={detail.writeup_markdown || ''} />
                  </div>
                ) : (
                  <div style={{ color: '#94a3b8', padding: 18 }}>
                    该题目尚未生成 <code>writeup.md</code>。你可以点击上方「启动单题 Swarm 求解」或在对话中让 Agent 补全题解。
                  </div>
                )
              )}

              {detailTab === 'files' && (
                <div className="grid-2">
                  <div style={{ maxHeight: 380, overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: 4 }}>
                    {(detail.files || []).map((f: any) => (
                      <button
                        key={f.path}
                        className={`list-item-btn ${activeFile?.path === f.path ? 'active' : ''}`}
                        style={{ padding: '7px 10px' }}
                        onClick={() => openFile(f.path)}
                      >
                        <div className="row-flex" style={{ justifyContent: 'space-between' }}>
                          <span style={{ fontSize: '0.8rem', fontFamily: 'monospace' }}>{f.path}</span>
                          <span style={{ fontSize: '0.72rem', color: '#64748b' }}>{f.bytes} B</span>
                        </div>
                      </button>
                    ))}
                  </div>
                  <div>
                    {activeFile ? (
                      <>
                        <div style={{ fontSize: '0.78rem', color: '#94a3b8', marginBottom: 6 }}>
                          文件预览: <code>{activeFile.path}</code>
                        </div>
                        <pre className="code-block" style={{ maxHeight: 360 }}>
                          {activeFile.binary ? activeFile.preview : activeFile.content}
                        </pre>
                      </>
                    ) : (
                      <div style={{ color: '#64748b', padding: 16, fontSize: '0.84rem' }}>
                        点击左侧任意源码、脚本或文本文件即可预览内容
                      </div>
                    )}
                  </div>
                </div>
              )}

              {detailTab === 'manifest' && (
                <pre className="code-block" style={{ maxHeight: 420 }}>
                  {Object.keys(detail.manifest || {}).length > 0
                    ? JSON.stringify(detail.manifest, null, 2)
                    : '暂无 solution/manifest.json 记录'}
                </pre>
              )}
            </>
          )}
        </div>
      </div>

      {/* Create Local Challenge Modal */}
      {createOpen && (
        <div className="modal-backdrop" onClick={() => setCreateOpen(false)}>
          <div className="modal-panel" onClick={(e) => e.stopPropagation()}>
            <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 14 }}>
              <strong>新建本地 CTF 题目包（metadata.yml）</strong>
              <button className="icon-btn" onClick={() => setCreateOpen(false)}>
                <X size={16} />
              </button>
            </div>
            <div className="grid-2" style={{ marginBottom: 10 }}>
              <div>
                <label className="field-label">题目名称 *</label>
                <input className="input" value={newName} onChange={(e) => setNewName(e.target.value)} placeholder="例如: baby-heap-2026" />
              </div>
              <div>
                <label className="field-label">题目分类</label>
                <select className="select" value={newCat} onChange={(e) => setNewCat(e.target.value)}>
                  <option value="pwn">pwn</option>
                  <option value="web">web</option>
                  <option value="reverse">reverse</option>
                  <option value="crypto">crypto</option>
                  <option value="misc">misc</option>
                  <option value="ai">ai</option>
                </select>
              </div>
            </div>
            <div className="grid-2" style={{ marginBottom: 10 }}>
              <div>
                <label className="field-label">远程连接信息（可选）</label>
                <input className="input" value={newConn} onChange={(e) => setNewConn(e.target.value)} placeholder="nc 127.0.0.1 9999 或 http://..." />
              </div>
              <div>
                <label className="field-label">分值</label>
                <input className="input" type="number" value={newValue} onChange={(e) => setNewValue(Number(e.target.value))} />
              </div>
            </div>
            <div style={{ marginBottom: 12 }}>
              <label className="field-label">题目描述</label>
              <textarea className="textarea" rows={4} value={newDesc} onChange={(e) => setNewDesc(e.target.value)} placeholder="粘贴题目描述、提示或环境说明..." />
            </div>
            {createErr && <div style={{ color: '#fda4af', fontSize: '0.82rem', marginBottom: 10 }}>{createErr}</div>}
            <div className="row-flex" style={{ justifyContent: 'flex-end' }}>
              <button className="btn" onClick={() => setCreateOpen(false)}>取消</button>
              <button className="btn btn-primary" disabled={!newName.trim()} onClick={handleCreate}>
                创建题目包
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
