<script setup lang="ts">
// Setup, step 2. With AI connected it says so, and image and video generation
// is an optional "too" underneath; Start creating sits below everything, so
// it's the way on whether or not you add generation. Without AI it's just the
// generation choices: Stimma Credits, your own ComfyUI (one button checks and
// adds it), or any STP server.
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useWebSocket } from '../../composables/useWebSocket'
import { useAuth } from '../../composables/useAuth'
import { usePrivacyLockdown } from '../../composables/usePrivacyLockdown'
import { useSettingsApi } from '../../composables/useSettingsApi'
import { checkToolProvider, type ToolProviderConfig } from '../../composables/useToolProviderCheck'
import { comfyUIStpUrl, isComfyUIProvider, nextComfyUIIdentity, toolProviderHost } from '../../utils/toolProviderBrands'
import type { ToolProviderError } from '../../utils/toolProviderErrors'
import { sanitizeSvg } from '../../utils/sanitizeHtml'
import { MODEL_MARK_SVGS } from '../tools/modelMarks'
import { GOOGLE_GEMINI_SVG } from '../../utils/modelVendorSvgs'
import Button from '../ui/Button.vue'
import Spinner from '../ui/Spinner.vue'
import ToolProviderBrandIcon from '../tools/ToolProviderBrandIcon.vue'
import ToolProviderConnectForm from '../settings/sections/ToolProviderConnectForm.vue'

const props = defineProps<{
  /** The AI connected in step 1, by name ("Claude", "OpenRouter"), "Your AI" for local models; '' when none. */
  aiName: string
  pendingAdds: Map<string, ToolProviderConfig & { tool_count: number | null }>
}>()
const emit = defineEmits<{ changed: [] }>()

const hasAI = computed(() => Boolean(props.aiName))
const local = computed(() => props.aiName === 'Your AI')

const { user, isAuthenticated, signInWithBrowser } = useAuth()
const { privacyLockdownActive } = usePrivacyLockdown()
const { fetchSettings, createToolProvider } = useSettingsApi()

const MARKS = [
  { label: 'FLUX', svg: MODEL_MARK_SVGS.bfl, color: '' },
  { label: 'Nano Banana', svg: MODEL_MARK_SVGS['nano-banana'], color: '#f9d13a' },
  { label: 'Veo', svg: GOOGLE_GEMINI_SVG, color: '#8ab4f8' },
  { label: 'Seedream', svg: MODEL_MARK_SVGS.bytedance, color: '#4b64f4' },
  { label: 'GPT Image', svg: MODEL_MARK_SVGS.openai, color: '' },
].map(mark => ({ ...mark, html: sanitizeSvg(mark.svg) }))

// ── Stimma ───────────────────────────────────────────────────────────────
const signingIn = ref(false)
const signInError = ref('')
const account = computed(() => (user.value as any)?.email || (user.value as any)?.name || '')

async function signIn() {
  if (signingIn.value) return
  signingIn.value = true
  signInError.value = ''
  try {
    await signInWithBrowser('sign-in')
    emit('changed')
  } catch (error: any) {
    signInError.value = error?.message || 'Sign-in failed.'
  } finally {
    signingIn.value = false
  }
}

// ── ComfyUI and STP servers ──────────────────────────────────────────────
const providers = ref<any[]>([...props.pendingAdds.values()])
const comfyAddress = ref('')
const comfyChecking = ref(false)
const comfyFailure = ref<ToolProviderError | null>(null)
const stpOpen = ref(false)
// STP servers added here, shown as connected rows.
const addedHere = ref<string[]>([])
const stpError = ref('')

const COMFY_GUIDE_URL = 'https://stimma.ai/link/comfyui'

async function openComfyGuide() {
  try {
    const { desktop } = await import('../../desktop')
    await desktop.openExternal(COMFY_GUIDE_URL)
  } catch {
    window.open(COMFY_GUIDE_URL, '_blank', 'noopener,noreferrer')
  }
}

// The save writes config before the watcher publishes it in settings.
let loadVersion = 0
const comfy = computed(() => providers.value.find(provider => isComfyUIProvider(provider) && provider.enabled !== false) || null)
const comfyLine = computed(() => {
  const provider = comfy.value
  if (!provider) return 'Your own ComfyUI, on this computer or your network.'
  const host = toolProviderHost(provider.url)
  return provider.tool_count ? `${host} · ${provider.tool_count} workflows ready` : host
})
const stpAdded = computed(() => providers.value.filter(provider => addedHere.value.includes(provider.id)))

async function loadProviders() {
  const version = ++loadVersion
  try {
    const settings = await fetchSettings()
    if (version !== loadVersion) return
    const current = settings?.tool_providers || []
    for (const provider of current) props.pendingAdds.delete(provider.id)
    providers.value = [...current, ...props.pendingAdds.values()]
  } catch {
    // The rows still offer to connect.
  }
}

async function add(config: ToolProviderConfig, toolCount: number | null) {
  try {
    await createToolProvider(config)
  } catch (error: any) {
    // Already there (an earlier add that this page lost track of): it's added.
    await loadProviders()
    if (!providers.value.some(provider => provider.id === config.id && provider.url === config.url)) throw error
  }
  const saved = { ...config, tool_count: toolCount }
  props.pendingAdds.set(config.id, saved)
  providers.value = [...providers.value.filter(provider => provider.id !== config.id), saved]
  emit('changed')
  void loadProviders()
}

async function addComfy() {
  if (comfyChecking.value || comfy.value) return
  comfyChecking.value = true
  comfyFailure.value = null
  const url = comfyUIStpUrl(comfyAddress.value)
  try {
    // Ask the server what's added, not this page's copy.
    await loadProviders()
    if (comfy.value) return
    const identity = nextComfyUIIdentity(providers.value)
    const config: ToolProviderConfig = { id: identity.id, name: identity.name, type: 'websocket', url }
    const result = await checkToolProvider(config)
    if (!result.ok) {
      comfyFailure.value = comfyProblem(result.failure)
      return
    }
    await add(config, result.toolCount)
  } catch (error: any) {
    comfyFailure.value = { title: 'Couldn’t add ComfyUI', message: error?.response?.data?.detail || error?.message || 'Try again.' }
  } finally {
    comfyChecking.value = false
  }
}

/** ComfyUI answered but has no Stimma extension: say so rather than "couldn't connect". */
function comfyProblem(failure: ToolProviderError): ToolProviderError {
  if (failure.title !== 'Couldn’t connect') return failure
  return { title: 'Stimma extension not found', message: 'Install the Stimma extension in ComfyUI, restart ComfyUI, and try again.' }
}

async function stpConnected(config: ToolProviderConfig, result: { tool_count?: number | null }) {
  try {
    await add(config, result.tool_count ?? null)
    addedHere.value = [...addedHere.value, config.id]
    stpOpen.value = false
  } catch (error: any) {
    stpError.value = error?.response?.data?.detail || error?.message || 'Could not add that server.'
  }
}
// A server added or reconnecting elsewhere (or by an earlier add) shows here.
const { on, off } = useWebSocket()
const refresh = () => { void loadProviders() }
onMounted(() => {
  void loadProviders()
  on('provider_status_changed', refresh)
  on('tools_updated', refresh)
})
onUnmounted(() => {
  off('provider_status_changed', refresh)
  off('tools_updated', refresh)
})
</script>

<template>
  <div data-testid="generation-step">
    <div class="text-center">
      <img src="/logo.svg" class="mx-auto h-11 w-11" alt="" />
      <template v-if="hasAI">
        <h1 class="mt-4 font-brand text-[34px] font-semibold leading-[1.15] tracking-tight text-content compact:text-[28px]" data-testid="setup-ready-title">{{ aiName }} is ready</h1>
        <p class="mx-auto mt-2.5 max-w-[460px] text-[14px] leading-relaxed text-content-secondary">{{ local ? 'Tell it what you want to make.' : `Tell ${aiName} what you want to make.` }}</p>
      </template>
      <template v-else>
        <h1 class="mt-4 font-brand text-[34px] font-semibold leading-[1.15] tracking-tight text-content compact:text-[28px]">Add image and video generation</h1>
        <p class="mx-auto mt-2.5 max-w-[460px] text-[14px] leading-relaxed text-content-secondary">Make new images and video from a prompt.</p>
      </template>
    </div>

    <div v-if="hasAI" class="mt-10 text-center">
      <div class="text-[14px] font-medium text-content">Want image and video generation too?</div>
    </div>

    <div class="space-y-2.5" :class="hasAI ? 'mt-4' : 'mt-7'">
      <!-- Stimma Credits -->
      <div
        v-if="!privacyLockdownActive"
        data-testid="setup-stimma"
        class="rounded-lg border p-4 transition-colors duration-150"
        :class="isAuthenticated ? 'border-green-500/50 bg-green-500/[0.06]' : 'border-edge bg-surface-raised/60'"
      >
        <div class="flex items-center gap-3">
          <span class="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-overlay-subtle"><img src="/logo.svg" class="h-6 w-6" alt="" /></span>
          <div class="min-w-0 flex-1">
            <div class="text-[14px] font-semibold text-content">Stimma</div>
            <div class="truncate text-xs text-content-tertiary">{{ isAuthenticated ? account : 'Pay as you go with Stimma Credits' }}</div>
          </div>
          <span v-if="isAuthenticated" class="flex items-center gap-1.5 text-xs font-medium text-green-400"><span class="h-2 w-2 rounded-full bg-green-500" />Connected</span>
          <span v-else-if="signingIn" class="flex items-center gap-2 text-xs text-content-secondary"><Spinner size="sm" />Finish in your browser</span>
          <button
            v-else
            type="button"
            data-testid="setup-stimma-sign-in"
            class="whitespace-nowrap rounded-md px-4 py-2 text-xs font-semibold transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
            :class="hasAI ? 'bg-overlay-strong text-content hover:bg-overlay-hover' : 'bg-accent text-accent-on hover:bg-accent/90'"
            @click="signIn"
          >Sign in</button>
        </div>
        <div class="mt-3 flex flex-wrap items-center gap-1.5 pl-[52px] compact:pl-0">
          <span v-for="mark in MARKS" :key="mark.label" class="inline-flex items-center gap-1.5 rounded-md bg-overlay-subtle py-0.5 pl-1 pr-2 text-[11px] text-content-secondary">
            <span class="flex h-4 w-4 items-center justify-center text-content [&_svg]:h-3 [&_svg]:w-3" :style="mark.color ? { color: mark.color } : {}" v-html="mark.html" />{{ mark.label }}
          </span>
          <span class="text-[11px] text-content-tertiary">+ dozens more</span>
        </div>
        <p v-if="signInError" class="mt-2 pl-[52px] text-xs text-red-400 compact:pl-0">{{ signInError }}</p>
      </div>

      <!-- ComfyUI -->
      <div
        data-testid="setup-comfy"
        class="rounded-lg border p-4 transition-colors duration-150"
        :class="comfy ? 'border-green-500/50 bg-green-500/[0.06]' : 'border-edge bg-surface-raised/60'"
      >
        <div class="flex items-center gap-3">
          <span class="shrink-0"><ToolProviderBrandIcon kind="comfyui" /></span>
          <div class="min-w-0 flex-1">
            <div class="text-[14px] font-semibold text-content">ComfyUI</div>
            <div class="truncate text-xs text-content-tertiary">{{ comfyLine }}</div>
          </div>
          <span v-if="comfy" role="status" class="flex items-center gap-1.5 text-xs font-medium text-green-400"><span class="h-2 w-2 rounded-full bg-green-500" />{{ comfy.status === 'connected' ? 'Connected' : 'Added' }}</span>
        </div>
        <template v-if="!comfy">
          <p class="mt-3 pl-[52px] text-xs leading-relaxed text-content-secondary compact:pl-0" data-testid="setup-comfy-extension">
            Install the Stimma extension in ComfyUI first.
            <a :href="COMFY_GUIDE_URL" target="_blank" rel="noopener noreferrer" class="whitespace-nowrap font-medium text-accent-hi hover:text-accent" @click.prevent="openComfyGuide">Setup guide ↗</a>
          </p>
          <div class="mt-2.5 flex items-center gap-2 pl-[52px] compact:pl-0">
            <input
              v-model="comfyAddress"
              :disabled="comfyChecking"
              placeholder="localhost:8188"
              autocomplete="off"
              spellcheck="false"
              data-testid="setup-comfy-address"
              class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60 disabled:opacity-50"
              @input="comfyFailure = null"
              @keydown.enter="addComfy"
            />
            <Button size="sm" variant="secondary" :disabled="comfyChecking" data-testid="setup-comfy-add" @click="addComfy">
              <Spinner v-if="comfyChecking" size="sm" class="mr-1.5" />{{ comfyChecking ? 'Checking' : 'Add ComfyUI' }}
            </Button>
          </div>
          <p v-if="comfyFailure" class="mt-2 pl-[52px] text-xs compact:pl-0" data-testid="setup-comfy-failure">
            <span class="font-medium text-red-400">{{ comfyFailure.title }}.</span> <span class="text-content-secondary">{{ comfyFailure.message }}</span>
          </p>
        </template>
      </div>

      <!-- STP servers added here -->
      <div v-for="provider in stpAdded" :key="provider.id" class="flex items-center gap-3 rounded-lg border border-green-500/50 bg-green-500/[0.06] p-4">
        <span class="shrink-0"><ToolProviderBrandIcon kind="custom" /></span>
        <div class="min-w-0 flex-1">
          <div class="truncate text-[14px] font-semibold text-content">{{ provider.name }}</div>
          <div class="truncate text-xs text-content-tertiary">{{ toolProviderHost(provider.url) || provider.command }}</div>
        </div>
        <span class="flex items-center gap-1.5 text-xs font-medium text-green-400"><span class="h-2 w-2 rounded-full bg-green-500" />Connected</span>
      </div>

      <div v-if="stpOpen" class="rounded-lg border border-edge bg-surface-raised/60 p-4" data-testid="setup-stp">
        <ToolProviderConnectForm mode="custom" :providers="providers" @connected="stpConnected" @cancel="stpOpen = false; stpError = ''" />
        <p v-if="stpError" class="mt-3 text-xs text-red-400">{{ stpError }}</p>
      </div>
      <button v-else type="button" data-testid="setup-stp-open" class="block w-full pt-0.5 text-center text-xs text-content-tertiary transition-colors duration-150 hover:text-content" @click="stpOpen = true">Connect more tools with STP</button>
    </div>
  </div>
</template>
