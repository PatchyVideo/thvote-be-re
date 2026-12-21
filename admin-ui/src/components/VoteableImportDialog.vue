<script setup lang="ts">
import { computed, ref } from 'vue'
import { ApiError } from '@/api/client'
import { voteablesApi, type VoteableCategory, type VoteableImportReport } from '@/api/voteables'
import { useToast } from '@/composables/useToast'
import Modal from '@/components/Modal.vue'

const props = defineProps<{ category: VoteableCategory }>()
const emit = defineEmits<{ (e: 'close'): void; (e: 'imported'): void }>()
const { toast } = useToast()

const content = ref('')
const filename = ref('')
const busy = ref(false)
const report = ref<VoteableImportReport | null>(null)
const normalizedContent = computed(() => content.value.replace(/^\uFEFF/, '').trim())
const format = computed<'json' | 'csv'>(() =>
  /^[\[{]/.test(normalizedContent.value) ? 'json' : 'csv',
)
const label = computed(() => props.category === 'character' ? '角色' : '音乐')
const canImport = computed(() => {
  const r = report.value
  return !!r && !r.conflicts.length && !r.candidate_upserts &&
    r.create.length + r.update.length + r.work_created.length > 0
})
const unchanged = computed(() => {
  const r = report.value
  return r ? Math.max(0, r.totals.rows - r.create.length - r.update.length - r.conflicts.length) : 0
})

const REASONS: Record<string, string> = {
  DUPLICATE_NAME_IN_BATCH: '文件内名称重复',
  DUPLICATE_OLD_ID_IN_BATCH: '文件内旧 ID 重复',
  VOTEABLE_ID_NOT_FOUND: '指定的本体 ID 不存在',
  OLD_ID_VOTEABLE_ID_MISMATCH: '旧 ID 和本体 ID 指向不同对象',
  OLD_ID_MISMATCH: '同名对象的旧 ID 不一致',
}

function errMsg(error: unknown): string {
  return error instanceof ApiError ? error.detail : (error as Error).message
}

function close(): void {
  if (!busy.value) emit('close')
}

async function selectFile(event: Event): Promise<void> {
  const file = (event.target as HTMLInputElement).files?.[0]
  if (!file) return
  busy.value = true
  report.value = null
  try {
    content.value = await file.text()
    filename.value = file.name
  } catch (error) {
    content.value = ''
    filename.value = ''
    toast(errMsg(error), 'error')
  } finally {
    busy.value = false
  }
}

async function preview(): Promise<void> {
  report.value = null
  busy.value = true
  try {
    report.value = await voteablesApi.importCatalog({
      category: props.category,
      format: format.value,
      content: normalizedContent.value,
      dry_run: true,
    })
  } catch (error) {
    toast(errMsg(error), 'error')
  } finally {
    busy.value = false
  }
}

async function apply(): Promise<void> {
  if (!canImport.value || busy.value) return
  busy.value = true
  try {
    const result = await voteablesApi.importCatalog({
      category: props.category,
      format: format.value,
      content: normalizedContent.value,
      dry_run: false,
    })
    toast(`已新增 ${result.create.length} 个${label.value}，更新 ${result.update.length} 个`, 'success')
    emit('imported')
  } catch (error) {
    report.value = null
    toast(errMsg(error), 'error')
  } finally {
    busy.value = false
  }
}

function pretty(value: Record<string, unknown>): string {
  return JSON.stringify(value, null, 2)
}
</script>

<template>
  <Modal :title="'批量导入' + label + '基础资料'" @close="close">
    <p class="small muted">
      支持导出文件 JSON 或 CSV（可直接粘贴）。按本体 ID、旧 ID、名称匹配；
      未提供或留空的字段保留原值。不改变任何届次的候选名单。
      <template v-if="category === 'character'">作品内出场序号填在 appearance_order 列，使用非负整数。</template>
    </p>
    <input
      type="file" accept=".json,.csv,application/json,text/csv"
      :disabled="busy" @change="selectFile"
    />
    <p v-if="filename" class="small muted">{{ filename }}</p>
    <label class="lbl" style="margin-top: 0.7rem">
      导入内容（自动识别 {{ format.toUpperCase() }}）
    </label>
    <textarea
      v-model="content" class="field" style="width: 100%; min-height: 140px"
      :disabled="busy" placeholder='[{"name":"博丽灵梦","work":"东方灵异传"}]'
      @input="report = null"
    />

    <div v-if="report" style="margin-top: 0.7rem">
      <div class="row small">
        <span>总计 {{ report.totals.rows }}</span>
        <span>新增 {{ report.create.length }}</span>
        <span>更新 {{ report.update.length }}</span>
        <span>不变 {{ unchanged }}</span>
        <span>冲突 {{ report.conflicts.length }}</span>
      </div>
      <div v-if="report.conflicts.length" class="small">
        存在冲突，整批不会写入，请修改后重新预览。
        <ul>
          <li v-for="conflict in report.conflicts" :key="conflict.row">
            第 {{ conflict.row + 1 }} 条（{{ conflict.name || conflict.old_id || conflict.voteable_id || '未命名' }}）：
            {{ REASONS[conflict.reason] || conflict.reason }}
          </li>
        </ul>
      </div>
      <div v-if="report.work_created.length" class="small">
        将新增关联作品：
        <ul>
          <li v-for="work in report.work_created" :key="work.name">{{ work.name }}（{{ work.type }}）</li>
        </ul>
      </div>
      <div style="max-height: 280px; overflow: auto; margin-top: 0.6rem">
        <table v-if="report.create.length || report.update.length" class="tbl">
          <thead><tr><th>操作</th><th>对象</th><th>写入字段</th></tr></thead>
          <tbody>
            <tr v-for="(row, index) in report.create" :key="'create-' + index">
              <td>新增</td>
              <td>{{ row.name }}</td>
              <td><pre style="white-space: pre-wrap; overflow-wrap: anywhere">{{ pretty(row) }}</pre></td>
            </tr>
            <tr v-for="(row, index) in report.update" :key="'update-' + index">
              <td>更新</td>
              <td>#{{ row.voteable_id }}</td>
              <td><pre style="white-space: pre-wrap; overflow-wrap: anywhere">{{ pretty(row.diff) }}</pre></td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="row" style="margin-top: 1rem">
      <button class="btn ghost" :disabled="busy || !normalizedContent" @click="preview">预览</button>
      <button class="btn" :disabled="busy || !canImport" @click="apply">
        {{ busy ? '处理中…' : '确认导入' }}
      </button>
      <span class="spacer" />
      <button class="btn ghost" :disabled="busy" @click="close">取消</button>
    </div>
  </Modal>
</template>
