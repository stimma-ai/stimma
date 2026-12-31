<template>
  <div ref="row" class="relative flex min-w-0 items-center gap-x-5 compact:gap-x-1.5 compact:overflow-x-auto compact:[scrollbar-width:none]" data-testid="grid-toggles" @keydown.esc="closeMenu">
    <div v-for="g in groups" :key="g.key" class="flex flex-none items-center gap-1" role="group" :aria-label="g.name">
      <template v-if="!folded.has(g.key)">
        <span class="mr-1 text-xs text-content-tertiary">{{ g.name }}</span>
        <button
          v-for="v in g.values"
          :key="v"
          type="button"
          class="h-7 select-none whitespace-nowrap rounded-md px-2 text-xs font-medium tabular-nums transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
          :class="isOn(g, v) ? 'bg-overlay-medium text-content hover:bg-overlay-light' : 'text-content-muted hover:bg-overlay-subtle hover:text-content-secondary'"
          :aria-pressed="isOn(g, v)"
          :title="`Double-click to show only ${v}`"
          @click="toggle(g, v)"
          @dblclick="only(g, v)"
        >{{ v }}</button>
      </template>
      <div v-else class="relative min-w-0" data-grid-menu>
        <button
          type="button"
          class="flex h-7 min-w-0 max-w-full items-center gap-1.5 rounded-md px-2.5 text-xs transition-colors hover:bg-overlay-light compact:h-11 compact:px-3 compact:text-[13px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
          :class="summary(g) ? 'bg-overlay-medium' : 'bg-overlay-subtle'"
          :aria-expanded="menuKey === g.key"
          @click="menuKey = menuKey === g.key ? null : g.key"
        >
          <span class="flex-none" :class="summary(g) ? 'text-content-tertiary' : 'text-content-secondary'">{{ g.name }}</span>
          <span v-if="summary(g)" class="max-w-40 truncate font-medium tabular-nums text-content">{{ summary(g) }}</span>
          <Caret :open="menuKey === g.key" class="text-content-tertiary" />
        </button>
        <div v-if="menuKey === g.key && !isCompact" class="absolute left-0 top-full z-menu mt-1 max-h-80 min-w-[200px] max-w-xs overflow-y-auto rounded-lg border border-edge-subtle bg-surface py-1 shadow-lg custom-scrollbar">
          <div v-for="v in g.values" :key="v" class="group flex items-center hover:bg-overlay-subtle">
            <button type="button" role="menuitemcheckbox" :aria-checked="isOn(g, v)" class="flex min-w-0 flex-1 items-center gap-2 px-3 py-1.5 text-left text-xs tabular-nums" :class="isOn(g, v) ? 'text-content' : 'text-content-muted'" @click="toggle(g, v)" @dblclick="only(g, v)">
              <CheckIcon class="h-icon-inline w-icon-inline flex-none" :class="isOn(g, v) ? '' : 'invisible'" /><span class="truncate" :title="v">{{ v }}</span>
            </button>
            <button type="button" class="px-3 py-1.5 text-[11px] text-content-tertiary opacity-0 hover:text-content focus-visible:opacity-100 group-hover:opacity-100" @click="only(g, v)">Only</button>
          </div>
        </div>
      </div>
    </div>
    <button v-if="anyOff" type="button" class="ml-auto h-7 flex-none whitespace-nowrap rounded-md px-2 text-xs text-content-secondary transition-colors hover:bg-overlay-subtle hover:text-content compact:h-11" @click="$emit('update:off', {})">Show all</button>

    <!-- Natural widths, to decide what folds. -->
    <div ref="ruler" aria-hidden="true" class="pointer-events-none invisible absolute left-0 top-0 h-0 overflow-hidden whitespace-nowrap">
      <template v-for="g in groups" :key="g.key">
        <div data-kind="open" :data-key="g.key" class="inline-flex gap-1"><span class="mr-1 text-xs">{{ g.name }}</span><span v-for="v in g.values" :key="v" class="px-2 text-xs font-medium tabular-nums">{{ v }}</span></div>
        <div data-kind="closed" :data-key="g.key" class="inline-flex gap-1.5 px-2.5 text-xs"><span>{{ g.name }}</span><span class="font-medium">{{ g.values.length }} of {{ g.values.length }}</span><span class="w-3.5" /></div>
      </template>
    </div>

    <Sheet v-if="isCompact" :show="!!menuGroup" :title="menuGroup?.name || ''" @close="menuKey = null">
      <template v-if="menuGroup">
        <div v-for="v in menuGroup.values" :key="v" class="flex items-center">
          <button type="button" role="menuitemcheckbox" :aria-checked="isOn(menuGroup, v)" class="flex h-12 min-w-0 flex-1 items-center gap-3 px-4 text-left text-[15px] tabular-nums" :class="isOn(menuGroup, v) ? 'text-content' : 'text-content-muted'" @click="toggle(menuGroup, v)">
            <CheckIcon class="h-icon-canvas w-icon-canvas flex-none" :class="isOn(menuGroup, v) ? '' : 'invisible'" /><span class="truncate">{{ v }}</span>
          </button>
          <button type="button" class="h-12 px-4 text-[13px] text-content-secondary" @click="only(menuGroup, v)">Only</button>
        </div>
      </template>
    </Sheet>
  </div>
</template>

<script setup lang="ts">
// The toggles over a grid. A group that fits is a row of chips; when the row
// runs out of width the longest group folds into a menu first. Phones fold all.
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { CheckIcon } from '@heroicons/vue/24/outline'
import Caret from '../ui/Caret.vue'
import Sheet from '../ui/Sheet.vue'
import { useViewport } from '../../composables/useViewport'
import type { OffValues, ToggleGroup } from '../../utils/gridToggles'

const props = defineProps<{ groups: ToggleGroup[]; off: OffValues }>()
const emit = defineEmits<{ 'update:off': [off: OffValues] }>()
const { isCompact } = useViewport()

const isOn = (g: ToggleGroup, v: string) => !props.off[g.key]?.includes(v)
const onCount = (g: ToggleGroup) => g.values.filter(v => isOn(g, v)).length
const anyOff = computed(() => props.groups.some(g => onCount(g) < g.values.length))
const set = (g: ToggleGroup, values: string[]) => emit('update:off', { ...props.off, [g.key]: values })

function toggle(g: ToggleGroup, v: string) {
  const off = props.off[g.key] || []
  set(g, off.includes(v) ? off.filter(x => x !== v) : [...off, v])
}
function only(g: ToggleGroup, v: string) {
  set(g, g.values.filter(x => x !== v))
}
function summary(g: ToggleGroup) {
  const n = onCount(g)
  if (n === g.values.length) return ''
  if (n === 0) return 'None'
  if (n === 1) return g.values.find(v => isOn(g, v))
  return `${n} of ${g.values.length}`
}

const row = ref<HTMLElement | null>(null)
const ruler = ref<HTMLElement | null>(null)
const folded = ref(new Set<string>())
function fit() {
  if (isCompact.value) { folded.value = new Set(props.groups.map(g => g.key)); return }
  if (!row.value || !ruler.value) return
  const open: Record<string, number> = {}
  const closed: Record<string, number> = {}
  for (const el of ruler.value.children as HTMLCollectionOf<HTMLElement>) {
    (el.dataset.kind === 'open' ? open : closed)[el.dataset.key!] = el.offsetWidth
  }
  const room = row.value.clientWidth - 24 - 72 // side padding, Show all
  const next = new Set<string>()
  const total = () => props.groups.reduce((sum, g) => sum + (next.has(g.key) ? closed[g.key] : open[g.key]) + 20, 0)
  while (total() > room && next.size < props.groups.length) {
    next.add(props.groups.filter(g => !next.has(g.key)).sort((a, b) => open[b.key] - open[a.key])[0].key)
  }
  folded.value = next
}
let observer: ResizeObserver | undefined
onMounted(() => {
  observer = new ResizeObserver(fit)
  observer.observe(row.value!)
  fit()
})
watch(() => props.groups, () => nextTick(fit))
watch(isCompact, fit)

const menuKey = ref<string | null>(null)
const menuGroup = computed(() => props.groups.find(g => g.key === menuKey.value))
function closeMenu(event: KeyboardEvent) {
  if (!menuKey.value) return
  event.stopPropagation()
  menuKey.value = null
}
function outside(event: PointerEvent) {
  if (!(event.target as Element).closest?.('[data-grid-menu]')) menuKey.value = null
}
watch(menuKey, key => {
  document.removeEventListener('pointerdown', outside, true)
  if (key && !isCompact.value) document.addEventListener('pointerdown', outside, true)
})
onBeforeUnmount(() => {
  observer?.disconnect()
  document.removeEventListener('pointerdown', outside, true)
})
</script>
