export type MonitorState = 'draft' | 'scheduled' | 'queued' | 'monitoring' | 'pausing' | 'paused' | 'completed' | 'attention' | 'error'
export type CodexState = 'relay' | 'idle' | 'running' | 'quota' | 'approval' | 'reconnecting' | 'completed' | 'attention' | 'unknown'
export type Action = 'start' | 'pause' | 'enable'

export interface Schedule {
  mode: 'manual' | 'once' | 'daily'
  timezone: string
  at: string | null
  duration_minutes: number
  start: string | null
  end: string | null
}

export interface Limits {
  antigravity?: boolean
  routing_type?: 'off' | 'development' | 'docs' | 'tests' | 'review'
  max_relays?: number
  max_stalled_relays?: number
  task_minutes?: number
  max_resumes: number
  resume_until_complete?: boolean
}

export interface Job {
  id: string
  title: string
  cwd: string
  source: 'new' | 'existing'
  schedule: Schedule
  monitor_state: MonitorState
  codex_state: CodexState
  updated_at: string
  created_at: string
  next_start_at: string | null
  next_check_at: string | null
  window_end_at: string | null
  thread_id: string | null
  codex_project_id?: string | null
  resumes: number
  reset_count: number
  limits: Limits
  reviewer_model: string | null
}

export interface JobInput extends Limits {
  title: string
  cwd: string
  prompt: string | null
  thread_id: string | null
  codex_project_id?: string | null
  socket: string | null
  allow_detached_resume: boolean
  schedule: Schedule
  reviewer: { url: string; model: string; api_key_env: string } | null
}

export interface JobEvent {
  id: number
  occurred_at: string
  kind: string
  message: string
  details: Record<string, unknown>
}

export interface QuotaWindow {
  usedPercent: number
  resetsAt: number | null
  windowDurationMins: number
}

export interface Overview {
  host: string
  checked_at: string
  quota: {
    data: {
      short: QuotaWindow | null
      weekly: QuotaWindow | null
      available_reset_cards: number | null
      allowed: boolean | null
      blocked_type: string | null
    } | null
    fetched_at: string | null
    error: string | null
  }
}

const label: Record<string, string> = {
  title: '任务名称', cwd: '项目目录', prompt: '任务提示', thread_id: '会话 ID',
  socket: '共享 socket', max_resumes: '续跑上限', schedule: '排期', at: '开始时间',
  duration_minutes: '预约窗口长度', timezone: '时区', url: '服务地址', model: '模型名', api_key_env: '环境变量名',
}

async function request<T>(path: string, method = 'GET', body?: object, timeout = 10000): Promise<T> {
  const response = await fetch('/api' + path, {
    method,
    signal: AbortSignal.timeout(timeout),
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    const detail = error.detail
    if (typeof detail === 'string') throw new Error(detail)
    if (Array.isArray(detail)) {
      const first = detail[0]
      const key = first?.loc?.at(-1)
      const message = String(first?.msg || '请检查表单内容').replace(/^Value error, /, '')
      throw new Error((key && label[key] ? label[key] + ' · ' : '') + message)
    }
    throw new Error('请求失败（HTTP ' + response.status + '）')
  }
  return response.json()
}

export const api = {
  analytics: () => request<Analytics>('/analytics'),
  overview: () => request<Overview>('/overview'),
  jobs: () => request<Job[]>('/jobs'),
  events: (id: string) => request<JobEvent[]>('/jobs/' + id + '/events'),
  create: (job: JobInput, start = false) => request<Job>(start ? '/jobs?start=true' : '/jobs', 'POST', job, 55000),
  action: (id: string, action: Action) => request<Job>('/jobs/' + id + '/actions/' + action, 'POST', {}),
  schedule: (id: string, schedule: Schedule) => request<Job>('/jobs/' + id + '/schedule', 'PATCH', schedule),
}

export interface Project {
  id: string
  cwd: string
  name: string
  threads_checked_at: string | null
  threads: { id: string; name: string; status: string; branch: string | null; updated_at: number | null }[]
}

export interface DocumentSelection {
  id: string
  path: string
  first_line: number
  last_line: number
  sha256: string
}

export interface DocumentPreview {
  path: string
  content: string
  line_count: number
  sha256: string
}

export interface PlanItem {
  id: string
  title: string
  requirement: string
  mode: 'exclude' | 'observe' | 'execute'
  thread_id: string | null
  acceptance: string
  max_resumes: number
  depends_on: string[]
  document_ids: string[]
  checks: string[][]
}

export interface PlanRequest {
  request: string
  thread_id: string | null
  documents: DocumentSelection[]
}

export interface Proposal {
  schedule: Schedule
  items: PlanItem[]
  new_document: { path: string; content: string } | null
  continuous: boolean
}

export interface DraftInput extends PlanRequest, Proposal { version: number }
export interface Draft extends DraftInput {
  id: string
  updated_at: string
  documents: (DocumentSelection & { excerpt: string })[]
  window: { start: string; end: string } | null
}

export type DocumentVersions = Record<string, 'current' | 'changed' | 'unavailable'>

export type AcceptanceResult = 'passed' | 'failed'
export interface PlanRunItem {
  item_id: string
  job_id: string | null
  title: string
  mode: 'observe' | 'execute'
  thread_id: string | null
  monitor_state: MonitorState | null
  codex_state: CodexState | null
  acceptance: string
  acceptance_result: AcceptanceResult | null
  acceptance_evidence: string | null
  verification_result: AcceptanceResult | 'manual' | 'error' | null
  verification_evidence: string | null
  report_path: string | null
  blocking_items: string[]
  document_issues: { path: string; reason: 'changed' | 'unavailable' | 'unsafe' }[]
  observation: { status: string; turn_id: string | null; turn_status: string | null; checked_at: string } | null
  timezone: string | null
  next_start_at: string | null
  next_check_at: string | null
}

export interface PlanRun {
  id: string
  version: number
  created_at: string
  items: PlanRunItem[]
}

const orchestration = '/orchestration'
const projectApi = (id: string) => `${orchestration}/projects/${id}`
const planRunApi = (project: string, run: string, item: string) => `${projectApi(project)}/runs/${run}/items/${item}`

export const plansApi = {
  projects: () => request<Project[]>(`${orchestration}/projects`),
  discover: () => request<Project[]>(`${orchestration}/discover`, 'POST', {}, 60000),
  register: (cwd: string) => request<Project>(`${orchestration}/projects`, 'POST', { cwd }),
  documents: (id: string) => request<string[]>(`${projectApi(id)}/documents`),
  preview: (id: string, path: string) => request<DocumentPreview>(`${projectApi(id)}/document?${new URLSearchParams({ path })}`),
  drafts: (id: string) => request<Draft[]>(`${projectApi(id)}/drafts`),
  save: (id: string, draft: DraftInput, draftId: string | null) => draftId
    ? request<Draft>(`${projectApi(id)}/drafts/${draftId}`, 'PUT', draft)
    : request<Draft>(`${projectApi(id)}/drafts`, 'POST', draft),
  versions: (id: string, draftId: string) => request<DocumentVersions>(`${projectApi(id)}/drafts/${draftId}/documents`),
  planner: () => request<{ available: boolean; issue: string | null }>(`${orchestration}/planner`),
  generate: (id: string, data: PlanRequest) => request<Proposal>(`${projectApi(id)}/generate`, 'POST', data, 25000),
  runs: (project: string, draft: string) => request<PlanRun[]>(`${projectApi(project)}/drafts/${draft}/runs`),
  submit: (project: string, draft: string, version: number, codexProjectId?: string) => request<PlanRun>(
    `${projectApi(project)}/drafts/${draft}/runs`, 'POST', { version, codex_project_id: codexProjectId || null }, 55000),
  accept: (project: string, run: string, item: string, result: AcceptanceResult, evidence: string) =>
    request<PlanRun>(`${planRunApi(project, run, item)}/acceptance`, 'POST', { result, evidence }),
  resolveDocuments: (project: string, run: string, item: string, use_frozen: boolean) =>
    request<PlanRun>(`${planRunApi(project, run, item)}/documents`, 'POST', { use_frozen }),
  observe: (project: string, run: string, item: string) => request<PlanRun>(`${planRunApi(project, run, item)}/observe`, 'POST', {}, 55000),
  reportUrl: (project: string, run: string, item: string) => `/api${planRunApi(project, run, item)}/report`,
}

export interface CodexProject { id: string; name: string; roots: string[] }
export interface DesktopSession { id: string; title: string; cwd: string; project_id: string }
export interface GuardProjectCatalog { projects: CodexProject[]; sessions: DesktopSession[] }
export interface LiveSession { running: boolean; turn_id: string | null; interruptible: boolean; detail: string }
export interface SessionGuard {
  thread_id: string
  title: string
  cwd: string
  enabled: boolean
  uncertain: boolean
  resume_on_quota: boolean
  interruptible: boolean
  status: 'connecting' | 'running' | 'quota' | 'goal_ready' | 'confirming' | 'finished' | 'attention' | 'stopped' | 'interrupted'
  detail: string
  turn_id: string | null
  resumes: number
  next_check_at: string | null
  reset_at: string | null
  updated_at: string
}

export const guardApi = {
  catalog: () => request<GuardProjectCatalog>('/session-guards/project-catalog', 'GET', undefined, 55000),
  list: () => request<SessionGuard[]>('/session-guards'),
  liveStatus: (id: string) => request<LiveSession>(`/session-guards/${id}/live-status`, 'GET', undefined, 55000),
  enroll: (thread_id: string, resume_on_quota: boolean) =>
    request<SessionGuard>('/session-guards', 'POST', { thread_id, resume_on_quota }, 55000),
  startTurn: (id: string, payload: { prompt: string; previous_turn_id?: string; resume_on_quota?: boolean }) =>
    request<SessionGuard>(`/session-guards/${id}/start-turn`, 'POST', payload, 55000),
  interruptTurn: (id: string, turn_id: string) =>
    request<SessionGuard>(`/session-guards/${id}/interrupt-turn`, 'POST', { turn_id }, 20000),
  stop: (id: string) => request<{ stopped: boolean; guard: SessionGuard }>(`/session-guards/${id}/stop`, 'POST', {}),
  reconcile: (id: string) => request<{ checked: boolean; guard: SessionGuard }>(`/session-guards/${id}/reconcile`, 'POST', {}, 20000),
}

export interface AnalyticsEvent {
  id: number
  at: number
  kind: string
  dispatch?: boolean
  agent?: string
  routing_type?: string
  valid?: boolean
  review?: string
  state?: string
  result?: string
  short?: number
  weekly?: number
}

export interface AnalyticsTask {
  id: string
  title: string
  workers: number | null
  events: AnalyticsEvent[]
  counts: Record<string, number>
  samples: number
  seconds: number
  wait: number
}

export interface Analytics {
  at: number
  incomplete: boolean
  tasks: AnalyticsTask[]
}
