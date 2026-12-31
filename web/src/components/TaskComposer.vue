<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { AlertCircle, LoaderCircle, X } from 'lucide-vue-next'
import { api, guardApi } from '../api'
import type { DesktopSession, GuardProjectCatalog, Job, JobInput, LiveSession, SessionGuard } from '../api'
import { newSchedule, routingLabels } from '../format'
import ScheduleFields from './ScheduleFields.vue'

type Target = 'new' | 'desktop' | 'shared'
type Start = { projectId: string; cwd: string; threadId: string; prompt: string }
const props = defineProps<{ catalog: GuardProjectCatalog; projectId: string; sessionId: string; initial?: Start }>()
const emit = defineEmits<{
  close: []; created: [job: Job]; dispatched: [row: SessionGuard]; notice: [text: string]; plan: [context: Start]
}>()
const dialog = ref<HTMLDialogElement | null>(null)
const storageKey = 'monitor-agent-task-draft'
function savedDraft() {
  try { return JSON.parse(sessionStorage.getItem(storageKey) || 'null') as Start | null }
  catch { return null }
}
const stored = props.initial ?? savedDraft()
const restoresTarget = !!stored && (!props.projectId || props.projectId === stored.projectId)
  && (!props.sessionId || props.sessionId === stored.threadId)
const savedProject = props.catalog.projects.find(row => row.id === stored?.projectId)
const selectedProject = ref(props.projectId || (restoresTarget && savedProject?.id) || '')
const selectedSession = ref(props.sessionId || (restoresTarget && savedProject ? stored?.threadId ?? '' : ''))
const target = ref<Target>(selectedSession.value ? 'desktop' : 'new')
const method = ref<'direct' | 'plan'>('direct')
const project = computed(() => props.catalog.projects.find(row => row.id === selectedProject.value))
const sessions = computed(() => props.catalog.sessions.filter(row => row.project_id === selectedProject.value))
const session = computed(() => sessions.value.find(row => row.id === selectedSession.value))
const cwd = ref(selectedProject.value === stored?.projectId && stored?.cwd && (!savedProject || !!props.initial || savedProject.roots.includes(stored.cwd))
  ? stored.cwd : project.value?.roots.length === 1 ? project.value.roots[0] : '')
const prompt = ref(restoresTarget ? stored?.prompt ?? '' : '')
const title = ref('')
const schedule = ref(newSchedule())
const resume = ref(false)
const maxResumes = ref(4)
const relayEnabled = ref(false)
const routingType = ref<NonNullable<JobInput['routing_type']>>('off')
const maxRelays = ref(0)
const maxStalled = ref(0)
const taskMinutes = ref(0)
const sharedThread = ref('')
const socket = ref('')
const detached = ref(false)
const review = ref(false)
const reviewUrl = ref('')
const reviewModel = ref('')
const reviewEnv = ref('MONITOR_REVIEW_API_KEY')
const running = ref<LiveSession | null>(null)
const busy = ref('')
const error = ref('')
const manual = computed(() => target.value === 'shared' || !project.value)

watch(selectedProject, () => {
  selectedSession.value = sessions.value.length === 1 ? sessions.value[0].id : ''
  if (target.value === 'desktop' && !sessions.value.length) target.value = 'new'
  cwd.value = project.value?.roots.length === 1 ? project.value.roots[0] : ''
})
watch([target, selectedSession, method], () => { running.value = null; error.value = '' })
onMounted(() => dialog.value?.showModal())

function close() {
  if (!busy.value) emit('close')
}

function context(row?: DesktopSession): Start {
  return { projectId: project.value?.id ?? '', cwd: row?.cwd || cwd.value.trim(),
    threadId: row?.id ?? '', prompt: prompt.value.trim() }
}

function saveForLater(row = session.value) {
  try {
    sessionStorage.setItem(storageKey, JSON.stringify(context(row)))
    emit('notice', '草稿已保存在本机浏览器，当前回合继续执行')
    emit('close')
  } catch {
    error.value = '浏览器无法保存草稿，请保留此表单或复制指令。'
  }
}

function newTarget() {
  target.value = 'new'
  cwd.value = project.value?.roots.length === 1 ? project.value.roots[0] : ''
}

async function request(label: string, operation: () => Promise<void>) {
  if (busy.value) return
  busy.value = label
  error.value = ''
  try { await operation() }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '请求失败，请重试。' }
  finally { busy.value = '' }
}

async function ensureGuard(id: string) {
  const existing = (await guardApi.list()).find(row => row.thread_id === id)
  if (!existing) await guardApi.enroll(id, false)
}

function finish(row: SessionGuard) {
  if (row.uncertain) {
    emit('dispatched', row)
    error.value = '派发结果未确认。请先在会话详情核对结果，避免重复发送。'
    return
  }
  clearDraft()
  emit('dispatched', row)
}

function clearDraft() {
  try { sessionStorage.removeItem(storageKey) } catch { /* Browser storage is optional for dispatch. */ }
}

async function directToSession(row: DesktopSession) {
  const live = await guardApi.liveStatus(row.id)
  if (live.running) {
    running.value = live
    return
  }
  await ensureGuard(row.id)
  try {
    finish(await guardApi.startTurn(row.id, { prompt: prompt.value.trim(), resume_on_quota: resume.value }))
  } catch (cause) {
    const latest = await guardApi.liveStatus(row.id).catch(() => null)
    if (latest?.running) running.value = latest
    else throw cause
  }
}

function stopThenSend() {
  const row = session.value
  const expected = running.value?.turn_id
  if (!row || !expected || !running.value?.interruptible) return
  void request('正在提交停止请求…', async () => {
    await ensureGuard(row.id)
    const receipt = await guardApi.interruptTurn(row.id, expected)
    if (receipt.uncertain) {
      emit('dispatched', receipt)
      throw new Error('停止结果待核对，尚未发送新指令。')
    }
    busy.value = '正在确认旧回合已停止…'
    const deadline = Date.now() + 35000
    while (Date.now() < deadline) {
      const guard = (await guardApi.list()).find(item => item.thread_id === row.id)
      if (guard?.status === 'interrupted' && guard.turn_id === expected) {
        busy.value = '正在派发新指令…'
        finish(await guardApi.startTurn(row.id, { prompt: prompt.value.trim(), previous_turn_id: expected,
          resume_on_quota: resume.value }))
        return
      }
      if (!guard || guard.uncertain || guard.status !== 'confirming' && guard.status !== 'connecting') {
        throw new Error('旧回合没有确认中断，尚未发送新指令。请核对会话状态。')
      }
      await new Promise(resolve => setTimeout(resolve, 1000))
    }
    throw new Error('仍在确认停止结果，尚未发送新指令。草稿已保留在当前表单。')
  })
}

function submit() {
  if (busy.value || running.value) return
  if (target.value !== 'shared' && !prompt.value.trim()) return
  if (target.value === 'new' && method.value === 'direct' && relayEnabled.value && prompt.value.trim().length > 12000) {
    error.value = 'Antigravity 接力指令最多 12000 字，请缩短指令。'
    return
  }
  if (target.value === 'desktop' && !session.value) return
  if (method.value === 'plan' && target.value !== 'shared') {
    if (prompt.value.trim().length > 12000) {
      error.value = '计划要求最多 12000 字，请先缩短指令。'
      return
    }
    emit('plan', context(target.value === 'desktop' ? session.value : undefined))
    return
  }
  if (target.value === 'desktop') {
    void request('正在核对会话状态…', () => directToSession(session.value!))
    return
  }
  void request('正在创建任务…', async () => {
    const existing = target.value === 'shared'
    const job: JobInput = {
      title: title.value.trim() || prompt.value.trim().slice(0, 70) || '已有会话监测',
      cwd: cwd.value.trim(), codex_project_id: existing ? null : project.value?.id ?? null,
      prompt: existing ? null : prompt.value.trim(), thread_id: existing ? sharedThread.value.trim() : null,
      socket: existing && socket.value.trim() ? socket.value.trim() : null,
      allow_detached_resume: existing && detached.value, max_resumes: maxResumes.value,
      antigravity: !existing && relayEnabled.value,
      ...(!existing && relayEnabled.value ? {
        routing_type: routingType.value,
        max_relays: maxRelays.value, max_stalled_relays: maxStalled.value, task_minutes: taskMinutes.value,
      } : {}),
      schedule: { ...schedule.value, at: schedule.value.mode === 'once' ? schedule.value.at : null,
        start: schedule.value.mode === 'daily' ? schedule.value.start : null,
        end: schedule.value.mode === 'daily' ? schedule.value.end : null },
      reviewer: review.value ? { url: reviewUrl.value, model: reviewModel.value, api_key_env: reviewEnv.value } : null,
    }
    const created = await api.create(job, !existing)
    clearDraft()
    emit('created', created)
  })
}

const submitLabel = computed(() => method.value === 'plan' && target.value !== 'shared' ? '打开计划编排'
  : target.value === 'desktop' ? '发送并开始' : target.value === 'shared' ? '创建监测任务'
    : schedule.value.mode === 'manual' ? '创建并执行' : '创建并启用排期')
</script>

<template>
  <dialog ref="dialog" class="editor task-composer" aria-labelledby="composer-title" @cancel.prevent="close">
    <form @submit.prevent="submit">
      <header class="editor-head">
        <div><h2 id="composer-title">发起任务</h2><p v-if="project" class="muted">{{ project.name }}</p></div>
        <button type="button" class="icon-button" aria-label="关闭表单" :disabled="!!busy" @click="close"><X :size="18" /></button>
      </header>
      <div class="editor-body">
        <fieldset :disabled="!!busy">
          <legend>执行位置</legend>
          <div class="form-grid">
            <label><span>Codex 项目</span><select v-model="selectedProject">
              <option value="">手动指定目录</option>
              <option v-for="item in catalog.projects" :key="item.id" :value="item.id">{{ item.name }}</option>
            </select></label>
            <label><span>会话方式</span><select v-model="target">
              <option value="new">新建会话</option>
              <option value="desktop" :disabled="!sessions.length">使用已有桌面会话</option>
              <option value="shared">共享服务或离线会话</option>
            </select></label>
            <label v-if="target === 'desktop'" class="form-wide"><span>目标会话</span><select v-model="selectedSession" required>
              <option value="">选择会话</option>
              <option v-for="row in sessions" :key="row.id" :value="row.id">{{ row.title }}</option>
            </select><small v-if="session" class="muted">{{ session.cwd }}</small></label>
            <label v-else-if="manual" class="form-wide"><span>工作目录（绝对路径）</span><input v-model="cwd" required autocomplete="off"></label>
            <label v-else class="form-wide"><span>工作目录</span><select v-model="cwd" required>
              <option value="">选择项目中的实际工作目录</option>
              <option v-for="root in project!.roots" :key="root" :value="root">{{ root }}</option>
            </select></label>
            <template v-if="target === 'shared'">
              <label><span>会话 ID</span><input v-model="sharedThread" required></label>
              <label><span>共享 socket 路径</span><input v-model="socket" :required="!detached"></label>
              <label class="checkbox form-wide"><input v-model="detached" type="checkbox"><span>确认原会话关闭，可离线接管</span></label>
            </template>
          </div>
        </fieldset>
        <fieldset :disabled="!!busy">
          <legend>{{ target === 'shared' ? '监测设置' : '任务要求' }}</legend>
          <div class="form-grid">
            <div v-if="target !== 'shared'" class="composer-method form-wide" role="group" aria-label="执行方式">
              <label class="checkbox"><input v-model="method" type="radio" name="execution-method" value="direct"><span>直接发送任务</span></label>
              <label class="checkbox"><input v-model="method" type="radio" name="execution-method" value="plan"><span>先编排执行计划</span></label>
              <small v-if="method === 'plan'" class="muted">可手动编排，也可在下一步使用已配置的第三方模型生成草稿。</small>
            </div>
            <label v-if="target !== 'desktop' && (target === 'shared' || method === 'direct')"><span>任务名称（可选）</span><input v-model="title" maxlength="100"></label>
            <label v-if="target !== 'shared'" class="form-wide"><span>任务指令</span><textarea v-model="prompt" :maxlength="method === 'plan' ? 12000 : target === 'desktop' ? 20000 : 32000" rows="4" placeholder="说明要做的工作和完成标准" required /></label>
            <template v-if="target === 'new' && method === 'direct'">
              <label class="checkbox form-wide"><input v-model="relayEnabled" type="checkbox"><span>启用 Antigravity 接力</span></label>
              <p v-if="relayEnabled" class="muted form-wide">将任务指令和工作区访问权交给本机 agy，可能消耗 Google 额度。请使用干净的 Git 根目录，指令最多 12000 字。每次接力最多 20 分钟，之后由 Codex 审核并继续。</p>
              <template v-if="relayEnabled">
                <label class="form-wide"><span>按任务类型分配</span>
                  <select v-model="routingType">
                    <option v-for="(label, key) in routingLabels" :key="key" :value="key">{{ label }}</option>
                  </select>
                </label>
                <p v-if="routingType === 'docs' || routingType === 'tests'" class="muted form-wide">首次派发时，任一窗口已用达 90% 即可提前交给 agy。额度耗尽时仍可接力。实际分配原因见任务时间线。</p>
                <label><span>接力次数上限</span><input v-model.number="maxRelays" type="number" min="0" max="100" required></label>
                <label><span>连续无改动次数上限</span><input v-model.number="maxStalled" type="number" min="0" max="100" required></label>
                <label><span>任务总时限（分钟）</span><input v-model.number="taskMinutes" type="number" min="0" max="43200" required></label>
                <p class="muted form-wide">0 表示不限。次数达到上限后只等 Codex。总时限包含等待和离线时间，到期停止新派发，不中断正在执行的回合。</p>
              </template>
            </template>
            <label v-if="target === 'desktop' && method === 'direct'" class="checkbox form-wide"><input v-model="resume" type="checkbox"><span>额度自然恢复后自动续跑普通回合</span></label>
          </div>
        </fieldset>
        <fieldset v-if="target !== 'desktop' && (target === 'shared' || method === 'direct')" class="composer-review" :disabled="!!busy">
          <legend>第三方状态摘要</legend>
          <div class="form-grid">
            <label class="checkbox form-wide"><input v-model="review" type="checkbox"><span>启用第三方状态摘要</span></label>
            <p class="muted form-wide">启用后，任务进入等待额度、完成或待核对等状态时，会向所填模型请求摘要。</p>
            <template v-if="review">
              <label class="form-wide"><span>Chat Completions HTTPS 地址</span><input v-model="reviewUrl" type="url" required></label>
              <label><span>模型名称</span><input v-model="reviewModel" required></label>
              <label><span>密钥环境变量名</span><input v-model="reviewEnv" required></label>
            </template>
          </div>
        </fieldset>
        <details v-if="target !== 'desktop' && (target === 'shared' || method === 'direct')">
          <summary>排期与续跑</summary>
          <fieldset class="advanced" :disabled="!!busy">
            <ScheduleFields v-model="schedule" />
            <div class="form-grid">
              <label><span>最大自动续跑次数</span><input v-model.number="maxResumes" type="number" min="0" max="30" required></label>
            </div>
          </fieldset>
        </details>
        <div v-if="running" class="notice notice-warn composer-conflict" role="status">
          <strong><AlertCircle :size="18" aria-hidden="true" />目标会话正在执行</strong>
          <p>{{ running.detail }}。新指令尚未发送。</p>
          <div class="plan-actions">
            <button type="button" class="button" :disabled="!!busy" @click="saveForLater()">保留当前回合并保存草稿</button>
            <button type="button" class="button composer-danger" :disabled="!!busy || !running.interruptible" @click="stopThenSend">停止当前回合后发送</button>
            <button type="button" class="button" :disabled="!!busy" @click="newTarget">改用新会话</button>
          </div>
        </div>
        <p v-if="error" class="notice notice-error" role="alert">{{ error }}</p>
        <p v-if="busy" class="composer-busy" role="status"><LoaderCircle :size="16" aria-hidden="true" />{{ busy }}</p>
      </div>
      <footer class="editor-footer">
        <button type="button" class="button" :disabled="!!busy" @click="close">取消</button>
        <button type="submit" class="button primary" :disabled="!!busy || !!running">{{ busy || submitLabel }}</button>
      </footer>
    </form>
  </dialog>
</template>

<style scoped>
.composer-conflict { display: grid; gap: var(--sp-3); }
.composer-conflict strong, .composer-busy { display: flex; align-items: center; gap: var(--sp-2); }
.composer-danger { color: var(--red); border-color: var(--red); }
.composer-busy { color: var(--blue-text); }
.task-composer small { overflow-wrap: anywhere; }
.composer-method { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2) var(--sp-4); }
.composer-method small { width: 100%; }
.composer-review p { font-size: .9rem; }
</style>
