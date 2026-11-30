<script setup lang="ts">
import { computed } from 'vue'
import { CalendarDays, Clock3, RefreshCw, Ticket } from 'lucide-vue-next'
import type { Overview } from '../api'
import { displayTime } from '../format'

const props = defineProps<{ overview: Overview | null; loading: boolean }>()
const stale = computed(() => {
  const quota = props.overview?.quota
  return !!(quota?.fetched_at && props.overview
    && Date.parse(props.overview.checked_at) - Date.parse(quota.fetched_at) > 120000)
})
const metrics = computed(() => {
  const data = props.overview?.quota.data
  return [
    { label: '5 小时额度', icon: Clock3, window: data?.short, cards: null, percent: true },
    { label: '周额度', icon: CalendarDays, window: data?.weekly, cards: null, percent: true },
    { label: '可用重置卡', icon: Ticket, window: null, cards: data?.available_reset_cards, percent: false },
  ]
})

function remaining(used: number) {
  return Math.max(0, Math.min(100, 100 - used))
}
</script>

<template>
  <section class="quota-area" aria-label="账户额度">
    <div v-if="overview?.quota.error" class="notice notice-warn" role="status">
      额度查询暂不可用。{{ overview.quota.error }}
    </div>
    <div v-else-if="stale" class="notice notice-warn" role="status">额度数据超过两分钟未更新。</div>
    <div class="quotas" :aria-busy="loading">
      <article v-for="metric in metrics" :key="metric.label" class="quota panel">
        <div class="quota-top">
          <h2><component :is="metric.icon" :size="22" aria-hidden="true" />{{ metric.label }}</h2>
          <span class="quota-refresh"><RefreshCw :size="13" aria-hidden="true" />{{ overview?.quota.fetched_at ? '更新于 ' + displayTime(overview.quota.fetched_at) : '尚未采集' }}</span>
        </div>
        <div class="quota-reading">
          <template v-if="metric.percent">
            <strong>{{ metric.window ? remaining(metric.window.usedPercent) + '%' : '—' }}</strong>
            <span v-if="metric.window" class="muted">剩余 · {{ displayTime(metric.window.resetsAt) }} 刷新</span>
            <span v-else class="muted">等待官方额度</span>
          </template>
          <template v-else>
            <strong>{{ metric.cards == null ? '—' : metric.cards + ' 张' }}</strong>
            <span class="muted">由任务设置自动兑换</span>
          </template>
        </div>
        <progress v-if="metric.percent" :aria-label="metric.label + '剩余比例'" :value="metric.window ? remaining(metric.window.usedPercent) : 0" max="100" />
      </article>
    </div>
  </section>
</template>
