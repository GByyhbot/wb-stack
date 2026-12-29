<script setup lang="ts">
import { computed } from 'vue'
import { Clock, Flame, Hourglass, Pin, RefreshCw, Star } from 'lucide-vue-next'
import type { Account } from '@/api'
import { AVATAR_COLORS, availOf, fmtCredits } from '@/utils/format'

const props = defineProps<{
  account: Account
  index: number
  isPinned: boolean
  busyKey: string | null
}>()

const emit = defineEmits<{
  editNote: [account: Account]
  pin: [name: string]
  checkin: [id: number]
  refreshQuota: [id: number]
  validate: [id: number]
  toggleStatus: [account: Account]
  remove: [account: Account]
  reauth: [account: Account]
  resolve: [account: Account, flag: 'pending' | 'risk' | 'all']
  growthManual: [id: number]
}>()

const avail = computed(() => availOf(props.account))
const pct = computed(() => props.account.quota_percent)
const barClass = computed(() => {
  if (pct.value == null) return 'from-indigo-500 to-violet-400'
  if (pct.value <= 10) return 'from-red-500 to-rose-400'
  if (pct.value <= 30) return 'from-amber-500 to-amber-300'
  return 'from-indigo-500 to-violet-400'
})

const avatarBg = computed(() => AVATAR_COLORS[props.index % AVATAR_COLORS.length])
const avatarChar = computed(
  () => (props.account.name || '?').replace(/[^0-9A-Za-z\u4e00-\u9fa5]/g, '').slice(-1) || '?',
)

const expireInfo = computed(() => {
  const exp = props.account.quota_expire_at
  if (!exp) return null
  const days = Math.floor((new Date(exp).getTime() - Date.now()) / 86400000)
  const label = `${exp.slice(5, 10)} 到期`
  if (days < 0) return { text: '已过期', tone: 'text-[var(--red)]', expired: true }
  if (days <= 3) return { text: `${label}（${days}天）`, tone: 'text-[var(--amber)]', expired: false }
  return { text: label, tone: '', expired: false }
})

const statusMeta = computed(() => {
  if (props.account.gateway_only) {
    return {
      text: '仅代理',
      cls: 'bg-violet-400/15 text-[var(--violet)] border-violet-400/25',
    }
  }
  if (props.account.status === 'active') {
    return { text: '正常', cls: 'bg-emerald-400/15 text-[var(--green)] border-emerald-400/25' }
  }
  if (props.account.status === 'error') {
    return { text: '异常', cls: 'bg-rose-400/15 text-[var(--red)] border-rose-400/25' }
  }
  return {
    text: '停用',
    cls: 'bg-slate-400/12 text-[var(--text-muted)] border-[var(--border-subtle)]',
  }
})

// 已添加（面板纳管、非仅代理）且需要重新登录的账号：
// 状态为「异常」（令牌失效）或积分已过期，都可直接重新授权原账号。
const needsReauth = computed(() => {
  const a = props.account
  if (a.gateway_only || a.id == null) return false
  return (
    a.status === 'error' ||
    Boolean(expireInfo.value?.expired) ||
    Boolean(a.reauth_needed) ||
    Boolean(a.token_unsaved) ||
    Boolean(a.account_risk) ||
    (a.session_dead_count ?? 0) >= 3
  )
})

// 升级批1：刷新防重放状态（待核实 / token_unsaved / 风控待复核 / session_dead 计数 / 下次可刷）
const nextRefreshText = computed(() => {
  const ts = props.account.next_refresh_at || 0
  if (!ts || ts * 1000 <= Date.now()) return ''
  const d = new Date(ts * 1000)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
})
const refreshFlags = computed(() => {
  const a = props.account
  const out: { key: string; text: string; cls: string; canClear?: boolean }[] = []
  if (a.pending_review)
    out.push({
      key: 'pending',
      text: `待核实（上次刷新未落盘，${Math.max(1, Math.ceil((a.pending_remaining || 0) / 60))} 分钟后可重试）`,
      cls: 'bg-amber-400/15 text-amber-300 border-amber-400/30',
      canClear: true,
    })
  if (a.token_unsaved)
    out.push({
      key: 'unsaved',
      text: '令牌未落盘（已停用旧令牌，需重新授权）',
      cls: 'bg-rose-400/15 text-[var(--red)] border-rose-400/30',
    })
  if (a.account_risk)
    out.push({
      key: 'risk',
      text: '上游风控待复核（已暂停刷新与派发）',
      cls: 'bg-orange-400/15 text-orange-300 border-orange-400/30',
      canClear: true,
    })
  if ((a.session_dead_count ?? 0) > 0)
    out.push({
      key: 'dead',
      text: `令牌连续失效 ${a.session_dead_count}/3`,
      cls: 'bg-slate-400/12 text-[var(--text-muted)] border-[var(--border-subtle)]',
    })
  if (nextRefreshText.value)
    out.push({
      key: 'next',
      text: `退避中，下次可刷 ${nextRefreshText.value}`,
      cls: 'bg-slate-400/12 text-[var(--text-muted)] border-[var(--border-subtle)]',
    })
  // 升级批2（P1）：6004 限额冷却截止（上游重置墙钟 + 抖动）
  const cd = props.account.cooldown_until || 0
  if (cd && cd * 1000 > Date.now()) {
    const d = new Date(cd * 1000)
    const hhmmss = [d.getHours(), d.getMinutes(), d.getSeconds()]
      .map((n) => String(n).padStart(2, '0'))
      .join(':')
    out.push({
      key: 'cooldown',
      text: `限额冷却至 ${hhmmss}（上游重置+抖动）`,
      cls: 'bg-sky-400/15 text-sky-300 border-sky-400/30',
    })
  }
  return out
})

const isBusy = (action: string) =>
  props.busyKey === `${props.account.id ?? props.account.name}:${action}`
</script>

<template>
  <div
    class="rounded-2xl border bg-[var(--bg-elevated)] p-4 flex flex-col gap-3.5 transition-colors hover:border-indigo-500/40"
    :class="[
      account.priority === 1
        ? 'border-indigo-500/50 shadow-[inset_0_0_0_1px_rgba(99,102,241,0.2)]'
        : 'border-[var(--border-subtle)]',
      account.gateway_only ? 'border-dashed opacity-92' : '',
    ]"
  >
    <!-- 顶部身份与状态 -->
    <div class="flex items-start justify-between gap-2">
      <div class="flex items-center gap-2.5 min-w-0">
        <div
          class="w-9 h-9 rounded-full shrink-0 text-white font-bold text-xs flex items-center justify-center"
          :style="{ background: avatarBg }"
        >
          {{ avatarChar }}
        </div>
        <div class="min-w-0">
          <div class="text-sm font-semibold flex items-center gap-1.5 truncate">
            <Star v-if="account.priority === 1" class="w-3.5 h-3.5 text-amber-400 shrink-0" />
            <span class="truncate">{{ account.name }}</span>
          </div>
          <div class="mono text-[11px] text-[var(--text-muted)] truncate max-w-[180px]">
            {{ account.user_id || (account.gateway_only ? 'gateway pool' : '-') }}
          </div>
        </div>
      </div>
      <span class="text-[11px] px-2.5 py-0.5 rounded-full border whitespace-nowrap" :class="statusMeta.cls">
        {{ statusMeta.text }}
      </span>
    </div>

    <!-- 备注 -->
    <div
      v-if="account.gateway_only"
      class="text-[11px] text-[var(--text-secondary)] bg-[var(--bg-card)] border border-dashed border-[var(--border-subtle)] rounded-xl px-2.5 py-1.5"
    >
      🔗 仅代理池账号 · 面板未纳管签到
    </div>
    <button
      v-else
      type="button"
      class="text-left text-[11px] text-[var(--text-secondary)] bg-[var(--bg-card)] border border-dashed border-[var(--border-subtle)] rounded-xl px-2.5 py-1.5 hover:border-indigo-500/40 hover:text-[var(--text-primary)] cursor-pointer transition-colors"
      @click="emit('editNote', account)"
    >
      {{ account.note ? `📝 ${account.note}` : '📝 添加备注…' }}
    </button>

    <!-- 积分进度 -->
    <div>
      <div class="flex items-baseline justify-between gap-2">
        <div>
          <span class="mono text-xl font-bold">
            {{ avail != null ? fmtCredits(Math.round(avail * 100) / 100) : '—' }}
          </span>
          <span class="text-[11px] text-[var(--text-muted)] ml-1.5">可用积分</span>
        </div>
        <span class="mono text-xs text-[var(--text-secondary)]">
          {{ pct != null ? `${Math.round(pct)}%` : '' }}
        </span>
      </div>
      <div class="mt-1.5 h-1.5 rounded-full bg-slate-900/80 overflow-hidden">
        <div
          class="h-full rounded-full bg-gradient-to-r transition-all duration-400"
          :class="barClass"
          :style="{ width: `${Math.min(100, Math.max(0, pct || 0))}%` }"
        />
      </div>
    </div>

    <!-- 元信息 -->
    <div
      v-if="account.gateway_only"
      class="flex justify-between text-[11px] text-[var(--text-muted)]"
    >
      <span>无独立令牌</span>
      <span>不参与签到</span>
    </div>
    <div v-else class="flex flex-wrap justify-between gap-1.5 text-[11px] text-[var(--text-muted)]">
      <span class="inline-flex items-center gap-1">
        <Flame class="w-3.5 h-3.5" />连签 {{ account.checkin_streak || 0 }} 天
      </span>
      <span class="inline-flex items-center gap-1">
        <Clock class="w-3.5 h-3.5" />{{
          account.last_checkin_at ? account.last_checkin_at.slice(5, 16) : '从未签到'
        }}
      </span>
      <span v-if="expireInfo" class="inline-flex items-center gap-1" :class="expireInfo.tone">
        <Flame v-if="expireInfo.expired" class="w-3.5 h-3.5" />
        <Hourglass v-else class="w-3.5 h-3.5" />
        {{ expireInfo.text }}
      </span>
    </div>

    <!-- 刷新状态（升级批1：防重放/待核实/退避） -->
    <div v-if="refreshFlags.length" class="flex flex-wrap gap-1.5">
      <span
        v-for="f in refreshFlags"
        :key="f.key"
        class="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg border text-[11px]"
        :class="f.cls"
      >
        {{ f.text }}
        <button
          v-if="f.canClear && account.id != null"
          type="button"
          class="ml-0.5 underline decoration-dotted hover:text-[var(--text-primary)] cursor-pointer"
          @click="emit('resolve', account, f.key === 'risk' ? 'risk' : 'pending')"
        >
          解除
        </button>
      </span>
    </div>

    <!-- 成长任务分级标注（升级批2：定时只跑幂等领奖，点亮类手动确认） -->
    <div class="text-[11px] text-[var(--text-muted)]">
      成长分级：定时仅幂等领奖 · 点亮类待手动
    </div>

    <!-- 操作栏 -->
    <div class="flex items-center justify-between gap-1.5 flex-wrap pt-2.5 border-t border-[var(--border-subtle)]">
      <div class="flex gap-1.5 flex-wrap">
        <button
          v-if="needsReauth"
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] border cursor-pointer transition-colors bg-amber-400/15 text-amber-300 border-amber-400/35 hover:bg-amber-400/25"
          @click="emit('reauth', account)"
        >
          <RefreshCw class="w-3 h-3" />重新授权
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] border cursor-pointer transition-colors disabled:opacity-50"
          :class="
            isPinned
              ? 'bg-indigo-500/18 text-indigo-300 border-indigo-500/35'
              : 'bg-[var(--bg-card)] text-[var(--text-secondary)] border-[var(--border-subtle)] hover:border-indigo-500/40 hover:text-[var(--text-primary)]'
          "
          :disabled="isBusy('pin')"
          @click="emit('pin', account.name)"
        >
          <Pin class="w-3 h-3" />{{ isPinned ? '当前使用' : '设为当前' }}
        </button>

        <template v-if="!account.gateway_only && account.id != null">
          <button
            type="button"
            class="px-2.5 py-1 rounded-lg text-[11px] border border-[var(--border-subtle)] bg-[var(--bg-card)] text-[var(--text-secondary)] hover:border-indigo-500/40 hover:text-[var(--text-primary)] cursor-pointer disabled:opacity-50"
            :disabled="isBusy('checkin')"
            @click="emit('checkin', account.id)"
          >
            {{ isBusy('checkin') ? '签到中…' : '签到' }}
          </button>
          <button
            type="button"
            class="px-2.5 py-1 rounded-lg text-[11px] border border-[var(--border-subtle)] bg-[var(--bg-card)] text-[var(--text-secondary)] hover:border-indigo-500/40 hover:text-[var(--text-primary)] cursor-pointer disabled:opacity-50"
            :disabled="isBusy('quota')"
            @click="emit('refreshQuota', account.id)"
          >
            {{ isBusy('quota') ? '刷新中…' : '余额' }}
          </button>
          <button
            type="button"
            class="px-2.5 py-1 rounded-lg text-[11px] border border-[var(--border-subtle)] bg-[var(--bg-card)] text-[var(--text-secondary)] hover:border-indigo-500/40 hover:text-[var(--text-primary)] cursor-pointer disabled:opacity-50"
            :disabled="isBusy('validate')"
            @click="emit('validate', account.id)"
          >
            {{ isBusy('validate') ? '验证中…' : '验证' }}
          </button>
          <button
            type="button"
            class="px-2.5 py-1 rounded-lg text-[11px] border border-[var(--border-subtle)] bg-[var(--bg-card)] text-[var(--text-secondary)] hover:border-indigo-500/40 hover:text-[var(--text-primary)] cursor-pointer disabled:opacity-50"
            :disabled="isBusy('growth')"
            title="手动执行成长点亮类任务（接单/补登/盲盒/开 Buddy/派出）"
            @click="emit('growthManual', account.id)"
          >
            {{ isBusy('growth') ? '执行中…' : '手动成长' }}
          </button>
        </template>
      </div>

      <div class="flex gap-1.5">
        <button
          v-if="!account.gateway_only"
          type="button"
          class="px-2.5 py-1 rounded-lg text-[11px] border border-[var(--border-subtle)] bg-[var(--bg-card)] cursor-pointer disabled:opacity-50"
          :class="account.status === 'active' ? 'text-[var(--red)]' : 'text-indigo-300'"
          :disabled="isBusy('toggle')"
          @click="emit('toggleStatus', account)"
        >
          {{ account.status === 'active' ? '停用' : '启用' }}
        </button>
        <button
          type="button"
          class="px-2.5 py-1 rounded-lg text-[11px] border border-[var(--border-subtle)] bg-[var(--bg-card)] text-[var(--red)] hover:border-rose-500/40 cursor-pointer"
          @click="emit('remove', account)"
        >
          删除
        </button>
      </div>
    </div>
  </div>
</template>
