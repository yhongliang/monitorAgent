<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { plansApi } from '../api'
import type { DocumentPreview, DocumentSelection, DocumentVersions, Draft, DraftInput, PlanRequest, Project } from '../api'
import { displayTime, newSchedule } from '../format'
import PlanItems from './PlanItems.vue'
import PlanRuns from './PlanRuns.vue'
import ScheduleFields from './ScheduleFields.vue'

const projects = ref<Project[]>([])
const projectId = ref('')
const project = computed(() => projects.value.find(entry => entry.id === projectId.value))
const directory = ref('')
const documentPaths = ref<string[]>([])
const documentPath = ref('')
const preview = ref<DocumentPreview | null>(null)
const firstLine = ref(1)
const lastLine = ref(1)
const excerpts = ref<Record<string, string>>({})
const versions = ref<DocumentVersions>({})
const drafts = ref<Draft[]>([])
const draftId = ref<string | null>(null)
const window = ref<Draft['window']>(null)
const planner = ref<{ available: boolean; issue: string | null }>({ available: false, issue: null })
const busy = ref(false)
const error = ref('')
const feedback = ref('')
const draft = ref<DraftInput>(blankDraft())
const savedSignature = ref('')
const dirty = computed(() => JSON.stringify(draft.value) !== savedSignature.value)
const emit = defineEmits<{ openJob: [id: string] }>()
const statusLabels: Record<string, string> = { active: '有运行记录', idle: '空闲', notLoaded: '未加载', systemError: '系统错误' }
const versionLabels: Record<string, string> = { changed: '文件已变更，已保留原片段', unavailable: '文件暂不可读取，已保留原片段' }
const previewLines = computed(() => preview.value?.content.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/).slice(0, preview.value.line_count) ?? [])

function blankDraft(): DraftInput {
  return { version: 0, request: '', thread_id: null, documents: [], schedule: newSchedule(), items: [], new_document: null,
    continuous: false }
}

async function operation(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = feedback.value = ''
  try { await action() }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '请求失败' }
  finally { busy.value = false }
}

function newDraft() {
  draftId.value = null
  draft.value = blankDraft()
  savedSignature.value = ''
  versions.value = {}
  excerpts.value = {}
  window.value = null
}

async function setProject(id: string) {
  projectId.value = id
  documentPath.value = ''
  preview.value = null
  documentPaths.value = []
  drafts.value = []
  newDraft()
  if (!id) return
  const [docs, saved] = await Promise.allSettled([plansApi.documents(id), plansApi.drafts(id)])
  if (docs.status === 'fulfilled') documentPaths.value = docs.value
  if (saved.status === 'fulfilled') drafts.value = saved.value
  if (docs.status === 'rejected') throw docs.reason
  if (saved.status === 'rejected') throw saved.reason
}

onMounted(() => void operation(async () => {
  const [available, config] = await Promise.all([plansApi.projects(), plansApi.planner()])
  projects.value = available
  planner.value = config
  if (available.length === 1) await setProject(available[0].id)
}))

function discover() {
  return operation(async () => {
    projects.value = await plansApi.discover()
    if (!projectId.value && projects.value.length === 1) await setProject(projects.value[0].id)
    feedback.value = '已更新本机会话列表'
  })
}

function register() {
  return operation(async () => {
    const entry = await plansApi.register(directory.value.trim())
    if (!projects.value.some(row => row.id === entry.id)) projects.value.push(entry)
    if (projectId.value !== entry.id) await setProject(entry.id)
    directory.value = ''
  })
}

function readDocument() {
  return operation(async () => {
    preview.value = null
    const doc = await plansApi.preview(projectId.value, documentPath.value.trim())
    preview.value = doc
    firstLine.value = 1
    lastLine.value = doc.line_count || 1
  })
}

function addExcerpt() {
  const doc = preview.value
  if (!doc || !Number.isInteger(firstLine.value) || !Number.isInteger(lastLine.value)
      || firstLine.value < 1 || firstLine.value > lastLine.value || lastLine.value > doc.line_count) {
    error.value = '请输入预览范围内有效的起止行号'
    return
  }
  const excerpt = previewLines.value.slice(firstLine.value - 1, lastLine.value).join('\n')
  if (excerpt.length > 12000) { error.value = '片段过长，请缩小选择范围'; return }
  const id = crypto.randomUUID()
  draft.value.documents.push({ id, path: doc.path, sha256: doc.sha256, first_line: firstLine.value, last_line: lastLine.value })
  excerpts.value[id] = excerpt
  feedback.value = '已引用需求片段'
  error.value = ''
}

function removeExcerpt(doc: DocumentSelection) {
  draft.value.documents = draft.value.documents.filter(entry => entry.id !== doc.id)
  for (const item of draft.value.items) item.document_ids = item.document_ids.filter(id => id !== doc.id)
  delete excerpts.value[doc.id]
  delete versions.value[doc.id]
}

function loadDraft(saved: Draft) {
  draftId.value = saved.id
  const selected = JSON.parse(JSON.stringify(saved)) as Draft
  const { version, request, thread_id, schedule, items, new_document } = selected
  for (const item of items) {
    item.max_resumes ??= 0
    item.checks ??= []
  }
  const documents = selected.documents.map(({ excerpt, ...doc }) => doc)
  draft.value = { version, request, thread_id, schedule, items, new_document, documents, continuous: selected.continuous ?? false }
  savedSignature.value = JSON.stringify(draft.value)
  excerpts.value = Object.fromEntries(selected.documents.map(doc => [doc.id, doc.excerpt]))
  window.value = saved.window
  versions.value = {}
}

function openDraft(saved: Draft) {
  return operation(async () => {
    loadDraft(saved)
    versions.value = await plansApi.versions(projectId.value, saved.id)
  })
}

function requestData(): PlanRequest {
  return { request: draft.value.request, thread_id: draft.value.thread_id, documents: draft.value.documents }
}

function generate() {
  return operation(async () => {
    const proposal = await plansApi.generate(projectId.value, requestData())
    draft.value = { ...draft.value, ...proposal, continuous: draft.value.continuous }
    window.value = null
    feedback.value = '已生成草稿，请核对任务、意向和排期'
  })
}

function save() {
  return operation(async () => {
    const saved = await plansApi.save(projectId.value, draft.value, draftId.value)
    drafts.value = [saved, ...drafts.value.filter(entry => entry.id !== saved.id)]
    loadDraft(saved)
    feedback.value = '计划草稿已保存'
    versions.value = await plansApi.versions(projectId.value, saved.id)
  })
}
</script>

<template>
  <div class="page-heading"><div><h1>对话编排</h1><p>选择本机项目和需求，整理可保存的执行计划草稿。</p></div></div>
  <div aria-live="polite">
    <p v-if="error" class="notice notice-error" role="alert">{{ error }}</p>
    <p v-if="feedback" class="notice notice-success">{{ feedback }}</p>
  </div>
  <div class="plan-workspace">
    <aside class="panel plan-panel plan-stack" aria-label="项目与需求">
      <div class="plan-row"><h2>项目与需求</h2><button type="button" class="button" :disabled="busy" @click="discover">发现 Codex 会话</button></div>
      <form class="plan-stack" @submit.prevent="register">
        <label>手动添加项目<input v-model="directory" placeholder="项目绝对目录" maxlength="4096" :disabled="busy" required></label>
        <div><button type="submit" class="button" :disabled="busy || !directory.trim()">添加项目</button></div>
      </form>
      <label>当前项目
        <select :value="projectId" :disabled="busy" @change="operation(() => setProject(($event.target as HTMLSelectElement).value))">
          <option value="">选择项目</option>
          <option v-for="entry in projects" :key="entry.id" :value="entry.id">{{ entry.cwd }}</option>
        </select>
      </label>
      <template v-if="project">
        <p class="muted plan-path">{{ project.cwd }}</p>
        <label>关联会话<select v-model="draft.thread_id" :disabled="busy">
          <option :value="null">不关联已有会话</option>
          <option v-if="draft.thread_id && !project.threads.some(thread => thread.id === draft.thread_id)" :value="draft.thread_id" disabled>会话暂不可见 · {{ draft.thread_id }}</option>
          <option v-for="thread in project.threads" :key="thread.id" :value="thread.id">{{ thread.name }} · {{ statusLabels[thread.status] || '待核对' }}{{ thread.branch ? ' · ' + thread.branch : '' }} · {{ thread.id }}</option>
        </select></label>
        <p v-if="project.threads_checked_at" class="muted">会话快照 · {{ displayTime(project.threads_checked_at) }}</p>
        <form class="plan-stack" @submit.prevent="readDocument">
          <label>项目内的需求文档<input v-model="documentPath" list="plan-documents" placeholder="docs/requirements.md" maxlength="1024" :disabled="busy" required></label>
          <datalist id="plan-documents"><option v-for="path in documentPaths" :key="path" :value="path" /></datalist>
          <div><button type="submit" class="button" :disabled="busy || !documentPath.trim()">预览文档</button></div>
        </form>
        <template v-if="preview">
          <p class="muted">{{ preview.path }} · {{ preview.line_count }} 行</p>
          <ol class="plan-preview" :aria-label="'文档预览 ' + preview.path"><li v-for="(line, index) in previewLines" :key="index">{{ line }}</li></ol>
          <div v-if="preview.line_count" class="form-grid">
            <label><span>起始行</span><input v-model.number="firstLine" type="number" min="1" :max="preview.line_count" :disabled="busy"></label>
            <label><span>结束行</span><input v-model.number="lastLine" type="number" min="1" :max="preview.line_count" :disabled="busy"></label>
          </div>
          <div><button type="button" class="button" :disabled="busy || !preview.line_count || draft.documents.length >= 10" @click="addExcerpt">引用片段</button></div>
        </template>
        <section v-if="draft.documents.length" class="plan-stack" aria-label="已引用的片段">
          <details v-for="doc in draft.documents" :key="doc.id" class="plan-item">
            <summary>{{ doc.path }} · {{ doc.first_line }}–{{ doc.last_line }} 行</summary>
            <p v-if="versions[doc.id] && versions[doc.id] !== 'current'" class="notice notice-warn">{{ versionLabels[versions[doc.id]] }}</p>
            <pre class="plan-preview">{{ excerpts[doc.id] }}</pre>
            <button type="button" class="button" :disabled="busy" @click="removeExcerpt(doc)">移除引用</button>
          </details>
        </section>
      </template>
    </aside>
    <section class="panel plan-panel plan-stack" aria-label="执行计划草稿">
      <div class="plan-row"><h2>执行计划草稿</h2><button v-if="project" type="button" class="button" :disabled="busy" @click="newDraft">新建草稿</button></div>
      <p v-if="!project" class="muted">选择或添加项目后开始编排。</p>
      <template v-else>
        <details v-if="drafts.length" class="plan-item">
          <summary>已保存草稿（{{ drafts.length }}）</summary>
          <ul class="plan-drafts"><li v-for="saved in drafts" :key="saved.id">
            <button type="button" class="button" :disabled="busy" :aria-current="saved.id === draftId ? 'true' : undefined" @click="openDraft(saved)">
              {{ (saved.request || saved.items[0]?.title || '未命名草稿').slice(0, 80) }} · {{ displayTime(saved.updated_at) }}
            </button>
          </li></ul>
        </details>
        <form @submit.prevent="save">
          <fieldset class="plan-stack plan-form" :disabled="busy">
            <label>本轮任务要求<textarea v-model="draft.request" rows="4" maxlength="12000" placeholder="描述要做的工作、时间和验收条件" /></label>
            <p class="muted">{{ planner.available ? '生成时会将本轮要求和已引用片段提交给配置的编排模型。' : (planner.issue || '正在检查编排模型') + '。也可手动编辑草稿。' }}</p>
            <div><button type="button" class="button" :disabled="!planner.available || !draft.request.trim()" @click="generate">生成计划草稿</button></div>
            <ScheduleFields v-model="draft.schedule" planning @input="window = null" @change="window = null" />
            <p v-if="window" class="muted">已解析的窗口 · {{ displayTime(window.start, draft.schedule.timezone) }} – {{ displayTime(window.end, draft.schedule.timezone) }} · {{ draft.schedule.timezone }}</p>
            <label class="plan-toggle"><input v-model="draft.continuous" type="checkbox">持续执行，额度恢复后自动续跑</label>
            <p v-if="draft.continuous" class="muted">5 小时与周额度恢复后继续原任务。每个执行阶段会生成项目内验收文档。已设置的排期仍生效。</p>
            <PlanItems v-model="draft.items" :threads="project.threads" :documents="draft.documents" :continuous="draft.continuous" />
            <section class="plan-stack">
              <div class="plan-row"><h3>需求文档草稿</h3>
                <button v-if="draft.new_document" type="button" class="button" @click="draft.new_document = null">移除文档草稿</button>
                <button v-else type="button" class="button" @click="draft.new_document = { path: '', content: '' }">添加文档草稿</button>
              </div>
              <template v-if="draft.new_document">
                <label>目标相对路径<input v-model="draft.new_document.path" required maxlength="1024" placeholder="docs/requirements.md"></label>
                <label>文档内容<textarea v-model="draft.new_document.content" rows="5" maxlength="24000" required /></label>
              </template>
            </section>
            <div class="plan-row"><p class="muted">保存草稿只记录计划。</p><button type="submit" class="button primary">保存草稿</button></div>
          </fieldset>
        </form>
        <PlanRuns v-if="draftId" :key="`${draftId}:${draft.version}`" :project="project.id" :draft="draftId"
          :version="draft.version" :dirty="dirty" :scheduled="draft.schedule.mode !== 'manual'"
          :has-items="draft.items.some(item => item.mode !== 'exclude')"
          :has-checks="draft.items.some(item => item.mode === 'execute' && item.checks.length > 0)"
          :has-existing-execution="draft.items.some(item => item.mode === 'execute' && !!item.thread_id)" @open-job="emit('openJob', $event)" />
      </template>
    </section>
  </div>
</template>
