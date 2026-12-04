/**
 * Adding a local model server and choosing the one model to use from it.
 *
 * The server is added by its address (Stimma never looks for servers). A
 * server with one model has it tested and turned on right away; a server
 * with several asks which one to use, and only that one is tested. Another
 * model from the same server is added the same way: add the server again
 * and pick again. A model that passes is turned on, and the backend gives it
 * any model role that has nothing working yet.
 *
 * Used by the setup flow and by Settings → AI connections → Add server.
 */
import { reactive } from 'vue'
import { useLocalModels, normalizeServerAddress, type LocalProvider, type ProviderModel, type ServedModel } from './useLocalModels'

/** What each required check proves, in the words of "does not appear to support …". */
const MISSING: Record<string, string> = {
  tools: 'tool calling',
  vision: 'images',
  text: 'plain text replies',
  thinking: 'switching thinking on and off',
  context: 'a long enough context',
}
const REQUIRED = ['tools', 'vision', 'text', 'thinking', 'context']

export const LOCAL_REQUIREMENT = 'Stimma requires models that support tool calling and images.'

/** One sentence on what a failed model lacks. */
export function missingCapability(model: ProviderModel | null | undefined): string {
  const results = model?.last_test_results || {}
  const failed = REQUIRED.find(key => results[key]?.passed === false)
  return `This model does not appear to support ${failed ? MISSING[failed] : 'what Stimma needs'}.`
}

const state = reactive({
  /** The model chosen on each server this session. */
  picks: {} as Record<string, string>,
  /** What each server serves, as last listed. */
  served: {} as Record<string, ServedModel[]>,
})

export interface AddResult {
  provider: LocalProvider
  served: ServedModel[]
  /** Several models: ask which one to use. */
  choose: boolean
  /** Added now, rather than a server that was already there. */
  created: boolean
}

export function useLocalServerSetup() {
  const local = useLocalModels()

  function existingServer(address: string) {
    const url = normalizeServerAddress(address)
    return local.store.providers.find(provider => provider.base_url.replace(/\/+$/, '') === url) || null
  }

  async function listServed(providerId: string) {
    const models = await local.servedModels(providerId)
    state.served[providerId] = models
    return models
  }

  /**
   * Add a server (or reuse one already added at that address) and list its
   * models. One model is tested and turned on now; with several, the caller
   * asks which (`choose`).
   */
  async function add(address: string, apiKey = ''): Promise<AddResult> {
    const existing = existingServer(address)
    const provider = existing || await local.addServer(address, apiKey)
    let served: ServedModel[] = []
    try {
      served = await listServed(provider.id)
    } catch {
      // The server's page lists the models and says why it can't.
    }
    if (served.length === 1) {
      void use(provider.id, served[0])
      return { provider, served, choose: false, created: !existing }
    }
    return { provider, served, choose: served.length > 1, created: !existing }
  }

  /** Test the chosen model; it's turned on when it passes. */
  async function use(providerId: string, model: ServedModel) {
    state.picks[providerId] = model.id
    const saved = local.providerById(providerId)?.models.find(item => item.model_id === model.id)
    if (saved?.last_test_passed && !local.failureFor(providerId, model.id)) {
      if (!saved.enabled) await local.setEnabled(providerId, model.id, true)
      return saved
    }
    return local.check(providerId, model, { turnOn: true })
  }

  /** Try the chosen model again. */
  function retry(providerId: string) {
    const modelId = state.picks[providerId]
    if (!modelId) return null
    const served = state.served[providerId]?.find(model => model.id === modelId)
    return local.check(providerId, served || { id: modelId, name: modelId }, { turnOn: true })
  }

  /** The chosen model, when its test failed. */
  function failedPick(providerId: string) {
    const modelId = state.picks[providerId]
    return modelId ? local.failureFor(providerId, modelId) : null
  }

  /** Forget a failed choice; the server goes when nothing else on it is in use. */
  async function dismiss(providerId: string) {
    const provider = local.providerById(providerId)
    const inUse = provider?.models.some(model => model.enabled && model.last_test_passed)
    if (inUse) {
      const modelId = state.picks[providerId]
      if (modelId) delete local.store.failures[`${providerId}\n${modelId}`]
      delete state.picks[providerId]
      return
    }
    delete state.picks[providerId]
    delete state.served[providerId]
    await local.removeServer(providerId)
  }

  return { state, local, add, listServed, use, retry, failedPick, dismiss }
}
