<script setup lang="ts">
// One plan (Claude, ChatGPT, Antigravity) in the setup flow. The tile is the
// button: clicking it starts connecting, and its steps open under the row of
// tiles. Connected reads at a glance: green edge, a check, account and plan.
import { computed } from 'vue'
import type { PlanKind, PlanStatus } from '../../composables/useAIConnections'
import Spinner from '../ui/Spinner.vue'
import { sanitizeSvg } from '../../utils/sanitizeHtml'
import { MODEL_VENDORS } from '../../utils/modelVendors'
import { GOOGLE_GEMINI_SVG } from '../../utils/modelVendorSvgs'
import { MODEL_MARK_SVGS } from '../tools/modelMarks'
import { PLAN_VENDORS, programFound } from '../settings/connections/planVendors'

const props = defineProps<{
  kind: PlanKind
  status?: PlanStatus
  /** Its steps are open below. */
  active?: boolean
  /** Another tile's steps are open. */
  dim?: boolean
  /** Just connected. */
  flash?: boolean
}>()
defineEmits<{ pick: [] }>()

const vendor = computed(() => PLAN_VENDORS[props.kind])

// Each plan's mark in its brand color, as the app draws these marks elsewhere.
const MARKS: Record<PlanKind, { svg: string; color: string }> = {
  claude: { svg: MODEL_VENDORS.anthropic.svg, color: '#D97757' },
  chatgpt: { svg: MODEL_MARK_SVGS.openai, color: '' },
  antigravity: { svg: GOOGLE_GEMINI_SVG, color: '#8ab4f8' },
}
const mark = computed(() => ({ html: sanitizeSvg(MARKS[props.kind].svg), color: MARKS[props.kind].color }))
const connected = computed(() => props.status?.state === 'connected')
</script>

<template>
  <button
    type="button"
    :data-testid="`plan-tile-${kind}`"
    :aria-pressed="active"
    class="relative flex min-w-0 flex-col items-center rounded-lg border px-3 pb-4 pt-5 text-center transition-all duration-200 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 compact:px-2 compact:pb-3 compact:pt-4"
    :class="[
      connected ? 'border-green-500/60 bg-green-500/[0.07]'
      : active ? 'border-accent/70 bg-surface-raised'
      : 'border-edge bg-surface-raised/50 hover:border-edge-strong hover:bg-surface-raised',
      dim ? 'opacity-45' : '',
      flash ? 'animate-[plan-tile-pop_.6s_ease-out]' : '',
    ]"
    @click="$emit('pick')"
  >
    <span v-if="connected" class="absolute right-2.5 top-2.5 flex h-5 w-5 items-center justify-center rounded-full bg-green-500 text-white compact:right-1.5 compact:top-1.5">
      <svg class="h-3 w-3" fill="none" viewBox="0 0 24 24" stroke-width="3.2" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="m5 13 4 4L19 7" /></svg>
    </span>

    <span
      class="flex h-12 w-12 shrink-0 items-center justify-center rounded-lg bg-overlay-subtle text-content compact:h-10 compact:w-10 [&_svg]:h-6 [&_svg]:w-6 compact:[&_svg]:h-5 compact:[&_svg]:w-5"
      :style="mark.color ? { color: mark.color } : {}"
      aria-hidden="true"
      v-html="mark.html"
    />
    <span class="mt-3 text-[15px] font-semibold leading-none text-content">{{ vendor.name }}</span>

    <template v-if="connected && status">
      <span v-if="status.account" class="mt-2 w-full truncate text-[11.5px] leading-tight text-content-secondary">{{ status.account }}</span>
      <span v-if="status.limit" class="mt-1 text-[11.5px] font-medium leading-tight text-amber-400">Limit reached</span>
      <span v-else class="mt-1 w-full truncate text-[11.5px] font-medium leading-tight text-green-400">{{ status.plan ? `Connected · ${status.plan}` : 'Connected' }}</span>
    </template>
    <span v-else-if="active" class="mt-2 flex items-center gap-1.5 text-[11.5px] text-content-secondary"><Spinner size="sm" />Connecting</span>
    <span v-else-if="programFound(status)" class="mt-2 text-[11.5px] leading-tight text-content-secondary">On this computer</span>
    <span v-else class="mt-2 text-[11.5px] leading-tight text-content-tertiary">{{ vendor.tiers }}</span>
  </button>
</template>

<style>
@keyframes plan-tile-pop { 0% { transform: scale(.96) } 45% { transform: scale(1.035) } 100% { transform: scale(1) } }
</style>
