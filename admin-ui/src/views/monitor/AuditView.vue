<script setup lang="ts">
import { onMounted, reactive } from 'vue'
import { monitorApi } from '@/api/monitor'
import type { AdminAuditItem, Paged } from '@/api/types'
import DataTable from '@/components/DataTable.vue'
import FilterBar from '@/components/FilterBar.vue'
import type { Column } from '@/components/types'
import { useAsync } from '@/composables/useAsync'
import { usePagination } from '@/composables/usePagination'

const props = defineProps<{ userId?: string }>()
const filters = reactive({ vote_year: '', target_type: '', target_id: '', action: '' })
const { data, loading, run } = useAsync<Paged<AdminAuditItem>>()
const { page, size, total, pageCount, hasPrev, hasNext, setTotal } = usePagination(props.userId ? 5 : 30)
const actions: Record<string, string> = {
  invalidate: '作废', restore: '恢复', exclude: '静默排除', review: '保存复核',
  ban: '全局封禁', unban: '解除封禁', approve: '通过提名', reject: '驳回提名',
}
const targets: Record<string, string> = {
  user: '账号', voter_exclusion: '统计资格', voter_review: '复核', paper_answer: '答卷',
  dojin_nomination: '二创提名', raw_character: '角色票', raw_music: '音乐票',
  raw_cp: 'CP 票', raw_dojin: '二创原票',
}
const columns: Column[] = [
  { key: 'occurred_at', label: '时间 / 届次' }, { key: 'action', label: '操作' },
  { key: 'target_id', label: '对象' }, { key: 'note', label: '原因与变更' },
  { key: 'actor_id', label: '操作主体' },
]
async function load(target = 1): Promise<void> {
  const r = await run(() => monitorApi.audit({
    ...filters, user_id: props.userId, vote_year: Number(filters.vote_year) || undefined,
    page: target, page_size: size.value,
  }))
  if (r) {
    page.value = target
    setTotal(r.total)
  }
}
onMounted(() => load())
</script>

<template>
  <div :class="userId ? 'h2' : 'h1'">{{ userId ? '该账号的处置记录（全部届次）' : '处置审计' }}</div>
  <FilterBar v-if="!userId">
    <label>届次 <input v-model="filters.vote_year" class="field year" type="number" min="1" placeholder="全部" /></label>
    <label>对象
      <select v-model="filters.target_type" class="field">
        <option value="">全部</option>
        <option v-for="(label, key) in targets" :key="key" :value="key">{{ label }}</option>
      </select>
    </label>
    <label>对象 ID <input v-model.trim="filters.target_id" class="field" @keyup.enter="load()" /></label>
    <label>操作
      <select v-model="filters.action" class="field">
        <option value="">全部</option>
        <option v-for="(label, key) in actions" :key="key" :value="key">{{ label }}</option>
      </select>
    </label>
    <template #actions><button class="btn" :disabled="loading" @click="load()">查询</button></template>
  </FilterBar>
  <DataTable
    :columns="columns" :rows="data?.items || []" :loading="loading" empty-text="暂无处置记录"
    :page="page" :page-count="pageCount" :total="total"
    :has-prev="hasPrev && !loading" :has-next="hasNext && !loading"
    @prev="load(page - 1)" @next="load(page + 1)"
  >
    <template #cell-occurred_at="{ row }">
      {{ new Date(row.occurred_at).toLocaleString('zh-CN', { hour12: false }) }}
      <div class="muted small">{{ row.vote_year === null ? '全局' : '届次 ' + row.vote_year }}</div>
    </template>
    <template #cell-action="{ value }">{{ actions[value] || value }}</template>
    <template #cell-target_id="{ row }">
      {{ targets[row.target_type] || row.target_type }}
      <span v-if="row.target_type === 'paper_answer'">· 第 {{ row.after_state.attempt }} 批</span>
      <div class="mono small wrap">{{ row.target_id }}</div>
    </template>
    <template #cell-note="{ row }">
      <div class="wrap">{{ [row.reason_code, row.note].filter(Boolean).join(' · ') }}</div>
      <details>
        <summary>查看变更</summary>
        <div class="small wrap">之前 {{ JSON.stringify(row.before_state) }}</div>
        <div class="small wrap">之后 {{ JSON.stringify(row.after_state) }}</div>
        <div v-if="row.request_id" class="small muted wrap">请求 {{ row.request_id }}</div>
      </details>
    </template>
    <template #cell-actor_id="{ row }">
      {{ row.actor_kind === 'shared' ? '共享凭据' : row.actor_kind }}
      <div class="small muted">{{ row.actor_id }}</div>
    </template>
  </DataTable>
</template>

<style scoped>
.year { width: 6rem; }
.wrap { max-width: 21rem; overflow-wrap: anywhere; }
summary { color: var(--indigo); cursor: pointer; }
</style>
