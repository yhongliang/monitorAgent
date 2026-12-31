<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { ArrowLeft, PanelsTopLeft, Plus, RefreshCw } from 'lucide-vue-next'
import { api } from './api'
import type { Action, CodexProject, DesktopSession, GuardProjectCatalog, Job, JobEvent, Overview, Schedule, SessionGuard } from './api'
import AnalyticsPanel from './components/AnalyticsPanel.vue'
import JobDetails from './components/JobDetails.vue'
import JobEditor from './components/JobEditor.vue'
import JobList from './components/JobList.vue'
import Orchestration from './components/Orchestration.vue'
import SessionGuards from './components/SessionGuards.vue'
import QuotaSummary from './components/QuotaSummary.vue'
import TaskComposer from './components/TaskComposer.vue'

type PlanContext = { projectId: string; cwd: string; threadId: string; prompt: string }
const workbench = ref<InstanceType<typeof SessionGuards> | null>(null)
const overview = ref<Overview | null>(null)
const jobs = ref<Job[]>([])
const events = ref<JobEvent[]>([])
const selected = ref<string | null>(null)
const project = ref<CodexProject>()
const session = ref<DesktopSession>()
const catalog = ref<GuardProjectCatalog>({ projects: [], sessions: [] })
const observations = ref<SessionGuard[]>([])
const job = computed(() => jobs.value.find(row => row.id === selected.value) || null)
const loading = ref(true)
const refreshing = ref(false)
const busy = ref(false)
const online = ref(false)
const serviceError = ref('')
const eventError = ref('')
const editorError = ref('')
const feedback = ref('')
const actionError = ref('')
const editor = ref(false)
const composer = ref(false)
const composerInitial = ref<PlanContext>()
const inspector = ref<'' | 'job' | 'plan'>('')
const plan = ref<PlanContext>()
const planDirty = ref(false)
const detailHeading = ref<HTMLElement | null>(null)
const planDirectory = ref('')
let polling: ReturnType<typeof setInterval> | undefined
let eventVersion = 0

function pathKey(path: string) {
  return path.replace(/\\/g, '/').replace(/\/+$/, '')
}
const projectJobs = computed(() => {
  const target = project.value
  if (!target) return jobs.value
  const threadProjects = new Map(catalog.value.sessions.map(item => [item.id, item.project_id]))
  const roots = catalog.value.projects.flatMap(item => item.roots.map(path => ({ id: item.id, path: pathKey(path) })))
    .sort((left, right) => right.path.length - left.path.length)
  return jobs.value.filter(item => {
    const known = item.codex_project_id || (item.thread_id && threadProjects.get(item.thread_id))
    if (known) return known === target.id
    const directory = pathKey(item.cwd)
    return roots.find(root => directory === root.path || directory.startsWith(root.path + '/'))?.id === target.id
  })
})
const summary = computed(() => {
  const jobs = projectJobs.value
  const tracked = new Set(jobs.map(row => row.thread_id))
  const visible = new Set(catalog.value.sessions.filter(row => !project.value || row.project_id === project.value.id).map(row => row.id))
  const sessions = observations.value.filter(row => visible.has(row.thread_id) && !tracked.has(row.thread_id))
  return [
    { label: '执行中', value: jobs.filter(row => row.monitor_state === 'monitoring' && row.codex_state !== 'quota').length
      + sessions.filter(row => row.status === 'running').length },
    { label: '等待额度', value: jobs.filter(row => row.monitor_state === 'monitoring' && row.codex_state === 'quota').length
      + sessions.filter(row => row.status === 'quota').length },
    { label: '待处理', value: jobs.filter(row => row.monitor_state === 'attention' || row.monitor_state === 'error').length
      + sessions.filter(row => row.status === 'attention').length },
    { label: '已完成', value: jobs.filter(row => row.monitor_state === 'completed').length
      + sessions.filter(row => row.status === 'finished').length },
  ]
})

function errorText(error: unknown) {
  return error instanceof Error ? error.message : '请求失败'
}

async function readEvents() {
  const id = selected.value
  if (!id) return
  const version = ++eventVersion
  try {
    const data = await api.events(id)
    if (selected.value === id && eventVersion === version) {
      events.value = data
      eventError.value = ''
    }
  } catch (error) {
    if (selected.value === id && eventVersion === version) eventError.value = errorText(error)
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const [status, rows] = await Promise.all([api.overview(), api.jobs()])
    overview.value = status
    if (!busy.value) {
      jobs.value = rows
      if (selected.value) void readEvents()
    }
    online.value = true
    serviceError.value = ''
  } catch (error) {
    online.value = false
    serviceError.value = '暂时无法连接本机服务 · ' + errorText(error)
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

watch(selected, () => {
  events.value = []
  eventError.value = ''
  void readEvents()
})
watch(() => job.value?.thread_id, (current, previous) => {
  if (current && !previous && !catalog.value.sessions.some(row => row.id === current)) workbench.value?.refreshStatus()
})
watch(project, item => { planDirectory.value = item?.roots.length === 1 ? item.roots[0] : '' })

onMounted(() => {
  void refresh()
  polling = setInterval(() => { void refresh() }, 4000)
})
onUnmounted(() => clearInterval(polling))

function syncWorkspace() {
  void refresh()
  workbench.value?.refreshStatus()
}

function update(updated: Job) {
  const index = jobs.value.findIndex(entry => entry.id === updated.id)
  if (index >= 0) jobs.value.splice(index, 1, updated)
  else jobs.value.unshift(updated)
}

async function saveSchedule(payload: Schedule) {
  const id = selected.value
  if (!id || busy.value) return
  busy.value = true
  editorError.value = ''
  try {
    update(await api.schedule(id, payload))
    editor.value = false
    feedback.value = '排期已更新'
  } catch (error) { editorError.value = errorText(error) }
  finally { busy.value = false }
}

async function runAction(action: Action) {
  const id = selected.value
  if (!id || busy.value) return
  busy.value = true
  actionError.value = feedback.value = ''
  try {
    update(await api.action(id, action))
    void readEvents()
    feedback.value = { start: '任务已加入监测队列', pause: '已请求暂停监测', enable: '排期已启用' }[action]
  } catch (error) { actionError.value = errorText(error) }
  finally { busy.value = false }
}

function canNavigate() {
  return inspector.value !== 'plan' || !planDirty.value || window.confirm('编排草稿尚未保存。确定离开当前编辑吗？')
}

function resetInspector() {
  inspector.value = ''
  selected.value = null
  planDirty.value = false
  actionError.value = feedback.value = ''
}

function goBack() {
  if (canNavigate()) resetInspector()
}

function setContext(nextProject?: CodexProject, nextSession?: DesktopSession) {
  project.value = nextProject
  session.value = nextSession
}

function focusDetail() {
  if (window.matchMedia('(max-width: 720px)').matches) void nextTick(() => detailHeading.value?.focus())
}

function openJob(id: string) {
  selected.value = id
  inspector.value = 'job'
  actionError.value = ''
  focusDetail()
  void refresh()
}

function openPlanJob(id: string) {
  if (canNavigate()) openJob(id)
}

function openComposer(initial?: PlanContext) {
  if (!initial && inspector.value === 'plan' && planDirty.value) {
    if (!canNavigate()) return
    resetInspector()
  }
  composerInitial.value = initial
  composer.value = true
}

function taskCreated(created: Job) {
  composer.value = false
  update(created)
  if (created.codex_project_id && project.value?.id !== created.codex_project_id) {
    workbench.value?.selectProject(created.codex_project_id, true)
  }
  openJob(created.id)
  feedback.value = created.monitor_state === 'queued' ? '任务已入队，等待 Codex 执行'
    : created.monitor_state === 'scheduled' ? '任务已创建并启用排期' : '监测任务已创建'
}

function dispatched(row: SessionGuard) {
  if (row.uncertain) {
    workbench.value?.showDispatched(row)
    return
  }
  composer.value = false
  workbench.value?.showDispatched(row)
}

function openPlan(context: PlanContext) {
  composer.value = false
  plan.value = context
  selected.value = null
  planDirty.value = false
  inspector.value = 'plan'
  focusDetail()
}

function openProjectPlans() {
  if (!project.value || !planDirectory.value) return
  openPlan({ projectId: project.value.id, cwd: planDirectory.value, threadId: '', prompt: '' })
}
</script>

<template>
  <header class="chrome">
    <div class="chrome-inner">
      <div class="brand"><PanelsTopLeft :size="28" :stroke-width="1.8" aria-hidden="true" /><span>Codex 监测控制台</span></div>
      <div class="chrome-tools">
        <span class="service-state" :title="overview?.host"><i class="dot" :data-tone="online ? 'green' : 'gray'" />{{ online ? '本机服务' : loading ? '正在连接' : '服务离线' }}</span>
        <button class="icon-button refresh" type="button" aria-label="同步项目和状态" title="同步项目和状态" :disabled="refreshing || busy" @click="syncWorkspace"><RefreshCw :size="19" /></button>
      </div>
    </div>
  </header>
  <main class="workspace-page">
    <div class="page-heading workspace-heading">
      <div><h1>项目工作台</h1><p>选中项目或会话，发起任务并跟踪执行。</p></div>
      <button type="button" class="button primary create-button" :disabled="!online" @click="openComposer()"><Plus :size="20" aria-hidden="true" />发起任务</button>
    </div>
    <p v-if="serviceError" class="notice notice-error" role="alert">{{ serviceError }}</p>
    <details class="workspace-quota">
      <summary>
        <strong>Codex 额度</strong>
        <span>5 小时<span v-if="overview?.quota?.data?.short"> · 已用 {{ overview.quota.data.short.usedPercent }}%</span></span>
        <span>每周<span v-if="overview?.quota?.data?.weekly"> · 已用 {{ overview.quota.data.weekly.usedPercent }}%</span></span>
      </summary>
      <QuotaSummary :overview="overview" :loading="loading" />
    </details>
    <AnalyticsPanel />
    <p v-if="feedback" class="notice notice-success" role="status">{{ feedback }}</p>
    <p v-if="actionError" class="notice notice-error" role="alert">{{ actionError }}</p>
    <SessionGuards ref="workbench" :can-navigate="canNavigate" @catalog="catalog = $event"
      @observations="observations = $event" @context="setContext" @navigate="resetInspector">
      <template v-if="inspector" #inspector>
        <div class="workspace-context" ref="detailHeading" tabindex="-1">
          <button type="button" class="button" @click="goBack"><ArrowLeft :size="16" aria-hidden="true" />返回{{ session ? '会话' : '任务列表' }}</button>
        </div>
        <JobDetails v-if="inspector === 'job'" :job="job" :events="events" :event-error="eventError"
          :busy="busy" :online="online" @action="runAction" @edit="editorError = ''; editor = true" />
        <Orchestration v-else-if="plan" :key="plan.cwd + plan.threadId + plan.prompt" :workspace="plan"
          @open-job="openPlanJob" @dirty="planDirty = $event" @send-plan="openComposer" @submitted="refresh" />
      </template>
      <div class="workspace-project">
        <div class="workspace-project-heading">
          <h2>{{ project?.name ?? '全部任务' }}</h2>
          <div v-if="project" class="workspace-plan-link">
            <select v-if="project.roots.length > 1" v-model="planDirectory" aria-label="计划工作目录">
              <option value="">选择计划工作目录</option>
              <option v-for="path in project.roots" :key="path" :value="path">{{ path }}</option>
            </select>
            <button type="button" class="button" :disabled="!planDirectory || !online" @click="openProjectPlans">计划与验收</button>
          </div>
        </div>
        <dl class="workspace-summary">
          <div v-for="item in summary" :key="item.label"><dt>{{ item.label }}</dt><dd>{{ item.value }}</dd></div>
        </dl>
        <JobList :key="project?.id ?? 'all'" :jobs="projectJobs" :selected="selected" :loading="loading" :online="online"
          @select="openJob" @create="openComposer()" />
      </div>
    </SessionGuards>
  </main>
  <TaskComposer v-if="composer" :catalog="catalog" :project-id="composerInitial?.projectId ?? project?.id ?? ''"
    :session-id="composerInitial?.threadId ?? session?.id ?? ''" :initial="composerInitial"
    @close="composer = false" @created="taskCreated" @dispatched="dispatched" @notice="feedback = $event" @plan="openPlan" />
  <JobEditor v-if="editor && job" :job="job" :busy="busy" :error="editorError" @close="editor = false" @schedule="saveSchedule" />
</template>

<style scoped>
.workspace-page { display: grid; gap: var(--sp-4); }
.workspace-heading { margin-bottom: 0; }
.workspace-quota { padding: var(--sp-3) var(--sp-4); background: var(--surface); border: 1px solid var(--line); border-radius: var(--control-radius); }
.workspace-quota summary { cursor: pointer; }
.workspace-quota summary > span { color: var(--muted); margin-inline-start: var(--sp-4); }
.workspace-quota :deep(.quota-area) { margin: var(--sp-3) 0 0; }
.workspace-project { display: grid; gap: var(--sp-4); min-width: 0; }
.workspace-project :deep(.job-list), .workspace-page :deep(.job-detail) { min-height: 0; }
.workspace-project-heading, .workspace-plan-link { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-3); }
.workspace-project-heading { justify-content: space-between; }
.workspace-project-heading h2 { overflow-wrap: anywhere; }
.workspace-plan-link { min-width: 0; }
.workspace-plan-link select { max-width: min(24rem, 100%); }
.workspace-summary { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin: 0; border-block: 1px solid var(--line); }
.workspace-summary > div { display: grid; gap: var(--sp-1); padding: var(--sp-3); }
.workspace-summary > div + div { border-inline-start: 1px solid var(--line-soft); }
.workspace-summary dt { font-size: .85rem; color: var(--muted); }
.workspace-summary dd { margin: 0; font-size: 1.25rem; font-weight: 700; font-variant-numeric: tabular-nums; }
.workspace-context { overflow-wrap: anywhere; }
@media (max-width: 720px) {
  .workspace-heading { flex-wrap: wrap; }
  .workspace-summary > div { padding: var(--sp-2); }
}
@media (max-width: 480px) {
  .workspace-project :deep(th:first-child), .workspace-project :deep(td:first-child) { width: 52%; }
  .workspace-project :deep(th:nth-child(2)), .workspace-project :deep(td:nth-child(2)),
  .workspace-project :deep(th:nth-child(3)), .workspace-project :deep(td:nth-child(3)) { width: 24%; }
  .workspace-project :deep(th:last-child), .workspace-project :deep(td:last-child) { display: none; }
  .workspace-project :deep(.task-name > span) { white-space: normal; overflow-wrap: anywhere; }
}
</style>
