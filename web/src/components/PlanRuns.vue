<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { plansApi } from '../api'
import type { AcceptanceResult, PlanRun, PlanRunItem } from '../api'
import { codexLabels, displayTime, monitorLabels } from '../format'

const props = defineProps<{
  project: string; draft: string; version: number; dirty: boolean; scheduled: boolean;
  codexProjectId?: string;
  hasItems: boolean; hasExistingExecution: boolean; hasChecks: boolean;
}>()
const emit = defineEmits<{ openJob: [id: string]; submitted: [] }>()
const runs = ref<PlanRun[]>([])
const selected = ref('')
const current = computed(() => runs.value.find(run => run.id === selected.value))
const submitted = computed(() => runs.value.some(run => run.version === props.version))
const evidence = ref<Record<string, string>>({})
const busy = ref(false)
const error = ref('')
const feedback = ref('')
const documentReasons = { changed: '内容已变更', unavailable: '无法读取', unsafe: '路径需要核对' }
const observationStatus: Record<string, string> = { active: '活动中', idle: '空闲', notLoaded: '未加载', systemError: '系统错误' }
const turnStatus: Record<string, string> = { completed: '完成', inProgress: '进行中', failed: '失败', interrupted: '已中断' }
let timer: ReturnType<typeof setInterval> | undefined
let readVersion = 0

async function operation(action: () => Promise<void>) {
  if (busy.value) return
  readVersion += 1
  error.value = feedback.value = ''
  busy.value = true
  try { await action() }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '请求失败' }
  finally { busy.value = false }
}

async function refresh() {
  const version = ++readVersion
  const updated = await plansApi.runs(props.project, props.draft)
  if (version !== readVersion) return
  runs.value = updated
  if (!runs.value.some(run => run.id === selected.value)) selected.value = runs.value[0]?.id || ''
}

onMounted(() => {
  void operation(refresh)
  timer = setInterval(() => {
    if (!busy.value && runs.value.length) void refresh().catch(() => {})
  }, 4000)
})
onUnmounted(() => clearInterval(timer))

function update(run: PlanRun) {
  const existing = runs.value.findIndex(entry => entry.id === run.id)
  if (existing < 0) runs.value.unshift(run)
  else runs.value[existing] = run
  selected.value = run.id
}

function submit() {
  return operation(async () => {
    update(await plansApi.submit(props.project, props.draft, props.version, props.codexProjectId))
    feedback.value = '计划已提交'
    emit('submitted')
  })
}

function accept(run: PlanRun, item: PlanRunItem, result: AcceptanceResult) {
  return operation(async () => {
    update(await plansApi.accept(props.project, run.id, item.item_id, result, evidence.value[item.item_id].trim()))
    delete evidence.value[item.item_id]
    feedback.value = result === 'passed' ? '已记录验收通过' : '已记录验收失败'
  })
}

function resolveDocuments(run: PlanRun, item: PlanRunItem, frozen: boolean) {
  return operation(async () => {
    update(await plansApi.resolveDocuments(props.project, run.id, item.item_id, frozen))
    feedback.value = frozen ? '已确认沿用冻结片段' : '已请求重新检查文档'
  })
}

function observe(run: PlanRun, item: PlanRunItem) {
  return operation(async () => {
    update(await plansApi.observe(props.project, run.id, item.item_id))
    feedback.value = '已保存会话快照'
  })
}

function describeBlockers(run: PlanRun, item: PlanRunItem) {
  return run.items.filter(entry => item.blocking_items.includes(entry.item_id)).map(entry => {
    const status = entry.acceptance_result === 'failed' ? '验收失败'
      : entry.monitor_state === 'completed' ? '待验收'
      : entry.monitor_state ? monitorLabels[entry.monitor_state] : '待验收'
    return `${entry.title}（${status}）`
  }).join('、')
}
</script>

<template>
  <section class="plan-stack plan-run-section" aria-label="计划运行">
    <div class="plan-row">
      <h3>计划运行</h3>
      <div class="plan-actions">
        <button v-if="runs.length" type="button" class="button" :disabled="busy" @click="operation(refresh)">刷新运行状态</button>
        <button v-if="!submitted && hasItems" type="button" class="button primary" :disabled="busy || dirty || hasExistingExecution" @click="submit">
          {{ scheduled ? '按排期提交计划' : '立即提交计划' }}
        </button>
      </div>
    </div>
    <p v-if="dirty" class="muted">保存修改后可提交当前版本。</p>
    <p v-else-if="hasExistingExecution && !submitted" class="notice notice-warn">现有会话可提交为仅监测项。执行项请选择新建会话。</p>
    <p v-else-if="!submitted && hasItems" class="muted">提交会授权计划中的执行项，并保留任务排期、前置验收和续跑设置。</p>
    <p v-if="!submitted && hasChecks" class="muted">提交也会授权控制台运行已填写的验收程序。</p>
    <div aria-live="polite">
      <p v-if="error" class="notice notice-error" role="alert">{{ error }}</p>
      <p v-if="feedback" class="notice notice-success">{{ feedback }}</p>
    </div>
    <label v-if="runs.length > 1">已提交版本
      <select v-model="selected" :disabled="busy" @change="evidence = {}">
        <option v-for="run in runs" :key="run.id" :value="run.id">第 {{ run.version }} 版 · {{ displayTime(run.created_at) }}</option>
      </select>
    </label>
    <template v-if="current">
      <p class="muted">第 {{ current.version }} 版 · {{ displayTime(current.created_at) }} 已提交</p>
      <article v-for="item in current.items" :key="item.item_id" class="plan-item plan-stack">
        <div class="plan-row">
          <h4>{{ item.title }}</h4>
          <button v-if="item.job_id" type="button" class="button" @click="emit('openJob', item.job_id)">查看任务详情</button>
          <button v-else type="button" class="button" :disabled="busy || item.blocking_items.length > 0" @click="observe(current, item)">读取会话快照</button>
        </div>
        <p v-if="item.monitor_state">{{ monitorLabels[item.monitor_state] }} <span v-if="item.codex_state">· {{ codexLabels[item.codex_state] }}</span></p>
        <p v-else class="muted">仅监测 · {{ item.thread_id }}</p>
        <p v-if="item.blocking_items.length" class="notice notice-warn">等待前置验收 · {{ describeBlockers(current, item) }}</p>
        <p v-if="item.next_start_at" class="muted">计划开始 · {{ displayTime(item.next_start_at, item.timezone || undefined) }} · {{ item.timezone }}</p>
        <p v-if="item.next_check_at" class="muted">下次额度检查 · {{ displayTime(item.next_check_at, item.timezone || undefined) }} · {{ item.timezone }}</p>
        <p v-if="item.observation" class="muted">
          快照 · {{ displayTime(item.observation.checked_at) }} · {{ observationStatus[item.observation.status] || '状态待核对' }}
          <span v-if="item.observation.turn_status">· 最近回合 {{ turnStatus[item.observation.turn_status] || item.observation.turn_status }}</span>
        </p>
        <div v-if="item.document_issues.length" class="plan-stack">
          <p class="notice notice-warn">需求文档待核对，任务暂停派发。</p>
          <ul><li v-for="issue in item.document_issues" :key="issue.path">{{ issue.path }} · {{ documentReasons[issue.reason] }}</li></ul>
          <div class="plan-actions">
            <button type="button" class="button" :disabled="busy" @click="resolveDocuments(current, item, false)">重新核对文档</button>
            <button v-if="!item.document_issues.some(issue => issue.reason === 'unsafe')" type="button" class="button" :disabled="busy" @click="resolveDocuments(current, item, true)">沿用冻结片段并恢复</button>
          </div>
        </div>
        <p v-if="item.acceptance_evidence" class="plan-evidence">{{ item.acceptance_result === 'passed' ? '验收通过' : '验收失败' }} · {{ item.acceptance_evidence }}</p>
        <p v-if="item.verification_evidence && item.verification_evidence !== item.acceptance_evidence" class="muted">{{ item.verification_evidence }}</p>
        <p v-if="item.report_path" class="plan-path">
          <a :href="plansApi.reportUrl(project, current.id, item.item_id)" target="_blank" rel="noopener">打开验收文档</a> · <code>{{ item.report_path }}</code>
        </p>
        <div v-if="item.monitor_state === 'completed' && item.acceptance_result !== 'passed'" class="plan-stack">
          <p>验收条件 · {{ item.acceptance }}</p>
          <label>验收证据<textarea v-model="evidence[item.item_id]" rows="2" maxlength="4000" :disabled="busy" /></label>
          <div class="plan-actions">
            <button type="button" class="button primary" :disabled="busy || !evidence[item.item_id]?.trim()" @click="accept(current, item, 'passed')">确认验收通过</button>
            <button type="button" class="button" :disabled="busy || !evidence[item.item_id]?.trim()" @click="accept(current, item, 'failed')">记录验收失败</button>
          </div>
        </div>
      </article>
    </template>
  </section>
</template>
