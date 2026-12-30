<template>
  <div data-testid="tool-list">
    <!-- Filter box. A drilled-in list on a phone gives its room to the rows. -->
    <div v-if="!(isCoarsePointer && drilled)" class="px-2.5 py-2 border-b border-edge-subtle">
      <div class="relative">
        <MagnifyingGlassIcon class="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 text-content-muted" :stroke-width="2" />
        <input
          ref="searchInputRef"
          v-model="searchQuery"
          type="text"
          placeholder="Find a tool"
          class="w-full bg-overlay-subtle border border-edge-subtle rounded-md px-2.5 py-1.5 pl-8 text-[13px] text-content placeholder:text-content-muted focus:outline-none focus:border-edge"
          @mousedown.stop
          @click.stop
          @keydown="onSearchKey"
        />
      </div>
    </div>

    <div v-if="loading || !usageReady" class="px-3 py-2 text-xs text-content-tertiary">
      Loading tools...
    </div>
    <div v-else-if="ranked.all.length === 0" class="px-3 py-2 text-xs text-content-tertiary">
      No compatible tools
    </div>
    <template v-else>
      <!-- Where a drilled-in list came from, and the way back -->
      <button v-if="drilled && !searching" type="button" :class="[rowClass, 'border-b border-edge-subtle']" @click="back">
        <ChevronLeftIcon class="w-3 h-3 flex-shrink-0 text-content-muted" :stroke-width="2" />
        <svg v-if="view !== 'all'" class="w-3.5 h-3.5 flex-shrink-0 text-content-tertiary" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
          <path stroke-linecap="round" stroke-linejoin="round" :d="getTaskTypeIconPath(view)" />
        </svg>
        <span class="flex-1 font-medium text-content">{{ view === 'all' ? 'All tools' : jobLabel(view) }}</span>
      </button>

      <!-- Every job, each opening its tools -->
      <template v-if="view === 'all' && !searching">
        <button v-for="taskType in taskTypes" :key="taskType" type="button" :class="rowClass" @click="view = taskType">
          <svg class="w-3.5 h-3.5 flex-shrink-0 text-content-tertiary" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" :d="getTaskTypeIconPath(taskType)" />
          </svg>
          <span class="flex-1 text-content">{{ jobLabel(taskType) }}</span>
          <span class="text-[11.5px] text-content-muted font-mono tabular-nums">{{ byTask[taskType].length }}</span>
          <ChevronRightIcon class="w-3 h-3 flex-shrink-0 text-content-muted" :stroke-width="2" />
        </button>
      </template>

      <template v-else>
        <div v-if="rows.length === 0" class="px-3 py-2 text-xs text-content-tertiary">
          No matching tools
        </div>
        <button
          v-for="(entry, i) in rows"
          :key="entry.key"
          type="button"
          :class="[rowClass, 'group', searching && i === highlighted ? 'bg-overlay-light' : '']"
          @click="choose(entry, $event)"
        >
          <span class="w-3.5 h-3.5 flex-shrink-0" :class="isStimmaCloudTool(entry.tool) ? '' : 'text-content-tertiary'">
            <ToolIcon :tool="entry.tool" size="xs" :bare="true" :ring="false" />
          </span>
          <span class="flex-1 min-w-0 truncate">{{ entry.label }}<PlusIcon v-if="shiftHeld" class="inline-block w-3.5 h-3.5 ml-1.5 align-[-2px] text-green-400 opacity-0 group-hover:opacity-100" :stroke-width="2.5" /></span>
          <!-- Inside one job the job is known; which provider runs it isn't. -->
          <ToolProviderLabel v-if="inTask && !entry.tab" :cloud="isStimmaCloudTool(entry.tool)" :provider-name="entry.tool.provider_name" class="pl-3" />
          <span v-else class="flex-shrink-0 max-w-[45%] truncate pl-3 text-[11.5px] text-content-muted">{{ entry.detail }}</span>
        </button>
        <template v-if="!drilled && !searching && hasMore">
          <div class="border-t border-edge-subtle my-1"></div>
          <button type="button" :class="rowClass" @click="openAll">
            <Squares2X2Icon class="w-3.5 h-3.5 flex-shrink-0 text-content-tertiary" :stroke-width="2" />
            <span class="flex-1 text-content">All tools</span>
            <span class="text-[11.5px] text-content-muted font-mono tabular-nums">{{ toolCount }}</span>
            <ChevronRightIcon class="w-3 h-3 flex-shrink-0 text-content-muted" :stroke-width="2" />
          </button>
        </template>
      </template>
    </template>
  </div>
</template>

<script setup lang="ts">
// The tools media can be sent to: the few most likely first (utils/toolRanking),
// then all of them by job. Named tabs are their own rows.
import { ref, computed, toRef, watch, nextTick, onMounted, onUnmounted } from 'vue'
import { ChevronLeftIcon, ChevronRightIcon, MagnifyingGlassIcon, PlusIcon, Squares2X2Icon } from '@heroicons/vue/24/outline'
import { useViewport } from '../composables/useViewport'
import type { ProviderToolSummary } from '../composables/useProvidersApi'
import { loadToolUsage, useRankedTools } from '../composables/useRankedTools'
import type { WorkspaceTab } from '../composables/useWorkspaceTabs'
import ToolIcon from './tools/ToolIcon.vue'
import ToolProviderLabel from './tools/ToolProviderLabel.vue'
import { isStimmaCloudTool } from '../utils/stimmaCloud'
import { getTaskTypeIconPath, formatTaskTypeAction, formatTaskTypeLabel, TASK_TYPE_ORDER } from '../utils/taskTypeIcons'
import { searchTools, type SendTarget, type ToolEntry } from '../utils/toolRanking'

const props = withDefaults(defineProps<{
  tools: ProviderToolSummary[]
  target: SendTarget
  loading?: boolean
}>(), { loading: false })

const emit = defineEmits<{
  (e: 'select', tool: ProviderToolSummary, taskType: string, event?: MouseEvent | KeyboardEvent): void
  (e: 'select-instance', tab: WorkspaceTab, tool: ProviderToolSummary, taskType: string, event?: MouseEvent | KeyboardEvent): void
}>()

const { allowsAutofocus, isCoarsePointer } = useViewport()
const { eligible, ranked } = useRankedTools(toRef(props, 'tools'), toRef(props, 'target'))

const rowClass = 'w-full px-3.5 py-2 text-left text-[13px] text-content hover:bg-overlay-light flex items-center gap-2.5'

const searchQuery = ref('')
const searchInputRef = ref<HTMLInputElement | null>(null)
const highlighted = ref(0)
/** '' is the short list, 'all' the jobs, anything else one job's tools. */
const view = ref('')
const usageReady = ref(false)
const searching = computed(() => !!searchQuery.value.trim())
const drilled = computed(() => view.value !== '')
const inTask = computed(() => drilled.value && view.value !== 'all' && !searching.value)

const toolCount = computed(() => eligible.value.length)

const byTask = computed(() => {
  const groups: Record<string, ToolEntry[]> = {}
  for (const entry of ranked.value.all) {
    for (const taskType of entry.taskTypes) (groups[taskType] ??= []).push({ ...entry, taskType })
  }
  return groups
})
const taskTypes = computed(() => [
  ...TASK_TYPE_ORDER.filter(taskType => byTask.value[taskType]),
  ...Object.keys(byTask.value).filter(taskType => !TASK_TYPE_ORDER.includes(taskType)),
])
// A clip can be upscaled whole or as a frame: two jobs of one name say which.
const jobLabel = (taskType: string) => {
  const action = formatTaskTypeAction(taskType)
  return taskTypes.value.some(other => other !== taskType && formatTaskTypeAction(other) === action) ? formatTaskTypeLabel(taskType) : action
}
// By job there can be more to pick than the short list has: other tools, other
// jobs of the same tool, more named tabs.
const hasMore = computed(() => Object.values(byTask.value).reduce((sum, entries) => sum + entries.length, 0) > ranked.value.suggested.length)

const rows = computed(() => {
  if (searching.value) return searchTools(ranked.value.all, searchQuery.value)
  return drilled.value ? byTask.value[view.value] ?? [] : ranked.value.suggested
})
watch(searchQuery, () => { highlighted.value = 0 })

function openAll() {
  view.value = taskTypes.value.length === 1 ? taskTypes.value[0] : 'all'
}

function back() {
  view.value = view.value === 'all' || taskTypes.value.length === 1 ? '' : 'all'
}

function choose(entry: ToolEntry, event?: MouseEvent | KeyboardEvent) {
  if (entry.tab) emit('select-instance', entry.tab, entry.tool, entry.taskType, event)
  else emit('select', entry.tool, entry.taskType, event)
}

function onSearchKey(event: KeyboardEvent) {
  if (!searching.value || props.loading || !usageReady.value || !rows.value.length) return
  if (event.key === 'ArrowDown') highlighted.value = Math.min(highlighted.value + 1, rows.value.length - 1)
  else if (event.key === 'ArrowUp') highlighted.value = Math.max(highlighted.value - 1, 0)
  else if (event.key === 'Enter' && !event.isComposing) choose(rows.value[highlighted.value], event)
  else return
  event.preventDefault()
}

// While shift is held, hovered rows show a green + (shift-click adds to the
// tool's inputs instead of replacing them). Mirrors shift-drag on the sidebar.
// Reset on window blur so a stale "held" state can't stick.
const shiftHeld = ref(false)
function onShiftKey(e: KeyboardEvent) {
  if (e.key === 'Shift') shiftHeld.value = e.type === 'keydown'
}
function onWindowBlur() {
  shiftHeld.value = false
}
onMounted(() => {
  void loadToolUsage().then(() => { usageReady.value = true })
  window.addEventListener('keydown', onShiftKey)
  window.addEventListener('keyup', onShiftKey)
  window.addEventListener('blur', onWindowBlur)
})
onUnmounted(() => {
  window.removeEventListener('keydown', onShiftKey)
  window.removeEventListener('keyup', onShiftKey)
  window.removeEventListener('blur', onWindowBlur)
})

// Public method: reset state and focus search
function reset() {
  searchQuery.value = ''
  view.value = ''
  nextTick(() => {
    if (allowsAutofocus.value) searchInputRef.value?.focus()
  })
}

defineExpose({ reset, drilled })
</script>
