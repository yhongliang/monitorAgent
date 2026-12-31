<script setup lang="ts">
import { computed } from 'vue'
import { CalendarDays, ClipboardList, Clock3, FileText, Globe2, Pause, Pencil, Play } from 'lucide-vue-next'
import type { Action, Job, JobEvent } from '../api'
import { codexLabels, describeSchedule, displayTime, eventLabels, monitorLabels, routingLabels, tone } from '../format'

const props = defineProps<{ job: Job | null; events: JobEvent[]; eventError: string; busy: boolean; online: boolean }>()
const emit = defineEmits<{ action: [action: Action]; edit: [] }>()
const active = computed(() => !!props.job && ['queued', 'monitoring', 'pausing'].includes(props.job.monitor_state))
const finished = computed(() => props.job?.monitor_state === 'completed')
const canEnable = computed(() => !!props.job && props.job.schedule.mode !== 'manual'
  && ['paused', 'attention', 'error'].includes(props.job.monitor_state))
const canPause = computed(() => !!props.job && ['scheduled', 'queued', 'monitoring'].includes(props.job.monitor_state))
</script>

<template>
  <section class="panel job-detail" aria-labelledby="task-detail-heading" :aria-busy="busy">
    <h2 id="task-detail-heading">任务详情</h2>
    <div v-if="job" class="detail-content">
      <h3 class="detail-title"><FileText :size="23" aria-hidden="true" /><span>{{ job.title }}</span></h3>

      <div class="detail-summary">
        <div class="schedule-summary">
          <CalendarDays :size="21" aria-hidden="true" />
          <div>
            <h4>排期</h4>
            <p>{{ describeSchedule(job.schedule) }}</p>
            <span v-if="job.schedule.mode !== 'manual'" class="timezone"><Globe2 :size="14" aria-hidden="true" />{{ job.schedule.timezone }}</span>
          </div>
        </div>
        <div class="detail-actions">
          <button v-if="!active && !finished" class="button primary" type="button" :disabled="busy || !online" @click="emit('action', 'start')"><Play :size="17" aria-hidden="true" />立即监测</button>
          <button v-if="canPause" class="button" type="button" :disabled="busy || !online" @click="emit('action', 'pause')"><Pause :size="17" aria-hidden="true" />暂停监测</button>
          <button v-if="canEnable" class="button" type="button" :disabled="busy || !online" @click="emit('action', 'enable')"><CalendarDays :size="17" aria-hidden="true" />启用排期</button>
          <button v-if="!active && !finished" class="button" type="button" :disabled="busy || !online" @click="emit('edit')"><Pencil :size="16" aria-hidden="true" />编辑排期</button>
        </div>
      </div>

      <p v-if="job.monitor_state === 'pausing'" class="notice notice-warn">暂停中。若有活动回合，将等待它结束。</p>
      <p v-if="job.next_check_at" class="notice">下次检查额度 · {{ displayTime(job.next_check_at, job.schedule.timezone) }}</p>

      <div class="events">
        <h4><Clock3 :size="20" aria-hidden="true" />最近事件</h4>
        <p v-if="eventError" class="notice notice-error" role="alert">{{ eventError }}</p>
        <ol v-if="events.length" class="timeline">
          <li v-for="event in events" :key="event.id">
            <i class="dot" :data-tone="tone[event.kind] || 'blue'" />
            <div>
              <div class="event-heading">
                <time :datetime="event.occurred_at">{{ displayTime(event.occurred_at, job.schedule.timezone) }}</time>
                <span class="pill" :data-tone="tone[event.kind]">{{ eventLabels[event.kind] || event.kind }}</span>
              </div>
              <p>{{ event.message }}</p>
              <p v-if="typeof event.details.turn_id === 'string'">回合 · {{ event.details.turn_id }}</p>
              <p v-if="event.kind === 'waiting_for_quota' && typeof event.details.reset_at === 'number'">预计刷新 · {{ displayTime(event.details.reset_at, job.schedule.timezone) }} · {{ job.schedule.timezone }}</p>
              <p v-if="event.kind === 'acceptance' && typeof event.details.evidence === 'string'" class="plan-evidence">{{ event.details.evidence }}</p>
            </div>
          </li>
        </ol>
        <p v-else-if="!eventError" class="muted timeline-empty">正在读取事件记录。</p>
      </div>

      <details class="job-config">
        <summary>任务参数</summary>
        <dl>
          <dt>项目目录</dt><dd>{{ job.cwd }}</dd>
          <dt>监测状态</dt><dd>{{ monitorLabels[job.monitor_state] }}</dd>
          <dt>Codex 状态</dt><dd>{{ codexLabels[job.codex_state] }}</dd>
          <dt>会话 ID</dt><dd>{{ job.thread_id || '尚未分配' }}</dd>
          <template v-if="job.limits.antigravity"><dt>按任务类型分配</dt><dd>{{ routingLabels[job.limits.routing_type ?? 'off'] }}</dd>
            <dt>接力上限</dt><dd>{{ job.limits.max_relays || '不限' }}</dd>
            <dt>连续无改动上限</dt><dd>{{ job.limits.max_stalled_relays || '不限' }}</dd>
            <dt>任务总时限</dt><dd>{{ job.limits.task_minutes ? job.limits.task_minutes + ' 分钟' : '不限' }}</dd>
          </template>
          <dt>续跑次数</dt><dd>{{ job.resumes }} / {{ job.limits.resume_until_complete ? '持续执行' : job.limits.max_resumes }}</dd>
          <dt v-if="job.reset_count">历史兑换</dt><dd v-if="job.reset_count">{{ job.reset_count }} 张</dd>
          <dt>第三方摘要</dt><dd>{{ job.reviewer_model || '未启用' }}</dd>
        </dl>
      </details>
    </div>
    <div v-else class="empty detail-empty">
      <ClipboardList :size="28" aria-hidden="true" />
      <strong>选择一个任务</strong>
      <span>可查看当前排期、执行状态和最近事件。</span>
    </div>
  </section>
</template>
