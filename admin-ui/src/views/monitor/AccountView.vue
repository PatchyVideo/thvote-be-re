<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import AuditView from './AuditView.vue'
import DataTable from '@/components/DataTable.vue'
import type { Column } from '@/components/types'
import { monitorApi } from '@/api/monitor'
import { useAsync } from '@/composables/useAsync'
import { useToast } from '@/composables/useToast'
import type { AccountDetail, EventOutcome } from '@/api/types'

const props = defineProps<{ voteId: string }>()
const { data, loading, run } = useAsync<AccountDetail>()
const { toast } = useToast()
const review = reactive({ status: '', note: '' })
const disposition = reactive({ reason: '', note: '' })
const writing = ref(false)
const auditVersion = ref(0)

const columns: Column[] = [
  { key: 'occurred_at', label: '时间' },
  { key: 'event_type', label: '操作 / 批次' },
  { key: 'outcome', label: '结果' },
  { key: 'ip_prefix', label: '网段 / 与注册时对比' },
  { key: 'device_id', label: '设备 / 环境' },
  { key: 'fill_duration_ms', label: '本次耗时' },
]
const actions: Record<string, string> = {
  auth_register: '注册', auth_login: '登录', auth_send_code: '发送验证码',
  auth_captcha: '人机验证', auth_contact: '验证联系方式', rate_limit: '限流',
  vote_character: '角色投票', vote_music: '音乐投票', vote_cp: 'CP 投票',
  vote_dojin: '二创提名', questionnaire_submit: 'V2 问卷',
}
const outcomes: Record<EventOutcome, [string, string]> = {
  accepted: ['已接受', 'ok'], idempotent_noop: ['重复提交', 'gray'],
  rejected: ['被拒', 'upcoming'], failed: ['失败', 'bad'],
}
const relations: Record<string, string> = {
  same_ip: '相同 IP', same_prefix: '同一网段', different_prefix: '跨网段', unknown: '无法比较',
}
const userAgents: Record<string, string> = {
  missing: '缺少 UA', scripted: '脚本 UA', present: '有 UA',
}
const pageCount = computed(() => data.value
  ? Math.max(1, Math.ceil(data.value.event_total / data.value.event_page_size)) : 1)

function matchLabel(match: boolean | null): string {
  return match === null ? '无法比较' : match ? '曾匹配' : '未匹配'
}

function formatTime(value: string): string {
  return new Date(value).toLocaleString('zh-CN', { hour12: false })
}

async function load(page: number, refreshReview = false): Promise<void> {
  const id = props.voteId
  const r = await run(() => monitorApi.account(id, page))
  if (r && refreshReview && id === props.voteId) {
    review.status = r.review?.status || ''
    review.note = r.review?.note || ''
  }
}
watch(() => props.voteId, () => {
  data.value = null
  disposition.reason = disposition.note = ''
  load(1, true)
}, { immediate: true })

async function saveReview(): Promise<void> {
  const account = data.value
  if (!account) return
  writing.value = true
  try {
    await monitorApi.review(account.vote_id, { vote_year: account.vote_year, ...review })
    toast('复核已保存，统计资格不变', 'success')
    auditVersion.value++
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    writing.value = false
  }
}

async function changeExclusion(): Promise<void> {
  const account = data.value
  if (!account) return
  const excluded = !account.exclusion.excluded
  const action = excluded ? '静默排除' : '恢复统计资格'
  if (!window.confirm(`届次 ${account.vote_year} · ${account.vote_id}
确认${action}？登录和提交不受影响，主榜需重新计票。`)) return
  writing.value = true
  try {
    await monitorApi.exclusion(account.vote_id, {
      vote_year: account.vote_year, excluded,
      reason_code: disposition.reason.trim() || undefined,
      note: disposition.note.trim() || undefined,
    })
    if (props.voteId !== account.vote_id) return
    disposition.reason = disposition.note = ''
    toast('统计资格已更新，请重新计票', 'success')
    auditVersion.value++
    await load(account.event_page)
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    writing.value = false
  }
}
</script>

<template>
  <div class="h1">账号详情 <span class="mono">{{ voteId }}</span></div>
  <div v-if="loading && !data" class="card loading">加载中…</div>
  <template v-else-if="data && data.vote_id === voteId">
    <section class="card">
      <div class="h2">注册与本届提交</div>
      <dl class="registration">
        <div><dt>注册时间</dt><dd>{{ data.register_date ? formatTime(data.register_date) : '未知' }}</dd></div>
        <div><dt>注册网段</dt><dd class="mono">{{ data.register_ip_prefix || '未知' }}</dd></div>
        <div><dt>投票与注册 IP</dt><dd>{{ matchLabel(data.register_to_vote_ip_match) }}</dd></div>
        <div><dt>问卷与注册 IP</dt><dd>{{ matchLabel(data.register_to_questionnaire_ip_match) }}</dd></div>
      </dl>
      <div class="small">注册设备　<span class="mono device">{{ data.register_device_id || '未知' }}</span></div>
      <details v-if="data.ip_groups.length || data.device_groups.length">
        <summary>原票聚类归属</summary>
        <div class="row">
          <span v-for="ip in data.ip_groups" :key="ip" class="badge gray mono">{{ ip }}</span>
          <span v-for="device in data.device_groups" :key="device" class="badge gray mono device">{{ device }}</span>
        </div>
      </details>
    </section>

    <section class="card">
      <div class="row">
        <strong>V2 问卷 · {{ data.questionnaire_batch_total }} 个保存批次</strong>
        <span class="spacer" />
        <RouterLink :to="{ path: '/questionnaire-submissions', query: { vote_id: voteId } }">查看答卷</RouterLink>
      </div>
      <details v-if="data.questionnaire_batches.length">
        <summary>最近 {{ data.questionnaire_batches.length }} 批，重复提交不新增批次</summary>
        <div v-for="batch in data.questionnaire_batches" :key="batch.attempt ?? 'legacy'" class="row small batch">
          <b>{{ batch.attempt === null ? '历史批次' : '第 ' + batch.attempt + ' 批' }}</b>
          <span>{{ formatTime(batch.created_at) }}</span>
          <span>{{ batch.answer_count }} 条答案</span>
          <span v-if="batch.invalidated" class="badge bad">已作废</span>
        </div>
      </details>
    </section>

    <div class="card">
      <div class="row h2">
        届次 {{ data.vote_year }} · 统计资格
        <span class="badge" :class="data.exclusion.excluded ? 'upcoming' : 'gray'">
          {{ data.exclusion.excluded ? '已静默排除' : '未按届排除' }}
        </span>
      </div>
      <p v-if="data.exclusion.excluded" class="small device">
        {{ [data.exclusion.reason_code, data.exclusion.note].filter(Boolean).join(' · ') || '未填写原因' }}
      </p>
      <div class="row">
        <label>理由码（选填）<input v-model="disposition.reason" class="field" maxlength="64" /></label>
        <label class="grow">处置备注（选填）<input v-model="disposition.note" class="field" /></label>
        <button class="btn" :class="{ danger: !data.exclusion.excluded }"
                :disabled="writing || loading" @click="changeExclusion">
          {{ data.exclusion.excluded ? '恢复本届资格' : '本届静默排除' }}
        </button>
      </div>
      <p class="muted small">只影响本届统计，不改变全局封禁、登录和提交权限。主榜、趋势和问卷结果需重算。</p>
      <div class="h2">本届人工复核</div>
      <div class="row">
        <div>
          <label class="lbl">状态</label>
          <input class="field" v-model="review.status" maxlength="32" placeholder="suspicious / cleared / …" />
        </div>
        <div style="flex: 1; min-width: 200px">
          <label class="lbl">备注</label>
          <input class="field" style="width: 100%" v-model="review.note" />
        </div>
        <button class="btn" style="align-self: flex-end" :disabled="writing || loading" @click="saveReview">保存复核</button>
      </div>
      <div class="muted small" style="margin-top: 0.4rem">
        复核状态和备注不影响统计资格。
      </div>
    </div>

    <AuditView :key="voteId + ':' + auditVersion" :user-id="voteId" />

    <div class="row h2">
      操作时间线
      <span class="muted small">本届与账号级操作 · 被拒 {{ data.rejected_count }} 次，失败 {{ data.failed_count }} 次</span>
    </div>
    <DataTable
      :columns="columns" :rows="data.security_events" :loading="loading"
      :page="data.event_page" :page-count="pageCount" :total="data.event_total"
      :has-prev="!loading && data.event_page > 1" :has-next="!loading && data.event_page < pageCount"
      empty-text="暂无安全事件记录"
      @prev="load(data.event_page - 1)" @next="load(data.event_page + 1)"
    >
      <template #cell-occurred_at="{ row }">
        <span class="nowrap">{{ formatTime(row.occurred_at) }}</span>
        <div class="muted small">{{ row.vote_year === null ? '账号' : '本届' }} · {{ row.source }}</div>
      </template>
      <template #cell-event_type="{ row }">
        <span class="nowrap">{{ actions[row.event_type] || row.event_type }}</span>
        <div v-if="row.business_attempt != null" class="small muted">第 {{ row.business_attempt }} 批</div>
        <div v-else-if="row.provider" class="small muted">{{ row.provider }}</div>
      </template>
      <template #cell-outcome="{ row }">
        <span class="badge nowrap" :class="outcomes[row.outcome as EventOutcome][1]">
          {{ outcomes[row.outcome as EventOutcome][0] }}
        </span>
        <div v-if="row.reason_code" class="small mono reason">{{ row.reason_code }}</div>
      </template>
      <template #cell-ip_prefix="{ row }">
        <span class="mono nowrap">{{ row.ip_prefix || '—' }}</span>
        <div class="small muted">{{ relations[row.ip_relation] }}</div>
      </template>
      <template #cell-device_id="{ row }">
        <span class="mono small device">{{ row.device_id || '—' }}</span>
        <div v-if="row.business_category" class="small muted">{{ userAgents[row.ua_kind] }}</div>
      </template>
      <template #cell-fill_duration_ms="{ value }">
        <span class="nowrap">{{ value == null ? '—' : value + ' ms' }}</span>
      </template>
    </DataTable>

    <div class="card">
      <div class="h2">各类别投票(取证原始数据)</div>
      <div v-for="(rows, cat) in data.votes" :key="cat" style="margin-bottom: 0.7rem">
        <div class="row"><b>{{ cat }}</b><span class="badge gray">{{ rows.length }}</span></div>
        <pre
          v-if="rows.length"
          class="small mono"
          style="
            background: #fafbfc;
            padding: 0.6rem;
            border-radius: 8px;
            overflow: auto;
            max-height: 220px;
          "
          >{{ JSON.stringify(rows, null, 2) }}</pre
        >
      </div>
    </div>
  </template>
  <div v-else class="card empty">账号详情加载失败。<button class="btn ghost" @click="load(1, true)">重试</button></div>
</template>

<style scoped>
.grow { flex: 1; min-width: 12rem; }
.row > label { display: grid; gap: 0.25rem; font-size: 0.78rem; color: var(--muted); }
.row > button { align-self: end; }
.registration { display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 1rem; }
dt, summary { color: var(--muted); font-size: 0.82rem; }
dd { margin: 0.3rem 0 0; font-size: 0.92rem; }
summary { cursor: pointer; padding: 0.7rem 0 0.25rem; }
.batch { border-top: 1px solid var(--border); padding: 0.45rem 0; }
.nowrap { white-space: nowrap; }
.device, .reason { overflow-wrap: anywhere; }
.reason { margin-top: 0.25rem; max-width: 13rem; }
</style>
