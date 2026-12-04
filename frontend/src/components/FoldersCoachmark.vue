<template>
  <template v-if="visible">
    <Coachmark
      v-if="!isCompact && anchorEl"
      :target="anchorEl"
      :width="300"
      :content-key="`${phase}${added.length}`"
      data-testid="folders-coachmark"
      @lost="anchorEl = null"
    >
      <FoldersCoachmarkBody />
    </Coachmark>
    <Teleport v-else-if="isCompact" to="body">
      <div class="fixed inset-x-4 bottom-[calc(1rem+var(--safe-bottom))] z-top rounded-lg border border-edge bg-surface-raised px-4 pb-3 pt-3.5 shadow-[0_12px_32px_rgba(0,0,0,0.55),0_2px_8px_rgba(0,0,0,0.4)]" data-testid="folders-coachmark">
        <FoldersCoachmarkBody />
      </div>
    </Teleport>
  </template>
</template>

<script setup>
/**
 * The coach mark right after setup: on Assets, an offer to add the folders
 * where the person keeps images and past generations. Add folders opens the
 * folder picker straight away; each folder chosen is listed as being added.
 * Stimma scans it in the background, so there are no counts or progress:
 * it only knows what's in a folder once it has looked. Shown once.
 *
 * Wide screens point at Assets in the sidebar; on a phone, where the sidebar
 * is a drawer, the same card sits at the bottom of the screen.
 */
import { computed, defineComponent, h, onBeforeUnmount, ref, watch } from 'vue'
import { FolderIcon } from '@heroicons/vue/24/outline'
import Coachmark from './ui/Coachmark.vue'
import Button from './ui/Button.vue'
import { useReadiness } from '../composables/useReadiness'
import { useViewport } from '../composables/useViewport'
import { useFoldersCoachmark, markFoldersCoachmarkSeen } from '../composables/useFoldersCoachmark'
import { addLibraryFolder, chooseFolder } from '../composables/useLibraryFolders'
import { desktop } from '../desktop'

const SETTLE_DELAY_MS = 1000

const { due } = useFoldersCoachmark()
const { shouldShowPanel } = useReadiness()
const { isCompact } = useViewport()

const phase = ref('ask') // ask | picking | added
const added = ref([])
const error = ref('')
const settled = ref(false)
const closed = ref(false)
const anchorEl = ref(null)
let settleTimer = null

const ready = computed(() => due.value && !shouldShowPanel.value && !['ios', 'android'].includes(desktop.kind))
const visible = computed(() => settled.value && !closed.value && phase.value !== 'picking')

watch(ready, (ok) => {
  clearTimeout(settleTimer)
  if (!ok) { settled.value = false; return }
  settleTimer = setTimeout(() => {
    anchorEl.value = document.querySelector('[data-tour="assets"]')
    settled.value = true
  }, SETTLE_DELAY_MS)
}, { immediate: true })

onBeforeUnmount(() => clearTimeout(settleTimer))

async function addFolders() {
  error.value = ''
  const before = phase.value
  // The picker is a dialog of its own; the bubble steps aside while it's open.
  phase.value = 'picking'
  let path = null
  try {
    path = await chooseFolder()
  } catch {
    path = null
  }
  if (!path) {
    phase.value = before
    return
  }
  try {
    await addLibraryFolder(path)
    if (!added.value.includes(path)) added.value = [...added.value, path]
    phase.value = 'added'
  } catch (err) {
    error.value = err?.response?.data?.detail || 'Could not add that folder.'
    phase.value = before
  }
}

function close() {
  closed.value = true
  markFoldersCoachmarkSeen()
}

const linkClass = 'rounded-md px-2 py-1 text-xs text-content-tertiary transition-colors duration-150 hover:bg-overlay-subtle hover:text-content'

const FoldersCoachmarkBody = defineComponent({
  setup() {
    return () => phase.value === 'added'
      ? h('div', { 'data-testid': 'folders-coachmark-added' }, [
          h('div', { class: 'mb-1 text-[13px] font-semibold text-content' }, 'Adding your images'),
          ...added.value.map(path => h('div', { class: 'flex items-center gap-2 py-1 font-mono text-[11.5px] text-content-secondary', title: path }, [
            h(FolderIcon, { class: 'h-4 w-4 shrink-0 text-content-tertiary' }),
            h('span', { class: 'min-w-0 truncate' }, path),
          ])),
          h('div', { class: 'mt-1.5 text-[12px] leading-relaxed text-content-tertiary' }, 'They\'ll show up in Assets as Stimma finds them. You can keep working.'),
          error.value ? h('p', { class: 'mt-2 text-xs text-red-400' }, error.value) : null,
          h('div', { class: 'mt-3 flex items-center justify-end gap-1.5' }, [
            h('button', { type: 'button', class: linkClass, onClick: addFolders }, 'Add another folder'),
            h(Button, { size: 'sm', onClick: close }, () => 'Done'),
          ]),
        ])
      : h('div', { 'data-testid': 'folders-coachmark-ask' }, [
          h('div', { class: 'mb-1 text-[13px] font-semibold text-content' }, 'Bring in your images'),
          h('div', { class: 'mb-3 text-[12.5px] leading-relaxed text-content-secondary' }, 'Add the folders where you keep your images and past generations. Your files stay where they are.'),
          error.value ? h('p', { class: 'mb-2 text-xs text-red-400' }, error.value) : null,
          h('div', { class: 'flex items-center justify-end gap-1.5' }, [
            h('button', { type: 'button', class: linkClass, onClick: close }, 'Not now'),
            h(Button, { size: 'sm', onClick: addFolders }, () => 'Add folders'),
          ]),
        ])
  },
})
</script>
