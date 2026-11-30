export type MonitorState = 'draft' | 'scheduled' | 'queued' | 'monitoring' | 'pausing' | 'paused' | 'completed' | 'attention' | 'error'
export type CodexState = 'idle' | 'running' | 'quota' | 'approval' | 'reconnecting' | 'completed' | 'attention' | 'unknown'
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
  max_resumes: number
  max_auto_resets: number
  reserve_reset_cards: number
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
  socket: '共享 socket', max_resumes: '续跑上限', max_auto_resets: '兑换上限',
  reserve_reset_cards: '预留重置卡', schedule: '排期', at: '开始时间',
  duration_minutes: '预约窗口长度', timezone: '时区', url: '服务地址', model: '模型名', api_key_env: '环境变量名',
}

async function request<T>(path: string, method = 'GET', body?: object): Promise<T> {
  const response = await fetch('/api' + path, {
    method,
    signal: AbortSignal.timeout(10000),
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
  overview: () => request<Overview>('/overview'),
  jobs: () => request<Job[]>('/jobs'),
  events: (id: string) => request<JobEvent[]>('/jobs/' + id + '/events'),
  create: (job: JobInput) => request<Job>('/jobs', 'POST', job),
  action: (id: string, action: Action) => request<Job>('/jobs/' + id + '/actions/' + action, 'POST', {}),
  schedule: (id: string, schedule: Schedule) => request<Job>('/jobs/' + id + '/schedule', 'PATCH', schedule),
}
