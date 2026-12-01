<script setup lang="ts">
import type { DocumentSelection, PlanItem, Project } from '../api'

defineProps<{ threads: Project['threads']; documents: DocumentSelection[]; continuous: boolean }>()
const items = defineModel<PlanItem[]>({ required: true })

function addItem() {
  items.value.push({ id: crypto.randomUUID(), title: '', requirement: '', mode: 'exclude',
    thread_id: null, acceptance: '', max_resumes: 0, depends_on: [], document_ids: [], checks: [] })
}

function removeItem(id: string) {
  items.value = items.value.filter(item => item.id !== id)
  for (const item of items.value) item.depends_on = item.depends_on.filter(ref => ref !== id)
}

function changeMode(item: PlanItem) {
  if (item.mode === 'execute') return
  if (item.mode === 'exclude') item.thread_id = null
  for (const next of items.value) next.depends_on = next.depends_on.filter(ref => ref !== item.id)
}

function updateArgs(argv: string[], value: string) {
  argv.splice(1, argv.length - 1, ...(value ? value.split('\n') : []))
}
</script>

<template>
  <section class="plan-stack" aria-label="计划任务">
    <div class="plan-row"><h3>计划任务</h3><button class="button" type="button" :disabled="items.length >= 30" @click="addItem">添加任务</button></div>
    <article v-for="(item, index) in items" :key="item.id" class="plan-item plan-stack">
      <div class="form-grid">
        <label><span>任务名称</span><input v-model="item.title" required maxlength="100"></label>
        <label><span>执行意向</span><select v-model="item.mode" @change="changeMode(item)">
          <option value="exclude">不纳入</option><option value="observe">仅监测</option><option value="execute">执行并监测</option>
        </select></label>
        <label v-if="item.mode !== 'exclude'" class="form-wide"><span>任务会话</span><select v-model="item.thread_id" :required="item.mode === 'observe'">
          <option :value="null" :disabled="item.mode === 'observe'">{{ item.mode === 'observe' ? '请选择已有会话' : '新建会话' }}</option>
          <option v-if="item.thread_id && !threads.some(thread => thread.id === item.thread_id)" :value="item.thread_id" disabled>会话暂不可见 · {{ item.thread_id }}</option>
          <option v-for="thread in threads" :key="thread.id" :value="thread.id">{{ thread.name }} · {{ thread.id }}</option>
        </select></label>
        <label class="form-wide"><span>任务要求</span><textarea v-model="item.requirement" rows="2" maxlength="6000" :required="item.mode === 'execute'" /></label>
        <label class="form-wide"><span>验收条件</span><textarea v-model="item.acceptance" rows="2" maxlength="4000" :required="item.mode === 'execute'" /></label>
        <label v-if="item.mode === 'execute' && !continuous"><span>额度恢复后的续跑上限</span><input v-model.number="item.max_resumes" type="number" min="0" max="30" required></label>
      </div>
      <section v-if="item.mode === 'execute'" class="plan-stack" aria-label="自动验收检查">
        <div class="plan-row"><h4>自动验收检查</h4><button class="button" type="button" :disabled="item.checks.length >= 6" @click="item.checks.push([''])">添加验收检查</button></div>
        <p v-if="item.checks.length" class="muted">控制台会在项目目录运行这些程序。检查通过后自动放行依赖项。Windows 请填写可执行文件，例如 python。</p>
        <div v-for="(argv, checkIndex) in item.checks" :key="checkIndex" class="plan-item plan-stack">
          <label>检查程序<input v-model="argv[0]" required maxlength="1024" placeholder="python"></label>
          <label>每行一个参数<textarea :value="argv.slice(1).join('\n')" rows="3" placeholder="-m&#10;unittest&#10;discover"
            @input="updateArgs(argv, ($event.target as HTMLTextAreaElement).value)" /></label>
          <div><button class="button" type="button" @click="item.checks.splice(checkIndex, 1)">移除检查</button></div>
        </div>
      </section>
      <fieldset v-if="items.slice(0, index).some(other => other.mode === 'execute')" class="plan-choices">
        <legend>前置任务</legend>
        <label v-for="other in items.slice(0, index).filter(other => other.mode === 'execute')" :key="other.id">
          <input v-model="item.depends_on" type="checkbox" :value="other.id">{{ other.title || '未命名任务' }}
        </label>
      </fieldset>
      <fieldset v-if="documents.length" class="plan-choices">
        <legend>需求来源</legend>
        <label v-for="doc in documents" :key="doc.id"><input v-model="item.document_ids" type="checkbox" :value="doc.id">{{ doc.path }} · {{ doc.first_line }}–{{ doc.last_line }} 行</label>
      </fieldset>
      <div><button type="button" class="button" @click="removeItem(item.id)">移除任务</button></div>
    </article>
  </section>
</template>
