<script setup lang="ts">
import { ExternalLink, KeyRound, X } from 'lucide-vue-next'

const props = defineProps<{
  open: boolean
  accountName: string
  running: boolean
  authUrl: string
  statusText: string
}>()

const emit = defineEmits<{
  cancel: []
  close: []
}>()
</script>

<template>
  <Teleport to="body">
    <div
      v-if="props.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-xs p-4"
      @click.self="emit('close')"
    >
      <div
        class="w-full max-w-md rounded-2xl border border-[var(--border-strong)] bg-[var(--bg-card)] p-5 shadow-2xl"
      >
        <div class="flex items-start justify-between gap-3">
          <div class="flex items-center gap-2 min-w-0">
            <KeyRound class="w-4 h-4 text-amber-400 shrink-0" />
            <h3 class="text-sm font-semibold truncate">重新授权 · {{ props.accountName }}</h3>
          </div>
          <button
            type="button"
            class="p-1 rounded-lg text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
            aria-label="关闭"
            @click="emit('close')"
          >
            <X class="w-4 h-4" />
          </button>
        </div>
        <p class="mt-2 text-[11px] leading-relaxed text-[var(--text-muted)]">
          用<b class="text-[var(--text-secondary)]">同一个账号</b>在官方页面完成一次登录（国内版微信扫码）。
          授权成功后会自动刷新该账号令牌、清空过期标记并恢复为「正常」，名称与优先级保持不变。
        </p>

        <div
          v-if="props.authUrl"
          class="mt-3 rounded-xl bg-[var(--bg-elevated)] border border-[var(--border-subtle)] px-3 py-2.5 text-[11px] leading-relaxed break-all"
        >
          <a
            :href="props.authUrl"
            target="_blank"
            rel="noopener"
            class="inline-flex items-start gap-1.5 text-indigo-400 underline decoration-indigo-400/40"
          >
            <ExternalLink class="w-3.5 h-3.5 shrink-0 mt-0.5" />
            <span>打开官方授权页（未自动弹出时点此，10 分钟内有效）</span>
          </a>
        </div>

        <div
          v-if="props.statusText"
          class="mt-3 rounded-xl bg-[var(--bg-elevated)] border border-[var(--border-subtle)] px-3 py-2.5 text-xs leading-relaxed text-[var(--text-secondary)]"
        >
          {{ props.statusText }}
        </div>

        <div class="mt-4 flex justify-end gap-2">
          <button
            v-if="props.running"
            type="button"
            class="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-3.5 py-2 text-xs text-[var(--text-secondary)] cursor-pointer"
            @click="emit('cancel')"
          >
            取消授权
          </button>
          <button
            v-else
            type="button"
            class="rounded-xl bg-indigo-600 px-3.5 py-2 text-xs font-medium text-white hover:bg-indigo-500 cursor-pointer"
            @click="emit('close')"
          >
            关闭
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
