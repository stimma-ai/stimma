<script setup lang="ts">
// One service reached with an API key. Before a key is saved the page asks
// for one; after, it shows what is connected: the key, and the service's
// models with switches. Every switch saves at once. A model's own page
// (ProviderModelSetup) is a click away, never forced.
import { computed, onMounted, ref, watch } from 'vue'
import { TrashIcon } from '@heroicons/vue/24/outline'
import {
  useApiKeyModels, apiKeyKind, errorDetail, isInMenu,
  type CatalogModel, type KeyedModel,
} from '../../../composables/useApiKeyModels'
import { useViewport } from '../../../composables/useViewport'
import Button from '../../ui/Button.vue'
import Spinner from '../../ui/Spinner.vue'
import Toggle from '../../ui/Toggle.vue'
import SettingRow from '../SettingRow.vue'
import ProviderModelSetup from '../ProviderModelSetup.vue'
import ConnectionHeader from './ConnectionHeader.vue'

const props = defineProps<{ kind: string }>()
const emit = defineEmits<{ back: [] }>()

// Open catalogs list hundreds of models; past this many, search narrows them.
const BROWSE_LIMIT = 12
const MATCH_LIMIT = 30

const keyed = useApiKeyModels()
const { store, providerFor, connect, disconnect, catalog, check, setEnabled, saveModel, removeModel, failureFor, isTesting } = keyed
const { allowsAutofocus } = useViewport()

const kindInfo = computed(() => apiKeyKind(props.kind))
const title = computed(() => kindInfo.value?.name || props.kind)
const openCatalog = computed(() => Boolean(kindInfo.value?.openCatalog))
const provider = computed(() => providerFor(props.kind))

const keyDraft = ref('')
const editingKey = ref(false)
const connecting = ref(false)
const keyError = ref('')
const actionError = ref('')
const removing = ref(false)
const offered = ref<CatalogModel[]>([])
const loadingOffered = ref(false)
const offeredError = ref('')
const search = ref('')
const openModelId = ref('')

interface Row { id: string; name: string; context_length?: number | null; saved: KeyedModel | null }

const savedRows = computed<Row[]>(() => {
  const current = provider.value
  if (!current) return []
  const rows = current.models.map(model => ({ id: model.model_id, name: model.name || model.model_id, context_length: model.max_context_tokens, saved: model }))
  // What's on first; a curated list keeps its own order.
  return openCatalog.value ? rows.sort((a, b) => Number(isOn(b)) - Number(isOn(a)) || a.name.localeCompare(b.name)) : rows
})
const unsavedOffered = computed(() => {
  const saved = new Set((provider.value?.models || []).map(model => model.model_id))
  return offered.value.filter(model => !saved.has(model.id))
})
const needsSearch = computed(() => unsavedOffered.value.length > BROWSE_LIMIT)
const offeredRows = computed<Row[]>(() => {
  const query = search.value.trim().toLowerCase()
  if (needsSearch.value && !query) return []
  const matches = unsavedOffered.value.filter(model => !query || `${model.name} ${model.id}`.toLowerCase().includes(query))
  return matches.slice(0, MATCH_LIMIT).map(model => ({ id: model.id, name: model.name || model.id, context_length: model.context_length, saved: null }))
})
const moreMatches = computed(() => {
  const query = search.value.trim().toLowerCase()
  if (!query) return 0
  const count = unsavedOffered.value.filter(model => `${model.name} ${model.id}`.toLowerCase().includes(query)).length
  return Math.max(0, count - MATCH_LIMIT)
})
const anyOn = computed(() => savedRows.value.some(row => isOn(row)))

function failed(row: Row) {
  const current = provider.value
  if (!current) return null
  return failureFor(current.id, row.id)
}
function isOn(row: Row) {
  const current = provider.value
  return Boolean(current && row.saved && isInMenu(current, row.saved) && !failed(row))
}
function testing(row: Row) {
  return Boolean(provider.value && isTesting(provider.value.id, row.id))
}
// One plain status per row; the check's details are on the model's page.
function statusOf(row: Row) {
  if (testing(row)) return { dot: 'bg-accent-hi animate-pulse-soft', text: 'Testing…' }
  const failure = failed(row)
  if (failure) return { dot: 'bg-red-500', text: failure.last_error || 'Failed' }
  if (row.saved?.served === false) return { dot: 'bg-amber-500', text: 'No longer offered' }
  if (isOn(row)) {
    return { dot: 'bg-green-500', text: 'In model menu' }
  }
  if (row.saved) return { dot: 'bg-content-muted', text: 'Off' }
  return { dot: 'bg-content-muted', text: 'Not tested' }
}

async function toggle(row: Row, on: boolean) {
  const current = provider.value
  if (!current) return
  actionError.value = ''
  try {
    if (!on) return await setEnabled(current.id, row.id, false)
    if (!openCatalog.value || (row.saved?.last_test_passed && !failed(row))) return await setEnabled(current.id, row.id, true)
    await check(current.id, row, { turnOn: true })
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not save this model.')
  }
}

async function loadOffered() {
  const current = provider.value
  if (!current || !openCatalog.value) return
  loadingOffered.value = true
  offeredError.value = ''
  try {
    offered.value = await catalog(current.id)
  } catch (error) {
    offeredError.value = errorDetail(error, 'Could not load the models.')
  } finally {
    loadingOffered.value = false
  }
}

async function saveKey() {
  const key = keyDraft.value.trim()
  if (!key || connecting.value) return
  connecting.value = true
  keyError.value = ''
  try {
    const created = !provider.value
    const saved = await connect(props.kind, key)
    keyDraft.value = ''
    editingKey.value = false
    if (openCatalog.value) {
      await loadOffered()
      // A service with a single model: turn it on now.
      if (created && offered.value.length === 1) void check(saved.id, offered.value[0], { turnOn: true })
    }
  } catch (error) {
    keyError.value = errorDetail(error, 'That key did not work.')
  } finally {
    connecting.value = false
  }
}
function cancelKeyEdit() {
  keyDraft.value = ''
  keyError.value = ''
  editingKey.value = false
}

async function openKeyPage() {
  const url = kindInfo.value?.keyUrl
  if (!url) return
  try {
    const { desktop } = await import('../../../desktop')
    await desktop.openExternal(url)
  } catch {
    window.open(url, '_blank', 'noopener,noreferrer')
  }
}

async function remove() {
  const current = provider.value
  if (!current) return
  removing.value = true
  actionError.value = ''
  try {
    await disconnect(current.id)
    emit('back')
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not remove this connection.')
  } finally {
    removing.value = false
  }
}

// The model page.
const openRow = computed<Row | null>(() => {
  if (!openModelId.value) return null
  return savedRows.value.find(row => row.id === openModelId.value)
    || offeredRows.value.find(row => row.id === openModelId.value)
    || (() => {
      const model = unsavedOffered.value.find(item => item.id === openModelId.value)
      return model ? { id: model.id, name: model.name || model.id, context_length: model.context_length, saved: null } : null
    })()
})
const openModel = ref<KeyedModel | null>(null)
watch([openRow, () => store.failures], () => {
  const row = openRow.value
  const current = provider.value
  if (!row || !current) { openModel.value = null; return }
  const source = failureFor(current.id, row.id) || row.saved
  openModel.value = source
    ? JSON.parse(JSON.stringify(source))
    : {
        id: `${current.id}:${row.id}`, model_id: row.id, name: row.name, enabled: false,
        max_context_tokens: row.context_length || 128000, reasoning: { mode: 'none', levels: ['off'], default: 'off', quick_task: 'off', control: 'none' },
        content_policy_enabled: true, extra_body: {}, extra_system_prompt: '', reasoning_control_source: 'auto', last_test_results: {},
      }
}, { deep: true, immediate: true })
const openIsSaved = computed(() => Boolean(openRow.value?.saved))

async function testOpen() {
  const current = provider.value
  if (!current || !openRow.value) return
  actionError.value = ''
  try {
    await check(current.id, openRow.value, { turnOn: false })
  } catch (error) {
    actionError.value = errorDetail(error, 'The model check failed.')
  }
}
async function saveOpen() {
  const current = provider.value
  if (!current || !openModel.value || !openIsSaved.value) return
  actionError.value = ''
  try {
    await saveModel(current.id, openModel.value)
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not save model settings.')
  }
}
async function removeOpen() {
  const current = provider.value
  if (!current || !openRow.value) return
  try {
    await removeModel(current.id, openRow.value.id)
    openModelId.value = ''
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not remove this model.')
  }
}
function openModelPage(row: Row) {
  actionError.value = ''
  openModelId.value = row.id
}

/** One step back: model page → service page → list. */
function back() {
  if (openModelId.value) openModelId.value = ''
  else emit('back')
}
defineExpose({ back })

watch(() => provider.value?.id, (id, previous) => {
  if (id && id !== previous && !offered.value.length) void loadOffered()
})
onMounted(async () => {
  if (!store.loaded) await keyed.loadProviders().catch(() => {})
  if (provider.value) void loadOffered()
})
</script>

<template>
  <div v-if="provider && openRow && openModel" class="max-w-[640px]" data-testid="api-key-model-page">
    <ConnectionHeader :title="openModel.name || openRow.name" :icon="kind" @back="openModelId = ''" />
    <ProviderModelSetup
      :model="openModel"
      :is-new="!openIsSaved"
      :show-commit="false"
      :testable="openCatalog"
      :removable="openCatalog"
      :testing="testing(openRow)"
      :error="actionError"
      @test="testOpen"
      @save="saveOpen"
      @remove="removeOpen"
    />
  </div>

  <div v-else class="max-w-[640px]" data-testid="api-key-page">
    <ConnectionHeader :title="title" :icon="kind" @back="emit('back')" />

    <div v-if="!store.loaded" class="flex items-center gap-2 text-xs text-content-tertiary"><Spinner size="sm" /></div>

    <template v-else>
      <!-- The key -->
      <template v-if="!provider || editingKey">
        <p class="text-sm text-content-secondary">
          {{ kindInfo?.keyHelp }}
          <button type="button" class="ml-1 text-accent-hi hover:text-accent hover:underline" @click="openKeyPage">Get an API key ↗</button>
        </p>
        <h4 class="mt-7 text-xs font-semibold text-content-secondary">API key</h4>
        <div class="mt-2 flex items-center gap-2">
          <input
            v-model="keyDraft"
            type="password"
            autocomplete="off"
            spellcheck="false"
            :disabled="connecting"
            :autofocus="allowsAutofocus"
            placeholder="Paste API key"
            aria-label="API key"
            data-testid="api-key-input"
            class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60 disabled:opacity-50"
            @keydown.enter="saveKey"
          />
          <Button size="sm" :disabled="!keyDraft.trim()" :loading="connecting" data-testid="api-key-connect" @click="saveKey">{{ provider ? 'Save' : 'Connect' }}</Button>
          <Button v-if="provider" size="sm" variant="ghost" :disabled="connecting" @click="cancelKeyEdit">Cancel</Button>
        </div>
        <p v-if="keyError" class="mt-2 text-xs text-red-400" data-testid="api-key-error">{{ keyError }}</p>
      </template>
      <div v-else>
        <SettingRow label="API key" description="Saved">
          <span class="flex items-center gap-1.5 text-xs text-content-tertiary"><span class="h-2 w-2 rounded-full" :class="provider.last_test_passed === false ? 'bg-red-500' : 'bg-green-500'" />{{ provider.last_test_passed === false ? 'Check failed' : 'Connected' }}</span>
          <Button size="sm" variant="secondary" data-testid="api-key-change" @click="editingKey = true">Change key</Button>
        </SettingRow>
      </div>

      <!-- The models -->
      <template v-if="provider">
        <h4 class="mt-8 text-xs font-semibold text-content-secondary">Show in model menu</h4>
        <p v-if="openCatalog && !anyOn" class="mt-1 text-xs text-content-tertiary">Turn on the models you want to use. Stimma tests each one first.</p>

        <div class="mt-2 divide-y divide-edge-subtle" data-testid="api-key-models">
          <div v-for="row in [...savedRows, ...offeredRows]" :key="row.id" class="py-2.5" :data-testid="`api-key-model-${row.id}`">
            <div class="flex items-center gap-3">
              <button type="button" class="min-w-0 flex-1 rounded-md text-left focus-visible:outline-none focus-visible:ring-2 ring-accent/60" @click="openModelPage(row)">
                <span class="block truncate text-[13px] text-content underline-offset-2 hover:underline">{{ row.name }}</span>
                <span class="mt-0.5 flex min-w-0 items-center gap-1.5 text-[11px] text-content-tertiary">
                  <span class="h-1.5 w-1.5 shrink-0 rounded-full" :class="statusOf(row).dot" />
                  <span class="truncate">{{ statusOf(row).text }}</span>
                </span>
              </button>
              <Toggle
                :model-value="isOn(row) || testing(row)"
                :disabled="Boolean(failed(row)) || (openCatalog && Boolean(store.testing))"
                :label="row.name"
                @update:model-value="toggle(row, $event)"
              />
            </div>
          </div>
        </div>

        <template v-if="openCatalog">
          <div v-if="loadingOffered" class="mt-4 flex items-center gap-2 text-xs text-content-tertiary"><Spinner size="sm" /></div>
          <p v-else-if="offeredError" class="mt-3 text-xs text-red-400">{{ offeredError }}</p>
          <div v-else-if="needsSearch || search" class="mt-4">
            <input
              v-model="search"
              type="search"
              :placeholder="`Find a model (${unsavedOffered.length} more)`"
              aria-label="Find a model"
              data-testid="api-key-search"
              class="w-full rounded-md bg-field px-3 py-2 text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60"
            />
            <p v-if="search.trim() && !offeredRows.length" class="mt-2 text-xs text-content-tertiary">No matching models.</p>
            <p v-else-if="moreMatches" class="mt-2 text-xs text-content-tertiary">{{ moreMatches }} more match. Keep typing to narrow the list.</p>
          </div>
        </template>

        <p v-if="actionError" class="mt-3 text-xs text-red-400">{{ actionError }}</p>

        <div class="mt-8 flex gap-2">
          <Button variant="danger-ghost" size="sm" :loading="removing" data-testid="api-key-remove" @click="remove"><TrashIcon class="mr-1 h-icon-nav w-icon-nav" />Remove</Button>
        </div>
      </template>
    </template>
  </div>
</template>
