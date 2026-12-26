import { useEffect, useState } from 'react';
import { BookOpen, Bot, CheckCircle2, CloudDownload, FileText, RefreshCw, Search, Trash2 } from 'lucide-react';
import { api } from '../api';
import { SimpleMarkdown } from './ChatWorkbenchPage';

interface Props {
  onAskAgent: (prompt: string) => void;
  onMutated?: () => void;
}

export function KnowledgePage({ onAskAgent, onMutated }: Props) {
  const [status, setStatus] = useState<any>(null);
  const [query, setQuery] = useState('');
  const [kindFilter, setKindFilter] = useState('');
  const [searchHits, setSearchHits] = useState<any[]>([]);
  const [searching, setSearching] = useState(false);
  const [docView, setDocView] = useState<{ title: string; content: string; id?: string } | null>(null);
  const [selectedInbox, setSelectedInbox] = useState<string>('');
  const [inboxContent, setInboxContent] = useState<string>('');
  const [syncRef, setSyncRef] = useState('main');
  const [syncing, setSyncing] = useState(false);
  const [approving, setApproving] = useState(false);
  const [discarding, setDiscarding] = useState(false);
  const [reindexing, setReindexing] = useState(false);
  const [toast, setToast] = useState<{ ok: boolean; text: string } | null>(null);

  const loadStatus = () => {
    api.knowledgeStatus().then(setStatus).catch(() => {});
  };

  useEffect(() => {
    loadStatus();
  }, []);

  const handleSearch = async () => {
    if (!query.trim()) return;
    setSearching(true);
    setToast(null);
    try {
      const res = await api.knowledgeSearch(query.trim(), kindFilter);
      const hits = Array.isArray(res) ? res : res?.results || res?.hits || [];
      setSearchHits(hits);
    } catch (err: any) {
      setToast({ ok: false, text: `检索失败: ${err?.message || String(err)}` });
    } finally {
      setSearching(false);
    }
  };

  const openDoc = async (docId: string, title: string) => {
    try {
      const res = await api.knowledgeRead(docId, 1, 200);
      setDocView({ title, content: res.content || res.text || JSON.stringify(res, null, 2), id: docId });
    } catch (err: any) {
      setDocView({ title, content: `读取失败: ${err.message}` });
    }
  };

  const openInboxDraft = async (filename: string) => {
    setSelectedInbox(filename);
    setToast(null);
    try {
      const res = await api.knowledgeInboxRead(filename);
      setInboxContent(res.content || '');
    } catch (err: any) {
      setInboxContent('');
      setToast({ ok: false, text: `读取草稿失败: ${err?.message || String(err)}` });
    }
  };

  const approveDraft = async (filename: string) => {
    if (approving) return;
    setApproving(true);
    setToast(null);
    try {
      const res = await api.knowledgeApprove(filename, true);
      if (res.ok) {
        setToast({ ok: true, text: `已批准入库并重建本地索引：${filename}` });
        setSelectedInbox('');
        setInboxContent('');
        loadStatus();
        onMutated?.();
      } else {
        setToast({ ok: false, text: res.error || '入库失败' });
      }
    } catch (err: any) {
      setToast({ ok: false, text: `入库失败: ${err?.message || String(err)}` });
    } finally {
      setApproving(false);
    }
  };

  const discardDraft = async (filename: string) => {
    if (discarding) return;
    if (!window.confirm(`确认丢弃待审草稿「${filename}」吗？`)) return;
    setDiscarding(true);
    setToast(null);
    try {
      const res = await api.knowledgeInboxDelete(filename);
      if (res.ok) {
        setToast({ ok: true, text: `已删除草稿：${filename}` });
        setSelectedInbox('');
        setInboxContent('');
        loadStatus();
        onMutated?.();
      } else {
        setToast({ ok: false, text: res.error || '删除草稿失败' });
      }
    } catch (err: any) {
      setToast({ ok: false, text: `删除草稿失败: ${err?.message || String(err)}` });
    } finally {
      setDiscarding(false);
    }
  };

  const reindexLocal = async () => {
    if (reindexing) return;
    setReindexing(true);
    setToast(null);
    try {
      const res = await api.knowledgeIndexLocal();
      setToast({
        ok: Boolean(res.ok),
        text: res.ok ? '已重建本地精选知识库 FTS5 索引' : res.error || '重建失败',
      });
      loadStatus();
    } catch (err: any) {
      setToast({ ok: false, text: `重建索引失败: ${err?.message || String(err)}` });
    } finally {
      setReindexing(false);
    }
  };

  const handleSyncExternal = async () => {
    setSyncing(true);
    setToast(null);
    try {
      const res = await api.knowledgeSync(syncRef.trim() || 'main');
      setToast({
        ok: Boolean(res.ok),
        text: res.ok
          ? `上游 CTF 知识快照同步完成 (${res.result?.snapshot_id || 'ok'})`
          : res.error || '同步失败',
      });
      loadStatus();
    } catch (err: any) {
      setToast({ ok: false, text: `同步失败: ${err?.message || String(err)}` });
    } finally {
      setSyncing(false);
    }
  };

  const drafts = status?.inbox_drafts || [];
  const localDocs = status?.local_docs || [];

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>离线 CTF 知识库与 Inbox 草稿审阅</h1>
          <p>FTS5 离线检索、上游知识快照同步、本地索引重建与待审经验草稿一键入库</p>
        </div>
        <div className="row-flex">
          <input
            className="input"
            style={{ width: 120 }}
            value={syncRef}
            onChange={(e) => setSyncRef(e.target.value)}
            placeholder="main"
            title="Git 分支 / Tag / Commit"
          />
          <button className="btn" disabled={syncing} onClick={handleSyncExternal}>
            <CloudDownload size={14} /> {syncing ? '同步中...' : '同步上游快照'}
          </button>
          <button className="btn" disabled={reindexing} onClick={reindexLocal}>
            <RefreshCw size={14} /> {reindexing ? '重建中...' : '重建本地索引'}
          </button>
          <button
            className="btn btn-primary"
            onClick={() =>
              onAskAgent('请帮我盘点 knowledge/inbox/ 里的待审草稿，按技术价值排序并推荐值得入库的几篇。')
            }
          >
            <Bot size={14} /> 让 Agent 协助审稿
          </button>
        </div>
      </div>

      {toast && (
        <div
          className="card"
          style={{
            borderColor: toast.ok ? '#10b981' : '#f43f5e',
            color: toast.ok ? '#6ee7b7' : '#fda4af',
            padding: 12,
          }}
        >
          {toast.text}
        </div>
      )}

      <div className="grid-3" style={{ marginBottom: 16 }}>
        <div className="kpi">
          <div className="kpi-label">精选本地知识文档</div>
          <div className="kpi-val">{localDocs.length}</div>
        </div>
        <div className="kpi">
          <div className="kpi-label">待审阅 Inbox 草稿</div>
          <div className="kpi-val" style={{ color: '#fcd34d' }}>{drafts.length}</div>
        </div>
        <div className="kpi">
          <div className="kpi-label">外部快照文档数</div>
          <div className="kpi-val" style={{ color: '#7dd3fc' }}>
            {status?.external?.document_count ?? 0}
          </div>
        </div>
      </div>

      {/* Offline Search */}
      <div className="card">
        <div className="card-title">
          <Search size={16} color="#38bdf8" /> 离线全文检索
        </div>
        <div className="row-flex" style={{ marginBottom: 12 }}>
          <input
            className="input"
            style={{ flex: 1 }}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && handleSearch()}
            placeholder="输入关键词，如: postgresql, android jni, snakeyaml, prompt injection, mt19937..."
          />
          <select
            className="select"
            style={{ width: 150 }}
            value={kindFilter}
            onChange={(e) => setKindFilter(e.target.value)}
          >
            <option value="">全部文档类型</option>
            <option value="article">article</option>
            <option value="writeup">writeup</option>
            <option value="cheatsheet">cheatsheet</option>
            <option value="tool">tool</option>
            <option value="script">script</option>
          </select>
          <button className="btn btn-primary" disabled={searching} onClick={handleSearch}>
            {searching ? '检索中...' : '检索'}
          </button>
        </div>

        {searchHits.length > 0 && (
          <div className="grid-2">
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              {searchHits.map((h: any, i: number) => (
                <button
                  key={h.document_id || i}
                  className="list-item-btn"
                  onClick={() => openDoc(h.document_id, h.title || h.document_id)}
                >
                  <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 4 }}>
                    <strong style={{ fontSize: '0.85rem' }}>{h.title || h.document_id}</strong>
                    <span className="badge badge-cyan">{h.source || h.kind || 'doc'}</span>
                  </div>
                  <div style={{ fontSize: '0.78rem', color: '#94a3b8' }}>
                    {String(h.snippet || h.summary || '').slice(0, 140)}
                  </div>
                </button>
              ))}
            </div>
            <div>
              {docView ? (
                <div style={{ background: '#0b1120', border: '1px solid #26334d', borderRadius: 10, padding: 14, maxHeight: 380, overflowY: 'auto' }}>
                  <div style={{ fontWeight: 700, marginBottom: 8 }}>{docView.title}</div>
                  <SimpleMarkdown text={docView.content} />
                </div>
              ) : (
                <div style={{ color: '#64748b', padding: 16 }}>点击左侧检索结果阅读原文</div>
              )}
            </div>
          </div>
        )}
      </div>

      {/* Inbox Draft Review */}
      <div className="split-pane">
        <div className="card" style={{ padding: 12, maxHeight: 520, overflowY: 'auto' }}>
          <div className="card-title">
            <FileText size={15} color="#f59e0b" /> knowledge/inbox/ 待审草稿 ({drafts.length})
          </div>
          {drafts.length === 0 ? (
            <div style={{ color: '#64748b', fontSize: '0.84rem', padding: 10 }}>暂无待审草稿</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              {drafts.map((d: any) => (
                <button
                  key={d.filename}
                  className={`list-item-btn ${selectedInbox === d.filename ? 'active' : ''}`}
                  onClick={() => openInboxDraft(d.filename)}
                >
                  <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 3 }}>
                    <strong style={{ fontSize: '0.84rem' }}>{d.title}</strong>
                    <span
                      className={`badge ${d.verification_status === 'verified' ? 'badge-emerald' : 'badge-amber'}`}
                      style={{ fontSize: '0.67rem' }}
                    >
                      {d.verification_status === 'verified' ? '已验证' : '待人工核验'}
                    </span>
                  </div>
                  <div style={{ fontSize: '0.74rem', color: '#94a3b8', marginTop: 2 }}>
                    <code>{d.filename}</code> · {d.bytes} B
                  </div>
                </button>
              ))}
            </div>
          )}
        </div>

        <div className="card">
          {selectedInbox ? (
            <>
              <div className="row-flex" style={{ justifyContent: 'space-between', marginBottom: 12 }}>
                <div className="card-title" style={{ margin: 0 }}>
                  <BookOpen size={16} color="#38bdf8" /> {selectedInbox}
                </div>
                <div className="row-flex" style={{ gap: 8 }}>
                  <button className="btn btn-danger" disabled={discarding || approving} onClick={() => discardDraft(selectedInbox)}>
                    <Trash2 size={14} /> {discarding ? '丢弃中...' : '丢弃草稿'}
                  </button>
                  <button className="btn btn-primary" disabled={approving || discarding} onClick={() => approveDraft(selectedInbox)}>
                    <CheckCircle2 size={14} /> {approving ? '入库与建索引中...' : '批准入库并重建索引'}
                  </button>
                </div>
              </div>
              <div
                style={{
                  background: '#0b1120',
                  border: '1px solid #26334d',
                  borderRadius: 10,
                  padding: 14,
                  maxHeight: 440,
                  overflowY: 'auto',
                }}
              >
                <SimpleMarkdown text={inboxContent} />
              </div>
            </>
          ) : (
            <div style={{ color: '#64748b', padding: 24, textAlign: 'center' }}>
              点击左侧 <code>knowledge/inbox/</code> 草稿预览全文，确认后一键批准入库或丢弃
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
