/**
 * Typed client for the backend API.
 *
 * Types mirror `backend/api/schemas.py`. They're hand-written for now; once the
 * surface grows it's worth generating them from the OpenAPI schema FastAPI
 * already serves at /openapi.json instead of maintaining two copies.
 */

export type JobSummary = {
  id: string;
  short_id: string;
  topic: string;
  status: string;
  created_at: string;
  updated_at: string;
  tags: string[];
  total_tokens_used: number;
  word_count: number | null;
  style: string | null;
};

export type JobDetail = JobSummary & {
  completed_at: string | null;
  current_stage: string | null;
  error: string | null;
  revision_count: number;
  total_api_calls: number;
  final_score: number | null;
  preferences: Record<string, unknown>;
};

export type Stage = {
  id: string;
  stage_type: string;
  stage_label: string;
  status: string;
  started_at: string | null;
  completed_at: string | null;
  duration_seconds: number | null;
  agent_role: string | null;
  model_used: string | null;
  tokens_used: number;
  error: string | null;
  output_path: string | null;
};

export type Task = {
  id: string;
  type: string;
  status: string;
  depends_on: string[];
  critical: boolean;
  attempts: number;
  error: string | null;
  emitted_by: string | null;
  started_at: string | null;
  completed_at: string | null;
};

export type ModelCost = {
  provider: string;
  model: string;
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
};

export type Cost = {
  per_model: ModelCost[];
  images: { model: string; generated: number; failed: number; cost_usd: number };
  sessions: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cost_usd: number;
};

export type Gate = {
  id: string;
  kind: "query" | "angle" | "image";
  status: string;
  payload: {
    queries?: string[];
    angles?: Angle[];
    prompts?: ImagePrompt[];
  };
  answer: Record<string, unknown> | null;
  created_at: string;
  resolved_at: string | null;
};

export type Angle = {
  id: number;
  title: string;
  description: string;
  target_audience: string;
  tone: string;
};

export type ImagePrompt = {
  id: string;
  type: string;
  title: string;
  prompt: string;
  placement: string;
  aspect_ratio: string;
};

export type GateAnswer = {
  queries?: string[];
  angle_id?: number;
  action?: "approve" | "skip" | "regenerate";
  prompts?: ImagePrompt[];
  // Only meaningful with action: "regenerate" on an angle gate.
  hint?: string;
};

export type Article = {
  markdown: string;
  has_images: boolean;
};

export type Stats = {
  total_cost_usd: number;
  total_input_tokens: number;
  total_output_tokens: number;
  job_count: number;
};

export type Publication = {
  status: "open" | "merged" | "closed";
  slug: string;
  pr_number: number;
  pr_url: string;
  /** The article on Vercel's preview deployment of the PR; null until it finishes building. */
  preview_url: string | null;
  /** Null until merged (or if AGENTIC_PUBLISH_SITE_URL isn't set). */
  live_url: string | null;
  created_at: string;
  merged_at: string | null;
  /** Only on the response that opened the PR. */
  warnings: string[];
};

/** A suggested writing style (GET /api/styles); any other style works too. */
export interface StylePreset {
  label: string;
  value: string;
}

export type Budget = {
  allocated_usd: number | null;
  spent_usd: number;
  remaining_usd: number | null;
};

export type Artifact = {
  path: string;
  content: string;
};

export type SupervisorVerdict = {
  supervisor_id: string;
  section_id: string;
  score: number;
  verdict: string;
  feedback: string;
  plan_adherence: boolean;
};

export type RevisionRound = {
  round: number;
  revised_sections: string[];
  avg_scores: Record<string, number>;
};

export type Review = {
  verdicts: SupervisorVerdict[];
  revision_history: RevisionRound[];
};

export type JobUpdate =
  | {
      type: "checkpoint";
      job_status: string;
      tasks: Task[];
      live_cost_usd: number;
      live_input_tokens: number;
      live_output_tokens: number;
    }
  | { type: "done" };

export type JobCreate = {
  topic: string;
  word_count?: number;
  style?: string;
  main_image?: boolean;
  content_images?: number;
  image_style?: string;
  writing_strategy?: "single" | "round_robin" | "competitive";
  voting_strategy?: "average" | "unanimous" | "majority";
  supervisor_approval_threshold?: number;
};

export type User = {
  id: string;
  email: string;
  role: "admin" | "user";
  created_at: string;
};

export type ModelSetting = {
  role: string;
  provider: string;
  model: string;
  // null means "still the config/default.yaml default — no admin override yet".
  updated_at: string | null;
};

export type ModelProfile = {
  id: string;
  name: string;
  assignments: Record<string, { provider: string; model: string }>;
  created_at: string;
  updated_at: string;
};

export type OpenRouterModel = {
  id: string;
  name: string;
  prompt_price: number;
  completion_price: number;
  context_length: number | null;
};

export type ModelUsageHistory = {
  provider: string;
  model: string;
  avg_input_tokens: number;
  avg_output_tokens: number;
  // 0 means no completed stages yet for this role — not a real $0.00 estimate.
  sample_calls: number;
};

export type SuggestTopicsRequest = {
  hint?: string;
  count?: number;
};

export type WorkerJob = {
  id: string;
  short_id: string;
  topic: string;
  status: string;
  current_stage: string | null;
  owner_email: string | null;
};

export type WorkerStatus = {
  worker_id: number;
  last_heartbeat: string;
  alive: boolean;
  current_job: WorkerJob | null;
};

export type JobCostEstimate = {
  avg_cost_usd: number;
  avg_input_tokens: number;
  avg_output_tokens: number;
  sample_size: number;
  // false means no past article was within ~30% of the requested word
  // count, so this is an average across all past articles instead.
  matched_by_word_count: boolean;
};

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T | null> {
  // Same-origin under the Vite proxy in dev, but explicit rather than
  // implicit — required if this ever gets hit directly (no proxy) for the
  // httpOnly session cookie to be sent/received at all.
  const resp = await fetch(path, { ...init, credentials: "include" });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = (await resp.json()).detail;
      // FastAPI sends a list for multi-error responses — validation errors
      // ({msg: ...} objects) and publish's rule failures (plain strings).
      detail = Array.isArray(body)
        ? body.map((e) => (typeof e === "string" ? e : (e?.msg ?? String(e)))).join("; ")
        : (body ?? detail);
    } catch {
      // Non-JSON error body — fall back to the status text.
    }
    throw new ApiError(resp.status, detail);
  }
  if (resp.status === 204) return null;
  return resp.json() as Promise<T>;
}

async function get<T>(path: string): Promise<T> {
  return (await request<T>(path)) as T;
}

async function post<T>(path: string, body?: unknown): Promise<T> {
  return (await request<T>(path, {
    method: "POST",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  })) as T;
}

async function put<T>(path: string, body: unknown): Promise<T> {
  return (await request<T>(path, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })) as T;
}

async function del<T>(path: string): Promise<T> {
  return (await request<T>(path, { method: "DELETE" })) as T;
}

export const api = {
  listJobs: (params: { status?: string; search?: string; limit?: number } = {}) => {
    const q = new URLSearchParams();
    if (params.status) q.set("status", params.status);
    if (params.search) q.set("search", params.search);
    q.set("limit", String(params.limit ?? 100));
    return get<JobSummary[]>(`/api/jobs?${q}`);
  },
  getJob: (id: string) => get<JobDetail>(`/api/jobs/${id}`),
  getStages: (id: string) => get<Stage[]>(`/api/jobs/${id}/stages`),
  getTasks: (id: string) => get<Task[]>(`/api/jobs/${id}/tasks`),
  getCost: (id: string) => get<Cost>(`/api/jobs/${id}/cost`),
  // 204 (no pending gate) surfaces as null rather than an error.
  getGate: (id: string) => request<Gate>(`/api/jobs/${id}/gate`),
  getArticle: (id: string) => get<Article>(`/api/jobs/${id}/article`),
  answerGate: (id: string, answer: GateAnswer) => post<Gate>(`/api/jobs/${id}/gate`, answer),
  createJob: (body: JobCreate) => post<JobDetail>("/api/jobs", body),
  resumeJob: (id: string) => post<JobDetail>(`/api/jobs/${id}/resume`),
  // Cooperative — takes effect at the next checkpoint, not instantly.
  cancelJob: (id: string) => post<JobDetail>(`/api/jobs/${id}/cancel`),
  getStats: () => get<Stats>("/api/stats"),
  getBudget: () => get<Budget>("/api/budget"),
  getStyles: () => get<StylePreset[]>("/api/styles"),
  // null when the job has never been published.
  getPublication: (id: string) => get<Publication | null>(`/api/jobs/${id}/publication`),
  openPublication: (id: string) => post<Publication>(`/api/jobs/${id}/publication`),
  mergePublication: (id: string) => post<Publication>(`/api/jobs/${id}/publication/merge`),
  getArtifact: (id: string, path: string) =>
    get<Artifact>(`/api/jobs/${id}/artifact?path=${encodeURIComponent(path)}`),
  getReview: (id: string) => get<Review>(`/api/jobs/${id}/review`),
  login: (email: string, password: string) =>
    post<User>("/api/auth/login", { email, password }),
  logout: () => post<null>("/api/auth/logout"),
  me: () => get<User>("/api/auth/me"),
  listUsers: () => get<User[]>("/api/admin/users"),
  createUser: (body: { email: string; password: string; role: "admin" | "user" }) =>
    post<User>("/api/admin/users", body),
  listModelSettings: () => get<ModelSetting[]>("/api/admin/model-settings"),
  updateModelSetting: (role: string, body: { provider: string; model: string }) =>
    put<ModelSetting>(`/api/admin/model-settings/${encodeURIComponent(role)}`, body),
  resetModelSetting: (role: string) =>
    del<ModelSetting>(`/api/admin/model-settings/${encodeURIComponent(role)}`),
  listOpenRouterModels: () => get<OpenRouterModel[]>("/api/admin/openrouter/models"),
  listWorkers: () => get<WorkerStatus[]>("/api/admin/workers"),
  listModelProfiles: () => get<ModelProfile[]>("/api/admin/model-profiles"),
  createModelProfile: (name: string) => post<ModelProfile>("/api/admin/model-profiles", { name }),
  applyModelProfile: (id: string) =>
    post<ModelSetting[]>(`/api/admin/model-profiles/${encodeURIComponent(id)}/apply`),
  deleteModelProfile: (id: string) => del<null>(`/api/admin/model-profiles/${encodeURIComponent(id)}`),
  getModelUsageHistory: (role: string) =>
    get<ModelUsageHistory>(`/api/admin/model-settings/${encodeURIComponent(role)}/usage-history`),
  // 204 (no completed articles yet) surfaces as null rather than an error.
  getJobCostEstimate: (wordCount: number) =>
    request<JobCostEstimate>(`/api/jobs/cost-estimate?word_count=${wordCount}`),
  // Admin-only. Permanently removes the job's DB record and project folder.
  deleteJob: (id: string) => del<null>(`/api/jobs/${id}`),
  suggestTopics: (body: SuggestTopicsRequest = {}) =>
    post<{ topics: string[] }>("/api/jobs/suggest-topics", body),
};

/** WS URL for a job's live updates, same host/port as the page (Vite proxies
 * /ws the same way it proxies /api in dev). */
export function jobSocketUrl(jobId: string): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}/ws/jobs/${jobId}`;
}
