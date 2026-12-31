<script setup lang="ts">
import { computed, ref, shallowRef } from 'vue'
import { api, type Analytics, type AnalyticsEvent, type AnalyticsTask } from '../api'
import { displayTime, eventLabels, monitorLabels } from '../format'

const data = shallowRef<Analytics>()
const loading = ref(false)
const failed = ref(false)
const selected = ref('runs')
const limit = ref(10)
const tasks = computed(() => data.value?.tasks ?? [])

async function refresh() {
  if (loading.value) return
  loading.value = true
  failed.value = false
  try {
    data.value = await api.analytics()
  } catch {
    failed.value = true
  } finally {
    loading.value = false
  }
}

function toggle(e: Event) {
  if ((e.target as HTMLDetailsElement).open) refresh()
}

function duration(seconds: number, samples: number) {
  if (!samples) return '未知'
  if (seconds < 60) return seconds.toFixed(1) + ' 秒'
  const minutes = Math.floor(seconds / 60)
  return minutes >= 60 ? Math.floor(minutes / 60) + ' 小时 ' + minutes % 60 + ' 分' : minutes + ' 分 ' + Math.floor(seconds % 60) + ' 秒'
}

function rate(n: number, d: number, unknown = false) {
  return unknown ? '未知' : d ? (100 * n / d).toFixed(1) + '%' : '无数据'
}

const totals = computed(() => {
  const counts: Record<string, number> = {}
  for (const task of tasks.value) {
    for (const [key, value] of Object.entries(task.counts)) counts[key] = (counts[key] ?? 0) + value
  }
  return counts
})
function count(key: string) { return totals.value[key] ?? 0 }
const samples = computed(() => tasks.value.reduce((n, t) => n + t.samples, 0))
const metrics = computed(() => {
  const decided = count('success') + count('failure')
  const legacy = count('legacy_reviews') > 0
  const dispatches = count('agy') + count('codex')
  const share = (key: string) => dispatches ? '占派发 ' + rate(count(key), dispatches) : '实测'
  return [
    { key: 'runs', label: '执行次数', value: count('runs') },
    { key: 'success', label: '成功率', value: rate(count('success'), decided), note: count('success') + ' 次成功' },
    { key: 'failure', label: '失败率', value: rate(count('failure'), decided), note: count('failure') + ' 次失败' },
    { key: 'other', label: '未定结果', value: count('runs') - decided },
    { key: 'samples', label: '累计耗时', value: duration(tasks.value.reduce((n, t) => n + t.seconds, 0), samples.value), note: samples.value + ' 次有起止记录' },
    { key: 'wait', label: '额度等待', value: duration(tasks.value.reduce((n, t) => n + t.wait, 0), samples.value), note: '估算 · 含额度确认' },
    { key: 'codex', label: 'Codex 派发', value: count('codex'), note: share('codex') },
    { key: 'agy', label: 'agy 接力', value: count('agy'), note: share('agy') },
    { key: 'reports', label: '接力有效报告率', value: rate(count('reports'), count('agy'), !!count('unknown_reports')), note: count('reports') + ' 份已确认' },
    { key: 'reviews', label: '接力审核', value: count('reviews'), note: legacy ? '历史通过数未知' : count('passed') + ' 次通过' },
    { key: 'first_pass', label: '首轮审核通过率', value: rate(count('first_pass'), count('reviewed'), legacy), note: count('reviewed') + ' 项进入审核' },
    { key: 'rework', label: '返工需求', value: count('rework'), note: '估算 · 按事件计' },
    { key: 'parallel', label: '批次执行', value: count('parallel') },
    { key: 'integrated', label: '已集成', value: count('integrated') },
    { key: 'conflict', label: '合并冲突', value: count('conflict') },
    { key: 'manual', label: '批次转人工', value: count('manual') },
    { key: 'blocked', label: '未启动阻塞', value: count('blocked') },
  ]
})

function matches(task: AnalyticsTask, key: string) {
  const c = task.counts
  switch (key) {
    case 'runs': return true
    case 'other': return (c.runs ?? 0) > (c.success ?? 0) + (c.failure ?? 0)
    case 'samples': return task.samples > 0
    case 'wait': return task.events.some(e => ['waiting_for_quota', 'verifying_quota'].includes(e.kind))
    case 'reports': return !!c.agy
    case 'first_pass': return !!c.reviewed
    default: return !!c[key]
  }
}
const filtered = computed(() => tasks.value.filter(t => matches(t, selected.value)))
const labels: Record<string, string> = {
  ...monitorLabels, ...eventLabels, batch_result: '批次结果', integrating: '开始集成', merge_conflict: '合并冲突',
  batch_check: '批次检查', integrated: '已集成', manual: '转人工', blocked: '阻塞', passed: '通过',
  unconfirmed: '未确认', failed: '失败', timeout: '超时', unavailable: '不可用', stopped: '已停止',
  docs: '文档', tests: '测试', development: '开发', off: '默认分配',
}
function describe(e: AnalyticsEvent) {
  const parts = [eventLabels[e.kind] ?? labels[e.kind] ?? e.kind]
  if (e.dispatch) parts.push('已派发')
  if (e.routing_type) parts.push(e.routing_type === 'review' ? '审核任务' : labels[e.routing_type] ?? e.routing_type)
  if (e.agent) parts.push('候选 ' + (e.agent === 'wait' ? '等待' : e.agent))
  if (e.kind === 'relay_finished') parts.push(e.valid == null ? '报告未知' : e.valid ? '有效报告' : '无有效报告')
  if (e.review && e.review !== 'started') parts.push('审核' + labels[e.review])
  if (e.short != null) parts.push('5 小时已用 ' + e.short + '%')
  if (e.weekly != null) parts.push('周已用 ' + e.weekly + '%')
  for (const value of [e.state, e.result]) if (value) parts.push(labels[value] ?? value)
  return parts.join(' · ')
}
</script>

<template>
  <details class="analysis" @toggle="toggle">
    <summary><strong>统计与分析</strong><span>执行结果 · 双 Agent · 并行批次</span></summary>
    <div class="toolbar">
      <span>工作台与批次 · {{ data ? displayTime(data.at) + ' 快照' : '执行记录' }}</span>
      <button class="button" type="button" :disabled="loading" @click="refresh">{{ loading ? '读取中…' : '刷新统计' }}</button>
    </div>
    <p v-if="failed" class="notice notice-error" role="alert">统计读取失败，调度不受影响。{{ data ? '保留上次快照。' : '' }}</p>
    <p v-if="data?.incomplete" role="alert">部分记录损坏或缺失，以下统计可能不完整。</p>
    <template v-if="tasks.length">
      <div class="metrics">
        <button v-for="m in metrics" :key="m.key" type="button" :aria-pressed="selected === m.key"
          @click="selected = m.key; limit = 10">
          {{ m.label }}<strong>{{ m.value }}</strong><small>{{ m.note ?? '实测' }}</small>
        </button>
      </div>
      <p>执行成功率和失败率仅计明确结果，验收单独记录。耗时含等待，批次按子任务累加。返工按审核未确认和验收失败估算。</p>
      <p>其余指标按事件实测。Token 用量、费用、执行模型和实际返工次数未知。</p>
      <h4 aria-live="polite">{{ metrics.find(m => m.key === selected)?.label }} · {{ filtered.length }} 项关联任务</h4>
      <details v-for="task in filtered.slice(0, limit)" :key="task.id" class="trace">
        <summary><strong>{{ task.title }}</strong><span>{{ task.counts.runs ?? 0 }} 次执行 · 耗时 {{ duration(task.seconds, task.samples) }} · 等待 {{ duration(task.wait, task.samples) }}</span></summary>
        <p>{{ task.workers ? '批次并发上限 ' + task.workers : '工作台任务' }} · {{ task.id }}</p>
        <p>成功 {{ task.counts.success ?? 0 }} · 失败 {{ task.counts.failure ?? 0 }} · Codex 派发 {{ task.counts.codex ?? 0 }} · agy 接力 {{ task.counts.agy ?? 0 }} · 审核 {{ task.counts.reviews ?? 0 }} · 估算返工需求 {{ task.counts.rework ?? 0 }}</p>
        <ol>
          <li v-for="e in task.events" :key="e.id">
            <time>{{ new Date(e.at * 1000).toLocaleString('zh-CN') }} · #{{ e.id }}</time> {{ describe(e) }}
          </li>
        </ol>
      </details>
      <button v-if="filtered.length > limit" type="button" class="button" @click="limit += 10">显示更多任务</button>
    </template>
    <p v-else-if="data">暂无工作台执行记录或已结束的批次。</p>
  </details>
</template>

<style scoped>
.analysis { min-width: 0; padding: var(--sp-3) var(--sp-4); border: 1px solid var(--line); background: var(--surface); border-radius: var(--control-radius); overflow-wrap: anywhere; }
summary { cursor: pointer; }
summary span { margin-inline-start: var(--sp-4); }
span, p, small, time { color: var(--muted); font-size: .9rem; }
.toolbar { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-block: 12px; }
.metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(148px, 100%), 1fr)); gap: 8px; margin-bottom: 12px; }
.metrics button { text-align: left; background: var(--fill); padding: 12px; border: 1px solid transparent; border-radius: var(--control-radius); }
.metrics button:hover, .metrics button[aria-pressed=true] { background: var(--blue-soft); border-color: var(--blue); color: var(--blue-text); }
.metrics strong { display: block; font-size: 1.25rem; font-variant-numeric: tabular-nums; margin-block: 4px; }
h4 { margin-block: 16px 8px; }
.trace { padding-block: 10px; border-top: 1px solid var(--line-soft); }
ol { list-style: none; padding: 0; margin-bottom: 0; }
li { padding-block: 4px; }
time { display: inline-block; min-width: 15rem; font-variant-numeric: tabular-nums; }
@media (max-width: 640px) {
  summary span, time { display: block; margin: 0; min-width: 0; }
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
