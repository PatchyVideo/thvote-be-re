<script setup lang="ts">
import { RouterLink, RouterView } from 'vue-router'
import { useAuth } from '@/composables/useAuth'

const { clearSecret } = useAuth()

const nav = [
  { to: '/dashboard', label: '仪表盘' },
  { to: '/monitor/overview', label: '流量概览' },
  { to: '/monitor/clusters', label: '网络与设备聚类' },
  { to: '/monitor/suspects', label: '可疑名单' },
  { to: '/monitor/votes', label: '投票浏览器' },
  { to: '/users', label: '用户' },
  { to: '/candidates', label: '候选项' },
  { to: '/voteable-resources', label: '投票对象资源' },
  { to: '/nominations', label: '提名审核' },
  { to: '/questionnaires', label: '问卷配置' },
  { to: '/questionnaire-submissions', label: '答卷管理' },
  { to: '/sync', label: '数据同步' },
  { to: '/logs', label: '账号活动' },
  { to: '/monitor/audit', label: '处置审计' },
  { to: '/export', label: '导出' },
]
</script>

<template>
  <div class="topbar">
    <span class="brand">THVote 管理台</span>
    <RouterLink
      v-for="n in nav"
      :key="n.to"
      :to="n.to"
      class="navlink"
      active-class="active"
    >
      {{ n.label }}
    </RouterLink>
    <span class="spacer" />
    <span class="navlink" @click="clearSecret">登出</span>
  </div>
  <div class="page">
    <RouterView />
  </div>
</template>
