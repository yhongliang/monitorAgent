<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { guardApi } from '../api'
import type { GuardCandidate, SessionGuard } from '../api'
import { displayTime } from '../format'

const candidates = ref<GuardCandidate[]>([])
const guards = ref<SessionGuard[]>([])
const selected = ref('')
const authorized = ref(false)
const busy = ref(false)
const error = ref('')
const active = computed(() => guards.value.find(row => row.thread_id === selected.value && row.enabled))
const selectedCandidate = computed(() => candidates.value.find(row => row.id === selected.value))
const labels: Record<SessionGuard['status'], string> = {
  connecting: '等待桌面连接', running: 'Codex 执行中', quota: '等待额度恢复', goal_ready: '额度已恢复', confirming: '核对续跑结果',
  finished: '最近回合已完成', attention: '待核对', stopped: '已停止守护',
}
const tones = { connecting: 'blue', running: 'green', quota: 'amber', goal_ready: 'blue', confirming: 'blue',
  finished: 'green', attention: 'amber', stopped: 'gray' }
let timer: ReturnType<typeof setInterval> | undefined
let listVersion = 0

async function operation(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  ++listVersion
  try { await action() }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '会话守护请求失败' }
  finally { busy.value = false }
}

async function refresh() {
  const version = ++listVersion
  const rows = await guardApi.list()
  if (version === listVersion) guards.value = rows
}

function discover() {
  return operation(async () => { candidates.value = await guardApi.candidates() })
}

function start() {
  return operation(async () => {
    if (!selected.value || !authorized.value) return
    await guardApi.start(selected.value)
    authorized.value = false
    await refresh()
  })
}

function stop(id: string) {
  return operation(async () => { await guardApi.stop(id); await refresh() })
}

function reconcile(id: string) {
  return operation(async () => { await guardApi.reconcile(id); await refresh() })
}

onMounted(() => {
  void refresh().catch(() => { error.value = '无法读取会话守护状态' })
  timer = setInterval(() => { if (!busy.value) void refresh().catch(() => {}) }, 4000)
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <div class="page-heading"><div><h1>已有会话守护</h1><p>持续监控你在 Codex 桌面端已经启动的任务。</p></div></div>
  <p v-if="error" class="notice notice-error" role="alert">{{ error }}</p>
  <div class="plan-workspace">
    <section class="panel plan-panel plan-stack" aria-label="选择已有会话">
      <div class="plan-row"><h2>选择已有会话</h2><button type="button" class="button" :disabled="busy" @click="discover">读取 Codex 会话</button></div>
      <label>Codex 会话
        <select v-model="selected" :disabled="busy || !candidates.length" @change="authorized = false">
          <option value="">选择会话</option>
          <option v-for="entry in candidates" :key="entry.id" :value="entry.id">{{ entry.title }} · {{ entry.id }}</option>
        </select>
      </label>
      <p v-if="selectedCandidate" class="muted plan-path">{{ selectedCandidate.cwd }}</p>
      <p class="muted">请在 Windows 原生 Codex 桌面端打开所选会话，保持桌面端和控制台运行。原生 Goal 可在额度恢复后从桌面端继续。</p>
      <label class="plan-toggle"><input v-model="authorized" type="checkbox" :disabled="busy || !selected || !!active">授权普通回合在额度恢复后于原会话自动续跑</label>
      <div><button type="button" class="button primary" :disabled="busy || !selected || !authorized || !!active" @click="start">开始持续守护</button></div>
    </section>
    <section class="panel plan-panel plan-stack" aria-label="守护状态">
      <div class="plan-row"><h2>守护状态</h2><button type="button" class="button" :disabled="busy" @click="operation(refresh)">刷新守护状态</button></div>
      <p v-if="!guards.length" class="muted">选择已有会话后即可开始守护。</p>
      <article v-for="guard in guards" :key="guard.thread_id" class="plan-item plan-stack">
        <div class="plan-row"><h3>{{ guard.title }}</h3><span class="pill" :data-tone="tones[guard.status]">{{ labels[guard.status] }}</span></div>
        <p>{{ guard.detail }}</p>
        <p class="muted plan-path">{{ guard.thread_id }} · {{ guard.cwd }}</p>
        <p v-if="guard.reset_at" class="muted">预计额度刷新 · {{ displayTime(guard.reset_at) }}</p>
        <p v-if="guard.next_check_at" class="muted">下次检查 · {{ displayTime(guard.next_check_at) }}</p>
        <p class="muted plan-path">已确认续跑 {{ guard.resumes }} 次<span v-if="guard.turn_id"> · 回合 {{ guard.turn_id }}</span></p>
        <div v-if="guard.enabled"><button type="button" class="button" :disabled="busy" @click="stop(guard.thread_id)">停止守护</button></div>
        <div v-else-if="guard.uncertain"><button type="button" class="button" :disabled="busy" @click="reconcile(guard.thread_id)">重新核对原会话</button></div>
      </article>
    </section>
  </div>
</template>
