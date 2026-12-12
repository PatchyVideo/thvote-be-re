<script setup lang="ts">
import { onMounted } from 'vue'
import { monitorApi } from '@/api/monitor'
import { useAsync } from '@/composables/useAsync'
import DataTable from '@/components/DataTable.vue'
import StatCard from '@/components/StatCard.vue'
import type { OverviewResponse } from '@/api/types'
import type { Column } from '@/components/types'

const { data, loading, run } = useAsync<OverviewResponse>()
const dayCols: Column[] = [
  { key: 'date', label: '日期' },
  { key: 'count', label: '提交数' },
]
const states = {
  synced: ['已同步', 'ok'], stale: ['有新处置待重算', 'upcoming'], unknown: ['版本未知', 'gray'],
}
function refresh(): void {
  run(() => monitorApi.overview())
}
onMounted(refresh)
</script>

<template>
  <div class="h1">流量概览</div>
  <div v-if="loading && !data" class="card loading">加载中…</div>
  <template v-else-if="data">
    <section class="card">
      <div class="row">
        <strong>届次 {{ data.snapshot.vote_year }} · 结果快照</strong>
        <span class="badge" :class="states[data.snapshot.status][1]">{{ states[data.snapshot.status][0] }}</span>
        <span class="spacer" />
        <RouterLink v-if="data.snapshot.status !== 'synced'" to="/dashboard">前往仪表盘重算</RouterLink>
        <button class="icobtn" :disabled="loading" @click="refresh">刷新状态</button>
      </div>
      <div class="row muted small" style="margin-top: 0.65rem">
        <span>已发布版本 {{ data.snapshot.published_revision ?? '—' }}</span>
        <span>当前处置版本 {{ data.snapshot.current_revision }}</span>
        <span v-if="data.snapshot.last_disposition_at">最近影响统计的处置
          {{ new Date(data.snapshot.last_disposition_at).toLocaleString('zh-CN', { hour12: false }) }}
        </span>
      </div>
    </section>
    <div class="stats">
      <StatCard :value="data.distinct_ips" label="去重 IP" />
      <StatCard :value="data.distinct_devices" label="去重设备" />
      <StatCard
        v-for="(v, k) in data.category_totals"
        :key="k"
        :value="v"
        :label="k + ' 投票人'"
      />
    </div>
    <section class="card">
      <div class="h2">V2 问卷</div>
      <div class="row">
        <strong>{{ data.questionnaire_participants }} 个账号有答卷</strong>
        <span>新增 {{ data.questionnaire_events.accepted }}</span>
        <span>重复提交 {{ data.questionnaire_events.idempotent_noop }}</span>
        <span>被拒 {{ data.questionnaire_events.rejected }}</span>
        <span>失败 {{ data.questionnaire_events.failed }}</span>
      </div>
      <p class="muted small">参与人数按本届已保存答卷去重，操作次数从启用安全事件记录后统计。</p>
    </section>
    <div class="h2">四类原票按天提交</div>
    <DataTable :columns="dayCols" :rows="data.submissions_by_day" empty-text="暂无提交" />
  </template>
</template>
