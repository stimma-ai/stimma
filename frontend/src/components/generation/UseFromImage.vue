<template>
  <!-- Use from an image: what one image drew, a line per part, hung from the image. Using a
       line adds what it drew to that part's picks (a person's age, gender and descent can each
       be used on their own); dropping removes a bad variant from its pool with inline + toast
       Undo. The image keeps no state. A part the prompt no longer has reads quietly as not in
       it now. -->
  <Teleport to="body">
    <div v-if="open" class="fixed inset-0 z-menu" @click="emit('close')">
      <div
        ref="menuRef"
        role="menu"
        aria-label="Use in your prompt"
        data-use-list
        data-escape-layer
        tabindex="-1"
        class="fixed z-menu outline-none w-[340px] max-w-[calc(100vw-16px)] max-h-[min(28rem,calc(100dvh-16px))] bg-surface border border-edge-subtle rounded-lg shadow-lg p-1 flex flex-col gap-px overflow-y-auto overscroll-contain"
        :style="menuStyle"
        @click.stop
      >
        <div class="shrink-0 flex items-center gap-1.5 px-2 pt-1 pb-1 text-[11px] text-content-tertiary"><FluentIcon class="w-3.5 h-3.5" />Use in your prompt</div>
        <template v-for="p in parts" :key="p.key">
          <div v-if="!p.here" class="flex items-baseline gap-2 px-2 py-1.5 text-xs coarse:text-[13px] text-content-muted" :data-use-gone="p.key">
            <span class="w-20 shrink-0 break-words">{{ p.label }}</span>
            <span class="flex-1 min-w-0">Not in your prompt now</span>
          </div>
          <template v-else>
            <div
              class="group/use flex items-stretch rounded-md transition-opacity"
              :class="isDropped(p) ? 'opacity-70' : 'hover:bg-overlay-subtle'"
              :data-use-row="p.key"
              :data-dropped="isDropped(p) ? '' : undefined"
            >
              <button
                type="button"
                role="menuitem"
                :disabled="isDropped(p)"
                class="flex-1 min-w-0 flex items-start gap-2 px-2 py-1.5 coarse:py-2.5 rounded-md text-left text-xs coarse:text-[13px] outline-none focus-visible:ring-1 focus-visible:ring-selection/60 disabled:cursor-default"
                :data-use-part="p.key"
                @click="use(p)"
              >
                <span class="w-20 shrink-0 break-words text-content-tertiary">{{ p.label }}</span>
                <span
                  class="flex-1 min-w-0 leading-snug break-words"
                  :class="isDropped(p) ? 'line-through text-content-muted' : 'text-content'"
                ><span v-for="(x, k) in pieces(p)" :key="k" :class="!isDropped(p) && x.kept ? 'text-content-muted' : ''">{{ x.t }}</span></span>
                <span
                  v-if="!isDropped(p)"
                  class="shrink-0 text-[11px] text-selection opacity-0 group-hover/use:opacity-100 group-focus-within/use:opacity-100 coarse:opacity-100 transition-opacity"
                >Use</span>
              </button>
              <button
                v-if="!p.isList && !isDropped(p)"
                type="button"
                :disabled="busyDrop === p.key"
                class="shrink-0 px-2 coarse:min-w-11 flex items-center justify-center rounded-md text-content-muted hover:text-red-400 opacity-0 group-hover/use:opacity-100 focus-visible:opacity-100 coarse:opacity-100 disabled:pointer-events-none outline-none focus-visible:ring-1 focus-visible:ring-selection/60 transition-opacity"
                :aria-label="`Drop “${p.text}”`"
                title="Drop option"
                :data-drop-part="p.key"
                @click.stop="drop(p)"
              >
                <TrashIcon class="w-3.5 h-3.5" />
              </button>
              <button
                v-else-if="isDropped(p)"
                type="button"
                :disabled="busyDrop === p.key"
                class="shrink-0 self-center mr-1.5 px-2 py-0.5 coarse:py-1.5 coarse:min-w-11 rounded-md text-[11px] font-medium text-selection bg-selection/10 hover:bg-selection/20 disabled:opacity-50 outline-none focus-visible:ring-1 focus-visible:ring-selection/60 transition-colors"
                :data-undo-drop="p.key"
                @click.stop="undoDrop(p)"
              >Undo</button>
            </div>
            <!-- A person's broad strokes, each its own use. -->
            <div v-if="p.person && !isDropped(p)" class="flex flex-wrap items-baseline gap-x-1 pl-[6rem] pr-2 pb-1.5 text-[11px] coarse:text-xs" :data-use-facets="p.key">
              <span class="text-content-muted">or use {{ p.person.pronoun }}:</span>
              <template v-for="(f, i) in p.person.facets" :key="f.id">
                <span v-if="i" class="text-content-muted" aria-hidden="true">·</span>
                <button
                  type="button"
                  role="menuitem"
                  class="px-0.5 coarse:py-1.5 rounded text-content-secondary hover:text-selection outline-none focus-visible:ring-1 focus-visible:ring-selection/60"
                  :data-use-facet="f.id"
                  @click="use(p, f)"
                >{{ f.says }}</button>
              </template>
            </div>
          </template>
        </template>
      </div>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { TrashIcon } from '@heroicons/vue/24/outline'
import FluentIcon from '../icons/FluentIcon.vue'
import { useAnchoredMenuPosition } from '../../composables/useContextMenuPosition'
import { addToast } from '../../composables/useToasts'
import { flashSlot } from '../../composables/slotFlash'
import { cap, keptPieces, restoreVariant } from '../../utils/programChoices'
import { imageParts, undoUse, usedState, type Facet, type ImagePart } from '../../utils/fromImage'
import type { ChoiceState } from '../../utils/programWire'
import type { PromptProgram } from '../../composables/usePromptProgram'

/** `open`: one image's run record and where the list hangs from. */
const props = defineProps<{ open: { run: any; anchor: DOMRect } | null; program: PromptProgram }>()
const emit = defineEmits<{ (e: 'close'): void }>()

const menuRef = ref<HTMLElement | null>(null)
const anchorRect = computed(() => props.open?.anchor ?? null)
const visible = computed(() => !!props.open)
const { menuStyle } = useAnchoredMenuPosition(menuRef, anchorRect, visible, { gap: 6 })

const parts = computed(() => props.open ? imageParts(props.open.run, {
  slots: props.program.slots.value,
  choices: props.program.choices.value,
  states: props.program.states.value,
  pools: props.program.pools.value,
}) : [])

// Tracks dropped rows while this menu is open, storing their prior ChoiceState so Undo restores pins too.
type Drop = { before: ChoiceState | null; removedFromPool: boolean }
const dropped = ref<Record<string, Drop>>({})
const busyDrop = ref<string | null>(null)
const isDropped = (p: ImagePart) => Object.prototype.hasOwnProperty.call(dropped.value, p.key)

watch(() => props.open, () => {
  dropped.value = {}
  busyDrop.value = null
})

// The words the draw kept from the part, quieter (display only).
function pieces(p: ImagePart) {
  return p.words ? keptPieces(p.text, p.words, props.program.poolOf(p.key)?.keep) : [{ t: p.text }]
}

function use(p: ImagePart, facet?: Facet) {
  if (isDropped(p)) return
  const program = props.program
  const before = program.states.value[p.key] ?? null
  const next = usedState(p, program.states.value, program.poolOf(p.key), facet)
  if (next === undefined) return
  program.setState(p.key, next)
  flashSlot(p.key)
  const name = cap(program.slotById.value[p.key]?.words || p.label)
  addToast(`${name}: added ${facet ? facet.says : p.text}`, 'success', 6000, {
    label: 'Undo',
    // Takes back only what this use added; later edits and uses stay.
    onClick: () => { program.setState(p.key, undoUse(p, program.states.value, before, facet)); flashSlot(p.key) },
  })
}

async function drop(p: ImagePart) {
  if (busyDrop.value || isDropped(p) || p.isList) return
  const program = props.program
  const before = program.states.value[p.key] ?? null
  busyDrop.value = p.key
  try {
    const removedFromPool = await program.removeVariant(p.key, p.text, p.pool)
    if (typeof removedFromPool !== 'boolean') return
    const saved = { before, removedFromPool }
    dropped.value = { ...dropped.value, [p.key]: saved }
    flashSlot(p.key)
    const name = cap(program.slotById.value[p.key]?.words || p.label)
    addToast(`${name}: dropped ${p.text}`, 'info', 6000, {
      label: 'Undo',
      onClick: () => { void undoDrop(p, saved) },
    })
  } catch {
    addToast('Couldn’t drop that option.', 'error')
  } finally {
    busyDrop.value = null
  }
}

async function undoDrop(p: ImagePart, saved = dropped.value[p.key]) {
  if (busyDrop.value || !saved) return
  const program = props.program
  const { before, removedFromPool } = saved
  busyDrop.value = p.key
  try {
    if (removedFromPool) await program.unremoveVariant(p.key, p.text, p.pool)
    if (Object.prototype.hasOwnProperty.call(dropped.value, p.key)) {
      const next = { ...dropped.value }
      delete next[p.key]
      dropped.value = next
    }
    if (before?.add?.includes(p.text) || before?.values?.includes(p.text)) {
      program.setState(p.key, restoreVariant(program.states.value[p.key], before, p.text))
    }
    flashSlot(p.key)
  } catch {
    addToast('Couldn’t restore that option.', 'error')
  } finally {
    busyDrop.value = null
  }
}

// Teleported to the end of the page: focus moves in when it opens, and Escape closes it
// before anything under it (the Generation details dialog).
let returnTo: HTMLElement | null = null
function onKey(e: KeyboardEvent) {
  if (e.key !== 'Escape') return
  e.preventDefault()
  e.stopPropagation()
  emit('close')
}
watch(visible, (v) => {
  if (v) {
    returnTo = document.activeElement instanceof HTMLElement ? document.activeElement : null
    window.addEventListener('keydown', onKey, true)
    void nextTick(() => menuRef.value?.focus({ preventScroll: true }))
  } else {
    window.removeEventListener('keydown', onKey, true)
    const to = returnTo
    returnTo = null
    if (to?.isConnected) to.focus()
  }
})
onUnmounted(() => window.removeEventListener('keydown', onKey, true))
</script>
