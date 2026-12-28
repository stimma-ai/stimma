<template>
  <div class="bg-field text-sm" data-chat-agents>
    <div class="flex items-center gap-1 px-2">
      <button
        type="button" class="flex min-h-10 flex-1 min-w-0 items-center gap-2 px-1 text-left coarse:min-h-11"
        :aria-expanded="open" @click="open = !open"
      >
        <UserGroupIcon class="size-4 shrink-0 text-content-secondary" />
        <span class="shrink-0 font-medium">{{ agents.length }} {{ agents.length === 1 ? 'agent' : 'agents' }}</span>
        <span class="truncate text-xs" :class="needsInput ? 'text-accent-hi' : 'text-content-muted'">{{ summary }}</span>
        <ChevronDownIcon class="ml-auto size-3.5 shrink-0 text-content-muted" :class="{ 'rotate-180': open }" />
      </button>
      <button
        v-if="open && mine.length > 1" type="button"
        class="min-h-9 rounded-md px-2 text-xs text-content-secondary hover:bg-overlay-subtle coarse:min-h-11"
        @click="mine.forEach(agent => emit('stop', agent))"
      >Stop all</button>
    </div>
    <div v-if="open" class="max-h-[32vh] overflow-y-auto divide-y divide-edge-subtle border-t border-edge-subtle custom-scrollbar">
      <div
        v-for="agent in sorted" :key="agent.child_chat_id" class="flex items-center pr-1"
        :class="panelId === agent.child_chat_id ? 'bg-selection/15' : 'hover:bg-overlay-subtle'"
      >
        <button
          type="button" class="flex min-w-0 flex-1 items-center gap-2.5 px-3 py-2 text-left"
          :data-agent-id="agent.child_chat_id" @click="emit('open', agent.child_chat_id)"
        >
          <ExclamationCircleIcon v-if="agent.status === 'failed'" class="size-4 shrink-0 text-danger" />
          <ChatBubbleLeftEllipsisIcon v-else-if="agent.status === 'waiting_for_user'" class="size-4 shrink-0 text-accent-hi" />
          <CheckIcon v-else-if="agent.status === 'completed'" class="size-4 shrink-0 text-content-secondary" />
          <StopIcon v-else-if="agent.finished_at" class="size-4 shrink-0 text-content-muted" />
          <Spinner v-else size="sm" class="shrink-0" />
          <span class="min-w-0 flex-1">
            <span class="flex items-baseline gap-2">
              <span class="truncate font-medium">{{ agent.name }}</span>
              <span class="ml-auto shrink-0 text-xs" :class="agent.status === 'waiting_for_user' ? 'text-accent-hi' : 'text-content-secondary'">{{ agentStatus(agent) }}</span>
            </span>
            <span class="block truncate text-xs text-content-muted">
              {{ detail(agent) }}
            </span>
          </span>
        </button>
        <button
          v-if="agent.requester_id === chatId && !agent.finished_at" type="button"
          class="grid size-9 shrink-0 place-items-center rounded-md text-content-secondary hover:bg-overlay-subtle coarse:size-11"
          :disabled="stopping.has(agent.task_id)" :aria-label="`Stop ${agent.name}`" :title="`Stop ${agent.name}`"
          @click="emit('stop', agent)"
        >
          <StopIcon class="size-4" />
        </button>
        <ChevronRightIcon v-else class="pointer-events-none mx-2.5 size-4 shrink-0 text-content-muted" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { CheckIcon, ChatBubbleLeftEllipsisIcon, ChevronDownIcon, ChevronRightIcon, ExclamationCircleIcon, StopIcon, UserGroupIcon } from '@heroicons/vue/24/outline'
import Spinner from '../ui/Spinner.vue'
import { agentStatus, type ChatAgent } from '../../composables/useChatAgents'
import { useAvailableModels } from '../../composables/useAvailableModels'

const props = defineProps<{ agents: ChatAgent[]; chatId: number; panelId: number | null; stopping: Set<number> }>()
const emit = defineEmits<{ open: [id: number]; stop: [agent: ChatAgent] }>()
const { getModelDisplayName } = useAvailableModels()
const open = ref(false)
const active = computed(() => props.agents.filter(a => !a.finished_at))
const mine = computed(() => active.value.filter(a => a.requester_id === props.chatId))
const needsInput = computed(() => active.value.find(a => a.status === 'waiting_for_user'))
const sorted = computed(() => [...active.value, ...props.agents.filter(a => a.finished_at)])
const summary = computed(() => {
  const first = needsInput.value || sorted.value[0]
  if (!first) return ''
  if (needsInput.value || props.agents.length === 1) return `${first.name} · ${agentStatus(first)}`
  if (active.value.length) return `${active.value.length} working`
  const failed = props.agents.filter(a => a.status === 'failed').length
  return failed ? `${failed} failed` : 'Finished'
})
function detail(agent: ChatAgent) {
  const count = agent.media_ids?.length || 0
  return [agent.model && (getModelDisplayName(agent.model) || agent.model),
    count && `${count} ${count === 1 ? 'result' : 'results'}`,
    agent.question?.question || agent.summary].filter(Boolean).join(' · ')
}
</script>
