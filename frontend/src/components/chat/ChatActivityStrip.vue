<template>
  <!-- What the agent has going, docked on the composer: its wake-ups and its
       background work. Never more than two lines, however much is running, so
       the transcript stays in view. Past two, the rest sits behind one summary
       line: a sheet on a phone, a capped list on the desktop. -->
  <div class="divide-y divide-edge-subtle" data-chat-activity>
    <template v-if="!folded">
      <AgentTimersBar v-if="timers.length" :timers="timers" @cancel="id => emit('cancelTimer', id)" />
      <BackgroundTasksBar v-if="tasks.length" v-bind="{ tasks, chatId }" v-on="taskEvents" />
    </template>
    <template v-else>
      <div v-if="open && !isCompact" class="max-h-[40vh] divide-y divide-edge-subtle overflow-y-auto custom-scrollbar">
        <AgentTimersBar v-if="timers.length" :timers="timers" @cancel="id => emit('cancelTimer', id)" />
        <BackgroundTasksBar v-if="tasks.length" v-bind="{ tasks, chatId }" v-on="taskEvents" />
      </div>
      <AgentTimersBar v-else-if="timers.length" :timers="[soonest]" @cancel="id => emit('cancelTimer', id)" />
      <button
        type="button"
        class="flex min-h-10 w-full items-center gap-2.5 bg-field px-3 py-1.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset ring-accent/60 coarse:min-h-11"
        :aria-expanded="open"
        data-chat-activity-more
        @click="open = !open"
      >
        <Spinner v-if="tasks.length" size="sm" class="flex-shrink-0" />
        <ClockIcon v-else class="h-4 w-4 flex-shrink-0 text-content-tertiary" />
        <span class="min-w-0 flex-1 truncate text-sm">
          <span class="text-content">{{ summary.title }}</span>
          <span v-if="summary.detail" class="text-content-muted"> · {{ summary.detail }}</span>
        </span>
        <span class="flex-shrink-0 text-xs text-content-secondary">{{ open && !isCompact ? 'Show less' : 'Show all' }}</span>
      </button>
    </template>
    <Sheet v-if="isCompact" :show="open" title="In progress" @close="open = false">
      <div class="divide-y divide-edge-subtle border-t border-edge-subtle">
        <AgentTimersBar v-if="timers.length" :timers="timers" @cancel="id => emit('cancelTimer', id)" />
        <BackgroundTasksBar v-if="tasks.length" v-bind="{ tasks, chatId }" v-on="taskEvents" />
      </div>
    </Sheet>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ClockIcon } from '@heroicons/vue/24/outline'
import Spinner from '../ui/Spinner.vue'
import Sheet from '../ui/Sheet.vue'
import AgentTimersBar, { type AgentTimer } from './AgentTimersBar.vue'
import BackgroundTasksBar, { type BackgroundTask } from './BackgroundTasksBar.vue'
import { useViewport } from '../../composables/useViewport'
import { activitySummary } from '../../utils/backgroundTaskLine'

const props = defineProps<{ timers: AgentTimer[]; tasks: BackgroundTask[]; chatId?: number | null }>()
const emit = defineEmits<{
  cancelTimer: [id: string]
  stop: [id: string]
  view: [mediaId: number]
  viewList: [mediaIds: number[], index: number]
}>()

const MAX_LINES = 2

const { isCompact } = useViewport()
const open = ref(false)
const folded = computed(() => props.timers.length + props.tasks.length > MAX_LINES)
const soonest = computed(() => [...props.timers].sort((a, b) =>
  (Date.parse(a.fire_at_utc ?? '') || Infinity) - (Date.parse(b.fire_at_utc ?? '') || Infinity))[0])
const summary = computed(() => activitySummary(props.tasks, Math.max(0, props.timers.length - 1)))

// The desktop list folds away with its summary line; an open sheet stays until it is empty.
watch(() => [folded.value, props.timers.length + props.tasks.length] as const, ([isFolded, count]) => {
  if (!count || (!isFolded && !isCompact.value)) open.value = false
})

const taskEvents = {
  stop: (id: string) => emit('stop', id),
  // The picture opens over the chat, so the sheet gets out of its way.
  view: (id: number) => { if (isCompact.value) open.value = false; emit('view', id) },
  'view-list': (ids: number[], index: number) => { if (isCompact.value) open.value = false; emit('viewList', ids, index) },
}
</script>
