<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'
import type { Job, Schedule } from '../api'
import ScheduleFields from './ScheduleFields.vue'

const props = defineProps<{ job: Job; busy: boolean; error: string }>()
const emit = defineEmits<{ close: []; schedule: [payload: Schedule] }>()
const dialog = ref<HTMLDialogElement | null>(null)
const schedule = ref<Schedule>({ ...props.job.schedule })

onMounted(() => dialog.value?.showModal())

function close() {
  if (!props.busy) emit('close')
}

function save() {
  const timing = { ...schedule.value }
  if (timing.mode !== 'once') timing.at = null
  if (timing.mode !== 'daily') timing.start = timing.end = null
  emit('schedule', timing)
}
</script>

<template>
  <dialog ref="dialog" class="editor" aria-labelledby="editor-heading" @cancel.prevent="close">
    <form @submit.prevent="save" :aria-busy="busy">
      <header class="editor-head">
        <div><h2 id="editor-heading">编辑排期</h2><p class="muted">{{ job.title }}</p></div>
        <button class="icon-button" type="button" aria-label="关闭表单" :disabled="busy" @click="close"><X :size="19" /></button>
      </header>
      <div class="editor-body">
        <fieldset :disabled="busy"><legend>排期</legend><ScheduleFields v-model="schedule" /></fieldset>
        <p v-if="error" class="notice notice-error" role="alert">{{ error }}</p>
      </div>
      <footer class="editor-footer">
        <button type="button" class="button" :disabled="busy" @click="close">取消</button>
        <button type="submit" class="button primary" :disabled="busy">{{ busy ? '保存中…' : '保存排期' }}</button>
      </footer>
    </form>
  </dialog>
</template>
