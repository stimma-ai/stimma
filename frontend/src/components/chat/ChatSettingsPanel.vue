<template>
  <div
    class="flex-shrink-0 bg-base border-l border-edge flex flex-col transition-all duration-300 overflow-hidden"
    :class="isVisible ? 'w-80 opacity-100 compact:w-full' : 'w-0 opacity-0 pointer-events-none'"
  >
    <!-- Full panel content -->
    <div class="flex-1 flex flex-col overflow-hidden">
      <div class="flex-1 overflow-y-auto px-3 pt-3 pb-3 space-y-4">
        <!-- Additional Instructions section -->
        <div>
          <div class="flex items-center justify-between mb-1.5">
            <h4 class="text-xs font-semibold text-content-secondary">Additional instructions</h4>
            <button
              @click="showInstructionsModal = true"
              class="p-1 text-content-muted hover:text-content-secondary transition-colors"
              title="Expand editor"
            >
              <svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor">
                <path stroke-linecap="round" stroke-linejoin="round" d="M3.75 3.75v4.5m0-4.5h4.5m-4.5 0L9 9M3.75 20.25v-4.5m0 4.5h4.5m-4.5 0L9 15M20.25 3.75h-4.5m4.5 0v4.5m0-4.5L15 9m5.25 11.25h-4.5m4.5 0v-4.5m0 4.5L15 15" />
              </svg>
            </button>
          </div>
          <textarea
            v-model="localInstructions"
            placeholder="Give the agent special instructions for this chat..."
            rows="6"
            class="w-full bg-surface text-content text-sm border border-edge rounded-lg px-3 py-2 focus:outline-none focus:border-accent resize-none"
            @blur="saveInstructions"
          />
          <p class="text-[11px] text-content-muted mt-1 leading-relaxed">
            Guide the agent's behavior. Try: style preferences, output formats, tool constraints, or specific parameters like LoRAs and CFG values.
          </p>
        </div>

        <!-- This chat's memory (memory/chat.md). Global and project memory
             live in Settings and Project settings. -->
        <div>
          <h4 class="text-xs font-semibold text-content-secondary mb-1.5">Memory</h4>
          <textarea
            v-model="localMemory"
            placeholder="Nothing remembered for this chat yet"
            rows="6"
            class="w-full bg-surface text-content text-sm border border-edge rounded-lg px-3 py-2 focus:outline-none focus:border-accent resize-none"
            @blur="saveMemory"
          />
          <p class="text-[11px] text-content-muted mt-1 leading-relaxed">
            What the agent keeps in mind for this chat only. You and the agent can both edit it.
          </p>
        </div>

        <!-- Default follow-up behavior when agent is busy -->
        <div>
          <h4 class="text-xs font-semibold text-content-secondary mb-1.5">Follow-up while busy</h4>
          <div class="inline-flex rounded-md border border-edge bg-overlay-subtle p-0.5" role="radiogroup" aria-label="Default follow-up behavior">
            <button
              type="button"
              role="radio"
              :aria-checked="followupMode === 'steer'"
              data-chat-followup-mode="steer"
              class="h-7 px-3 rounded-md text-xs font-medium transition-colors"
              :class="followupMode === 'steer' ? 'bg-surface-raised text-content shadow-xs' : 'text-content-secondary hover:text-content'"
              @click="saveFollowupMode('steer')"
            >
              Steer
            </button>
            <button
              type="button"
              role="radio"
              :aria-checked="followupMode === 'queue'"
              data-chat-followup-mode="queue"
              class="h-7 px-3 rounded-md text-xs font-medium transition-colors"
              :class="followupMode === 'queue' ? 'bg-surface-raised text-content shadow-xs' : 'text-content-secondary hover:text-content'"
              @click="saveFollowupMode('queue')"
            >
              Queue
            </button>
          </div>
          <p class="text-[11px] text-content-muted mt-1 leading-relaxed">
            {{ followupMode === 'steer'
              ? `Enter steers into the active turn. ${altKeyLabel}Enter queues after it.`
              : `Enter queues after the active turn. ${altKeyLabel}Enter steers into it.` }}
          </p>
        </div>

        <!-- Tool permissions scoped to THIS chat. Hidden when none — the default
             approval is "always" (global), so chat-scoped entries are the exception;
             an empty section here would be pure noise. -->
        <div v-if="configuredTools.length > 0">
          <h4 class="text-xs font-semibold text-content-secondary mb-1.5">Tool permissions for this chat</h4>
          <div class="bg-surface rounded-lg border border-edge overflow-hidden">
            <ToolConfigRow
              v-for="(tool, idx) in configuredTools"
              :key="tool.full_tool_id"
              :tool="tool"
              :config="localToolConfig"
              :show-neutral="false"
              :show-border="idx < configuredTools.length - 1"
              @update:config="handleToolConfigUpdate"
              @remove="handleRemoveTool(tool.full_tool_id)"
            />
          </div>
        </div>
      </div>
    </div>

    <!-- Stimpack Editor Modal -->
    <StimpackEditorModal
      v-if="showStimpackEditor"
      :stimpack="editingStimpack"
      @close="showStimpackEditor = false"
      @save="handleStimpackSave"
    />

    <!-- Instructions Editor Modal -->
    <TextEditorModal
      v-if="showInstructionsModal"
      v-model="localInstructions"
      title="Additional Instructions"
      placeholder="Give the agent special instructions for this chat..."
      hint="Guide the agent's behavior for this chat. You can specify style preferences (e.g., 'always use photorealistic styles'), output formats (e.g., 'create sets of 4 images'), tool constraints (e.g., 'prefer Flux models over SDXL'), or specific generation parameters like LoRAs, CFG values, and sampling settings."
      @close="showInstructionsModal = false"
      @save="saveInstructions"
    />
  </div>
</template>

<script setup lang="ts">
import { reportActionError } from '../../composables/useToasts'
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import ToolConfigRow from './ToolConfigRow.vue'
import TextEditorModal from './TextEditorModal.vue'
import { useAgentPresetsApi, type AgentSettings, type ToolConfig } from '../../composables/useAgentPresetsApi'
import { useProvidersApi, type ProviderToolSummary } from '../../composables/useProvidersApi'
import { useWebSocket } from '../../composables/useWebSocket'
import { useFollowupMode, type FollowupMode } from '../../composables/useFollowupMode'
import StimpackEditorModal from '../settings/StimpackEditorModal.vue'
import { useStimpacksApi, type StimpackDetail } from '../../composables/useStimpacksApi'
import { formatTaskTypeLabel } from '../../utils/taskTypeIcons'

const props = defineProps<{
  chatId: number
  visible?: boolean
}>()

// Default visible to true if not provided
const isVisible = computed(() => props.visible ?? true)

const { getChatAgentSettings, updateChatAgentSettings } = useAgentPresetsApi()
const { listAllTools } = useProvidersApi()
const { on: onWsEvent } = useWebSocket()
const { getStimpack: getStimpackApi, updateStimpack: updateStimpackApi } = useStimpacksApi()
const { followupMode, setFollowupMode } = useFollowupMode()
const altKeyLabel = typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || '')
  ? '⌥'
  : 'Alt+'

async function saveFollowupMode(mode: FollowupMode) {
  if (followupMode.value === mode) return
  try {
    await setFollowupMode(mode)
  } catch (err) {
    reportActionError("Couldn't save follow-up behavior.", err)
  }
}

// Tabs

// State
const settings = ref<AgentSettings | null>(null)
const allTools = ref<ProviderToolSummary[]>([])
const loadingTools = ref(false)

// Local state for editing (to avoid constant API calls)
const localInstructions = ref('')
const localMemory = ref('')
const localToolConfig = ref<ToolConfig | null>(null)
const showInstructionsModal = ref(false)

// WebSocket unsubscribe functions
const wsUnsubscribes: (() => void)[] = []

// Computed: tools that are explicitly configured (in allowed or denied lists)
const configuredToolIds = computed(() => {
  const allowed = localToolConfig.value?.allowed_tools || []
  const denied = localToolConfig.value?.denied_tools || []
  return new Set([...allowed, ...denied])
})

const configuredTools = computed(() => {
  return allTools.value.filter(tool => configuredToolIds.value.has(tool.full_tool_id))
})

// Methods
async function loadSettings() {
  try {
    settings.value = await getChatAgentSettings(props.chatId)
    localInstructions.value = settings.value.additional_instructions || ''
    localMemory.value = settings.value.memory || ''
    localToolConfig.value = settings.value.tool_config || {
      allowed_tools: [],
      denied_tools: [],
    }
  } catch (err) {
    console.error('Failed to load agent settings:', err)
  }
}

async function loadTools() {
  loadingTools.value = true
  try {
    allTools.value = await listAllTools()
  } catch (err) {
    console.error('Failed to load tools:', err)
  } finally {
    loadingTools.value = false
  }
}

async function refreshSettings() {
  await loadSettings()
}

async function saveInstructions() {
  if (settings.value?.additional_instructions === localInstructions.value) return

  try {
    settings.value = await updateChatAgentSettings(props.chatId, {
      additional_instructions: localInstructions.value || null,
    })
  } catch (err) {
    reportActionError("Couldn't save instructions.", err)
  }
}

async function saveMemory() {
  if ((settings.value?.memory || '') === localMemory.value) return

  try {
    settings.value = await updateChatAgentSettings(props.chatId, {
      memory: localMemory.value,
    })
  } catch (err) {
    reportActionError("Couldn't save memory.", err)
  }
}

async function handleToolConfigUpdate(config: ToolConfig) {
  localToolConfig.value = config
  try {
    settings.value = await updateChatAgentSettings(props.chatId, {
      tool_config: config,
    })
  } catch (err) {
    reportActionError("Couldn't save permissions.", err)
  }
}

function handleClickOutsideStimpackMenu(event: MouseEvent) {
  const target = event.target as Element
  // Close stimpack menu if clicking outside
  if (openStimpackMenu.value && !target.closest?.('[data-stimpack-menu]')) {
    openStimpackMenu.value = null
  }
}

async function handleRemoveTool(toolId: string) {
  // Remove from both allowed and denied lists - create new object for reactivity
  const current = localToolConfig.value

  const newConfig = {
    allowed_tools: (current?.allowed_tools || []).filter(id => id !== toolId),
    denied_tools: (current?.denied_tools || []).filter(id => id !== toolId),
    v2_permissions: { ...(current?.v2_permissions || {}) },
  }

  await handleToolConfigUpdate(newConfig)
}

function formatTaskType(taskType: string): string {
  if (!taskType) return ''
  return formatTaskTypeLabel(taskType)
}

// Stimpack editor modal state
const editingStimpack = ref<StimpackDetail | null>(null)
const showStimpackEditor = ref(false)
const openStimpackMenu = ref<string | null>(null)

function toggleStimpackMenu(name: string) {
  openStimpackMenu.value = openStimpackMenu.value === name ? null : name
}

async function openStimpackEditor(name: string) {
  try {
    editingStimpack.value = await getStimpackApi(name)
    showStimpackEditor.value = true
  } catch (err) {
    console.error('Failed to load stimpack:', err)
  }
}

async function handleStimpackSave(data: { name: string; display_name: string; description: string; tags: string[]; content: string }) {
  try {
    await updateStimpackApi(data.name, {
      display_name: data.display_name,
      description: data.description,
      tags: data.tags,
      content: data.content,
    })
    showStimpackEditor.value = false
    editingStimpack.value = null
  } catch (err) {
    reportActionError("Couldn't save stimpack.", err)
  }
}

// Setup WebSocket subscriptions
function setupWebSocketSubscriptions() {
  // Listen for agent settings updates (HITL tool approval, external changes)
  wsUnsubscribes.push(onWsEvent('chat_agent_settings_updated', (data: any) => {
    if (data.chat_id !== props.chatId) return

    if (data.settings) {
      localInstructions.value = data.settings.additional_instructions || ''
      localToolConfig.value = data.settings.tool_config || {
        allowed_tools: [],
        denied_tools: [],
      }
      if (typeof data.settings.memory === 'string') localMemory.value = data.settings.memory
      settings.value = { ...settings.value, ...data.settings }
    }
  }))
  // The agent edited memory/chat.md
  wsUnsubscribes.push(onWsEvent('chat_memory_updated', (data: any) => {
    if (data.chat_id !== props.chatId || typeof data.memory !== 'string') return
    localMemory.value = data.memory
    if (settings.value) settings.value = { ...settings.value, memory: data.memory }
  }))
}

function cleanupWebSocketSubscriptions() {
  wsUnsubscribes.forEach(unsub => unsub())
  wsUnsubscribes.length = 0
}

// Watch for chat changes
watch(() => props.chatId, () => {
  loadSettings()
}, { immediate: true })

onMounted(() => {
  loadTools()
  setupWebSocketSubscriptions()
  document.addEventListener('mousedown', handleClickOutsideStimpackMenu)
})

onUnmounted(() => {
  cleanupWebSocketSubscriptions()
  document.removeEventListener('mousedown', handleClickOutsideStimpackMenu)
})
</script>
