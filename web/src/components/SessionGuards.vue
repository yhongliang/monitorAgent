<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { AlertCircle, CheckCircle2, ChevronDown, ChevronRight, Folder, FolderOpen, Info, LoaderCircle, RefreshCw, Search } from 'lucide-vue-next'
import { guardApi } from '../api'
import type { GuardCandidate, SessionGuard } from '../api'
import { displayTime } from '../format'

type Action = 'discover' | 'refresh' | 'enroll' | 'start' | 'interrupt' | 'continue' | 'stop' | 'reconcile'
type Feedback = { tone: 'info' | 'success' | 'warning' | 'error'; title: string; detail?: string }
const pendingLabels: Record<Action, string> = {
  discover: '正在读取 Codex 会话…', refresh: '正在刷新状态…', enroll: '正在保存设置…',
  start: '正在发送任务…', interrupt: '正在提交停止请求…', continue: '正在发送继续指令…',
  stop: '正在停止观察…', reconcile: '正在核对原会话…',
}
const actionNames: Record<Action, string> = {
  discover: '读取会话', refresh: '刷新状态', enroll: '保存设置', start: '发送任务',
  interrupt: '停止回合', continue: '继续任务', stop: '停止观察', reconcile: '核对原会话',
}
const statuses: Record<SessionGuard['status'], { label: string; tone: string }> = {
  connecting: { label: '连接中', tone: 'blue' },
  running: { label: '执行中', tone: 'blue' },
  quota: { label: '等待额度', tone: 'amber' },
  goal_ready: { label: '额度已恢复', tone: 'blue' },
  confirming: { label: '正在确认', tone: 'blue' },
  finished: { label: '已结束', tone: 'green' },
  attention: { label: '待核对', tone: 'amber' },
  stopped: { label: '已停止观察', tone: 'gray' },
  interrupted: { label: '已中断', tone: 'gray' },
}

const candidates = ref<GuardCandidate[]>([])
const guards = ref<SessionGuard[]>([])
const selected = ref('')
const search = ref('')
const expandedProjects = ref(new Set<string>())
const collapsedSearchProjects = ref(new Set<string>())
const drafts = ref<Record<string, string>>({})
const authorized = ref(false)
const busy = ref<Action | null>(null)
const feedback = ref<Feedback | null>(null)
const listFeedback = ref<Feedback | null>(null)
const pollError = ref(false)
const awaiting = ref<{ id: string; action: 'start' | 'continue' | 'interrupt' } | null>(null)
const detailHeading = ref<HTMLElement | null>(null)
const byId = computed(() => new Map(guards.value.map(row => [row.thread_id, row])))
const attached = computed(() => byId.value.get(selected.value))
const sessions = computed(() => {
  const rows = new Map<string, GuardCandidate>()
  for (const row of guards.value) rows.set(row.thread_id, { id: row.thread_id, title: row.title, cwd: row.cwd })
  for (const row of candidates.value) rows.set(row.id, row)
  return rows
})
const selectedSession = computed(() => sessions.value.get(selected.value))
const searchTerm = computed(() => search.value.trim().toLocaleLowerCase())
const projectOrder = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' })
const projects = computed(() => {
  const groups = new Map<string, GuardCandidate[]>()
  for (const session of sessions.value.values()) {
    const group = groups.get(session.cwd)
    if (group) group.push(session)
    else groups.set(session.cwd, [session])
  }
  const nameCounts = new Map<string, number>()
  const rows = [...groups].map(([path, sessions]) => {
    const name = path.split(/[\\/]/).filter(Boolean).at(-1) || path
    nameCounts.set(name, (nameCounts.get(name) ?? 0) + 1)
    return { path, name, sessions, id: `control-project-${encodeURIComponent(path)}` }
  })
  return rows.sort((a, b) => projectOrder.compare(a.name, b.name) || projectOrder.compare(a.path, b.path))
    .map(project => ({ ...project, showPath: (nameCounts.get(project.name) ?? 0) > 1 }))
})
const visibleProjects = computed(() => {
  const filter = searchTerm.value
  if (!filter) return projects.value
  return projects.value.map(project => project.path.toLocaleLowerCase().includes(filter) ? project : {
    ...project,
    sessions: project.sessions.filter(session => `${session.title} ${session.id}`.toLocaleLowerCase().includes(filter)),
  }).filter(project => project.sessions.length)
})
const prompt = computed({
  get: () => drafts.value[selected.value] ?? '',
  set: (value: string) => { drafts.value[selected.value] = value },
})
const confirmed = computed(() => attached.value?.status === 'confirming')
const sendBlocked = computed(() => attached.value?.uncertain || confirmed.value || attached.value?.status === 'running'
  || attached.value?.interruptible)
const enrollLabel = computed(() => attached.value?.enabled ? '保存续跑设置' : attached.value ? '重新观察会话' : '加入控制台')
const displayedFeedback = computed<Feedback>(() => {
  if (busy.value && busy.value !== 'discover' && busy.value !== 'refresh') {
    return { tone: 'info', title: pendingLabels[busy.value] }
  }
  if (feedback.value) return feedback.value
  const row = attached.value
  if (row?.enabled && row.status === 'confirming') return { tone: 'info', title: '正在确认指令结果', detail: row.detail }
  if (row?.uncertain) return { tone: 'warning', title: '上一条指令结果待核对', detail: '先核对原会话的最新状态，确认接下来可以执行的操作。' }
  if (row) return {
    tone: row.status === 'attention' || row.status === 'quota' ? 'warning' : 'info',
    title: statuses[row.status].label,
    detail: row.detail,
  }
  return { tone: 'info', title: '会话可以直接派发任务', detail: '也可以先加入控制台，查看原会话是否正在执行。' }
})
const shownListFeedback = computed<Feedback | null>(() => busy.value === 'discover' || busy.value === 'refresh'
  ? { tone: 'info', title: pendingLabels[busy.value] } : listFeedback.value)
const icons = { info: Info, success: CheckCircle2, warning: AlertCircle, error: AlertCircle }

let timer: ReturnType<typeof setInterval> | undefined
let listVersion = 0

function projectExpanded(path: string) {
  return searchTerm.value ? !collapsedSearchProjects.value.has(path) : expandedProjects.value.has(path)
}

function toggleProject(path: string) {
  const paths = searchTerm.value ? collapsedSearchProjects.value : expandedProjects.value
  if (paths.has(path)) paths.delete(path)
  else paths.add(path)
}

watch(searchTerm, () => collapsedSearchProjects.value.clear())

function selectSession(id: string, focus = false) {
  if (selected.value === id) return
  selected.value = id
  const path = selectedSession.value?.cwd
  if (path) expandedProjects.value.add(path)
  authorized.value = byId.value.get(id)?.resume_on_quota ?? false
  feedback.value = null
  if (focus && window.matchMedia('(max-width: 720px)').matches) {
    void nextTick(() => detailHeading.value?.focus())
  }
}

function applyGuard(row: SessionGuard) {
  guards.value = byId.value.has(row.thread_id)
    ? guards.value.map(item => item.thread_id === row.thread_id ? row : item)
    : [row, ...guards.value]
}

async function refresh() {
  const version = ++listVersion
  const rows = await guardApi.list()
  if (version !== listVersion) return
  guards.value = rows
  pollError.value = false
  if (!selected.value && rows.length) selectSession(rows.find(row => row.uncertain)?.thread_id ?? rows[0].thread_id)
}

function refreshQuietly() {
  void refresh().catch(() => { pollError.value = true })
}

async function operation(action: Action, run: () => Promise<Feedback>) {
  if (busy.value) return
  const target = action === 'discover' || action === 'refresh' ? listFeedback : feedback
  busy.value = action
  target.value = null
  ++listVersion
  try { target.value = await run() }
  catch (error) {
    target.value = { tone: 'error', title: `${actionNames[action]}未完成`, detail: error instanceof Error ? error.message : '暂时无法连接，请重试。' }
    if (target === feedback) refreshQuietly()
  } finally { busy.value = null }
}

function discover() {
  void operation('discover', async () => {
    candidates.value = await guardApi.candidates()
    return { tone: 'success', title: `已读取 ${candidates.value.length} 个会话` }
  })
}

function refreshStatus() {
  void operation('refresh', async () => {
    await refresh()
    return { tone: 'success', title: '状态已刷新' }
  })
}

function enroll() {
  void operation('enroll', async () => {
    const wasEnabled = attached.value?.enabled
    const row = await guardApi.enroll(selected.value, authorized.value)
    applyGuard(row)
    return { tone: 'success', title: wasEnabled ? '续跑设置已保存' : '已开始观察' }
  })
}

function recordReceipt(row: SessionGuard, action: 'start' | 'continue' | 'interrupt'): Feedback {
  applyGuard(row)
  if (row.uncertain) return {
    tone: 'warning', title: `${actionNames[action]}结果待核对`, detail: '请核对原会话的最新状态，再决定是否重试。',
  }
  awaiting.value = { id: row.thread_id, action }
  return { tone: 'info', title: 'Codex 已收到指令，正在核对结果', detail: row.detail }
}

function sendTask() {
  if (!selected.value || !prompt.value.trim() || sendBlocked.value) return
  void operation('start', async () => {
    const id = selected.value
    if (!attached.value) applyGuard(await guardApi.enroll(id, false))
    const row = await guardApi.startTurn(id, { prompt: prompt.value.trim(), resume_on_quota: authorized.value })
    if (!row.uncertain) prompt.value = ''
    return recordReceipt(row, 'start')
  })
}

function interrupt(row: SessionGuard) {
  if (!row.turn_id) return
  const turn = row.turn_id
  void operation('interrupt', async () => recordReceipt(await guardApi.interruptTurn(row.thread_id, turn), 'interrupt'))
}

function continueTask(row: SessionGuard) {
  if (!row.turn_id) return
  const previous = row.turn_id
  void operation('continue', async () => recordReceipt(await guardApi.startTurn(row.thread_id, {
    prompt: '请根据原会话的任务要求和已经完成的进度，从中断处继续执行。',
    previous_turn_id: previous,
  }), 'continue'))
}

function stop(id: string) {
  void operation('stop', async () => {
    const result = await guardApi.stop(id)
    applyGuard(result.guard)
    return { tone: 'success', title: '已停止观察', detail: '仍可在这里查看和控制原会话。' }
  })
}

function reconcile(id: string) {
  void operation('reconcile', async () => {
    const result = await guardApi.reconcile(id)
    applyGuard(result.guard)
    const running = result.guard.status === 'running'
    return { tone: running ? 'warning' : 'success', title: running ? '回合仍在运行' : '已核对原会话', detail: result.guard.detail }
  })
}

watch(guards, () => {
  if (!awaiting.value) return
  const { id, action } = awaiting.value
  const row = byId.value.get(id)
  if (!row || row.status === 'confirming' || row.status === 'connecting') return
  awaiting.value = null
  if (id !== selected.value) return
  if (row.uncertain || row.status === 'attention' || row.status === 'quota') {
    feedback.value = { tone: 'warning', title: statuses[row.status].label, detail: row.detail }
  } else {
    const title = action === 'interrupt' ? (row.status === 'interrupted' ? '当前回合已停止' : '已核对目标回合')
      : row.status === 'finished' ? '回合已结束' : 'Codex 已开始执行'
    feedback.value = { tone: 'success', title, detail: row.detail }
  }
})

onMounted(() => {
  refreshQuietly()
  timer = setInterval(() => { if (!busy.value) refreshQuietly() }, 4000)
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <div class="page-heading control-heading">
    <div><h1>会话控制</h1><p>在原 Codex 会话中启动、停止和继续任务。</p></div>
    <button class="button" type="button" :disabled="!!busy" @click="refreshStatus">
      <component :is="busy === 'refresh' ? LoaderCircle : RefreshCw" :size="16" :class="{ spin: busy === 'refresh' }" aria-hidden="true" />
      {{ busy === 'refresh' ? '刷新中…' : '刷新状态' }}
    </button>
  </div>
  <div class="panel control-workspace">
    <aside class="control-list" aria-labelledby="control-list-title">
      <div class="control-row">
        <h2 id="control-list-title">会话列表</h2>
        <button type="button" class="button primary" :disabled="!!busy" @click="discover">
          <LoaderCircle v-if="busy === 'discover'" class="spin" :size="16" aria-hidden="true" />
          {{ busy === 'discover' ? '读取中…' : '读取 Codex 会话' }}
        </button>
      </div>
      <label class="control-search">
        <Search :size="17" aria-hidden="true" />
        <input v-model="search" type="search" aria-label="搜索会话或项目" placeholder="搜索会话或项目">
      </label>
      <p v-if="shownListFeedback" class="control-list-result" :data-tone="shownListFeedback.tone"
        :role="shownListFeedback.tone === 'error' ? 'alert' : 'status'">
        {{ shownListFeedback.title }}<span v-if="shownListFeedback.detail"> · {{ shownListFeedback.detail }}</span>
      </p>
      <p v-if="pollError" class="control-list-result" data-tone="warning" role="status">自动刷新暂不可用，当前显示的是上次读取的状态。</p>
      <ul v-if="visibleProjects.length" class="control-projects">
        <li v-for="project in visibleProjects" :key="project.path">
          <button type="button" class="control-project" :aria-expanded="projectExpanded(project.path)"
            :aria-controls="project.id" :title="project.path" @click="toggleProject(project.path)">
            <component :is="projectExpanded(project.path) ? ChevronDown : ChevronRight" :size="15" aria-hidden="true" />
            <component :is="projectExpanded(project.path) ? FolderOpen : Folder" :size="17" aria-hidden="true" />
            <span class="control-project-name"><strong>{{ project.name }}</strong><small v-if="project.showPath" dir="auto">{{ project.path }}</small></span>
            <span class="control-project-count" :aria-label="`${project.sessions.length} 个会话`">{{ project.sessions.length }}</span>
          </button>
          <ul v-show="projectExpanded(project.path)" :id="project.id" class="control-sessions">
            <li v-for="session in project.sessions" :key="session.id">
              <button type="button" :aria-current="selected === session.id ? 'true' : undefined"
                :disabled="!!busy" :title="session.title" @click="selectSession(session.id, true)">
                <span class="control-session-name">{{ session.title }}</span>
                <span v-if="byId.has(session.id)" class="pill" :data-tone="statuses[byId.get(session.id)!.status].tone">
                  {{ statuses[byId.get(session.id)!.status].label }}
                </span>
              </button>
            </li>
          </ul>
        </li>
      </ul>
      <p v-else class="control-list-result muted">{{ search.trim() ? '没有匹配的会话' : '读取 Codex 会话后，可按名称或项目查找。' }}</p>
    </aside>
    <section class="control-detail" aria-labelledby="control-detail-title">
      <template v-if="selectedSession">
        <div>
          <div class="control-title">
            <h2 id="control-detail-title" ref="detailHeading" tabindex="-1">{{ selectedSession.title }}</h2>
            <span v-if="attached" class="pill" :data-tone="statuses[attached.status].tone">{{ statuses[attached.status].label }}</span>
          </div>
          <p class="control-path muted" :title="selectedSession.cwd">{{ selectedSession.cwd }}</p>
        </div>
        <div class="control-progress" :data-tone="displayedFeedback.tone">
          <div class="control-progress-copy" :role="displayedFeedback.tone === 'error' ? 'alert' : 'status'">
            <component :is="(busy && busy !== 'discover' && busy !== 'refresh') || confirmed ? LoaderCircle : icons[displayedFeedback.tone]"
              :class="{ spin: (busy && busy !== 'discover' && busy !== 'refresh') || confirmed }" :size="21" aria-hidden="true" />
            <div><strong>{{ displayedFeedback.title }}</strong><p v-if="displayedFeedback.detail">{{ displayedFeedback.detail }}</p>
              <p v-if="attached?.reset_at">预计额度恢复 · {{ displayTime(attached.reset_at) }}</p>
            </div>
          </div>
          <div v-if="attached" class="plan-actions control-commands">
            <button v-if="attached.uncertain && !attached.enabled" type="button" class="button" :disabled="!!busy" @click="reconcile(attached.thread_id)">
              {{ busy === 'reconcile' ? '核对中…' : '重新核对原会话' }}
            </button>
            <button v-if="attached.interruptible && attached.turn_id && !attached.uncertain" type="button" class="button control-danger"
              :disabled="!!busy" @click="interrupt(attached)">
              {{ busy === 'interrupt' ? '提交停止中…' : '停止当前回合' }}
            </button>
            <button v-if="attached.status === 'interrupted'" type="button" class="button" :disabled="!!busy" @click="continueTask(attached)">
              {{ busy === 'continue' ? '提交继续中…' : '继续原任务' }}
            </button>
            <button v-if="attached.enabled && !confirmed" type="button" class="button" :disabled="!!busy" @click="stop(attached.thread_id)">
              {{ busy === 'stop' ? '停止观察中…' : '停止观察' }}
            </button>
          </div>
        </div>
        <form class="control-form" @submit.prevent="sendTask">
          <label for="control-prompt">任务指令</label>
          <textarea id="control-prompt" v-model="prompt" :disabled="!!busy" rows="4" maxlength="20000"
            placeholder="例如：根据原会话的要求继续实现，并完成验收检查。" />
          <label class="control-toggle"><input v-model="authorized" type="checkbox" :disabled="!!busy || attached?.uncertain || confirmed">额度自然恢复后自动续跑普通回合</label>
          <p v-if="sendBlocked" class="muted control-hint">{{ attached?.uncertain ? '核对上一条指令后可派发新任务。' : confirmed ? '正在核对上一条指令结果。' : '当前回合结束或停止后，可发送新任务。' }}</p>
          <div class="plan-actions">
            <button type="submit" class="button primary" :disabled="!!busy || !prompt.trim() || sendBlocked">
              {{ busy === 'start' ? '发送中…' : '发送并开始' }}
            </button>
            <button type="button" class="button" :disabled="!!busy || attached?.uncertain || confirmed || (attached?.enabled && attached.resume_on_quota === authorized)" @click="enroll">
              {{ busy === 'enroll' ? '保存中…' : enrollLabel }}
            </button>
          </div>
        </form>
        <details class="control-meta">
          <summary><ChevronDown :size="16" aria-hidden="true" />会话详情</summary>
          <dl>
            <dt>会话 ID</dt><dd>{{ selectedSession.id }}</dd>
            <template v-if="attached">
              <dt>最新回合</dt><dd>{{ attached.turn_id || '等待桌面同步' }}</dd>
              <dt>自动续跑</dt><dd>{{ attached.resume_on_quota ? '已允许' : '手动' }} · 已执行 {{ attached.resumes }} 次</dd>
              <dt>最新状态</dt><dd>{{ displayTime(attached.updated_at) }}<span v-if="attached.next_check_at"> · 下次检查 {{ displayTime(attached.next_check_at) }}</span></dd>
            </template>
          </dl>
        </details>
      </template>
      <div v-else class="control-empty">
        <h2 id="control-detail-title">选择要控制的会话</h2>
        <p class="muted">选择会话后即可查看执行状态、派发任务或继续原任务。</p>
      </div>
    </section>
  </div>
</template>

<style scoped>
.control-heading { align-items: flex-end; }
.control-heading > .button { color: var(--blue-text); }
.control-workspace { display: grid; grid-template-columns: minmax(275px, 32%) minmax(0, 1fr); }
.control-list, .control-detail { min-width: 0; padding: var(--sp-5); }
.control-list { border-inline-end: 1px solid var(--line); }
.control-row, .control-title { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.control-row { justify-content: space-between; }
.control-row h2 { font-size: 21px; }
.control-search { display: flex; align-items: center; gap: var(--sp-2); border: 1px solid var(--line); border-radius: var(--control-radius); margin-block: var(--sp-4); padding-inline: var(--sp-3); color: var(--muted); }
.control-search:focus-within { outline: 2px solid var(--blue); outline-offset: 2px; }
.control-search input { min-width: 0; width: 100%; padding-block: var(--sp-2); border: 0; background: transparent; outline: 0; }
.control-projects, .control-sessions { margin: 0; padding: 0; list-style: none; }
.control-projects { max-height: 34rem; overflow: auto; }
.control-projects > li + li { border-top: 1px solid var(--line-soft); }
.control-project, .control-sessions button { width: 100%; display: flex; align-items: center; gap: var(--sp-2); border: 0; border-radius: var(--control-radius); background: transparent; text-align: start; padding: var(--sp-2); }
.control-projects button:focus-visible { outline-offset: -2px; }
.control-projects button:hover:not(:disabled) { background: var(--fill); }
.control-project > svg, .control-project-count { color: var(--muted); }
.control-project-name { display: grid; flex: 1; min-width: 0; }
.control-project-name > *, .control-session-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.control-project-name small { color: var(--muted); font-size: .8rem; white-space: normal; overflow-wrap: anywhere; }
.control-project-count { flex: none; font-size: .8rem; font-variant-numeric: tabular-nums; }
.control-sessions { margin: 0 var(--sp-1) var(--sp-2) var(--sp-4); padding-inline-start: var(--sp-2); border-inline-start: 1px solid var(--line); }
.control-sessions button { justify-content: space-between; min-height: 38px; border-inline-start: 4px solid transparent; }
.control-sessions button[aria-current="true"] { background: var(--blue-soft); border-inline-start-color: var(--blue); }
.control-session-name { min-width: 0; }
.control-path { color: var(--muted); }
.control-sessions .pill { flex: none; }
.control-list-result { font-size: .9rem; margin-block: var(--sp-3); }
.control-list-result[data-tone="success"] { color: var(--green); }
.control-list-result[data-tone="warning"] { color: var(--amber); }
.control-list-result[data-tone="error"] { color: var(--red); }
.control-detail { display: grid; align-content: start; gap: var(--sp-5); }
.control-title h2 { min-width: 0; overflow-wrap: anywhere; }
.control-path { margin-top: var(--sp-1); overflow-wrap: anywhere; font-size: .92rem; }
.control-progress { padding: var(--sp-4); border: 1px solid var(--line); border-radius: var(--control-radius); background: var(--fill); color: var(--blue-text); }
.control-progress[data-tone="warning"] { color: var(--amber); background: var(--amber-soft); border-color: var(--amber); }
.control-progress[data-tone="success"] { color: var(--green); background: var(--green-soft); border-color: var(--green); }
.control-progress[data-tone="error"] { color: var(--red); background: var(--red-soft); border-color: var(--red); }
.control-progress-copy { display: flex; align-items: flex-start; gap: var(--sp-3); }
.control-progress-copy svg { flex: none; margin-top: var(--sp-1); }
.control-progress-copy strong { font-size: 1.08rem; }
.control-progress-copy p { color: var(--text); margin-top: var(--sp-1); }
.control-commands { justify-content: flex-end; color: var(--text); }
.control-commands:not(:empty) { margin-top: var(--sp-3); }
.control-danger { color: var(--red); border-color: var(--red); }
.control-danger:hover:not(:disabled) { background: var(--red-soft); }
.control-form { border-top: 1px solid var(--line); padding-top: var(--sp-4); display: grid; gap: var(--sp-3); }
.control-form > label:first-child { font-size: 17px; font-weight: 700; }
.control-form textarea { width: 100%; min-height: 7rem; resize: vertical; }
.control-toggle { display: flex; gap: var(--sp-2); align-items: center; }
.control-toggle input { flex: none; accent-color: var(--blue); }
.control-hint { font-size: .9rem; }
.control-meta { background: var(--fill); border-radius: var(--control-radius); padding: var(--sp-3); }
.control-meta summary { display: flex; align-items: center; gap: var(--sp-2); cursor: pointer; font-weight: 650; list-style: none; }
.control-meta summary::-webkit-details-marker { display: none; }
.control-meta dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--sp-2) var(--sp-4); margin-bottom: 0; }
.control-meta dd { margin: 0; overflow-wrap: anywhere; }
.control-empty { padding-block: var(--sp-3); }
.control-empty p { margin-top: var(--sp-2); }
.spin { animation: control-spin .9s linear infinite; }
@keyframes control-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin { animation: none; } }
@media (max-width: 720px) {
  .control-heading { align-items: flex-start; flex-wrap: wrap; }
  .control-workspace { grid-template-columns: minmax(0, 1fr); }
  .control-list { border-inline-end: 0; border-bottom: 1px solid var(--line); }
  .control-list, .control-detail { padding: var(--sp-4); }
  .control-projects { max-height: 16rem; }
  .control-commands { justify-content: flex-start; }
}
</style>
