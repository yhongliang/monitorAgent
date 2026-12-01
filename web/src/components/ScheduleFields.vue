<script setup lang="ts">
import type { Schedule } from '../api'

const model = defineModel<Schedule>({ required: true })
defineProps<{ planning?: boolean }>()
</script>

<template>
  <div class="form-grid">
    <label>
      <span>{{ planning ? '计划执行时机' : '监测方式' }}</span>
      <select v-model="model.mode">
        <option value="manual">{{ planning ? '待指定' : '手动启动' }}</option>
        <option value="once">预约一次</option>
        <option value="daily">每日时间窗口</option>
      </select>
    </label>
    <label v-if="model.mode !== 'manual'">
      <span>时区</span>
      <input v-model="model.timezone" required placeholder="Asia/Shanghai" autocomplete="off">
    </label>
    <template v-if="model.mode === 'once'">
      <label><span>预约时间</span><input v-model="model.at" type="datetime-local" required></label>
      <label><span>允许派发（分钟）</span><input v-model.number="model.duration_minutes" type="number" min="5" max="1440" required></label>
    </template>
    <template v-if="model.mode === 'daily'">
      <label><span>开始时间</span><input v-model="model.start" type="time" required></label>
      <label><span>结束时间</span><input v-model="model.end" type="time" required></label>
      <p v-if="model.start && model.end && model.end < model.start" class="form-wide muted">结束时间在次日。</p>
    </template>
  </div>
</template>
