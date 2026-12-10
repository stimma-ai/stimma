/**
 * Hosted AI services reached with an API key (OpenRouter, OpenAI, Anthropic…).
 *
 * Two kinds of catalog:
 *  - fixed services (OpenAI, Anthropic, Gemini, xAI) come with a curated
 *    model list, all on once the key is saved; switching one off or on is a
 *    plain save.
 *  - open catalogs (OpenRouter, Together AI, Fireworks AI) list hundreds of
 *    models; each starts off, and turning one on runs the model check first,
 *    one model at a time, like a local server's models.
 *
 * Every change is saved as it happens through the /models/providers
 * endpoints, so leaving a page never loses a model that was turned on. A
 * failed check can't be saved (the server keeps only models that pass), so
 * failures live here for the session.
 */
import { reactive } from 'vue'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { refreshAvailableModels } from './useAvailableModels'

export interface CheckResult { passed?: boolean; elapsed_ms?: number; error?: string; detail?: string }

export interface KeyedModel {
  id: string
  model_id: string
  name: string
  enabled: boolean
  served?: boolean
  max_context_tokens: number
  reasoning?: { mode?: string; control?: string; levels?: string[]; default?: string; quick_task?: string }
  last_tested_at?: string | null
  last_test_passed?: boolean | null
  last_error?: string | null
  last_test_results?: Record<string, CheckResult>
  [key: string]: any
}

export interface KeyedProvider {
  id: string
  kind: string
  name: string
  base_url: string
  enabled: boolean
  api_key_set?: boolean
  last_test_passed?: boolean | null
  last_error?: string | null
  models: KeyedModel[]
}

export interface CatalogModel { id: string; name: string; context_length?: number | null }

export interface ApiKeyKind {
  id: string
  name: string
  description: string
  keyHelp: string
  keyUrl: string
  /** Hundreds of models; each is checked before it can be on. */
  openCatalog: boolean
  /** The AI a fixed service's key runs, by the name people call it ("Claude"). */
  ai?: string
}

export const API_KEY_KINDS: ApiKeyKind[] = [
  { id: 'openrouter', name: 'OpenRouter', description: 'Hundreds of models with one key.', keyHelp: 'Create or manage keys in your OpenRouter account.', keyUrl: 'https://openrouter.ai/settings/keys', openCatalog: true },
  { id: 'together', name: 'Together AI', description: '', keyHelp: 'Create or manage keys in your Together AI account.', keyUrl: 'https://api.together.ai/settings/api-keys', openCatalog: true },
  { id: 'fireworks', name: 'Fireworks AI', description: '', keyHelp: 'Create or manage keys in your Fireworks AI account.', keyUrl: 'https://app.fireworks.ai/settings/users/api-keys', openCatalog: true },
  { id: 'openai', name: 'OpenAI API key', description: '', keyHelp: 'Create or manage keys in the OpenAI Platform.', keyUrl: 'https://platform.openai.com/api-keys', openCatalog: false, ai: 'GPT' },
  { id: 'anthropic', name: 'Anthropic API key', description: '', keyHelp: 'Create or manage keys in the Claude Console.', keyUrl: 'https://platform.claude.com/settings/keys', openCatalog: false, ai: 'Claude' },
  { id: 'google', name: 'Gemini API key', description: '', keyHelp: 'Create or manage keys in Google AI Studio.', keyUrl: 'https://aistudio.google.com/app/apikey', openCatalog: false, ai: 'Gemini' },
  { id: 'xai', name: 'xAI API key', description: '', keyHelp: 'Create or manage keys in the xAI Console.', keyUrl: 'https://console.x.ai/', openCatalog: false, ai: 'Grok' },
]

export function apiKeyKind(kind: string): ApiKeyKind | null {
  return API_KEY_KINDS.find(item => item.id === kind) || null
}

const KEYED = new Set(API_KEY_KINDS.map(kind => kind.id))

const store = reactive({
  providers: [] as KeyedProvider[],
  loaded: false,
  /** `${providerId}\n${modelId}` -> the failed check, for this session. */
  failures: {} as Record<string, KeyedModel>,
  /** The one check running anywhere in the app. */
  testing: null as null | { providerId: string; modelId: string; startedAt: number },
})

function api() { return getApiBase() }
function failureKey(providerId: string, modelId: string) { return `${providerId}\n${modelId}` }
function clone<T>(value: T): T { return JSON.parse(JSON.stringify(value)) }
function path(providerId: string) { return `${api()}/models/providers/${encodeURIComponent(providerId)}` }

export function errorDetail(error: any, fallback: string): string {
  const detail = error?.response?.data?.detail
  return typeof detail === 'string' && detail ? detail : fallback
}

/** A model that is in the model menu now. */
export function isInMenu(provider: KeyedProvider, model: KeyedModel): boolean {
  if (!model.enabled || model.served === false) return false
  // Open-catalog models are saved only after a check; fixed ones need none.
  return apiKeyKind(provider.kind)?.openCatalog ? model.last_test_passed === true : true
}

/**
 * The service is connected: its key is saved. A key saved while the service's
 * model list couldn't be fetched still counts; its starter models are on.
 */
export function isKeyConnected(provider: KeyedProvider | null | undefined): boolean {
  return Boolean(provider && (provider.api_key_set || provider.models.length))
}

export function modelsInMenu(provider: KeyedProvider | null): KeyedModel[] {
  return provider ? provider.models.filter(model => isInMenu(provider, model)) : []
}

async function loadProviders() {
  const { data } = await axios.get(`${api()}/models/providers`)
  store.providers = (data?.providers || []).filter((provider: KeyedProvider) => KEYED.has(provider.kind))
  store.loaded = true
  return store.providers
}

function providerFor(kind: string) {
  return store.providers.find(provider => provider.kind === kind) || null
}

function providerById(id: string) {
  return store.providers.find(provider => provider.id === id) || null
}

function replaceProvider(provider: KeyedProvider) {
  const index = store.providers.findIndex(item => item.id === provider.id)
  if (index === -1) store.providers.push(provider)
  else store.providers.splice(index, 1, provider)
}

/** Save a key for a service; a new one is created with no open-catalog model on. */
async function connect(kind: string, apiKey: string): Promise<KeyedProvider> {
  const existing = providerFor(kind)
  const { data } = existing
    ? await axios.patch(path(existing.id), { api_key: apiKey })
    : await axios.post(`${api()}/models/providers`, { kind, api_key: apiKey, model_ids: [] })
  replaceProvider(data)
  void refreshAvailableModels()
  return data
}

async function disconnect(providerId: string) {
  await axios.delete(path(providerId))
  for (const key of Object.keys(store.failures)) {
    if (key.startsWith(`${providerId}\n`)) delete store.failures[key]
  }
  store.providers = store.providers.filter(provider => provider.id !== providerId)
  void refreshAvailableModels()
}

/** The models an open-catalog service offers that Stimma can use. */
async function catalog(providerId: string): Promise<CatalogModel[]> {
  const { data } = await axios.get(`${path(providerId)}/models`)
  return data?.models || []
}

async function saveModels(providerId: string, models: KeyedModel[]) {
  const { data } = await axios.patch(path(providerId), { models })
  replaceProvider(data)
  void refreshAvailableModels()
  return data as KeyedProvider
}

async function saveModel(providerId: string, model: KeyedModel) {
  const provider = providerById(providerId)
  if (!provider) return
  const models = provider.models.some(item => item.id === model.id)
    ? provider.models.map(item => item.id === model.id ? model : item)
    : [...provider.models, model]
  return saveModels(providerId, models)
}

async function removeModel(providerId: string, modelId: string) {
  const provider = providerById(providerId)
  if (!provider) return
  delete store.failures[failureKey(providerId, modelId)]
  return saveModels(providerId, provider.models.filter(item => item.model_id !== modelId))
}

async function setEnabled(providerId: string, modelId: string, enabled: boolean) {
  const saved = providerById(providerId)?.models.find(model => model.model_id === modelId)
  if (!saved) return
  await saveModel(providerId, { ...saved, enabled })
}

function failureFor(providerId: string, modelId: string) {
  return store.failures[failureKey(providerId, modelId)] || null
}

function isTesting(providerId: string, modelId: string) {
  return store.testing?.providerId === providerId && store.testing.modelId === modelId
}

function handSet(model: KeyedModel) {
  return {
    name: model.name,
    content_policy_enabled: model.content_policy_enabled !== false,
    extra_system_prompt: model.extra_system_prompt || '',
    extra_body: clone(model.extra_body || {}),
  }
}

/**
 * Check one open-catalog model. `turnOn` saves it switched on when it passes;
 * otherwise a passing model keeps its switch and gets the new results.
 */
async function check(
  providerId: string,
  offered: CatalogModel,
  { turnOn = false }: { turnOn?: boolean } = {},
): Promise<KeyedModel | null> {
  if (store.testing) return null
  store.testing = { providerId, modelId: offered.id, startedAt: Date.now() }
  const key = failureKey(providerId, offered.id)
  try {
    const saved = providerById(providerId)?.models.find(model => model.model_id === offered.id)
    let profiled: KeyedModel
    try {
      const { data } = await axios.post(`${path(providerId)}/models/profile`, {
        model_id: offered.id,
        name: saved?.name || offered.name || offered.id,
        max_context_tokens: saved?.max_context_tokens || offered.context_length || undefined,
      })
      profiled = data.model
    } catch (error) {
      const failed: KeyedModel = {
        ...(saved ? clone(saved) : { id: `${providerId}:${offered.id}`, model_id: offered.id, name: offered.name || offered.id, max_context_tokens: 0 }),
        enabled: false,
        last_tested_at: new Date().toISOString(),
        last_test_passed: false,
        last_error: errorDetail(error, 'The model check failed.'),
        last_test_results: {},
      }
      store.failures[key] = failed
      return failed
    }

    if (!profiled.last_test_passed) {
      store.failures[key] = { ...profiled, enabled: false }
      return profiled
    }

    delete store.failures[key]
    const next: KeyedModel = saved
      ? { ...profiled, ...handSet(saved), enabled: turnOn || saved.enabled }
      : { ...profiled, enabled: turnOn }
    await saveModel(providerId, next)
    return next
  } finally {
    store.testing = null
  }
}

export function useApiKeyModels() {
  if (!store.loaded) void loadProviders().catch(() => {})
  return {
    store,
    loadProviders,
    providerFor,
    providerById,
    connect,
    disconnect,
    catalog,
    saveModel,
    removeModel,
    setEnabled,
    failureFor,
    isTesting,
    check,
  }
}
