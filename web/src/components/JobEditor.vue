<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'
import type { Job, JobInput, Schedule } from '../api'
import { newSchedule } from '../format'
import ScheduleFields from './ScheduleFields.vue'

const props = defineProps<{ job: Job | null; busy: boolean; error: string }>()
const emit = defineEmits<{ close: []; create: [payload: JobInput]; schedule: [payload: Schedule] }>()
const dialog = ref<HTMLDialogElement | null>(null)
const schedule = ref<Schedule>(props.job ? { ...props.job.schedule } : newSchedule())
const mode = ref<'new' | 'existing'>('new')
const advanced = ref(false)
const title = ref('')
const cwd = ref('')
const prompt = ref('')
const thread = ref('')
const socket = ref('')
const detached = ref(false)
const maxResumes = ref(4)
const maxCards = ref(0)
const reserve = ref(1)
const review = ref(false)
const reviewUrl = ref('')
const reviewModel = ref('')
const reviewEnv = ref('MONITOR_REVIEW_API_KEY')

onMounted(() => dialog.value?.showModal())

function close() {
  if (props.busy) return
  dialog.value?.close()
  emit('close')
}

function save() {
  const timing = { ...schedule.value }
  if (timing.mode !== 'once') timing.at = null
  if (timing.mode !== 'daily') {
    timing.start = null
    timing.end = null
  }
  if (props.job) {
    emit('schedule', timing)
    return
  }
  emit('create', {
    title: title.value, cwd: cwd.value,
    prompt: mode.value === 'new' ? prompt.value : null,
    thread_id: mode.value === 'existing' ? thread.value : null,
    socket: mode.value === 'existing' && socket.value ? socket.value : null,
    allow_detached_resume: mode.value === 'existing' && detached.value,
    schedule: timing,
    max_resumes: maxResumes.value, max_auto_resets: maxCards.value, reserve_reset_cards: reserve.value,
    reviewer: review.value ? { url: reviewUrl.value, model: reviewModel.value, api_key_env: reviewEnv.value } : null,
  })
}
</script>

<template>
  <dialog ref="dialog" class="editor" aria-labelledby="editor-heading" @cancel.prevent="close">
    <form @submit.prevent="save" :aria-busy="busy">
      <header class="editor-head">
        <div>
          <h2 id="editor-heading">{{ job ? '编辑排期' : '新建任务' }}</h2>
          <p v-if="job" class="muted">{{ job.title }}</p>
        </div>
        <button class="icon-button" type="button" aria-label="关闭表单" :disabled="busy" @click="close"><X :size="19" /></button>
      </header>

      <div class="editor-body">
        <fieldset v-if="!job" :disabled="busy">
          <legend>基本信息</legend>
          <div class="form-grid">
            <label><span>任务名称</span><input v-model="title" maxlength="100" required autofocus placeholder="夜间回归测试"></label>
            <label><span>任务来源</span><select v-model="mode"><option value="new">新建 Codex 会话</option><option value="existing">接管已有会话</option></select></label>
            <label class="form-wide"><span>项目目录（绝对路径）</span><input v-model="cwd" required placeholder="/Users/you/projects/example" autocomplete="off"></label>
            <label v-if="mode === 'new'" class="form-wide">
              <span>任务提示</span><textarea v-model="prompt" rows="4" maxlength="32000" required placeholder="描述要完成的任务与验收标准"></textarea>
            </label>
            <template v-else>
              <label><span>Codex 会话 ID</span><input v-model="thread" required autocomplete="off"></label>
              <label><span>共享 socket 路径</span><input v-model="socket" :required="!detached" autocomplete="off"></label>
              <label class="form-wide checkbox"><input v-model="detached" type="checkbox"><span>已确认原会话关闭，可离线接管</span></label>
            </template>
          </div>
        </fieldset>

        <fieldset :disabled="busy">
          <legend>排期</legend>
          <ScheduleFields v-model="schedule" />
        </fieldset>

        <details v-if="!job" :open="advanced" @toggle="advanced = ($event.target as HTMLDetailsElement).open">
          <summary>续跑、重置卡和第三方模型</summary>
          <fieldset :disabled="busy" class="advanced">
            <div class="form-grid">
              <label><span>最大自动续跑次数</span><input v-model.number="maxResumes" type="number" min="0" max="30" required></label>
              <label><span>重置卡兑换上限</span><input v-model.number="maxCards" type="number" min="0" max="20" required></label>
              <label v-if="maxCards > 0"><span>至少保留的重置卡</span><input v-model.number="reserve" type="number" min="0" max="100" required></label>
              <label class="form-wide checkbox"><input v-model="review" type="checkbox"><span>启用第三方状态摘要</span></label>
              <template v-if="review">
                <label class="form-wide"><span>Chat Completions HTTPS 地址</span><input v-model="reviewUrl" type="url" required placeholder="https://provider.example/v1/chat/completions"></label>
                <label><span>模型名称</span><input v-model="reviewModel" required></label>
                <label><span>密钥环境变量名</span><input v-model="reviewEnv" required autocomplete="off"></label>
              </template>
            </div>
          </fieldset>
        </details>
        <p v-if="error" class="notice notice-error" role="alert">{{ error }}</p>
      </div>

      <footer class="editor-footer">
        <button type="button" class="button" :disabled="busy" @click="close">取消</button>
        <button type="submit" class="button primary" :disabled="busy">{{ busy ? '保存中…' : job ? '保存排期' : '创建任务' }}</button>
      </footer>
    </form>
  </dialog>
</template>
