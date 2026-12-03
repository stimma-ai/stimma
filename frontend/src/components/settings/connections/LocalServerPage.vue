<script setup lang="ts">
// One local server. Its models are listed off; turning one on checks it first,
// one model at a time. A model that fails can't be turned on. A model's own
// page is the app's ProviderModelSetup.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { TrashIcon } from '@heroicons/vue/24/outline'
import { useLocalModels, errorDetail, type ProviderModel, type ServedModel } from '../../../composables/useLocalModels'
import { useAIConnections } from '../../../composables/useAIConnections'
import { useAvailableModels } from '../../../composables/useAvailableModels'
import { hasUsableLlmModel } from '../../../utils/settingsReadiness'
import Button from '../../ui/Button.vue'
import Spinner from '../../ui/Spinner.vue'
import Toggle from '../../ui/Toggle.vue'
import SettingRow from '../SettingRow.vue'
import ProviderModelSetup from '../ProviderModelSetup.vue'
import ConnectionHeader from './ConnectionHeader.vue'
import CheckChips from './CheckChips.vue'

const props = defineProps<{ providerId: string }>()
const emit = defineEmits<{ back: [] }>()

const local = useLocalModels()
const { store, providerById, servedModels, check, setEnabled, failureFor, isTesting, saveModel, removeModel, removeServer, loadProviders } = local
const { anyConnected } = useAIConnections()
const { models: catalog, fetchModels } = useAvailableModels()

const provider = computed(() => providerById(props.providerId))
const served = ref<ServedModel[]>([])
const loadingServed = ref(true)
const listError = ref('')
const actionError = ref('')
const openModelId = ref('')
const removing = ref(false)
const now = ref(Date.now())
let clock: ReturnType<typeof setInterval> | null = null

interface Row { id: string; name: string; context_length?: number | null; saved: ProviderModel | null; notServed: boolean }

const rows = computed<Row[]>(() => {
  const saved = provider.value?.models || []
  const byId = new Map(saved.map(model => [model.model_id, model]))
  const list: Row[] = served.value.map(model => ({
    id: model.id, name: model.name || model.id, context_length: model.context_length, saved: byId.get(model.id) || null, notServed: false,
  }))
  const servedIds = new Set(served.value.map(model => model.id))
  for (const model of saved) {
    if (!servedIds.has(model.model_id) && !loadingServed.value) {
      list.push({ id: model.model_id, name: model.name, saved: model, notServed: true })
    }
  }
  return list
})
const anyOn = computed(() => rows.value.some(row => row.saved?.enabled && row.saved.last_test_passed))
const elapsed = computed(() => store.testing ? Math.max(0, Math.round((now.value - store.testing.startedAt) / 1000)) : 0)

function failed(row: Row) {
  const failure = failureFor(props.providerId, row.id)
  if (failure) return failure
  return row.saved?.last_test_passed === false ? row.saved : null
}
function isOn(row: Row) {
  return Boolean(row.saved?.enabled && row.saved.last_test_passed && !failed(row) && !row.notServed)
}
function statusOf(row: Row) {
  if (isTesting(props.providerId, row.id)) return { dot: '', text: `Testing… ${elapsed.value}s` }
  const failure = failed(row)
  if (failure) return { dot: 'bg-red-500', text: failure.last_error || 'Failed' }
  if (row.notServed) return { dot: 'bg-amber-500', text: 'Not served' }
  if (row.saved?.last_test_passed) {
    return { dot: 'bg-green-500', text: row.saved.reasoning?.mode && row.saved.reasoning.mode !== 'none' ? 'Ready · Thinking' : 'Ready' }
  }
  return { dot: 'bg-content-muted', text: 'Not tested' }
}

function othersAvailable() {
  return anyConnected() || hasUsableLlmModel(catalog.value as any[], { stimmaCloudUsable: false })
}

async function toggle(row: Row, on: boolean) {
  actionError.value = ''
  try {
    if (!on) return await setEnabled(props.providerId, row.id, false)
    if (row.saved?.last_test_passed && !failed(row)) return await setEnabled(props.providerId, row.id, true, othersAvailable())
    await check(props.providerId, row, { turnOn: true, othersAvailable: othersAvailable() })
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not save this model.')
  }
}

// The model page.
const openRow = computed(() => rows.value.find(row => row.id === openModelId.value) || null)
const openModel = ref<ProviderModel | null>(null)
watch([openRow, () => store.failures], () => {
  const row = openRow.value
  if (!row) { openModel.value = null; return }
  const source = failureFor(props.providerId, row.id) || row.saved
  openModel.value = source
    ? JSON.parse(JSON.stringify(source))
    : {
        id: `${props.providerId}:${row.id}`, model_id: row.id, name: row.name, enabled: false,
        max_context_tokens: row.context_length || 128000, reasoning: { mode: 'none', levels: ['off'], default: 'off', quick_task: 'off', control: 'none' },
        content_policy_enabled: true, extra_body: {}, extra_system_prompt: '', reasoning_control_source: 'auto', last_test_results: {},
      }
}, { deep: true, immediate: true })
const openIsSaved = computed(() => Boolean(openRow.value?.saved))

async function testOpen() {
  if (!openRow.value) return
  actionError.value = ''
  try {
    await check(props.providerId, openRow.value, { turnOn: false })
  } catch (error) {
    actionError.value = errorDetail(error, 'The model check failed.')
  }
}
async function saveOpen() {
  if (!openModel.value || !openIsSaved.value) return
  actionError.value = ''
  try {
    await saveModel(props.providerId, openModel.value)
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not save model settings.')
  }
}
async function removeOpen() {
  if (!openRow.value) return
  try {
    await removeModel(props.providerId, openRow.value.id)
    openModelId.value = ''
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not remove this model.')
  }
}

async function remove() {
  removing.value = true
  try {
    await removeServer(props.providerId)
    emit('back')
  } catch (error) {
    actionError.value = errorDetail(error, 'Could not remove this server.')
  } finally {
    removing.value = false
  }
}

async function loadServed() {
  loadingServed.value = true
  listError.value = ''
  try {
    served.value = await servedModels(props.providerId)
  } catch (error) {
    listError.value = errorDetail(error, 'Could not reach this server.')
  } finally {
    loadingServed.value = false
  }
}

function back() {
  if (openModelId.value) openModelId.value = ''
  else emit('back')
}
defineExpose({ back })

onMounted(() => {
  if (!provider.value) void loadProviders().catch(() => {})
  void fetchModels(null)
  void loadServed()
  clock = setInterval(() => { now.value = Date.now() }, 1000)
})
onBeforeUnmount(() => { if (clock) clearInterval(clock) })
</script>

<template>
  <div v-if="provider && openRow && openModel" class="max-w-[640px]" data-testid="local-model-page">
    <ConnectionHeader :title="openModel.name || openRow.name" icon="local" @back="openModelId = ''" />
    <ProviderModelSetup
      :model="openModel"
      :is-new="!openIsSaved"
      :show-commit="false"
      :testing="isTesting(providerId, openRow.id)"
      :error="actionError"
      @test="testOpen"
      @save="saveOpen"
      @remove="removeOpen"
    />
  </div>

  <div v-else-if="provider" class="max-w-[640px]" data-testid="local-server-page">
    <ConnectionHeader :title="provider.name" icon="local" @back="emit('back')" />
    <div>
      <SettingRow label="Address" :description="provider.base_url">
        <span v-if="listError" class="flex items-center gap-1.5 text-xs text-content-tertiary"><span class="h-2 w-2 rounded-full bg-red-500" />Unavailable</span>
        <span v-else-if="!loadingServed" class="flex items-center gap-1.5 text-xs text-content-tertiary"><span class="h-2 w-2 rounded-full bg-green-500" />Connected</span>
      </SettingRow>
    </div>

    <h4 class="mt-8 text-xs font-semibold text-content-secondary">Show in model menu</h4>
    <p v-if="!anyOn && rows.length" class="mt-1 text-xs text-content-tertiary">Turn on the models you want to use. Stimma tests each one first.</p>
    <div v-if="loadingServed" class="mt-4 flex items-center gap-2 text-xs text-content-tertiary"><Spinner size="sm" /></div>
    <p v-else-if="listError" class="mt-2 text-xs text-red-400">{{ listError }}</p>
    <div v-else class="mt-2 divide-y divide-edge-subtle">
      <div v-for="row in rows" :key="row.id" class="py-2.5" :data-testid="`local-model-${row.id}`">
        <div class="flex items-center gap-3">
          <button type="button" class="min-w-0 flex-1 text-left focus-visible:outline-none focus-visible:ring-2 ring-accent/60 rounded-md" @click="openModelId = row.id">
            <span class="block truncate text-[13px] text-content underline-offset-2 hover:underline">{{ row.name }}</span>
            <span class="mt-0.5 flex min-w-0 items-center gap-1.5 text-[11px] text-content-tertiary">
              <Spinner v-if="isTesting(providerId, row.id)" size="sm" />
              <span v-else class="h-1.5 w-1.5 shrink-0 rounded-full" :class="statusOf(row).dot" />
              <span class="truncate" :class="isTesting(providerId, row.id) ? 'font-mono tabular-nums' : ''">{{ statusOf(row).text }}</span>
            </span>
          </button>
          <Toggle
            :model-value="isOn(row) || isTesting(providerId, row.id)"
            :disabled="Boolean(failed(row)) || Boolean(store.testing) || (row.notServed && !isOn(row))"
            :label="row.name"
            @update:model-value="toggle(row, $event)"
          />
        </div>
        <CheckChips v-if="isTesting(providerId, row.id)" class="mt-2" :results="{}" testing />
      </div>
    </div>
    <p v-if="actionError" class="mt-3 text-xs text-red-400">{{ actionError }}</p>

    <div class="mt-8 flex gap-2">
      <Button variant="danger-ghost" size="sm" :loading="removing" data-testid="local-remove" @click="remove"><TrashIcon class="mr-1 h-icon-nav w-icon-nav" />Remove</Button>
    </div>
  </div>

  <div v-else class="max-w-[640px]">
    <ConnectionHeader title="Local models" icon="local" @back="emit('back')" />
    <Spinner v-if="!store.loaded" size="sm" />
  </div>
</template>
