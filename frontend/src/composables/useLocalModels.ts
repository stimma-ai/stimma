/**
 * Local model servers: added by address, never discovered. Each server's
 * models start off; turning one on runs the model check first (text, tools,
 * vision, thinking, context), one model at a time across the app, because
 * servers like LM Studio swap models in and out. Only models that pass can be
 * on. The first one to pass fills the profile's empty Agent and Fast models.
 *
 * Saved through the existing /models/providers endpoints. A failed check
 * can't be saved (the server only keeps models that passed), so failures
 * live here for the session.
 */
import { reactive } from 'vue'
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { refreshAvailableModels } from './useAvailableModels'

export interface CheckResult { passed?: boolean; elapsed_ms?: number; error?: string; detail?: string }

export interface ProviderModel {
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

export interface LocalProvider {
  id: string
  kind: string
  name: string
  base_url: string
  enabled: boolean
  api_key_set?: boolean
  last_test_passed?: boolean | null
  last_error?: string | null
  models: ProviderModel[]
}

export interface ServedModel { id: string; name: string; context_length?: number | null }

const store = reactive({
  providers: [] as LocalProvider[],
  loaded: false,
  /** `${providerId}\n${modelId}` -> the failed check, for this session. */
  failures: {} as Record<string, ProviderModel>,
  /** The one check running anywhere in the app. */
  testing: null as null | { providerId: string; modelId: string; startedAt: number },
})

const AGENT_ROLES = ['chat', 'tool_assistant', 'quick_task', 'flow']

function api() { return getApiBase() }
function key(providerId: string, modelId: string) { return `${providerId}\n${modelId}` }
function clone<T>(value: T): T { return JSON.parse(JSON.stringify(value)) }

export function errorDetail(error: any, fallback: string): string {
  const detail = error?.response?.data?.detail
  return typeof detail === 'string' && detail ? detail : fallback
}

/** What a person types ("192.168.1.20:1234") as the server's API root. */
export function normalizeServerAddress(raw: string): string {
  let text = raw.trim().replace(/\/+$/, '')
  if (!text) return ''
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) text = `http://${text}`
  try {
    const url = new URL(text)
    if (url.pathname === '' || url.pathname === '/') url.pathname = '/v1'
    return url.toString().replace(/\/+$/, '')
  } catch {
    return text
  }
}

/** "192.168.1.20:1234" from a saved base URL. */
export function serverHost(baseUrl: string): string {
  try { return new URL(baseUrl).host || baseUrl } catch { return baseUrl }
}

async function loadProviders() {
  const { data } = await axios.get(`${api()}/models/providers`)
  store.providers = (data?.providers || []).filter((provider: LocalProvider) => provider.kind === 'local')
  store.loaded = true
  return store.providers
}

function providerById(id: string) {
  return store.providers.find(provider => provider.id === id) || null
}

async function addServer(address: string, apiKey = ''): Promise<LocalProvider> {
  const body: Record<string, any> = { kind: 'local', base_url: normalizeServerAddress(address), model_ids: [] }
  if (apiKey.trim()) body.api_key = apiKey.trim()
  const { data } = await axios.post(`${api()}/models/providers`, body)
  await loadProviders()
  return data
}

async function removeServer(id: string) {
  await axios.delete(`${api()}/models/providers/${encodeURIComponent(id)}`)
  for (const failure of Object.keys(store.failures)) {
    if (failure.startsWith(`${id}\n`)) delete store.failures[failure]
  }
  await loadProviders()
  void refreshAvailableModels()
}

/** The models a server lists now, without embedding models. */
async function servedModels(id: string): Promise<ServedModel[]> {
  const { data } = await axios.get(`${api()}/models/providers/${encodeURIComponent(id)}/models`)
  // Ollama and LM Studio list embedding models beside chat models and give no
  // type; none of them can chat.
  return (data?.models || []).filter((model: ServedModel) => !/embed/i.test(`${model.id} ${model.name}`))
}

async function saveModels(providerId: string, models: ProviderModel[]) {
  const { data } = await axios.patch(`${api()}/models/providers/${encodeURIComponent(providerId)}`, { models })
  const index = store.providers.findIndex(provider => provider.id === providerId)
  if (index !== -1) store.providers.splice(index, 1, data)
  void refreshAvailableModels()
  return data as LocalProvider
}

async function saveModel(providerId: string, model: ProviderModel) {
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
  delete store.failures[key(providerId, modelId)]
  return saveModels(providerId, provider.models.filter(item => item.model_id !== modelId))
}

function failureFor(providerId: string, modelId: string) {
  return store.failures[key(providerId, modelId)] || null
}

function isTesting(providerId: string, modelId: string) {
  return store.testing?.providerId === providerId && store.testing.modelId === modelId
}

/**
 * Fill the profile's unset model roles with this model, but only when nothing
 * else can run them: a plan or another model that's already on keeps them.
 */
async function fillEmptyRoles(slug: string, othersAvailable: boolean) {
  if (othersAvailable) return
  try {
    const { data } = await axios.get(`${api()}/settings/agent`)
    const current = data?.models || {}
    const empty = AGENT_ROLES.filter(role => !current[role]?.model || current[role].model === 'auto')
    if (!empty.length) return
    const models = Object.fromEntries(empty.map(role => [role, { model: slug, effort: null }]))
    await axios.patch(`${api()}/settings/agent`, { models })
    void refreshAvailableModels()
  } catch {
    // The model is on either way; the roles can be set in Agent settings.
  }
}

/**
 * Run the model check for one model. `turnOn` saves it switched on when it
 * passes; otherwise a passing model is kept, switched off, with its results.
 */
async function check(
  providerId: string,
  served: { id: string; name: string; context_length?: number | null },
  { turnOn = false, othersAvailable = true }: { turnOn?: boolean; othersAvailable?: boolean } = {},
): Promise<ProviderModel | null> {
  if (store.testing) return null
  store.testing = { providerId, modelId: served.id, startedAt: Date.now() }
  const failureKey = key(providerId, served.id)
  try {
    const saved = providerById(providerId)?.models.find(model => model.model_id === served.id)
    let profiled: ProviderModel
    try {
      const { data } = await axios.post(`${api()}/models/providers/${encodeURIComponent(providerId)}/models/profile`, {
        model_id: served.id,
        name: saved?.name || served.name || served.id,
        max_context_tokens: saved?.max_context_tokens || served.context_length || undefined,
      })
      profiled = data.model
    } catch (error) {
      const failed: ProviderModel = {
        ...(saved ? clone(saved) : { id: `${providerId}:${served.id}`, model_id: served.id, name: served.name || served.id, max_context_tokens: 0 }),
        enabled: false,
        last_tested_at: new Date().toISOString(),
        last_test_passed: false,
        last_error: errorDetail(error, 'The model check failed.'),
        last_test_results: {},
      }
      store.failures[failureKey] = failed
      return failed
    }

    if (!profiled.last_test_passed) {
      store.failures[failureKey] = { ...profiled, enabled: false }
      // A saved model that stops passing comes out of the menu.
      if (saved) await saveModel(providerId, { ...saved, ...pickResults(profiled), enabled: false })
      return profiled
    }

    delete store.failures[failureKey]
    // The check reports capabilities; settings set by hand on a saved model stay.
    const next: ProviderModel = saved
      ? { ...profiled, ...handSet(saved), enabled: turnOn || saved.enabled }
      : { ...profiled, enabled: turnOn }
    await saveModel(providerId, next)
    if (next.enabled) await fillEmptyRoles(next.id, othersAvailable)
    return next
  } finally {
    store.testing = null
  }
}

function pickResults(model: ProviderModel) {
  return {
    last_tested_at: model.last_tested_at,
    last_test_passed: model.last_test_passed,
    last_error: model.last_error,
    last_test_results: model.last_test_results,
  }
}

function handSet(model: ProviderModel) {
  return {
    name: model.name,
    content_policy_enabled: model.content_policy_enabled !== false,
    extra_system_prompt: model.extra_system_prompt || '',
    extra_body: clone(model.extra_body || {}),
  }
}

async function setEnabled(providerId: string, modelId: string, enabled: boolean, othersAvailable = true) {
  const saved = providerById(providerId)?.models.find(model => model.model_id === modelId)
  if (!saved) return
  await saveModel(providerId, { ...saved, enabled })
  if (enabled) await fillEmptyRoles(saved.id, othersAvailable)
}

export function useLocalModels() {
  if (!store.loaded) void loadProviders().catch(() => {})
  return {
    store,
    loadProviders,
    providerById,
    addServer,
    removeServer,
    servedModels,
    saveModel,
    removeModel,
    failureFor,
    isTesting,
    check,
    setEnabled,
  }
}
