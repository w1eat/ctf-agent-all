const BASE = '';

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${url}`, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  });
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
  messageJob: (runId: string, message: string) =>
    req<any>(`/api/jobs/${encodeURIComponent(runId)}/message`, {
      method: 'POST',
      body: JSON.stringify({ message }),
    }),
  guideJob: (runId: string, guidance: string) =>
    req<any>(`/api/jobs/${encodeURIComponent(runId)}/guide`, {
      method: 'POST',
      body: JSON.stringify({ guidance }),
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
  const resp = await fetch(`${BASE}/api/chat/threads/${threadId}/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });
  await consumeSSE(resp, onEvent);
}

export async function attachChatStream(
  threadId: string,
  onEvent: (event: string, data: any) => void,
  signal?: AbortSignal,
): Promise<void> {
  const resp = await fetch(`${BASE}/api/chat/threads/${threadId}/stream`, {
    method: 'GET',
    headers: { Accept: 'text/event-stream' },
    signal,
  });
  await consumeSSE(resp, onEvent);
}
