<script setup lang="ts">
// Setup, step 1: connect your AI. Three plan tiles, then two quieter ways in
// (local models, an API key). Every sign-in happens in place: the steps open
// under the tile or button that started them, and close into a connected
// tile or row.
import { computed, onMounted, ref, watch } from 'vue'
import { PLAN_KINDS, useAIConnections, type PlanKind } from '../../composables/useAIConnections'
import { errorDetail, serverHost, type LocalProvider, type ServedModel } from '../../composables/useLocalModels'
import { useLocalServerSetup, missingCapability, LOCAL_REQUIREMENT } from '../../composables/useLocalServerSetup'
import { apiKeyKind, isKeyConnected, useApiKeyModels } from '../../composables/useApiKeyModels'
import { useViewport } from '../../composables/useViewport'
import Button from '../ui/Button.vue'
import ProgressBar from '../ui/ProgressBar.vue'
import ProviderBrandIcon from '../models/ProviderBrandIcon.vue'
import ChatGPTPlanNotice from '../settings/connections/ChatGPTPlanNotice.vue'
import LocalModelChoice from '../settings/connections/LocalModelChoice.vue'
import PlanTile from './PlanTile.vue'
import PlanSetup from './PlanSetup.vue'

const emit = defineEmits<{ changed: [] }>()

const { store: plans, refresh: refreshPlans } = useAIConnections()
const setup = useLocalServerSetup()
const local = setup.local
const keyed = useApiKeyModels()
const { allowsAutofocus } = useViewport()

// What's open under the tiles or buttons: a plan, 'local' or 'key'.
const open = ref<'' | PlanKind | 'local' | 'key'>('')
const flash = ref('')
const isPlan = (value: string): value is PlanKind => (PLAN_KINDS as string[]).includes(value)
const planOpen = computed(() => isPlan(open.value) ? open.value : null)
const caret = computed(() => ({ claude: '16.67%', chatgpt: '50%', antigravity: '83.33%', local: '25%', key: '75%' } as Record<string, string>)[open.value] || '50%')

function close() {
  open.value = ''
}

function pickPlan(kind: PlanKind) {
  open.value = open.value === kind ? '' : kind
}

function planConnected(kind: PlanKind) {
  const done = open.value === kind
  if (done) open.value = ''
  flash.value = kind
  setTimeout(() => { if (flash.value === kind) flash.value = '' }, 700)
  emit('changed')
}

// ── Local models ─────────────────────────────────────────────────────────
const QUICK: [string, string][] = [['LM Studio', 'localhost:1234'], ['Ollama', 'localhost:11434'], ['vLLM', 'localhost:8000']]
const address = ref('')
const adding = ref(false)
const localError = ref('')
// Several models on a server: the one whose model is being chosen.
const choosing = ref<null | { providerId: string; created: boolean; models: ServedModel[] }>(null)

const servers = computed<LocalProvider[]>(() => local.store.providers.filter(provider => provider.enabled !== false))

function openLocal() {
  if (open.value === 'local') return cancelLocal()
  cancelLocal()
  open.value = 'local'
  address.value = ''
  localError.value = ''
}

async function addServer() {
  const typed = address.value.trim()
  if (!typed || adding.value) return
  adding.value = true
  localError.value = ''
  try {
    const result = await setup.add(typed)
    if (result.choose) {
      choosing.value = { providerId: result.provider.id, created: result.created, models: result.served }
    } else if (!result.served.length) {
      if (result.created) await setup.dismiss(result.provider.id).catch(() => {})
      localError.value = 'No models found on this server.'
    } else {
      open.value = ''
      emit('changed')
    }
  } catch (error) {
    localError.value = errorDetail(error, 'Could not reach that server.')
  } finally {
    adding.value = false
  }
}

async function chooseOn(providerId: string) {
  let models = setup.state.served[providerId]
  if (!models) {
    try { models = await setup.listServed(providerId) } catch { return }
  }
  open.value = 'local'
  localError.value = ''
  choosing.value = { providerId, created: false, models }
}

async function pick(model: ServedModel) {
  const providerId = choosing.value?.providerId
  if (!providerId) return
  choosing.value = null
  open.value = ''
  await setup.use(providerId, model).catch(() => {})
  emit('changed')
}

async function cancelLocal() {
  const current = choosing.value
  choosing.value = null
  if (open.value === 'local') open.value = ''
  if (current?.created) await setup.dismiss(current.providerId).catch(() => {})
}

async function retry(providerId: string) {
  await setup.retry(providerId)?.catch(() => {})
  emit('changed')
}

async function remove(providerId: string) {
  await setup.dismiss(providerId).catch(() => {})
  emit('changed')
}

function serverName(server: LocalProvider) {
  const host = serverHost(server.base_url)
  return server.name && server.name !== host ? `${server.name} · ${host}` : host
}

interface ServerRow { id: string; name: string; detail: string; state: 'testing' | 'failed' | 'ready' | 'idle'; failure: string; several: boolean }

const serverRows = computed<ServerRow[]>(() => servers.value
  .filter(server => server.id !== choosing.value?.providerId)
  .map(server => {
    const testing = local.store.testing[server.id]?.modelId || ''
    const failed = testing ? null : setup.failedPick(server.id)
    const on = server.models.filter(model => model.enabled && model.last_test_passed && model.served !== false)
    const served = setup.state.served[server.id] || []
    const nameOf = (id: string) => served.find(model => model.id === id)?.name || id
    return {
      id: server.id,
      name: serverName(server),
      detail: testing ? nameOf(testing) : failed ? failed.name || nameOf(failed.model_id) : on.map(model => model.name).join(', '),
      state: testing ? 'testing' : failed ? 'failed' : on.length ? 'ready' : 'idle',
      failure: failed ? `${LOCAL_REQUIREMENT} ${missingCapability(failed)}` : '',
      several: served.length > 1,
    }
  }))

// ── API key ──────────────────────────────────────────────────────────────
const KEY_KINDS = ['openrouter', 'openai', 'anthropic', 'google', 'together']
function serviceName(kind: string) {
  return (apiKeyKind(kind)?.name || kind).replace(/ API key$/, '')
}
const keyKind = ref('openrouter')
const keyText = ref('')
const keyBusy = ref(false)
const keyError = ref('')
// The service just connected (or the connected row opened).
const keyDone = ref('')
const keyInfo = computed(() => apiKeyKind(keyKind.value))
const keyRows = computed(() => keyed.store.providers.filter(isKeyConnected))

function openKey(doneKind = '') {
  if (open.value === 'key' && !doneKind) return close()
  void cancelLocal()
  open.value = 'key'
  keyText.value = ''
  keyError.value = ''
  keyDone.value = doneKind
}

async function connectKey() {
  const key = keyText.value.trim()
  if (!key || keyBusy.value) return
  keyBusy.value = true
  keyError.value = ''
  try {
    await keyed.connect(keyKind.value, key)
    keyText.value = ''
    keyDone.value = keyKind.value
    emit('changed')
  } catch (error) {
    keyError.value = errorDetail(error, `Could not connect ${serviceName(keyKind.value)}.`)
  } finally {
    keyBusy.value = false
  }
}

async function getKey() {
  const url = keyInfo.value?.keyUrl
  if (!url) return
  try {
    const { desktop } = await import('../../desktop')
    await desktop.openExternal(url)
  } catch {
    window.open(url, '_blank', 'noopener,noreferrer')
  }
}

// Leaving a plan, local or key panel for another closes the one before.
watch(open, (next, previous) => {
  if (previous === 'local' && next !== 'local') void cancelLocal()
})

// A model test ending changes whether AI is ready.
watch(() => Object.keys(local.store.testing).join(), (now, before) => {
  if (before && before !== now) emit('changed')
})

onMounted(() => {
  void refreshPlans()
  void local.loadProviders().catch(() => {})
  void keyed.loadProviders().catch(() => {})
})
</script>

<template>
  <div data-testid="connect-ai-step">
    <div class="text-center">
      <img src="/logo.svg" class="mx-auto h-11 w-11" alt="" />
      <h1 class="mt-4 font-brand text-[34px] font-semibold leading-[1.15] tracking-tight text-content compact:text-[28px]">Connect your AI</h1>
      <p class="mx-auto mt-2.5 max-w-[440px] text-[14px] leading-relaxed text-content-secondary">Sign in with your Claude, ChatGPT, or Google AI plan, or configure a local model.</p>
    </div>

    <!-- Plans -->
    <div class="mt-7 grid grid-cols-3 gap-3 compact:gap-2">
      <PlanTile
        v-for="kind in PLAN_KINDS"
        :key="kind"
        :kind="kind"
        :status="plans.connections[kind]"
        :active="open === kind && plans.connections[kind]?.state !== 'connected'"
        :dim="!!planOpen && planOpen !== kind"
        :flash="flash === kind"
        @pick="pickPlan(kind)"
      />
    </div>

    <div v-if="planOpen" class="relative mt-3">
      <span class="absolute -top-[5px] h-2.5 w-2.5 -translate-x-1/2 rotate-45 border-l border-t border-edge bg-surface-raised" :style="{ left: caret }" />
      <div class="rounded-lg border border-edge bg-surface-raised px-4 py-3.5">
        <PlanSetup :key="planOpen" :kind="planOpen" @connected="planConnected(planOpen)" @close="close" />
      </div>
    </div>

    <ChatGPTPlanNotice v-if="plans.connections.chatgpt?.state === 'connected'" class="mt-3" />

    <!-- Servers and keys, once there are any -->
    <div v-if="serverRows.length || keyRows.length" class="mt-4 space-y-1.5">
      <div
        v-for="row in serverRows"
        :key="row.id"
        :data-testid="`setup-server-${row.id}`"
        :data-state="row.state"
        class="rounded-lg border px-3.5 py-2.5 transition-colors duration-150"
        :class="row.state === 'testing' ? 'border-accent/40 bg-accent/[0.06]' : row.state === 'failed' ? 'border-red-500/40 bg-red-500/[0.05]' : row.state === 'idle' ? 'border-edge bg-surface-raised/50' : 'border-green-500/40 bg-green-500/[0.06]'"
      >
        <div class="flex items-center gap-3">
          <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-overlay-subtle"><ProviderBrandIcon provider="local" size="sm" /></span>
          <span class="min-w-0 flex-1">
            <span class="block truncate text-[13px] text-content">{{ row.name }}</span>
            <span v-if="row.detail" class="block truncate text-xs text-content-tertiary">{{ row.detail }}</span>
          </span>
          <span v-if="row.state === 'testing'" class="text-xs font-medium text-accent-hi">Testing…</span>
          <span v-else-if="row.state === 'failed'" class="text-xs font-medium text-red-400">Not compatible</span>
          <span v-else-if="row.state === 'ready'" class="flex items-center gap-1.5 text-xs font-medium text-green-400"><span class="h-2 w-2 rounded-full bg-green-500" />Ready</span>
          <button v-else-if="row.several" type="button" class="text-xs font-medium text-content hover:underline" @click="chooseOn(row.id)">Pick a model</button>
        </div>
        <div v-if="row.state === 'testing'" class="mt-2.5 pl-11">
          <ProgressBar indeterminate />
          <p class="mt-1.5 text-xs text-content-tertiary">Testing model capabilities. This may take a moment.</p>
        </div>
        <div v-else-if="row.state === 'failed'" class="mt-2 pl-11 text-xs">
          <p class="text-content-secondary" data-testid="setup-server-failure">{{ row.failure }}</p>
          <div class="mt-2 flex gap-3">
            <button v-if="row.several" type="button" class="font-medium text-content hover:underline" @click="chooseOn(row.id)">Pick another model</button>
            <button v-else type="button" class="font-medium text-content hover:underline" :disabled="Boolean(local.store.testing[row.id])" @click="retry(row.id)">Test again</button>
            <button type="button" class="text-content-tertiary transition-colors duration-150 hover:text-content" @click="remove(row.id)">Remove</button>
          </div>
        </div>
      </div>

      <button
        v-for="provider in keyRows"
        :key="provider.id"
        type="button"
        :data-testid="`setup-key-${provider.kind}`"
        class="flex w-full items-center gap-3 rounded-lg border border-green-500/40 bg-green-500/[0.06] px-3.5 py-2.5 text-left focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
        @click="openKey(provider.kind)"
      >
        <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-overlay-subtle"><ProviderBrandIcon :provider="provider.kind" size="sm" /></span>
        <span class="min-w-0 flex-1 truncate text-[13px] text-content">{{ serviceName(provider.kind) }} <span class="text-content-tertiary">· ••••••••••••</span></span>
        <span class="flex items-center gap-1.5 text-xs font-medium text-green-400"><span class="h-2 w-2 rounded-full bg-green-500" />Connected</span>
      </button>
    </div>

    <!-- Quieter ways in -->
    <div class="mt-4 grid grid-cols-2 gap-3 compact:gap-2">
      <button
        type="button"
        data-testid="setup-local"
        class="flex items-center gap-3 rounded-lg border px-3.5 py-3 text-left transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 compact:px-2.5"
        :class="open === 'local' ? 'border-accent/60 bg-surface-raised' : 'border-edge-subtle hover:border-edge hover:bg-surface-raised/60'"
        @click="openLocal"
      >
        <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-overlay-subtle text-content-secondary"><ProviderBrandIcon provider="local" size="sm" /></span>
        <span class="min-w-0">
          <span class="block text-[13px] font-medium text-content">{{ servers.length ? 'Add another server' : 'Local models' }}</span>
          <span class="block truncate text-[11.5px] text-content-tertiary">Ollama, LM Studio, vLLM…</span>
        </span>
      </button>
      <button
        type="button"
        data-testid="setup-key"
        class="flex items-center gap-3 rounded-lg border px-3.5 py-3 text-left transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 compact:px-2.5"
        :class="open === 'key' ? 'border-accent/60 bg-surface-raised' : 'border-edge-subtle hover:border-edge hover:bg-surface-raised/60'"
        @click="openKey()"
      >
        <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-overlay-subtle text-content-secondary">
          <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke-width="1.75" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M15.75 5.25a3 3 0 0 1 3 3m3 0a6 6 0 0 1-7.03 5.91c-.57-.1-1.17.03-1.58.44L10.5 17.25H8.25v2.25H6v2.25H2.25v-2.82c0-.6.24-1.17.66-1.6l6.47-6.46c.41-.41.54-1.01.44-1.58A6 6 0 1 1 21.75 8.25Z" /></svg>
        </span>
        <span class="min-w-0">
          <span class="block text-[13px] font-medium text-content">Use an API key</span>
          <span class="block truncate text-[11.5px] text-content-tertiary">OpenRouter, OpenAI, Anthropic…</span>
        </span>
      </button>
    </div>

    <!-- Local: the address, or which model -->
    <div v-if="open === 'local'" class="relative mt-3">
      <span class="absolute -top-[5px] h-2.5 w-2.5 -translate-x-1/2 rotate-45 border-l border-t border-edge bg-surface-raised" :style="{ left: caret }" />
      <div class="rounded-lg border border-edge bg-surface-raised px-4 py-3.5">
        <LocalModelChoice v-if="choosing" :provider-id="choosing.providerId" :models="choosing.models" @pick="pick" @cancel="cancelLocal" />
        <template v-else>
          <div class="text-[13px] text-content">Server address</div>
          <div class="mt-2 flex items-center gap-2">
            <input
              v-model="address"
              :disabled="adding"
              :autofocus="allowsAutofocus"
              placeholder="localhost:1234"
              autocomplete="off"
              spellcheck="false"
              data-testid="setup-local-address"
              class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60 disabled:opacity-50"
              @keydown.enter="addServer"
            />
            <Button size="sm" :disabled="!address.trim()" :loading="adding" data-testid="setup-local-add" @click="addServer">Add</Button>
          </div>
          <div class="mt-2 flex flex-wrap items-center gap-1.5 text-[11px] text-content-tertiary">
            <button v-for="[name, value] in QUICK" :key="name" type="button" class="rounded-md bg-overlay-subtle px-2 py-0.5 transition-colors duration-150 hover:text-content" @click="address = value">
              {{ name }} <span class="font-mono text-content-muted">{{ value }}</span>
            </button>
          </div>
          <p v-if="localError" class="mt-2 text-xs text-red-400">{{ localError }}</p>
        </template>
      </div>
    </div>

    <!-- API key: pick the service, paste, connected -->
    <div v-if="open === 'key'" class="relative mt-3">
      <span class="absolute -top-[5px] h-2.5 w-2.5 -translate-x-1/2 rotate-45 border-l border-t border-edge bg-surface-raised" :style="{ left: caret }" />
      <div class="rounded-lg border border-edge bg-surface-raised px-4 py-3.5">
        <div v-if="keyDone" class="flex items-center gap-2.5 text-[13px]" data-testid="setup-key-done">
          <span class="flex h-5 w-5 items-center justify-center rounded-full bg-green-500 text-white"><svg class="h-3 w-3" fill="none" viewBox="0 0 24 24" stroke-width="3.2" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="m5 13 4 4L19 7" /></svg></span>
          <span class="flex-1 font-medium text-content">{{ serviceName(keyDone) }} connected</span>
          <button type="button" class="text-xs text-content-tertiary transition-colors duration-150 hover:text-content" @click="close">Done</button>
        </div>
        <template v-else>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="kind in KEY_KINDS"
              :key="kind"
              type="button"
              :data-testid="`setup-key-kind-${kind}`"
              class="flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs transition-colors duration-150"
              :class="keyKind === kind ? 'border-accent/60 bg-accent/10 text-content' : 'border-edge-subtle text-content-secondary hover:text-content'"
              @click="keyKind = kind; keyError = ''"
            >
              <ProviderBrandIcon :provider="kind" size="sm" />{{ serviceName(kind) }}
            </button>
          </div>
          <div class="mt-3 flex items-center gap-2">
            <input
              v-model="keyText"
              type="password"
              autocomplete="off"
              :placeholder="`Paste your ${serviceName(keyKind)} key`"
              :disabled="keyBusy"
              data-testid="setup-key-input"
              class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60 disabled:opacity-50"
              @keydown.enter="connectKey"
            />
            <Button size="sm" :disabled="!keyText.trim()" :loading="keyBusy" data-testid="setup-key-connect" @click="connectKey">Connect</Button>
          </div>
          <p class="mt-2 text-xs text-content-tertiary">You pay {{ serviceName(keyKind) }} for what you use. <button type="button" class="text-content-secondary underline-offset-2 hover:underline" @click="getKey">Get a key</button></p>
          <p v-if="keyError" class="mt-2 text-xs text-red-400">{{ keyError }}</p>
        </template>
      </div>
    </div>
  </div>
</template>
