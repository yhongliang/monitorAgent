<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ArrowDownUp, ChevronLeft, ChevronRight, FileText, ListTodo, Search } from 'lucide-vue-next'
import type { Job, MonitorState } from '../api'
import { codexLabels, displayTime, monitorLabels, tone } from '../format'

const props = defineProps<{ jobs: Job[]; selected: string | null; loading: boolean; online: boolean }>()
const emit = defineEmits<{ select: [id: string]; create: [] }>()
const search = ref('')
const status = ref<MonitorState | ''>('')
const sort = ref<'latest' | 'soonest'>('latest')
const page = ref(1)
const pageSize = 8
const filters = computed(() => Object.entries(monitorLabels))
const filtered = computed(() => {
  const keyword = search.value.trim().toLowerCase()
  const rows = props.jobs.filter(job => {
    return (!status.value || job.monitor_state === status.value)
      && (!keyword || (job.title + ' ' + job.cwd).toLowerCase().includes(keyword))
  })
  if (sort.value === 'soonest') {
    return rows.sort((a, b) => {
      const left = a.next_check_at || a.next_start_at
      const right = b.next_check_at || b.next_start_at
      return (left || '9999').localeCompare(right || '9999')
    })
  }
  return rows.sort((a, b) => b.updated_at.localeCompare(a.updated_at))
})
const pages = computed(() => Math.max(1, Math.ceil(filtered.value.length / pageSize)))
const visible = computed(() => filtered.value.slice((page.value - 1) * pageSize, page.value * pageSize))
watch([search, status, sort], () => { page.value = 1 })
watch(pages, maximum => { page.value = Math.min(page.value, maximum) })

function projectPath(path: string) {
  return path.split(/[\\/]/).filter(Boolean).slice(-2).join('/') || path
}
</script>

<template>
  <section class="panel job-list" aria-labelledby="task-list-heading" :aria-busy="loading">
    <header class="list-head">
      <h2 id="task-list-heading">任务列表</h2>
      <div class="filters">
        <label class="search">
          <Search :size="17" aria-hidden="true" />
          <input v-model="search" aria-label="搜索任务或项目" placeholder="搜索任务或项目">
        </label>
        <select v-model="status" aria-label="筛选监测状态">
          <option value="">全部状态</option>
          <option v-for="[value, title] in filters" :key="value" :value="value">{{ title }}</option>
        </select>
      </div>
    </header>

    <div v-if="visible.length" class="table-wrap">
      <table>
        <thead>
          <tr>
            <th scope="col">任务</th>
            <th scope="col">监测状态</th>
            <th scope="col">Codex 状态</th>
            <th scope="col" :aria-sort="sort === 'soonest' ? 'ascending' : 'none'">
              <button type="button" class="table-sort" :aria-pressed="sort === 'soonest'"
                      @click="sort = sort === 'soonest' ? 'latest' : 'soonest'">
                下次监测 <ArrowDownUp :size="13" aria-hidden="true" />
              </button>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="job in visible" :key="job.id" :class="{ selected: job.id === selected }" @click="emit('select', job.id)">
            <td>
              <button type="button" class="task-name" :aria-pressed="job.id === selected" @click.stop="emit('select', job.id)">
                <FileText :size="17" aria-hidden="true" />
                <span :title="job.title">{{ job.title }}</span>
              </button>
              <span class="task-path" :title="job.cwd">{{ projectPath(job.cwd) }}</span>
            </td>
            <td><span class="pill" :data-tone="tone[job.monitor_state]">{{ monitorLabels[job.monitor_state] }}</span></td>
            <td><span class="codex-state"><i class="dot" :data-tone="tone[job.codex_state]" />{{ codexLabels[job.codex_state] }}</span></td>
            <td class="next-time">{{ displayTime(job.next_check_at || job.next_start_at, job.schedule.timezone) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="empty list-empty">
      <ListTodo :size="28" aria-hidden="true" />
      <strong>{{ loading ? '正在读取任务' : jobs.length ? '没有符合条件的任务' : online ? '还没有监测任务' : '等待本机服务' }}</strong>
      <span v-if="!loading && !jobs.length && online">新建任务后可立即监测，或预约允许派发的时间。</span>
      <button v-if="!loading && !jobs.length && online" class="button" type="button" @click="emit('create')">创建第一个任务</button>
    </div>

    <footer class="list-footer">
      <span>共 {{ filtered.length }} 条任务</span>
      <nav aria-label="任务分页">
        <button type="button" class="icon-button" aria-label="上一页" :disabled="page <= 1" @click="page -= 1"><ChevronLeft :size="16" /></button>
        <span class="page-number" aria-live="polite">{{ page }} / {{ pages }}</span>
        <button type="button" class="icon-button" aria-label="下一页" :disabled="page >= pages" @click="page += 1"><ChevronRight :size="16" /></button>
      </nav>
    </footer>
  </section>
</template>
