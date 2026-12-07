<template>
  <div>
    <div class="mb-3">
      <h3 class="font-brand text-xl font-semibold leading-tight text-content compact:hidden">Agent</h3>
      <p class="mt-1 max-w-xl text-xs text-content-tertiary">
        Configure default agent behavior for all chats in this profile. Per-chat settings can override these defaults.
      </p>
    </div>

    <!-- Loading state -->
    <div v-if="loading" class="flex items-center justify-center py-12">
      <div class="w-6 h-6 border-2 border-edge border-t-content-secondary rounded-full animate-spin"></div>
    </div>

    <div v-else class="mt-8 space-y-9">
      <!-- Models -->
      <div>
        <div class="flex items-baseline justify-between gap-4">
          <h4 class="text-xs font-semibold text-content-secondary">Models</h4>
          <button
            v-if="hasExplicitModels"
            type="button"
            class="text-[11px] text-content-tertiary hover:text-content"
            @click="resetModels"
          >Reset to defaults</button>
        </div>
        <p class="mt-1 max-w-xl text-xs leading-relaxed text-content-tertiary">
          Projects can override either one.
        </p>
        <div class="mt-3">
          <RoleModelRows
            :model-value="roleSlugs"
            :efforts="roleEfforts"
            @update:role="saveRoleModel"
            @update:effort="saveRoleEffort"
          />
        </div>
      </div>

      <!-- Follow-up behavior -->
      <div>
        <h4 class="text-xs font-semibold text-content-secondary">Follow-up behavior</h4>
        <p class="mt-1 max-w-xl text-xs leading-relaxed text-content-tertiary">
          Choose what Enter does when you send while the agent is busy. Press {{ altKeyLabel }}Enter to invert for one message.
        </p>
        <div class="mt-3 inline-flex rounded-md border border-edge bg-overlay-subtle p-0.5" role="radiogroup" aria-label="Default follow-up behavior">
          <button
            type="button"
            role="radio"
            :aria-checked="followupMode === 'steer'"
            data-followup-mode-option="steer"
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
            data-followup-mode-option="queue"
            class="h-7 px-3 rounded-md text-xs font-medium transition-colors"
            :class="followupMode === 'queue' ? 'bg-surface-raised text-content shadow-xs' : 'text-content-secondary hover:text-content'"
            @click="saveFollowupMode('queue')"
          >
            Queue
          </button>
        </div>
        <p class="mt-2 max-w-xl text-[11px] leading-relaxed text-content-muted">
          {{ followupMode === 'steer'
            ? 'Steer sends your follow-up into the running turn at the next step.'
            : 'Queue holds your follow-up until the current turn finishes, then runs it next.' }}
        </p>
      </div>

      <!-- Default Instructions -->
      <div>
        <h4 class="text-xs font-semibold text-content-secondary">Default instructions</h4>
        <textarea
          v-model="localInstructions"
          placeholder="Give the agent default instructions..."
          rows="6"
          class="mt-3 w-full bg-overlay-subtle text-content text-sm border border-transparent rounded-md px-3 py-2 focus:outline-none focus:border-accent focus-visible:ring-2 ring-accent/40 resize-none"
          @blur="saveInstructions"
        />
      </div>

      <!-- Memory -->
      <div>
        <h4 class="text-xs font-semibold text-content-secondary">Memory</h4>
        <p class="mt-1 max-w-xl text-xs leading-relaxed text-content-tertiary">
          What the agent remembers in every chat. You and the agent can both edit it.
        </p>
        <textarea
          v-model="localMemory"
          placeholder="No memories yet..."
          rows="6"
          class="mt-3 w-full bg-overlay-subtle text-content text-sm border border-transparent rounded-md px-3 py-2 focus:outline-none focus:border-accent focus-visible:ring-2 ring-accent/40 resize-none"
          @blur="saveMemory"
        />
      </div>

      <!-- Loading tools state -->
      <div v-if="loadingTools" class="flex items-center justify-center py-8 text-content-muted text-sm">
        Loading tools...
      </div>

      <!-- Tool Permissions -->
      <div v-else>
        <h4 class="text-xs font-semibold text-content-secondary">Tool permissions</h4>
        <p class="mt-1 max-w-xl text-xs leading-relaxed text-content-tertiary">The agent asks the first time it uses a tool. Tools you allow or block appear here.</p>
        <!-- -mx-3 cancels the rows' own px-3 so their text aligns with the
             section headings; hairlines between rows only (divide-y). -->
        <div v-if="configuredTools.length > 0 || allowedProviders.length > 0" class="mt-3 -mx-3 divide-y divide-edge-subtle">
          <div
            v-for="provider in allowedProviders"
            :key="`provider:${provider.id}`"
            class="flex items-center justify-between gap-3 px-3 py-2"
          >
            <div class="min-w-0 text-sm text-content truncate">
              {{ provider.name }}<span class="text-xs text-content-muted"> · all tools</span>
            </div>
            <div class="flex items-center gap-2 flex-shrink-0">
              <span class="text-[11px] font-medium text-green-500">Allowed</span>
              <button
                class="h-6 px-2 rounded-md text-[11px] text-content-muted hover:text-content hover:bg-overlay-subtle transition-colors"
                :title="`Ask again before using ${provider.name} tools`"
                @click="handleRemoveProvider(provider.id)"
              >Remove</button>
            </div>
          </div>
          <ToolConfigRow
            v-for="tool in configuredTools"
            :key="tool.full_tool_id"
            :tool="tool"
            :config="localToolConfig"
            :show-neutral="false"
            :show-border="false"
            @update:config="handleToolConfigUpdate"
            @remove="handleRemoveTool(tool.full_tool_id)"
          />
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { reportActionError } from '../../../composables/useToasts'
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import axios from 'axios'
import { getApiBase } from '../../../apiConfig'
import RoleModelRows from '../RoleModelRows.vue'
import ToolConfigRow from '../../chat/ToolConfigRow.vue'
import type { ToolConfig } from '../../../composables/useAgentPresetsApi'
import { useProvidersApi, type ProviderToolSummary } from '../../../composables/useProvidersApi'
import { useProfile } from '../../../composables/useProfile'
import { useAvailableModels } from '../../../composables/useAvailableModels'
import { useFollowupMode, type FollowupMode } from '../../../composables/useFollowupMode'
import { useWebSocket } from '../../../composables/useWebSocket'
import { replacementFor } from '../../../utils/servedChange'

type RoleSelection = { model: string; effort: string | null }
type RoleModels = Record<string, RoleSelection>

interface ProfileAgentSettings {
  additional_instructions: string
  memory: string
  tool_config: ToolConfig
  models: RoleModels
}

// The profile's two model slots: Agent for chats and flows, Fast for the tool
// screen, Fluent and quick tasks.
const ROLE_KEYS = ['agent', 'fast'] as const

function emptyModels(): RoleModels {
  return Object.fromEntries(
    ROLE_KEYS.map(role => [role, { model: 'auto', effort: null }])
  ) as RoleModels
}

const { listAllTools } = useProvidersApi()
const { currentProfileId } = useProfile()
const { fetchModels } = useAvailableModels()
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

// State
const loading = ref(false)
const loadingTools = ref(false)
const settings = ref<ProfileAgentSettings | null>(null)
const allTools = ref<ProviderToolSummary[]>([])

// Local editing state
const localInstructions = ref('')
const localMemory = ref('')
const localToolConfig = ref<ToolConfig>({
  allowed_tools: [],
  denied_tools: [],
})
const localModels = ref<RoleModels>(emptyModels())

const roleSlugs = computed(() => Object.fromEntries(
  Object.entries(localModels.value).map(([role, sel]) => [role, sel?.model || 'auto'])
))
const roleEfforts = computed(() => Object.fromEntries(
  Object.entries(localModels.value).map(([role, sel]) => [role, sel?.effort ?? null])
))

// Computed: tools that are explicitly configured (in allowed or denied lists)
const configuredToolIds = computed(() => {
  const allowed = localToolConfig.value?.allowed_tools || []
  const denied = localToolConfig.value?.denied_tools || []
  return new Set([...allowed, ...denied])
})

const configuredTools = computed(() => {
  return allTools.value.filter(tool => configuredToolIds.value.has(tool.full_tool_id))
})

// Whole providers allowed from the chat card ("Always allow ComfyUI").
const allowedProviders = computed(() => (localToolConfig.value?.allowed_providers || []).map(id => {
  const tool = allTools.value.find(t => t.provider_id === id)
  return { id, name: tool?.provider_name || id }
}))

async function handleRemoveProvider(providerId: string) {
  await handleToolConfigUpdate({
    ...localToolConfig.value,
    allowed_providers: (localToolConfig.value?.allowed_providers || []).filter(id => id !== providerId),
  })
}

async function handleRemoveTool(toolId: string) {
  // Remove from both allowed and denied lists
  const current = localToolConfig.value

  const newConfig = {
    allowed_tools: (current?.allowed_tools || []).filter(id => id !== toolId),
    denied_tools: (current?.denied_tools || []).filter(id => id !== toolId),
    v2_permissions: { ...(current?.v2_permissions || {}) },
  }

  await handleToolConfigUpdate(newConfig)
}

// Methods
async function loadSettings() {
  loading.value = true
  try {
    const response = await axios.get(`${getApiBase()}/settings/agent`)
    settings.value = response.data
    localInstructions.value = settings.value?.additional_instructions || ''
    localMemory.value = settings.value?.memory || ''
    localToolConfig.value = settings.value?.tool_config || {
      allowed_tools: [],
      denied_tools: [],
    }
    localModels.value = { ...emptyModels(), ...(settings.value?.models || {}) }
  } catch (err) {
    console.error('Failed to load agent settings:', err)
  } finally {
    loading.value = false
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

async function saveInstructions() {
  if (settings.value?.additional_instructions === localInstructions.value) return

  try {
    const value = localInstructions.value
    await axios.patch(`${getApiBase()}/settings/agent`, {
      additional_instructions: value,
    })
    if (settings.value) settings.value.additional_instructions = value
  } catch (err) {
    reportActionError("Couldn't save instructions.", err)
  }
}

async function saveMemory() {
  if (settings.value?.memory === localMemory.value) return

  try {
    const value = localMemory.value
    await axios.patch(`${getApiBase()}/settings/agent`, {
      memory: value,
    })
    if (settings.value) settings.value.memory = value
  } catch (err) {
    reportActionError("Couldn't save memory.", err)
  }
}

// '' from either control means "decide for me" — stored as the explicit 'auto'
// slug and a null effort, which is what the backend resolver reads.
async function saveSelection(role: string, patch: Partial<RoleSelection>) {
  const current = localModels.value[role] || { model: 'auto', effort: null }
  const selection = { ...current, ...patch }
  localModels.value = { ...localModels.value, [role]: selection }
  try {
    // Send ONLY the slot that changed. Posting the whole map would let a tab
    // opened before an edit elsewhere quietly reset the other slot.
    await axios.patch(`${getApiBase()}/settings/agent`, { models: { [role]: selection } })
    await fetchModels(null, true)
  } catch (err) {
    reportActionError("Couldn't save model.", err)
  }
}

// Changing the model clears the pinned effort: a level chosen for one model
// rarely means the same on another, and several models don't have it at all.
// The row then shows what the new model seeds to, so the change is visible.
const saveRoleModel = (role: string, slug: string) =>
  saveSelection(role, { model: slug || 'auto', effort: null })
const saveRoleEffort = (role: string, effort: string) =>
  saveSelection(role, { effort: effort || null })

const hasExplicitModels = computed(() => ROLE_KEYS.some(role => {
  const sel = localModels.value[role]
  return (sel?.model && sel.model !== 'auto') || (role === 'agent' && !!sel?.effort)
}))

/**
 * Back to a clean slate: both slots decide for themselves again.
 *
 * The rows repaint from the `auto` block the server already sent, so this is
 * instant. Persisting happens behind it; there is no second, visible flip when
 * the request lands.
 */
async function resetModels() {
  const cleared = emptyModels()
  localModels.value = cleared
  try {
    await axios.patch(`${getApiBase()}/settings/agent`, { models: cleared })
    await fetchModels(null, true)
  } catch (err) {
    reportActionError("Couldn't reset models.", err)
  }
}

async function handleToolConfigUpdate(config: ToolConfig) {
  // Tool rows edit only the tool lists; keep the provider grants alongside.
  if (config.allowed_providers === undefined) {
    config = { ...config, allowed_providers: localToolConfig.value?.allowed_providers || [] }
  }
  localToolConfig.value = config
  try {
    await axios.patch(`${getApiBase()}/settings/agent`, {
      tool_config: config,
    })
  } catch (err) {
    reportActionError("Couldn't save permissions.", err)
  }
}

// Load data on mount
onMounted(() => {
  loadSettings()
  loadTools()
})

// Reload when profile changes
watch(currentProfileId, () => {
  loadSettings()
})

// A model switch repointed saved roles: reload so a row neither shows the old
// model nor saves it back with an effort change.
const stopFollowingModelSwitch = useWebSocket().on('llm_providers_updated', (data: { replaces?: Record<string, string> }) => {
  if (Object.values(localModels.value).some(sel => replacementFor(sel?.model, data?.replaces))) loadSettings()
})
onUnmounted(stopFollowingModelSwitch)
</script>
