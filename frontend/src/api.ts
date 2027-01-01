const BASE = '';
const UI_TOKEN_STORAGE_KEY = 'ctco_ui_token';

// Auto-capture ?token=... on initial browser load when launched with --ui-token
if (typeof window !== 'undefined') {
  try {
    const params = new URLSearchParams(window.location.search);
    const urlTok = (params.get('token') || params.get('ui_token') || '').trim();
    if (urlTok) {
      window.localStorage.setItem(UI_TOKEN_STORAGE_KEY, urlTok);
      params.delete('token');
      params.delete('ui_token');
      const cleanQs = params.toString();
      const cleanUrl =
        window.location.pathname + (cleanQs ? `?${cleanQs}` : '') + window.location.hash;
      window.history.replaceState({}, '', cleanUrl);
    }
  } catch {
    // ignore storage errors
  }
}

export function getUiToken(): string {
  if (typeof window === 'undefined') return '';
  try {
    return (window.localStorage.getItem(UI_TOKEN_STORAGE_KEY) || '').trim();
  } catch {
    return '';
  }
}

export function setUiToken(token: string): void {
  if (typeof window === 'undefined') return;
  try {
    const clean = token.trim();
    if (clean) {
      window.localStorage.setItem(UI_TOKEN_STORAGE_KEY, clean);
    } else {
      window.localStorage.removeItem(UI_TOKEN_STORAGE_KEY);
    }
  } catch {
    // ignore
  }
}

function authHeaders(): Record<string, string> {
  const tok = getUiToken();
  return tok ? { 'X-CTCO-Token': tok } : {};
}

export function buildAuthedUrl(path: string): string {
  const tok = getUiToken();
  if (!tok) return `${BASE}${path}`;
  const sep = path.includes('?') ? '&' : '?';
  return `${BASE}${path}${sep}token=${encodeURIComponent(tok)}`;
}

let promptingToken = false;
let lastPromptCancelledAt = 0;

function promptForUiTokenOnce(sentToken: string): boolean {
  if (typeof window === 'undefined') return false;
  // Another parallel 401 handler already captured a fresh token; retry silently without prompting again.
  const latest = getUiToken();
  if (latest && latest !== sentToken) return true;
  if (promptingToken) return false;
  // Avoid nagging the user with N consecutive prompts when parallel startup requests all 401 after Cancel.
  if (Date.now() - lastPromptCancelledAt < 5000) return false;
  promptingToken = true;
  try {
    const entered = window.prompt(
      '当前 CTCO 控制台已启用访问口令保护（CTCO_UI_TOKEN），请输入访问口令：',
      latest,
    );
    if (entered && entered.trim()) {
      setUiToken(entered.trim());
      lastPromptCancelledAt = 0;
      return true;
    }
    lastPromptCancelledAt = Date.now();
    return false;
  } finally {
    promptingToken = false;
  }
}

async function req<T>(url: string, init?: RequestInit, retried = false): Promise<T> {
  const sentToken = getUiToken();
  const { headers: initHeaders, ...restInit } = init || {};
  const resp = await fetch(`${BASE}${url}`, {
    ...restInit,
    headers: {
      'Content-Type': 'application/json',
      ...authHeaders(),
      ...(initHeaders || {}),
    },
  });
  if (resp.status === 401 && !retried && promptForUiTokenOnce(sentToken)) {
    return req<T>(url, init, true);
  }
  if (!resp.ok) {
    const txt = await resp.text();
    let detail = txt;
    try {
      const parsed = JSON.parse(txt);
      if (parsed && typeof parsed.error === 'string' && parsed.error) {
        detail = parsed.error;
      }
    } catch {
      // keep raw text
    }
    throw new Error(detail || `HTTP ${resp.status}`);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  health: () => req<{ ok: boolean; environment: any }>('/api/health'),
  doctor: () =>
    req<{ ok: boolean; token_cost: number; active_jobs: number; checks: Array<{ id: string; name: string; ok: boolean; detail: string }> }>(
      '/api/doctor',
    ),

  // Brain & Settings
  getBrain: () => req<{ config: any; presets: any[] }>('/api/brain'),
  updateBrain: (body: any) => req<any>('/api/brain', { method: 'PUT', body: JSON.stringify(body) }),
  testBrain: (body?: any) =>
    req<any>('/api/brain/test', { method: 'POST', body: JSON.stringify(body || {}) }),
  ollamaModels: (baseUrl = 'http://127.0.0.1:11434') =>
    req<{ available: boolean; models: string[] }>(
      `/api/brain/ollama-models?base_url=${encodeURIComponent(baseUrl)}`,
    ),
  getSettings: () =>
    req<{ settings: any; effort_presets: any; expert_domains: any; available_solver_models: string[] }>(
      '/api/settings',
    ),
  updateSettings: (patch: Record<string, any>) =>
    req<{ ok: boolean; settings: any }>('/api/settings', { method: 'PUT', body: JSON.stringify(patch) }),
  resetSettings: () => req<{ ok: boolean; settings: any }>('/api/settings/reset', { method: 'POST' }),
  getEnvConfig: () => req<{ config: any }>('/api/env-config'),
  updateEnvConfig: (patch: Record<string, any>) =>
    req<{ ok: boolean; config: any }>('/api/env-config', { method: 'PUT', body: JSON.stringify(patch) }),

  // Long-Term Memories
  listMemories: () => req<any[]>('/api/memories'),
  addMemory: (body: { content: string; category?: string }) =>
    req<any>('/api/memories', { method: 'POST', body: JSON.stringify(body) }),
  deleteMemory: (id: string) => req<any>(`/api/memories/${id}`, { method: 'DELETE' }),
  clearMemories: () => req<any>('/api/memories', { method: 'DELETE' }),

  // Conversational Coordinator Threads
  listChatThreads: () => req<any[]>('/api/chat/threads'),
  createChatThread: (body?: { title?: string; challenge_name?: string | null; agent_id?: string }) =>
    req<any>('/api/chat/threads', { method: 'POST', body: JSON.stringify(body || {}) }),
  getChatThread: (threadId: string) =>
    req<{ thread: any; messages: any[]; active_run?: any }>(`/api/chat/threads/${threadId}`),
  updateChatThread: (
    threadId: string,
    body: { title?: string; challenge_name?: string | null; agent_id?: string },
  ) => req<any>(`/api/chat/threads/${threadId}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteChatThread: (threadId: string) =>
    req<any>(`/api/chat/threads/${threadId}`, { method: 'DELETE' }),
  stopChatTurn: (threadId: string) =>
    req<any>(`/api/chat/threads/${threadId}/stop`, { method: 'POST' }),
  steerChatTurn: (threadId: string, body: { message: string }) =>
    req<any>(`/api/chat/threads/${threadId}/steer`, { method: 'POST', body: JSON.stringify(body) }),
  reviewChatTool: (
    threadId: string,
    body: {
      call_id: string;
      review_status: 'pending' | 'approved_flag' | 'marked_false_positive' | 'dismissed';
      review_note?: string;
    },
  ) => req<any>(`/api/chat/threads/${threadId}/review`, { method: 'POST', body: JSON.stringify(body) }),
  approveChatTool: (
    threadId: string,
    body: { approval_id: string; decision: 'allow_once' | 'allow_tool' | 'deny'; reason?: string },
  ) => req<any>(`/api/chat/threads/${threadId}/approve`, { method: 'POST', body: JSON.stringify(body) }),
  compactChatThread: (threadId: string) =>
    req<any>(`/api/chat/threads/${threadId}/compact`, { method: 'POST' }),
  forkChatThread: (threadId: string, up_to_message_id?: string | null) =>
    req<any>(`/api/chat/threads/${threadId}/fork`, {
      method: 'POST',
      body: JSON.stringify({ up_to_message_id: up_to_message_id || null }),
    }),
  rewindChatThread: (threadId: string, from_message_id: string) =>
    req<any>(`/api/chat/threads/${threadId}/rewind`, {
      method: 'POST',
      body: JSON.stringify({ from_message_id }),
    }),
  exportChatMarkdown: (threadId: string) =>
    req<{ thread_id: string; filename: string; markdown: string }>(
      `/api/chat/threads/${threadId}/export-md`,
    ),
  getThreadBoard: (threadId: string) =>
    req<{ thread_id: string; items: any[] }>(`/api/chat/threads/${threadId}/board`),
  upsertThreadBoard: (threadId: string, body: Record<string, any>) =>
    req<{ ok: boolean; item: any; items: any[] }>(`/api/chat/threads/${threadId}/board`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  deleteThreadBoard: (threadId: string, challengeName: string) =>
    req<{ ok: boolean; items: any[] }>(
      `/api/chat/threads/${threadId}/board/${encodeURIComponent(challengeName)}`,
      { method: 'DELETE' },
    ),

  // Challenges & Writeups
  listChallenges: (params?: { category?: string; state?: string; q?: string }) => {
    const qs = new URLSearchParams();
    if (params?.category) qs.set('category', params.category);
    if (params?.state) qs.set('state', params.state);
    if (params?.q) qs.set('q', params.q);
    const s = qs.toString();
    return req<{ total: number; challenges: any[] }>(`/api/challenges${s ? `?${s}` : ''}`);
  },
  getChallenge: (name: string) => req<any>(`/api/challenges/${encodeURIComponent(name)}`),
  readChallengeFile: (name: string, path: string) =>
    req<any>(`/api/challenges/${encodeURIComponent(name)}/file?path=${encodeURIComponent(path)}`),
  createChallenge: (body: any) =>
    req<any>('/api/challenges', { method: 'POST', body: JSON.stringify(body) }),
  uploadChallengeFile: (name: string, filename: string, content_base64: string) =>
    req<any>(`/api/challenges/${encodeURIComponent(name)}/upload`, {
      method: 'POST',
      body: JSON.stringify({ filename, content_base64 }),
    }),
  deleteChallenge: (name: string) =>
    req<any>(`/api/challenges/${encodeURIComponent(name)}`, { method: 'DELETE' }),

  // Solve Jobs
  listJobs: () => req<{ jobs: any[]; historical_runs: any[]; recent_traces: any[] }>('/api/jobs'),
  startJob: (body: any) => req<any>('/api/jobs', { method: 'POST', body: JSON.stringify(body) }),
  getJob: (runId: string) => req<any>(`/api/jobs/${encodeURIComponent(runId)}`),
  deleteJob: (runId: string) =>
    req<{ ok: boolean; deleted?: string }>(`/api/jobs/${encodeURIComponent(runId)}`, {
      method: 'DELETE',
    }),
  pruneFinishedJobs: (threadId?: string | null) =>
    req<{ ok: boolean; deleted_count: number; deleted_run_ids: string[] }>(
      `/api/jobs${threadId ? `?thread_id=${encodeURIComponent(threadId)}` : ''}`,
      { method: 'DELETE' },
    ),
  stopJob: (runId: string) => req<any>(`/api/jobs/${encodeURIComponent(runId)}/stop`, { method: 'POST' }),
  messageJob: (
    runId: string,
    message: string,
    opts?: { challenge?: string; target_agent?: string },
  ) =>
    req<any>(`/api/jobs/${encodeURIComponent(runId)}/message`, {
      method: 'POST',
      body: JSON.stringify({
        message,
        challenge: opts?.challenge || '',
        target_agent: opts?.target_agent || '',
      }),
    }),
  guideJob: (
    runId: string,
    guidance: string,
    opts?: { challenge?: string; target_agent?: string },
  ) =>
    req<any>(`/api/jobs/${encodeURIComponent(runId)}/guide`, {
      method: 'POST',
      body: JSON.stringify({
        guidance,
        challenge: opts?.challenge || '',
        target_agent: opts?.target_agent || '',
      }),
    }),
  confirmJobLogin: (runId: string) =>
    req<any>(`/api/jobs/${encodeURIComponent(runId)}/confirm-login`, { method: 'POST' }),
  getJobStructured: (runId: string, limit = 120) =>
    req<{ run_id: string; events: any[] }>(
      `/api/jobs/${encodeURIComponent(runId)}/structured?limit=${limit}`,
    ),

  // Knowledge Base
  knowledgeStatus: () => req<any>('/api/knowledge/status'),
  knowledgeSearch: (q: string, kind = '', limit = 8) =>
    req<any>(
      `/api/knowledge/search?q=${encodeURIComponent(q)}&kind=${encodeURIComponent(kind)}&limit=${limit}`,
    ),
  knowledgeRead: (documentId: string, startLine = 1, lineCount = 150) =>
    req<any>(
      `/api/knowledge/read?document_id=${encodeURIComponent(documentId)}&start_line=${startLine}&line_count=${lineCount}`,
    ),
  knowledgeInboxRead: (filename: string) =>
    req<{ filename: string; content: string }>(`/api/knowledge/inbox/${encodeURIComponent(filename)}`),
  knowledgeInboxDelete: (filename: string) =>
    req<any>(`/api/knowledge/inbox/${encodeURIComponent(filename)}`, { method: 'DELETE' }),
  knowledgeApprove: (filename: string, operatorReviewed = true) =>
    req<any>('/api/knowledge/approve', {
      method: 'POST',
      body: JSON.stringify({ filename, operator_reviewed: operatorReviewed }),
    }),
  knowledgeIndexLocal: () => req<any>('/api/knowledge/index-local', { method: 'POST' }),
  knowledgeSync: (ref = 'main') =>
    req<any>('/api/knowledge/sync', { method: 'POST', body: JSON.stringify({ ref }) }),

  // Writeup Audit & Backfill + MCP + Docker Sandbox
  writeupsAudit: (challenge = '') =>
    req<{ total: number; rows: any[] }>(
      `/api/writeups/audit${challenge ? `?challenge=${encodeURIComponent(challenge)}` : ''}`,
    ),
  writeupsBackfill: (body: any) =>
    req<any>('/api/writeups/backfill', { method: 'POST', body: JSON.stringify(body) }),
  mcpStatus: () => req<any>('/api/mcp/status'),
  upsertMcpServer: (name: string, spec: any) =>
    req<any>(`/api/mcp/servers/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(spec),
    }),
  deleteMcpServer: (name: string) =>
    req<any>(`/api/mcp/servers/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  sandboxStatus: () => req<any>('/api/sandbox/status'),
  sandboxBuild: (body: { image?: string; skip_build?: boolean; min_free_gib?: number }) =>
    req<any>('/api/sandbox/build', { method: 'POST', body: JSON.stringify(body) }),

  // CTCO Custom Agents & Coordinators Studio
  listAgents: () => req<{ agents: any[]; tool_groups: Record<string, any>; templates: any[] }>('/api/agents'),
  createAgent: (body: any) => req<any>('/api/agents', { method: 'POST', body: JSON.stringify(body) }),
  updateAgent: (agentId: string, body: any) =>
    req<any>(`/api/agents/${encodeURIComponent(agentId)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deleteAgent: (agentId: string) =>
    req<any>(`/api/agents/${encodeURIComponent(agentId)}`, { method: 'DELETE' }),
};

async function consumeSSE(
  resp: Response,
  onEvent: (event: string, data: any) => void,
): Promise<void> {
  if (!resp.ok || !resp.body) {
    const txt = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${txt}`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const dispatchBlock = (block: string) => {
    let evName = 'message';
    const dataLines: string[] = [];
    for (const rawLine of block.split(/\r?\n/)) {
      const line = rawLine.trimEnd();
      if (!line || line.startsWith(':')) continue;
      if (line.startsWith('event:')) {
        evName = line.slice(6).trim();
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (!dataLines.length) return;
    const rawData = dataLines.join('\n');
    try {
      onEvent(evName, JSON.parse(rawData));
    } catch {
      onEvent(evName, rawData);
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buffer.indexOf('\n\n')) !== -1) {
      const block = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      if (block.trim()) dispatchBlock(block);
    }
  }
  if (buffer.trim()) dispatchBlock(buffer);
}

export async function streamChatTurn(
  threadId: string,
  body: {
    message: string;
    challenge_name?: string | null;
    agent_id?: string;
    images?: Array<{ name: string; mime_type: string; data_url: string }>;
    settings_override?: Record<string, any>;
  },
  onEvent: (event: string, data: any) => void,
  signal?: AbortSignal,
): Promise<void> {
  const sentToken = getUiToken();
  let resp = await fetch(`${BASE}/api/chat/threads/${threadId}/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body),
    signal,
  });
  if (resp.status === 401 && promptForUiTokenOnce(sentToken)) {
    resp = await fetch(`${BASE}/api/chat/threads/${threadId}/chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify(body),
      signal,
    });
  }
  await consumeSSE(resp, onEvent);
}

export async function attachChatStream(
  threadId: string,
  onEvent: (event: string, data: any) => void,
  signal?: AbortSignal,
): Promise<void> {
  const sentToken = getUiToken();
  let resp = await fetch(`${BASE}/api/chat/threads/${threadId}/stream`, {
    method: 'GET',
    headers: { Accept: 'text/event-stream', ...authHeaders() },
    signal,
  });
  if (resp.status === 401 && promptForUiTokenOnce(sentToken)) {
    resp = await fetch(`${BASE}/api/chat/threads/${threadId}/stream`, {
      method: 'GET',
      headers: { Accept: 'text/event-stream', ...authHeaders() },
      signal,
    });
  }
  await consumeSSE(resp, onEvent);
}
