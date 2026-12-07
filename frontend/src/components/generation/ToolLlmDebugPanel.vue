<template>
  <!-- Dev: unified LLM Debug Panel for ToolView (Fluent Sessions, ToolView Agent, Prompt Improver). -->
  <Modal :show="show" size="custom" custom-class="w-[1160px] max-w-[calc(100vw-2rem)]" @close="emit('close')">
    <div
      class="flex flex-col h-[min(88dvh,840px)]"
      data-tool-llm-debug-panel
      data-fluent-session-inspector
    >
      <!-- Header -->
      <div class="shrink-0 px-4 pt-3 pb-2.5 space-y-2">
        <div class="flex flex-wrap items-center gap-2">
          <button
            v-if="showBackButton"
            type="button"
            class="-ml-1.5 p-1 rounded-md text-content-tertiary hover:text-content hover:bg-overlay-subtle coarse:min-h-11 coarse:min-w-11 flex items-center justify-center"
            aria-label="Back to sessions"
            @click="backToList"
          >
            <ChevronLeftIcon class="w-icon-nav h-icon-nav" />
          </button>

          <span class="text-[14px] font-semibold text-content">LLM Debug</span>
          <span class="text-[10px] font-medium text-amber-600 dark:text-amber-400 bg-amber-500/15 px-1.5 py-0.5 rounded-md">
            Dev
          </span>

          <!-- Top-level 3-tab switcher -->
          <div
            class="inline-flex items-center rounded-lg bg-overlay-subtle/80 p-0.5 gap-0.5 ml-1"
            role="tablist"
            aria-label="LLM Debug sections"
          >
            <button
              v-for="tab in TABS"
              :key="tab.id"
              type="button"
              role="tab"
              :aria-selected="activeTab === tab.id"
              :data-llm-debug-tab="tab.id"
              :class="[
                'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-[12px] transition-colors',
                activeTab === tab.id
                  ? 'bg-surface text-content font-medium shadow-sm'
                  : 'text-content-tertiary hover:text-content',
              ]"
              @click="selectTab(tab.id)"
            >
              <span>{{ tab.label }}</span>
              <span
                v-if="tabRunning(tab.id)"
                class="w-1.5 h-1.5 rounded-full bg-amber-500 animate-pulse"
                aria-hidden="true"
              />
              <span
                v-else-if="tabErrors(tab.id)"
                class="w-1.5 h-1.5 rounded-full bg-red-500"
                aria-hidden="true"
              />
            </button>
          </div>

          <span class="flex-1" />

          <button
            type="button"
            class="flex items-center gap-1 text-[12px] text-content-tertiary hover:text-content px-2 py-1 rounded-md hover:bg-overlay-subtle disabled:opacity-50"
            :disabled="isLoading"
            title="Refresh active debug trace"
            @click="refreshActive"
          >
            <ArrowPathIcon :class="['w-3.5 h-3.5', isLoading ? 'animate-spin' : '']" />
            <span>Refresh</span>
          </button>

          <button
            v-if="canCopy"
            type="button"
            class="flex items-center gap-1 text-[12px] text-content-tertiary hover:text-content px-2 py-1 rounded-md hover:bg-overlay-subtle"
            title="Copy active trace JSON"
            data-llm-debug-copy-json
            @click="copyJson"
          >
            <ClipboardIcon class="w-3.5 h-3.5" />
            <span>{{ copiedJson ? 'Copied' : 'Copy JSON' }}</span>
          </button>

          <button
            type="button"
            class="text-content-tertiary hover:text-content p-1 rounded-md hover:bg-overlay-subtle"
            aria-label="Close"
            @click="emit('close')"
          >✕</button>
        </div>

        <div
          v-if="activeSummary"
          class="min-w-0 truncate text-[11px] text-content-muted font-mono tabular-nums"
          :title="activeSummary"
        >
          {{ activeSummary }}
        </div>
      </div>

      <!-- Tab content panes -->
      <FluentTraceTab
        v-show="activeTab === 'fluent'"
        ref="fluentTabRef"
        :active="show && activeTab === 'fluent'"
        :program="program"
      />
      <AgentTraceTab
        v-show="activeTab === 'agent'"
        ref="agentTabRef"
        :active="show && activeTab === 'agent'"
        :scope-key="effectiveScopeKey"
        :profile-id="profileId"
        :agent="agent"
      />
      <ImproverTraceTab
        v-show="activeTab === 'improver'"
        ref="improverTabRef"
        :active="show && activeTab === 'improver'"
        :scope-key="effectiveScopeKey"
        :profile-id="profileId"
      />
    </div>
  </Modal>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { ArrowPathIcon, ChevronLeftIcon, ClipboardIcon } from '@heroicons/vue/24/outline'
import Modal from '../ui/Modal.vue'
import FluentTraceTab from './debug/FluentTraceTab.vue'
import AgentTraceTab from './debug/AgentTraceTab.vue'
import ImproverTraceTab from './debug/ImproverTraceTab.vue'
import type { PromptProgram } from '../../composables/usePromptProgram'
import type { PromptEditorAgent } from '../../composables/promptEditorAgentKey'
import { writeClipboard, type LlmDebugTab } from '../../utils/llmDebugTrace'

const TABS: { id: LlmDebugTab; label: string }[] = [
  { id: 'fluent', label: 'Fluent' },
  { id: 'agent', label: 'ToolView Agent' },
  { id: 'improver', label: 'Prompt Improver' },
]

const props = withDefaults(defineProps<{
  show: boolean
  initialTab?: LlmDebugTab
  program?: PromptProgram | null
  scopeKey?: string | null
  profileId?: string | null
  agent?: PromptEditorAgent | null
}>(), {
  initialTab: 'fluent',
  program: null,
  scopeKey: null,
  profileId: null,
  agent: null,
})

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'update:tab', tab: LlmDebugTab): void
}>()

const activeTab = ref<LlmDebugTab>(props.initialTab)
const copiedJson = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null

const fluentTabRef = ref<InstanceType<typeof FluentTraceTab> | null>(null)
const agentTabRef = ref<InstanceType<typeof AgentTraceTab> | null>(null)
const improverTabRef = ref<InstanceType<typeof ImproverTraceTab> | null>(null)

const effectiveScopeKey = computed(() => props.scopeKey ?? props.program?.scopeKey?.value ?? null)

const activeTabController = computed(() => {
  if (activeTab.value === 'fluent') return fluentTabRef.value
  if (activeTab.value === 'agent') return agentTabRef.value
  return improverTabRef.value
})

const isLoading = computed(() => Boolean(activeTabController.value?.loading))
const canCopy = computed(() => Boolean(activeTabController.value?.canCopy))
const showBackButton = computed(() => Boolean(activeTabController.value?.showBackButton))
const activeSummary = computed(() => activeTabController.value?.summary || effectiveScopeKey.value || '')

function tabRunning(id: LlmDebugTab): boolean {
  if (id === 'fluent') return Boolean(fluentTabRef.value?.hasRunning)
  if (id === 'agent') return Boolean(agentTabRef.value?.hasRunning)
  return Boolean(improverTabRef.value?.hasRunning)
}

function tabErrors(id: LlmDebugTab): boolean {
  if (id === 'fluent') return Boolean(fluentTabRef.value?.hasErrors)
  if (id === 'agent') return Boolean(agentTabRef.value?.hasErrors)
  return Boolean(improverTabRef.value?.hasErrors)
}

function selectTab(tab: LlmDebugTab) {
  activeTab.value = tab
  copiedJson.value = false
  emit('update:tab', tab)
}

function refreshActive() {
  activeTabController.value?.refresh()
}

function backToList() {
  activeTabController.value?.backToList()
}

async function copyJson() {
  const payload = activeTabController.value?.getCopyPayload()
  if (payload == null) return
  const ok = await writeClipboard(JSON.stringify(payload, null, 2))
  if (ok) {
    copiedJson.value = true
    if (copiedTimer) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copiedJson.value = false }, 1500)
  }
}

watch(() => props.show, (open) => {
  if (open) {
    activeTab.value = props.initialTab
    copiedJson.value = false
  }
})

watch(() => props.initialTab, (nextTab) => {
  if (props.show) {
    activeTab.value = nextTab
    copiedJson.value = false
  }
})

onUnmounted(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})
</script>
