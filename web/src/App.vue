<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { PanelsTopLeft, Plus, RefreshCw } from 'lucide-vue-next'
import { api } from './api'
import type { Action, Job, JobEvent, JobInput, Overview, Schedule } from './api'
import JobDetails from './components/JobDetails.vue'
import JobEditor from './components/JobEditor.vue'
import JobList from './components/JobList.vue'
import Orchestration from './components/Orchestration.vue'
import SessionGuards from './components/SessionGuards.vue'
import QuotaSummary from './components/QuotaSummary.vue'

const overview = ref<Overview | null>(null)
const jobs = ref<Job[]>([])
const events = ref<JobEvent[]>([])
const selected = ref<string | null>(null)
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
const editor = ref<'create' | 'edit' | null>(null)
const section = ref<'jobs' | 'orchestration' | 'guards'>('jobs')
const orchestrationOpened = ref(false)
const guardsOpened = ref(false)
let polling: ReturnType<typeof setInterval> | undefined
let eventVersion = 0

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
  if (refreshing.value || busy.value) return
  refreshing.value = true
  try {
    const [summary, data] = await Promise.all([api.overview(), api.jobs()])
    overview.value = summary
    if (!busy.value) {
      jobs.value = data
      const current = selected.value
      if (!data.some(row => row.id === current)) {
        selected.value = data[0]?.id ?? null
      } else {
        void readEvents()
      }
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

onMounted(() => {
  void refresh()
  polling = setInterval(() => { void refresh() }, 4000)
})
onUnmounted(() => clearInterval(polling))

function showEditor(mode: 'create' | 'edit') {
  editorError.value = ''
  editor.value = mode
}

function update(updated: Job) {
  const index = jobs.value.findIndex(entry => entry.id === updated.id)
  if (index >= 0) jobs.value.splice(index, 1, updated)
  else jobs.value.unshift(updated)
  if (selected.value === updated.id) void readEvents()
  else selected.value = updated.id
}

async function saveTask(payload: JobInput) {
  await submit(() => api.create(payload), '任务已创建')
}

async function saveSchedule(payload: Schedule) {
  const id = selected.value
  if (id) await submit(() => api.schedule(id, payload), '排期已更新')
}

async function submit(operation: () => Promise<Job>, message: string) {
  busy.value = true
  editorError.value = ''
  feedback.value = ''
  actionError.value = ''
  try {
    update(await operation())
    editor.value = null
    feedback.value = message
  } catch (error) {
    editorError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function runAction(action: Action) {
  const id = selected.value
  if (!id || busy.value) return
  busy.value = true
  actionError.value = ''
  feedback.value = ''
  try {
    update(await api.action(id, action))
    feedback.value = { start: '任务已加入监测队列', pause: '已请求暂停监测', enable: '排期已启用' }[action]
  } catch (error) {
    actionError.value = errorText(error)
  } finally {
    busy.value = false
  }
}

function openPlanJob(id: string) {
  selected.value = id
  section.value = 'jobs'
  window.scrollTo(0, 0)
  void refresh()
}

function openSessionControl() {
  editor.value = null
  guardsOpened.value = true
  section.value = 'guards'
}
</script>

<template>
  <header class="chrome">
    <div class="chrome-inner">
      <div class="brand"><PanelsTopLeft :size="30" :stroke-width="1.8" aria-hidden="true" /><span>Codex 监测控制台</span></div>
      <div class="chrome-tools">
        <span class="service-state" :title="overview?.host"><i class="dot" :data-tone="online ? 'green' : 'gray'" />{{ online ? '本机服务' : loading ? '正在连接' : '服务离线' }}</span>
        <button class="icon-button refresh" type="button" aria-label="刷新控制台" :disabled="refreshing || busy" @click="refresh"><RefreshCw :size="20" /></button>
      </div>
    </div>
  </header>
  <main>
    <nav class="console-nav" aria-label="控制台功能">
      <button type="button" class="button" :aria-current="section === 'jobs' ? 'page' : undefined" @click="section = 'jobs'">任务监测</button>
      <button type="button" class="button" :aria-current="section === 'guards' ? 'page' : undefined" @click="openSessionControl">会话控制</button>
      <button type="button" class="button" :aria-current="section === 'orchestration' ? 'page' : undefined" @click="orchestrationOpened = true; section = 'orchestration'">对话编排</button>
    </nav>
    <div v-show="section === 'jobs'">
    <div class="page-heading">
      <div><h1>任务监测</h1><p>管理任务、排期和 Codex 额度。</p></div>
      <button type="button" class="button primary create-button" :disabled="!online || busy" @click="showEditor('create')"><Plus :size="22" aria-hidden="true" />新建任务</button>
    </div>
    <p v-if="serviceError" class="notice notice-error" role="alert">{{ serviceError }}</p>
    <QuotaSummary :overview="overview" :loading="loading" />
    <div v-if="feedback || actionError" class="operation-status" aria-live="polite">
      <p v-if="feedback" class="notice notice-success">{{ feedback }}</p>
      <p v-if="actionError" class="notice notice-error">{{ actionError }}</p>
    </div>
    <div class="workspace">
      <JobList :jobs="jobs" :selected="selected" :loading="loading" :online="online" @select="selected = $event" @create="showEditor('create')" />
      <JobDetails :job="job" :events="events" :event-error="eventError" :busy="busy" :online="online" @action="runAction" @edit="showEditor('edit')" />
    </div>
    </div>
    <div v-if="orchestrationOpened" v-show="section === 'orchestration'"><Orchestration @open-job="openPlanJob" /></div>
    <div v-if="guardsOpened" v-show="section === 'guards'"><SessionGuards /></div>
  </main>
  <JobEditor v-if="editor" :job="editor === 'edit' ? job : null" :busy="busy" :error="editorError"
             @close="editor = null" @create="saveTask" @schedule="saveSchedule" @session-control="openSessionControl" />
</template>
