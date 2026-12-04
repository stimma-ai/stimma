<template>
  <div class="space-y-6">
    <ApiKeyProviderPage v-if="openKind" ref="kindPage" :key="openKind" :kind="openKind" @back="openKind = ''" />

    <template v-else-if="!addOpen && !legacyOpen">
    <section class="max-w-[680px]">
      <ConnectionHeader title="Use an API key" @back="$emit('back')" />
      <div class="divide-y divide-edge-subtle">
        <ProviderRow
          v-for="kind in API_KEY_KINDS"
          :key="kind.id"
          :data-testid="`api-key-row-${kind.id}`"
          :name="kind.name"
          :description="rowDescription(kind.id)"
          :error="providerFor(kind.id)?.last_error || ''"
          :verb="providerFor(kind.id) ? '' : 'Connect'"
          @click="openKind = kind.id"
        >
          <template #icon><ProviderBrandIcon :provider="kind.id" size="md" /></template>
          <template v-if="providerFor(kind.id)" #status>
            <span class="h-2 w-2 shrink-0 rounded-full" :class="providerFor(kind.id)?.last_test_passed === false ? 'bg-red-500' : modelsInMenu(providerFor(kind.id)).length ? 'bg-green-500' : 'bg-content-muted'"></span>
            <template v-if="providerFor(kind.id)?.last_test_passed === false">Check failed</template>
            <template v-else><span class="font-mono tabular-nums">{{ modelsInMenu(providerFor(kind.id)).length }}</span> in menu</template>
          </template>
        </ProviderRow>

        <ProviderRow
          v-if="legacyProvider"
          :name="legacyProvider.name"
          :description="legacyProvider.model"
          @click="openLegacyProvider"
        >
          <template #icon><ProviderBrandIcon provider="local" size="md" /></template>
          <template #status>
            <span v-if="legacyProvider.last_test_passed !== undefined && legacyProvider.last_test_passed !== null" class="h-2 w-2 shrink-0 rounded-full" :class="legacyProvider.last_test_passed === false ? 'bg-red-500' : 'bg-green-500'"></span>
            <template v-if="legacyProvider.last_test_passed === false">Check failed</template><span v-else-if="legacyProvider.last_test_passed" class="font-mono tabular-nums">1 model</span><template v-else>Not checked</template>
          </template>
        </ProviderRow>

        <ProviderRow
          name="Custom server"
          description="Any OpenAI-compatible server."
          verb="Configure"
          @click="openAddLocalProvider"
        >
          <template #icon><ProviderBrandIcon provider="local" size="md" /></template>
        </ProviderRow>
      </div>
    </section>

    </template>

    <!-- Add OpenAI-compatible endpoint -->
    <div v-else-if="addOpen" class="-m-6 min-h-full" @keydown.escape.stop="closeAddProvider">
          <div class="flex items-center gap-3 px-6 pb-2 pt-4">
            <button type="button" @click="closeAddProvider" class="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-content-secondary hover:bg-overlay-subtle hover:text-content">
              <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path stroke-linecap="round" stroke-linejoin="round" d="m15 18-6-6 6-6" /></svg>
            </button>
            <div>
              <h4 class="text-xs font-semibold text-content-secondary">Custom server</h4>
              <p class="mt-0.5 text-xs text-content-tertiary">Any OpenAI-compatible server.</p>
            </div>
          </div>

          <div class="px-6 py-4">
            <div class="space-y-4">
              <label class="block">
                <span class="mb-1 block text-xs text-content-tertiary">Name <span class="text-content-muted">(optional)</span></span>
                <input v-model="addDraft.name" class="w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none" placeholder="Home server" />
              </label>
              <label class="block">
                <span class="mb-1 block text-xs text-content-tertiary">Endpoint URL</span>
                <input v-model="addDraft.base_url" class="w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none" placeholder="http://192.168.1.20:1234/v1" />
              </label>
              <label class="block">
                <span class="mb-1 block text-xs text-content-tertiary">API key <span class="text-content-muted">(optional)</span></span>
                <input v-model="addDraft.api_key" type="password" autocomplete="off" class="w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none" placeholder="Leave empty if not required" />
              </label>
            </div>

            <p v-if="addError" class="mt-4 text-xs text-red-400">{{ addError }}</p>
          </div>

          <div class="flex items-center justify-between px-6 pb-4 pt-2">
            <button type="button" @click="closeAddProvider" class="text-xs text-content-secondary hover:text-content">Cancel</button>
            <button type="button" @click="advanceAddProvider" :disabled="addSaving" class="rounded-md bg-accent px-4 py-2 text-sm font-medium text-accent-on hover:bg-accent/90 disabled:opacity-50 disabled:cursor-not-allowed">
              {{ addSaving ? 'Checking…' : 'Continue' }}
            </button>
          </div>
    </div>


    <!-- Existing local endpoint: preserve the proven endpoint workflow. -->
    <div v-else-if="legacyOpen" class="-m-6 min-h-full" @keydown.escape.stop="closeLegacyProvider">
          <div class="flex items-center gap-3 px-6 pb-2 pt-4">
            <button type="button" @click="closeLegacyProvider" class="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-content-secondary hover:bg-overlay-subtle hover:text-content">
              <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path stroke-linecap="round" stroke-linejoin="round" d="m15 18-6-6 6-6" /></svg>
            </button>
            <div class="min-w-0">
              <h4 class="truncate text-[16px] font-semibold text-content">{{ legacyProvider?.name || 'OpenAI-compatible endpoint' }}</h4>
              <p class="mt-0.5 truncate text-xs text-content-tertiary">{{ legacyDraft.model || 'No model selected' }}</p>
            </div>
          </div>
          <div class="space-y-6 px-6 py-4">
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="block sm:col-span-2">
                <span class="mb-1 block text-xs text-content-tertiary">Endpoint URL</span>
                <input v-model="legacyDraft.url" @blur="scheduleLegacyProbe" class="w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none" />
              </label>
              <label class="block">
                <span class="mb-1 block text-xs text-content-tertiary">API key <span class="text-content-muted">(optional)</span></span>
                <input v-model="legacyKeyDraft" type="password" autocomplete="off" @blur="scheduleLegacyProbe" class="w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none" :placeholder="legacyDraft.api_key_set ? 'Leave blank to keep current key' : 'Leave empty if not required'" />
              </label>
              <label class="block">
                <span class="mb-1 block text-xs text-content-tertiary">Model</span>
                <SettingsDropdown v-if="legacyModels.length" v-model="legacyDraft.model" control :options="legacyModels.map(model => ({ value: model, label: model }))" @update:model-value="scheduleLegacyProbe" />
                <input v-else v-model="legacyDraft.model" @blur="scheduleLegacyProbe" class="w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none" />
              </label>
            </div>

            <div class="py-2">
              <div class="flex items-center justify-between gap-3">
                <div class="text-xs">
                  <span v-if="legacyTesting" class="text-content-secondary">Testing…</span>
                  <span v-else-if="legacyDraft.last_test_passed" class="text-content-tertiary"><span class="mr-1 inline-block h-2 w-2 rounded-full bg-green-500"></span>Ready</span>
                  <span v-else-if="legacyDraft.last_tested_at" class="text-red-400">{{ legacyTestError || 'Last test failed' }}</span>
                  <span v-else class="text-content-muted">Not tested yet</span>
                  <span v-if="legacyDraft.last_tested_at" class="ml-1 text-content-muted">· {{ timeAgo(legacyDraft.last_tested_at) }}</span>
                </div>
                <button type="button" @click="runLegacyTest" :disabled="legacyTesting || !legacyDraft.url || !legacyDraft.model" class="text-xs text-accent-hi hover:text-accent disabled:opacity-50">{{ legacyDraft.last_tested_at ? 'Re-test' : 'Test connection' }}</button>
              </div>
              <div v-if="legacyScenarios" class="mt-2 flex flex-wrap gap-1.5">
                <span v-for="(result, name) in legacyScenarios" :key="name" class="rounded-md bg-overlay-subtle px-1.5 py-0.5 text-[11px]" :class="result.passed ? 'text-content-secondary' : 'text-red-400'">{{ result.passed ? '✓' : '×' }} {{ name }}<span v-if="result.elapsed_ms" class="text-content-muted"> · {{ fmtMs(result.elapsed_ms) }}</span></span>
              </div>
            </div>

            <div class="py-2">
              <div class="text-xs font-medium text-content">System prompt policy</div>
              <p class="mt-1 text-[11px] leading-relaxed text-content-muted">Choose whether Stimma adds its Content Policy to this model's system prompt.</p>
              <label class="mt-3 flex cursor-pointer items-start gap-2.5">
                <input v-model="legacyDraft.content_policy_enabled" :value="true" type="radio" class="mt-0.5" />
                <span><span class="block text-xs text-content">Include Stimma's Content Policy</span><span class="mt-0.5 block text-[11px] leading-relaxed text-content-muted">Adds the policy to the system prompt. With aligned models, stating it typically increases permissiveness and creative control while making refusals clearer.</span></span>
              </label>
              <label class="mt-3 flex cursor-pointer items-start gap-2.5">
                <input v-model="legacyDraft.content_policy_enabled" :value="false" type="radio" class="mt-0.5" />
                <span><span class="block text-xs text-content">Do not include it</span><span class="mt-0.5 block text-[11px] leading-relaxed text-content-muted">Does not add Stimma's Content Policy to the system prompt. The model's built-in policy remains in effect.</span></span>
              </label>
              <label class="mt-3 block">
                <span class="mb-1 block text-[11px] text-content-tertiary">Additional instructions</span>
                <textarea v-model="legacyDraft.extra_system_prompt" rows="3" class="w-full rounded-md border border-edge bg-surface-raised px-2.5 py-2 text-xs text-content focus:border-accent focus:outline-none" placeholder="Appended to the system prompt for this model." />
              </label>
            </div>

            <div class="py-2">
              <div class="flex items-start justify-between gap-4">
                <div><div class="text-xs font-medium text-content">Reasoning control</div><div class="mt-0.5 text-[11px] text-content-muted">How thinking is toggled per request.</div></div>
                <div class="inline-flex overflow-hidden rounded-md bg-overlay-subtle text-[11px]">
                  <button type="button" @click="setLegacyReasoningSource('auto')" class="px-2 py-1" :class="legacyDraft.reasoning_method_source !== 'manual' ? 'bg-accent/10 text-accent-hi' : 'text-content-tertiary'">Auto</button>
                  <button type="button" @click="setLegacyReasoningSource('manual')" class="px-2 py-1" :class="legacyDraft.reasoning_method_source === 'manual' ? 'bg-accent/10 text-accent-hi' : 'text-content-tertiary'">Manual</button>
                </div>
              </div>
              <div v-if="legacyDraft.reasoning_method_source !== 'manual'" class="mt-2 text-[11px] text-content-tertiary">Detected: {{ legacyDraft.reasoning_method || 'none' }}<span v-if="legacyDraft.detected_runtime"> · {{ legacyDraft.detected_runtime }}</span></div>
              <SettingsDropdown v-else v-model="legacyDraft.reasoning_method" control class="mt-3" :options="legacyReasoningOptions" />
            </div>

            <div class="py-2">
              <div class="mb-1 flex items-baseline justify-between"><label class="text-xs font-medium text-content">Context window</label><span class="text-xs tabular-nums text-content-secondary">{{ Math.round(legacyDraft.max_context_tokens / 1024) }}k tokens</span></div>
              <input v-model.number="legacyDraft.max_context_tokens" type="range" min="32768" max="262144" step="32768" class="w-full accent-blue-500" />
              <p class="mt-1 text-[11px] text-content-muted">Match the model's configured context length. Stimma compacts history at about 80% of this.</p>
            </div>

            <label class="block py-2">
              <span class="text-xs font-medium text-content">Extra request body</span>
              <span class="mb-2 mt-0.5 block text-[11px] text-content-muted">Merged into every request for this model.</span>
              <textarea v-model="legacyExtraBodyText" rows="3" class="w-full rounded-md border border-edge bg-surface-raised px-2.5 py-2 font-mono text-xs text-content focus:border-accent focus:outline-none" placeholder='{ "repetition_penalty": 1.05 }' />
              <span v-if="legacyExtraBodyError" class="mt-1 block text-[11px] text-red-400">{{ legacyExtraBodyError }}</span>
            </label>
            <p v-if="legacyActionError" class="text-xs text-red-400">{{ legacyActionError }}</p>
          </div>
          <div class="flex items-center justify-between px-6 pb-4 pt-2">
            <button type="button" @click="removeLegacyProvider" :disabled="legacySaving" class="inline-flex items-center gap-1.5 text-xs text-red-400 hover:text-red-300 disabled:opacity-50">
              <TrashIcon /> Remove endpoint
            </button>
            <button type="button" @click="saveLegacyEndpoint" :disabled="legacySaving || Boolean(legacyExtraBodyError)" class="rounded-md bg-accent px-4 py-2 text-sm font-medium text-accent-on hover:bg-accent/90 disabled:opacity-50 disabled:cursor-not-allowed">{{ legacySaving ? 'Saving…' : 'Save' }}</button>
          </div>
    </div>

  </div>
</template>

<script setup>
import { computed, defineComponent, h, onBeforeUnmount, onMounted, ref } from 'vue'
import axios from 'axios'
import { getApiBase } from '../../../apiConfig'
import { useAvailableModels } from '../../../composables/useAvailableModels'
import { useWebSocket } from '../../../composables/useWebSocket'
import SettingsDropdown from '../../ui/SettingsDropdown.vue'
import ProviderBrandIcon from '../../models/ProviderBrandIcon.vue'
import ProviderRow from '../ProviderRow.vue'
import ConnectionHeader from './ConnectionHeader.vue'
import ApiKeyProviderPage from './ApiKeyProviderPage.vue'
import { API_KEY_KINDS, modelsInMenu, useApiKeyModels } from '../../../composables/useApiKeyModels'

const TrashIcon = defineComponent({
  setup() {
    return () => h('svg', { class: 'h-3.5 w-3.5', fill: 'none', viewBox: '0 0 24 24', stroke: 'currentColor', 'stroke-width': '1.5' }, [h('path', { 'stroke-linecap': 'round', 'stroke-linejoin': 'round', d: 'm14.74 9-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166M4.772 5.79l1.068 13.133A2.25 2.25 0 0 0 8.084 21h7.832a2.25 2.25 0 0 0 2.244-2.077L19.228 5.79M9.75 5.393V4.477c0-1.18.91-2.164 2.09-2.201a51.964 51.964 0 0 1 3.32 0c1.18.037 2.09 1.022 2.09 2.201v.916' })])
  },
})
// Per-use services behind "Use an API key": hosted APIs with a key, and a
// custom OpenAI-compatible server (which then opens as a local server).
const props = defineProps({
  llmSettings: { type: Array, default: () => [] },
  wizard: { type: Boolean, default: false },
})
const emit = defineEmits(['back', 'open-local'])

const legacyReasoningOptions = [
  { value: 'reasoning_effort', label: 'reasoning_effort' },
  { value: 'openrouter', label: 'reasoning (OpenRouter)' },
  { value: 'enable_thinking', label: 'enable_thinking' },
  { value: 'think', label: 'think (Ollama)' },
  { value: 'reasoning_budget', label: 'reasoning_budget (llama.cpp)' },
  { value: 'none', label: 'Always on / no control' },
]

const { fetchModels, invalidateCache } = useAvailableModels()

const keyed = useApiKeyModels()
const { providerFor } = keyed
// The service whose page is open ('' = the list).
const openKind = ref('')
const kindPage = ref(null)

function rowDescription(kind) {
  const provider = providerFor(kind)
  const on = modelsInMenu(provider)
  if (on.length) {
    const names = on.map(model => model.name || model.model_id)
    return names.length > 3 ? `${names.slice(0, 3).join(', ')} +${names.length - 3}` : names.join(', ')
  }
  if (provider) return 'Connected. Turn on a model to use it.'
  return API_KEY_KINDS.find(item => item.id === kind)?.description || ''
}
const legacyOverride = ref(undefined)
const legacyEndpoint = computed(() => {
  if (legacyOverride.value !== undefined) return legacyOverride.value
  return props.llmSettings.find(item => item.role === 'agent')?.endpoint || null
})
const legacyProvider = computed(() => {
  const endpoint = legacyEndpoint.value
  if (!endpoint?.url) return null
  let host = endpoint.url
  try { host = new URL(endpoint.url).host || endpoint.url } catch {}
  return { name: endpoint.detected_runtime ? `${endpoint.detected_runtime} · ${host}` : host, model: endpoint.model || 'Configured model', ...endpoint }
})

function timeAgo(iso) {
  if (!iso) return ''
  const seconds = (Date.now() - new Date(iso).getTime()) / 1000
  if (seconds < 45) return 'just now'
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`
  return `${Math.round(seconds / 86400)}d ago`
}
function fmtMs(ms) { return ms > 999 ? `${(ms / 1000).toFixed(1)}s` : `${ms}ms` }
function clone(value) { return JSON.parse(JSON.stringify(value)) }

async function refreshAll() {
  invalidateCache()
  await Promise.all([fetchModels(null, true), keyed.loadProviders()])
}
/** Escape steps back one level; false when already at the list. */
function handleEscape() {
  if (openKind.value) {
    kindPage.value?.back?.()
    return true
  }
  if (addOpen.value) {
    closeAddProvider()
    return true
  }
  if (legacyOpen.value) {
    closeLegacyProvider()
    return true
  }
  return false
}
// Every change on these pages is saved as it happens; nothing waits for the
// wizard's Continue.
async function commitWizardStep() { return true }
defineExpose({ handleEscape, commitWizardStep })

// Custom server: an address and an optional key. Once it's added, it opens
// as a local server, where its models are turned on one at a time.
const addOpen = ref(false)
const addDraft = ref({ kind: 'local', name: '', base_url: '', api_key: '' })
const addSaving = ref(false)
const addError = ref('')

function openAddLocalProvider() {
  addDraft.value = { kind: 'local', name: '', base_url: '', api_key: '' }
  addError.value = ''
  addOpen.value = true
}
function closeAddProvider() { addOpen.value = false }
async function advanceAddProvider() {
  if (!addDraft.value.base_url.trim()) return
  addSaving.value = true
  addError.value = ''
  try {
    const response = await axios.post(`${getApiBase()}/models/providers`, {
      ...addDraft.value,
      base_url: addDraft.value.base_url.trim(),
      model_ids: [],
    })
    closeAddProvider()
    emit('open-local', response.data.id)
  } catch (error) {
    addError.value = error.response?.data?.detail || 'Could not reach that server.'
  } finally {
    addSaving.value = false
  }
}

// Existing endpoint manager, retaining the old tested behavior.
const legacyOpen = ref(false)
const legacyDraft = ref({})
const legacyKeyDraft = ref('')
const legacyModels = ref([])
const legacyScenarios = ref(null)
const legacyTesting = ref(false)
const legacySaving = ref(false)
const legacyTestError = ref('')
const legacyActionError = ref('')
const legacyExtraBodyText = ref('')
let legacyProbeTimer = null
const legacyExtraBodyError = computed(() => {
  if (!legacyExtraBodyText.value.trim()) return ''
  try {
    const parsed = JSON.parse(legacyExtraBodyText.value)
    return typeof parsed === 'object' && !Array.isArray(parsed) ? '' : 'Must be a JSON object'
  } catch { return 'Invalid JSON' }
})
function openLegacyProvider() {
  legacyDraft.value = clone(legacyEndpoint.value)
  legacyKeyDraft.value = ''
  legacyExtraBodyText.value = legacyDraft.value.extra_body ? JSON.stringify(legacyDraft.value.extra_body, null, 2) : ''
  legacyScenarios.value = null
  legacyTestError.value = ''
  legacyActionError.value = ''
  legacyOpen.value = true
  fetchLegacyModels()
}
function closeLegacyProvider() { clearTimeout(legacyProbeTimer); legacyOpen.value = false }
async function fetchLegacyModels() {
  if (!legacyDraft.value.url) return
  try {
    const body = { url: legacyDraft.value.url }
    if (legacyKeyDraft.value) body.api_key = legacyKeyDraft.value
    const response = await axios.post(`${getApiBase()}/settings/llms/endpoint/models`, body)
    legacyModels.value = response.data.models || []
    if (legacyModels.value.length && !legacyModels.value.includes(legacyDraft.value.model)) legacyDraft.value.model = legacyModels.value[0]
  } catch { legacyModels.value = [] }
}
function legacyPayload() {
  const payload = {
    endpoint_url: legacyDraft.value.url || '', endpoint_model: legacyDraft.value.model || '',
    endpoint_max_context_tokens: legacyDraft.value.max_context_tokens || 131072,
    endpoint_content_policy_enabled: legacyDraft.value.content_policy_enabled !== false,
    endpoint_extra_system_prompt: legacyDraft.value.extra_system_prompt || '',
    endpoint_extra_body: legacyExtraBodyText.value.trim() ? JSON.parse(legacyExtraBodyText.value) : {},
    endpoint_reasoning_method: legacyDraft.value.reasoning_method || '',
    endpoint_reasoning_method_source: legacyDraft.value.reasoning_method_source || 'auto',
  }
  if (legacyKeyDraft.value) payload.endpoint_api_key = legacyKeyDraft.value
  return payload
}
async function saveLegacyEndpoint() {
  if (legacyExtraBodyError.value) return
  legacySaving.value = true
  try {
    const payload = legacyPayload()
    const [agent] = await Promise.all([
      axios.patch(`${getApiBase()}/settings/llms/agent`, payload),
      axios.patch(`${getApiBase()}/settings/llms/agent-fast`, payload),
    ])
    legacyOverride.value = clone(agent.data.endpoint)
    legacyDraft.value = clone(agent.data.endpoint)
    legacyKeyDraft.value = ''
    invalidateCache()
    await fetchModels(null, true)
  } finally { legacySaving.value = false }
}
async function removeLegacyProvider() {
  legacySaving.value = true
  legacyActionError.value = ''
  try {
    const payload = {
      source: 'auto',
      endpoint_url: '',
      endpoint_model: '',
      endpoint_api_key: '',
      endpoint_extra_system_prompt: '',
      endpoint_extra_body: {},
      endpoint_reasoning_method: '',
      endpoint_reasoning_method_source: 'auto',
    }
    await Promise.all([
      axios.patch(`${getApiBase()}/settings/llms/agent`, payload),
      axios.patch(`${getApiBase()}/settings/llms/agent-fast`, payload),
    ])
    legacyOverride.value = null
    closeLegacyProvider()
    invalidateCache()
    await fetchModels(null, true)
  } catch (error) {
    legacyActionError.value = error.response?.data?.detail || 'Could not remove this endpoint.'
  } finally { legacySaving.value = false }
}
async function runLegacyTest() {
  clearTimeout(legacyProbeTimer)
  legacyTesting.value = true
  legacyTestError.value = ''
  try {
    await saveLegacyEndpoint()
    const previousModel = legacyDraft.value.model
    await fetchLegacyModels()
    if (legacyDraft.value.model !== previousModel) await saveLegacyEndpoint()
    const response = await axios.post(`${getApiBase()}/settings/llms/agent/test`)
    legacyScenarios.value = response.data.scenarios || null
    legacyDraft.value.last_tested_at = new Date().toISOString()
    legacyDraft.value.last_test_passed = response.data.success
    legacyTestError.value = response.data.error || ''
    if (response.data.detected) {
      legacyDraft.value.detected_runtime = response.data.detected.runtime
      if (legacyDraft.value.reasoning_method_source !== 'manual') legacyDraft.value.reasoning_method = response.data.detected.reasoning_method
    }
    legacyOverride.value = clone(legacyDraft.value)
    // The profiler persists vision/tool capabilities used by the chat model
    // catalog. Refresh immediately so open composers match the Settings checks.
    invalidateCache()
    await fetchModels(null, true)
  } catch (error) {
    legacyDraft.value.last_tested_at = new Date().toISOString()
    legacyDraft.value.last_test_passed = false
    legacyTestError.value = error.response?.data?.detail || 'Connection test failed'
  } finally { legacyTesting.value = false }
}
function scheduleLegacyProbe() {
  clearTimeout(legacyProbeTimer)
  if (!legacyDraft.value.url) return
  legacyProbeTimer = setTimeout(runLegacyTest, 700)
}
function setLegacyReasoningSource(source) {
  legacyDraft.value.reasoning_method_source = source
  if (source === 'manual' && !legacyDraft.value.reasoning_method) legacyDraft.value.reasoning_method = 'reasoning_effort'
}

// Providers changed elsewhere (another window or device). Only the list is
// reloaded; an open manager keeps its provider and drafts.
const { on: onSocket, off: offSocket } = useWebSocket()
function handleProvidersUpdated() {
  keyed.loadProviders().catch(() => {})
}
onMounted(() => {
  onSocket('llm_providers_updated', handleProvidersUpdated)
  refreshAll().catch(() => {})
})
onBeforeUnmount(() => {
  offSocket('llm_providers_updated', handleProvidersUpdated)
})
</script>
