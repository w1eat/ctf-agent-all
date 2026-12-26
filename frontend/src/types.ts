export interface EnvironmentInfo {
  python_version: string;
  docker_available: boolean;
  challenges_total: number;
  challenges_solved: number;
  writeups_count: number;
  active_jobs: number;
  solver_mcp_servers: string[];
  inbox_drafts: number;
}

export interface ChallengeSummary {
  dir_name: string;
  rel_path: string;
  name: string;
  native_id?: string;
  category: string;
  value: number;
  state: string;
  challenge_mode?: string;
  connection_info?: string;
  description_preview?: string;
  files?: string[];
  has_writeup: boolean;
  has_exp: boolean;
  exp_count?: number;
  manifest_status?: string;
  confirmation_source?: string;
  flag_preview?: string;
  records_count?: number;
}

export interface SolveJob {
  run_id: string;
  thread_id?: string;
  mode: string;
  challenge: string;
  platform: string;
  models: string[];
  command: string[];
  msg_port: number;
  status: string;
  running: boolean;
  pid?: number | null;
  exit_code?: number | null;
  log_path: string;
  flags_detected?: string[];
  log_lines?: number;
  recent_logs?: string[];
  summary?: Record<string, any>;
  started_at: number;
  ended_at?: number | null;
}

export interface ChatThread {
  id: string;
  title: string;
  challenge_name?: string | null;
  agent_id?: string;
  created_at: number;
  updated_at: number;
  is_running?: boolean;
}

export interface AgentProfile {
  id: string;
  name: string;
  description: string;
  engine: 'ctco' | 'claude' | 'codex';
  is_builtin: boolean;
  can_coordinate: boolean;
  protocol_override?: string;
  model_override: string;
  base_url_override: string;
  api_key_env_override?: string;
  has_api_key_override?: boolean;
  api_key_override_masked?: string;
  reasoning_effort: string;
  system_prompt: string;
  tool_groups: string[];
  created_at?: number;
  updated_at?: number;
}
