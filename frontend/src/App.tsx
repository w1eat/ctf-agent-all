import { useEffect, useState } from 'react';
import {
  BookOpen,
  Bot,
  Brain,
  Flag,
  MessageSquare,
  MessageSquarePlus,
  Plug,
  Radio,
  Settings,
  Shield,
  Trash2,
} from 'lucide-react';
import { api } from './api';
import { AgentProfile, ChallengeSummary, ChatThread, EnvironmentInfo, SolveJob } from './types';
import { BrainConfigModal } from './components/BrainConfigModal';
import { ChatWorkbenchPage } from './pages/ChatWorkbenchPage';
import { AgentsPage } from './pages/AgentsPage';
import { ChallengesPage } from './pages/ChallengesPage';
import { SolveWorkbenchPage } from './pages/SolveWorkbenchPage';
import { KnowledgePage } from './pages/KnowledgePage';
import { McpHubPage } from './pages/McpHubPage';
import { SettingsPage } from './pages/SettingsPage';

type TabKey = 'chat' | 'agents' | 'challenges' | 'solve' | 'knowledge' | 'mcp' | 'settings';

export function App() {
  const [tab, setTab] = useState<TabKey>('chat');
  const [env, setEnv] = useState<EnvironmentInfo | null>(null);
  const [brainConfig, setBrainConfig] = useState<any>(null);
  const [runtimeSettings, setRuntimeSettings] = useState<any>(null);
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [brainModalOpen, setBrainModalOpen] = useState(false);
  const [agents, setAgents] = useState<AgentProfile[]>([]);
  const [toolGroups, setToolGroups] = useState<Record<string, any>>({});
  const [agentTemplates, setAgentTemplates] = useState<any[]>([]);
  const [activeAgentId, setActiveAgentId] = useState<string>('ctco');
  const [challenges, setChallenges] = useState<ChallengeSummary[]>([]);
  const [jobs, setJobs] = useState<SolveJob[]>([]);
  const [historicalRuns, setHistoricalRuns] = useState<any[]>([]);
  const [recentTraces, setRecentTraces] = useState<any[]>([]);
  const [threads, setThreads] = useState<ChatThread[]>([]);
  const [activeThreadId, setActiveThreadId] = useState<string | null>(() => {
    try {
      return localStorage.getItem('ctf_agent_active_thread_id') || null;
    } catch {
      return null;
    }
  });
  const [runningThreadIds, setRunningThreadIds] = useState<string[]>([]);
  const [settingsSubTab, setSettingsSubTab] = useState<string | undefined>(undefined);
  const [chatDraftPrompt, setChatDraftPrompt] = useState<string>('');
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);

  useEffect(() => {
    try {
      if (activeThreadId) localStorage.setItem('ctf_agent_active_thread_id', activeThreadId);
      else localStorage.removeItem('ctf_agent_active_thread_id');
    } catch {
      // ignore
    }
  }, [activeThreadId]);

  const refreshHealth = () => {
    api.health().then((r) => setEnv(r.environment)).catch(() => {});
  };

  const refreshChallenges = () => {
    api.listChallenges().then((r) => setChallenges(r.challenges || [])).catch(() => {});
  };

  const refreshAgents = () => {
    api
      .listAgents()
      .then((r) => {
        setAgents(r.agents || []);
        setToolGroups(r.tool_groups || {});
        setAgentTemplates(r.templates || []);
      })
      .catch(() => {});
  };

  const refreshJobs = () => {
    api
      .listJobs()
      .then((r) => {
        setJobs(r.jobs || []);
        setHistoricalRuns(r.historical_runs || []);
        setRecentTraces(r.recent_traces || []);
      })
      .catch(() => {});
  };

  const refreshThreads = async () => {
    try {
      const list = await api.listChatThreads();
      setThreads(list);
      return list;
    } catch {
      return [];
    }
  };

  useEffect(() => {
    refreshHealth();
    refreshAgents();
    refreshChallenges();
    refreshJobs();
    api.getBrain().then((r) => setBrainConfig(r.config)).catch(() => {});
    api
      .getSettings()
      .then((r) => {
        setRuntimeSettings(r.settings);
        setAvailableModels(r.available_solver_models || []);
      })
      .catch(() => {});
    refreshThreads().then((list) => {
      if (list.length === 0) {
        setActiveThreadId(null);
        try {
          localStorage.removeItem('ctf_agent_active_thread_id');
        } catch {
          // ignore
        }
        return;
      }
      const saved = (() => {
        try {
          return localStorage.getItem('ctf_agent_active_thread_id');
        } catch {
          return null;
        }
      })();
      if (saved && list.some((t: any) => t.id === saved)) {
        setActiveThreadId(saved);
      } else {
        const runningFirst = list.find((t: any) => t.is_running);
        setActiveThreadId((runningFirst || list[0]).id);
      }
    });
  }, []);

  const handlePatchSettings = async (patch: Record<string, any>) => {
    const res = await api.updateSettings(patch);
    setRuntimeSettings(res.settings);
  };

  const handleResetSettings = async () => {
    const res = await api.resetSettings();
    setRuntimeSettings(res.settings);
  };

  const handleNewChat = async () => {
    const thr = await api.createChatThread({
      title: '新 CTCO 协调对话',
      agent_id: activeAgentId || 'ctco',
    });
    setThreads((prev) => [thr, ...prev]);
    setActiveThreadId(thr.id);
    setTab('chat');
  };

  const handleEnsureThread = async (challengeName?: string | null, agentId?: string): Promise<string> => {
    if (activeThreadId) return activeThreadId;
    const thr = await api.createChatThread({
      title: '新 CTCO 协调对话',
      challenge_name: challengeName || null,
      agent_id: agentId || activeAgentId || 'ctco',
    });
    setThreads((prev) => [thr, ...prev]);
    setActiveThreadId(thr.id);
    return thr.id;
  };

  const handleDeleteThread = async (id: string, e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      await api.deleteChatThread(id);
      setThreads((prev) => {
        const next = prev.filter((t) => t.id !== id);
        setActiveThreadId((cur) => (cur === id ? next[0]?.id || null : cur));
        return next;
      });
      setRunningThreadIds((prev) => prev.filter((x) => x !== id));
      void refreshJobs();
    } catch {
      void refreshThreads();
    }
  };

  const handleAskAgent = (prompt: string) => {
    setChatDraftPrompt(prompt);
    setTab('chat');
  };

  const brainReady = Boolean(brainConfig?.configured);
  const activeJobsCount = jobs.filter((j) => j.running).length;

  return (
    <div className="layout">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-title">
            <Shield size={20} color="#38bdf8" /> CTCO
          </div>
          <div className="brand-sub">多模型 CTF 协调器与自定义 Agent 工坊</div>
        </div>

        <button
          className="btn btn-primary"
          style={{ width: '100%', justifyContent: 'center', marginBottom: 6 }}
          onClick={handleNewChat}
        >
          <MessageSquarePlus size={16} /> 新建 CTCO 协调对话
        </button>

        {/* Thread History */}
        <div className="sidebar-section-label">历史作战对话</div>
        <div className="thread-list">
          {threads.length === 0 ? (
            <div style={{ fontSize: '0.76rem', color: '#64748b', padding: '6px 10px' }}>
              暂无对话，点击上方新建或直接发指令
            </div>
          ) : (
            threads.map((t) => (
              <div
                key={t.id}
                className={`thread-item ${tab === 'chat' && activeThreadId === t.id ? 'active' : ''}`}
                onClick={() => {
                  setActiveThreadId(t.id);
                  setTab('chat');
                }}
              >
                <MessageSquare size={14} style={{ flexShrink: 0 }} />
                <span className="thread-title">{t.title}</span>
                {(t.is_running || runningThreadIds.includes(t.id)) && (
                  <span className="dot green" title="该对话正在后台持续执行" style={{ flexShrink: 0 }} />
                )}
                <button
                  className="thread-del"
                  title="删除对话"
                  onClick={(e) => handleDeleteThread(t.id, e)}
                >
                  <Trash2 size={13} />
                </button>
              </div>
            ))
          )}
        </div>

        {/* LLM Brain Status Card */}
        <button
          className={`sidebar-brain-card ${brainReady ? 'ready' : 'unconfigured'}`}
          onClick={() => setBrainModalOpen(true)}
        >
          <div className="row-flex" style={{ justifyContent: 'space-between', width: '100%' }}>
            <span className="row-flex" style={{ gap: 6, fontWeight: 600, fontSize: '0.8rem' }}>
              <Brain size={15} /> {brainReady ? '大脑已就绪' : '配置大脑模型'}
            </span>
            <span className={`dot ${brainReady ? 'green' : 'amber'}`} />
          </div>
          <div style={{ fontSize: '0.74rem', color: '#94a3b8', marginTop: 3, textAlign: 'left' }}>
            {brainReady ? `${brainConfig.provider} · ${brainConfig.model}` : '接入 DeepSeek / OpenAI / Ollama'}
          </div>
        </button>

        {/* Control Plane Navigation */}
        <div className="sidebar-section-label">CTCO 协调与管理工具</div>
        <button
          className={`nav-btn ${tab === 'agents' ? 'active' : ''}`}
          onClick={() => {
            refreshAgents();
            setTab('agents');
          }}
        >
          <Bot size={16} /> Agent 中心 ({agents.length})
        </button>
        <button
          className={`nav-btn ${tab === 'challenges' ? 'active' : ''}`}
          onClick={() => {
            refreshChallenges();
            setTab('challenges');
          }}
        >
          <Flag size={16} /> 题目与中文题解 ({challenges.length})
        </button>
        <button
          className={`nav-btn ${tab === 'solve' ? 'active' : ''}`}
          onClick={() => {
            refreshJobs();
            setTab('solve');
          }}
        >
          <Radio size={16} /> 求解任务与监控
          {activeJobsCount > 0 && (
            <span className="badge badge-emerald" style={{ marginLeft: 'auto', fontSize: '0.68rem' }}>
              {activeJobsCount} 运行中
            </span>
          )}
        </button>
        <button
          className={`nav-btn ${tab === 'knowledge' ? 'active' : ''}`}
          onClick={() => setTab('knowledge')}
        >
          <BookOpen size={16} /> 离线知识库与草稿
          {env && env.inbox_drafts > 0 && (
            <span className="badge badge-amber" style={{ marginLeft: 'auto', fontSize: '0.68rem' }}>
              {env.inbox_drafts} 待审
            </span>
          )}
        </button>
        <button className={`nav-btn ${tab === 'mcp' ? 'active' : ''}`} onClick={() => setTab('mcp')}>
          <Plug size={16} /> MCP 工具链与审计
        </button>
        <button
          className={`nav-btn ${tab === 'settings' ? 'active' : ''}`}
          onClick={() => {
            setSettingsSubTab(undefined);
            setTab('settings');
          }}
        >
          <Settings size={16} /> 系统设置
          {runtimeSettings && (
            <span className="badge badge-slate" style={{ marginLeft: 'auto', fontSize: '0.67rem' }}>
              {runtimeSettings.agent_mode === 'swarm_race'
                ? 'swarm'
                : runtimeSettings.agent_mode === 'plan' || runtimeSettings.agent_mode === 'parallel'
                  ? 'plan'
                  : 'auto'}
            </span>
          )}
        </button>

        <div className="env-pill">
          <div style={{ fontWeight: 600, color: '#cbd5e1', marginBottom: 2 }}>本机作战环境</div>
          <div>
            题库: {env ? `${env.challenges_solved}/${env.challenges_total} 已解 · ${env.writeups_count} 题解` : '探测中'}
          </div>
          <div>
            Docker: {env?.docker_available ? '✓' : '未检测'} · MCP:{' '}
            {env?.solver_mcp_servers?.length ? env.solver_mcp_servers.join('/') : '未配置'}
          </div>
        </div>
      </aside>

      <main className={`main-area ${tab === 'chat' ? 'chat-mode' : ''}`}>
        {/* Keep ChatWorkbenchPage mounted across tab switches so SSE streams stay live */}
        <div style={{ display: tab === 'chat' ? 'block' : 'none', height: '100%' }}>
          <ChatWorkbenchPage
            isVisible={tab === 'chat'}
            threadId={activeThreadId}
            brainConfig={brainConfig}
            settings={runtimeSettings}
            agents={agents}
            activeAgentId={activeAgentId}
            onChangeActiveAgent={setActiveAgentId}
            challenges={challenges}
            jobs={jobs}
            externalDraftPrompt={chatDraftPrompt}
            onConsumeExternalDraft={() => setChatDraftPrompt('')}
            onPatchSettings={handlePatchSettings}
            onOpenBrainModal={() => setBrainModalOpen(true)}
            onOpenSettings={(sub) => {
              setSettingsSubTab(sub);
              setTab('settings');
            }}
            onNavigateTab={(t) => setTab(t as TabKey)}
            onSelectThread={(tid) => {
              setActiveThreadId(tid);
              setTab('chat');
              refreshThreads();
            }}
            onNewChat={handleNewChat}
            onThreadMutated={() => {
              refreshThreads();
              refreshChallenges();
              refreshHealth();
            }}
            onRefreshJobs={() => {
              refreshJobs();
              refreshHealth();
            }}
            onRunningThreadsChange={setRunningThreadIds}
            onEnsureThread={handleEnsureThread}
          />
        </div>

        {tab === 'agents' && (
          <AgentsPage
            agents={agents}
            toolGroups={toolGroups}
            templates={agentTemplates}
            onRefresh={() => {
              void api.listAgents().then((r) => {
                setAgents(r.agents || []);
                setToolGroups(r.tool_groups || {});
                setAgentTemplates(r.templates || []);
                if (activeAgentId && !(r.agents || []).some((a: any) => a.id === activeAgentId)) {
                  setActiveAgentId('ctco');
                }
              }).catch(() => {});
            }}
            onUseInChat={async (aid) => {
              setActiveAgentId(aid);
              if (activeThreadId) {
                await api.updateChatThread(activeThreadId, { agent_id: aid }).catch(() => {});
              }
              setTab('chat');
            }}
          />
        )}

        {tab === 'challenges' && (
          <ChallengesPage
            challenges={challenges}
            onRefresh={() => {
              refreshChallenges();
              refreshHealth();
            }}
            onAskAgent={handleAskAgent}
            onStartSingleSolve={async (dirName) => {
              const job = await api.startJob({ mode: 'single', challenge: dirName });
              refreshJobs();
              setSelectedJobId(job.run_id);
              setTab('solve');
            }}
          />
        )}

        {tab === 'solve' && (
          <SolveWorkbenchPage
            agents={agents}
            challenges={challenges}
            jobs={jobs}
            historicalRuns={historicalRuns}
            recentTraces={recentTraces}
            availableModels={availableModels}
            settings={runtimeSettings}
            initialRunId={selectedJobId}
            onRefresh={() => {
              refreshJobs();
              refreshHealth();
            }}
          />
        )}

        {tab === 'knowledge' && <KnowledgePage onAskAgent={handleAskAgent} onMutated={refreshHealth} />}

        {tab === 'mcp' && (
          <McpHubPage
            historicalRuns={historicalRuns}
            onAskAgent={handleAskAgent}
            onOpenJobLog={(rid) => {
              refreshJobs();
              setSelectedJobId(rid);
              setTab('solve');
            }}
          />
        )}

        {tab === 'settings' && (
          <SettingsPage
            settings={runtimeSettings}
            brainConfig={brainConfig}
            agents={agents}
            availableModels={availableModels}
            initialSubTab={settingsSubTab}
            onPatchSettings={handlePatchSettings}
            onResetSettings={handleResetSettings}
            onOpenBrainModal={() => setBrainModalOpen(true)}
          />
        )}
      </main>

      <BrainConfigModal
        open={brainModalOpen}
        onClose={() => setBrainModalOpen(false)}
        onSaved={(cfg) => setBrainConfig(cfg)}
      />
    </div>
  );
}
