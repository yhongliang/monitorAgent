import type { CodexState, MonitorState, Schedule } from './api'

export const monitorLabels: Record<MonitorState, string> = {
  draft: '未排期', scheduled: '已预约', queued: '已排队', monitoring: '监测中', pausing: '暂停中',
  paused: '已暂停', completed: '已完成', attention: '待处理', error: '错误',
}

export const codexLabels: Record<CodexState, string> = {
  relay: '接力中', idle: '未派发', running: '运行中', quota: '等待额度', approval: '等待审批',
  reconnecting: '重新连接', completed: '已完成', attention: '待处理', unknown: '待核对',
}

export const routingLabels = {
  off: '关闭，额度耗尽时接力', development: '开发，额度耗尽时接力',
  docs: '文档，低额度时优先接力', tests: '测试，低额度时优先接力', review: '审核，仅用 Codex',
}

export const eventLabels: Record<string, string> = {
  agent_route: '分配原因', relay_started: '接力开始', relay_finished: '接力结束', relay_review: '接力复核',
  relay_skipped: '跳过接力', relay_unavailable: '接力不可用',
  created: '已创建', schedule: '排期更新', start: '手动开始', enable: '启用排期', pause: '暂停请求',
  queued: '已排队', monitoring: '开始监测', running: 'Codex 运行', approval: '等待审批',
  waiting_for_quota: '等待额度', verifying_quota: '确认额度', review: '模型摘要', reset: '重置卡',
  completed: '已完成', finished: '监测结果', reconnecting: '重新连接', window_closed: '时段结束',
  window_missed: '错过排期', interrupted: '服务重启', manual_check: '待核对', resume_limit: '续跑上限',
  plan_submitted: '计划提交', acceptance: '验收', document_changed: '文档变更',
  document_frozen: '沿用冻结片段', document_recheck: '重新核对文档',
  verification: '自动验收', resumed_after_restart: '恢复额度等待',
}

export const tone: Record<string, string> = {
  relay: 'blue', scheduled: 'blue', queued: 'blue', monitoring: 'green', running: 'green', completed: 'green',
  quota: 'amber', approval: 'amber', reconnecting: 'amber', pausing: 'amber', attention: 'amber',
  unknown: 'amber', error: 'red', waiting_for_quota: 'amber', verifying_quota: 'blue', reset: 'blue',
  window_missed: 'amber', interrupted: 'amber',
}

export function displayTime(value: string | number | null | undefined, timezone?: string) {
  if (value == null) return '—'
  const date = new Date(typeof value === 'number' ? value * 1000 : value)
  return new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: timezone,
  }).format(date)
}

export function describeSchedule(schedule: Schedule) {
  if (schedule.mode === 'daily') return '每天 ' + schedule.start + '–' + schedule.end
  if (schedule.mode === 'once' && schedule.at) return schedule.at.replace('T', ' ') + ' · ' + schedule.duration_minutes + ' 分钟'
  return '手动启动'
}

export function newSchedule(): Schedule {
  return { mode: 'manual', timezone: 'Asia/Shanghai', at: null, duration_minutes: 480, start: '23:00', end: '07:00' }
}
