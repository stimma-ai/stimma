<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition-opacity duration-150"
      leave-active-class="transition-opacity duration-150"
      enter-from-class="opacity-0"
      leave-to-class="opacity-0"
    >
      <div
        v-if="panelVisible"
        data-testid="readiness-panel"
        class="fixed inset-0 z-top flex items-center justify-center bg-overlay-backdrop p-6 backdrop-blur-sm compact:p-0"
      >
        <section class="relative flex h-[820px] max-h-[94vh] w-[1180px] max-w-[96vw] flex-col overflow-hidden rounded-lg border border-edge bg-surface shadow-2xl compact:h-full compact:max-h-none compact:w-full compact:max-w-none compact:rounded-none compact:border-0">
          <button
            type="button"
            data-testid="readiness-dismiss"
            aria-label="Close"
            class="absolute right-4 top-4 z-10 flex h-8 w-8 items-center justify-center rounded-lg text-content-tertiary hover:bg-overlay-subtle hover:text-content"
            @click="dismissWizard('dismissed')"
          >
            <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.75">
              <path stroke-linecap="round" d="M6 6l12 12M18 6L6 18" />
            </svg>
          </button>

          <div v-if="loading" class="flex flex-1 items-center justify-center">
            <Spinner size="lg" hue="border-t-content-secondary" />
          </div>

          <div v-else-if="loadError" class="flex flex-1 items-center justify-center p-8 text-center">
            <div>
              <p class="text-sm text-red-400">{{ loadError }}</p>
              <button type="button" class="mt-4 rounded-md bg-surface-raised px-4 py-2 text-sm font-medium text-content hover:bg-surface-hover" @click="loadWizardSettings">
                Retry
              </button>
            </div>
          </div>

          <template v-else>
            <!-- WELCOME -->
            <div v-if="step === 'welcome'" class="relative flex min-h-0 flex-1 flex-col justify-center overflow-y-auto px-11 py-9 compact:px-5">
              <GlowCanvas class="absolute inset-0" :blobs="WELCOME_GLOW" />
              <div class="relative mx-auto max-w-2xl text-center">
                <h1 class="text-[28px] font-semibold tracking-tight text-content">Stimma needs AI to work</h1>
                <p class="mt-2.5 text-sm leading-relaxed text-content-secondary">
                  Use your ChatGPT, Claude, or Antigravity plan, or local models. Add generation tools for images, video, and audio.
                </p>
              </div>

              <div class="relative mt-9 grid grid-cols-[1fr_auto_1fr] items-start gap-8 compact:grid-cols-1 compact:gap-6">
                <!-- AI -->
                <div class="min-w-0 w-full max-w-[350px] justify-self-end text-right compact:justify-self-center compact:text-center">
                  <h3 class="text-xs font-semibold text-content-secondary">AI</h3>
                  <p class="mt-1.5 text-xs leading-relaxed text-content-secondary">Run chat, the agent, and prompt enhancement.</p>
                  <div class="mt-3 flex flex-wrap justify-end gap-1.5 compact:justify-center">
                    <WizardBrandChip v-for="chip in chatChips" :key="chip.label" :chip="chip" side="chat" />
                  </div>
                </div>

                <!-- Stimma hub -->
                <div class="relative w-[196px] self-center px-3 pb-3 pt-6 text-center compact:hidden">
                  <img src="/logo.svg" class="relative mx-auto h-16 w-16" alt="" />
                  <div class="relative mt-3 font-brand text-[17px] font-medium lowercase tracking-[0.12em] text-content">stimma</div>
                </div>

                <!-- Generation tools -->
                <div class="min-w-0 w-full max-w-[350px] justify-self-start compact:justify-self-center compact:text-center">
                  <h3 class="text-xs font-semibold text-content-secondary">Generation tools</h3>
                  <p class="mt-1.5 text-xs leading-relaxed text-content-secondary">Create and edit images, video, and audio.</p>
                  <div class="mt-3 flex flex-wrap gap-1.5 compact:justify-center">
                    <WizardBrandChip v-for="chip in genChips" :key="chip.label" :chip="chip" side="gen" />
                  </div>
                </div>
              </div>

              <p class="relative mt-8 text-center text-xs text-content-tertiary">Mix and match services freely. You can change them at any time.</p>

            </div>

            <!-- STEP 1 · AI -->
            <div v-else-if="step === 'llm'" class="min-h-0 flex-1 overflow-y-auto px-10 py-9 compact:px-5">
              <div class="max-w-3xl">
                <template v-if="!inConnectionPage">
                  <div class="text-xs font-semibold text-content-secondary">Step 1 of 3 · AI</div>
                  <h1 class="mt-2 text-2xl font-semibold tracking-tight text-content">Connect your AI</h1>
                  <p class="mt-2 text-sm text-content-secondary">Runs chat, the agent, and prompt enhancement.</p>
                  <div v-if="llmReady" class="mt-5 flex items-center gap-3 rounded-lg border border-green-500/30 bg-green-500/10 px-4 py-3">
                    <svg class="h-4 w-4 shrink-0 text-green-400" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75 11.25 15 15 9.75M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z" /></svg>
                    <p class="text-sm text-content-secondary">You're all set. Continue, or add more below.</p>
                  </div>
                </template>
                <div :class="inConnectionPage ? '' : 'mt-6'">
                  <AIConnectionsSection
                    ref="aiServicesSection"
                    :llm-settings="settings?.llm_settings || []"
                    :setup-required="!llmReady"
                    wizard
                  />
                </div>
              </div>
            </div>

            <!-- STEP 2 · generation tools -->
            <div v-else-if="step === 'generation'" class="min-h-0 flex-1 overflow-y-auto px-10 py-9 compact:px-5">
              <div class="max-w-3xl">
                <div class="text-xs font-semibold text-content-secondary">Step 2 of 3 · Generation tools</div>
                <h1 class="mt-2 text-2xl font-semibold tracking-tight text-content">Connect generation tools</h1>
                <p class="mt-2 text-sm text-content-secondary">Generation tools create and edit images, video, and audio.</p>
                <div v-if="generationReady && !toolProvidersSection?.settingUp" class="mt-5 flex items-center gap-3 rounded-lg border border-green-500/30 bg-green-500/10 px-4 py-3">
                  <svg class="h-4 w-4 shrink-0 text-green-400" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75 11.25 15 15 9.75M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z" /></svg>
                  <p class="text-sm text-content-secondary">You're all set. Continue, or add more providers below.</p>
                </div>
                <div class="mt-6">
                  <ToolProvidersSection
                    ref="toolProvidersSection"
                    :providers="settings?.tool_providers || []"
                    :available-sidecars="settings?.available_sidecars || []"
                    :installed-sidecars="settings?.installed_sidecars || []"
                    :setup-required="!generationReady"
                    wizard
                    @update="handleToolProviderUpdate"
                    @create="handleToolProviderCreate"
                    @delete="handleToolProviderDelete"
                  />
                </div>
              </div>
            </div>

            <!-- STEP 3 · folders -->
            <div v-else-if="step === 'folders'" class="min-h-0 flex-1 overflow-y-auto px-10 py-9 compact:px-5">
              <div class="max-w-3xl">
                <div class="text-xs font-semibold text-content-secondary">Step 3 of 3 · Your library</div>
                <h1 class="mt-2 text-2xl font-semibold tracking-tight text-content">Add your image folders</h1>
                <p class="mt-2 text-sm text-content-secondary">
                  Add folders of AI artwork you've made — ComfyUI outputs, Midjourney downloads, photos,
                  renders, and other reference imagery. Everything becomes part of your library to browse,
                  search, and remix.
                </p>
                <div class="mt-6">
                  <FoldersSection
                    :folders="settings?.folders || []"
                    wizard
                    @update="handleFoldersUpdate"
                    @rescan="handleFolderRescan"
                  />
                </div>
              </div>
            </div>

            <!-- END · state-dependent -->
            <div v-else class="relative flex min-h-0 flex-1 flex-col justify-center overflow-y-auto px-10 py-9 compact:px-5">
              <GlowCanvas class="absolute inset-0" :blobs="END_GLOW" />

              <!-- AI connected: welcome -->
              <div v-if="llmReady" class="relative flex flex-col items-center text-center">
                <div class="relative">
                  <div
                    class="relative mx-auto flex h-[76px] w-[76px] items-center justify-center rounded-[19px] border border-transparent p-2 shadow-[0_0_42px_rgba(6,182,212,.18),0_14px_34px_rgba(0,0,0,.5)]"
                    :style="{ background: 'linear-gradient(#12151d,#12151d) padding-box, linear-gradient(135deg, rgba(13,148,136,.9), rgba(6,182,212,.8) 50%, rgba(99,102,241,.9)) border-box' }"
                  >
                    <img src="/logo.svg" class="h-full w-full" alt="" />
                  </div>
                </div>
                <h1 class="relative mt-6 text-3xl font-semibold tracking-tight text-content">Welcome to Stimma</h1>
                <p v-if="allReady" class="relative mt-2 text-sm text-content-secondary">Stimma is ready.</p>
              </div>
              <p v-if="llmReady && !allReady" class="absolute inset-x-0 bottom-6 text-center text-xs text-content-tertiary">You can add generation tools any time in Settings.</p>

              <!-- No AI -->
              <div v-else-if="!llmReady" class="relative flex flex-col items-center text-center">
                <h1 class="text-3xl font-semibold tracking-tight text-content">No AI connected</h1>
                <p class="mt-2 max-w-xl text-sm text-content-secondary">Chat and the agent need it. You can connect it later in Settings.</p>
                <button
                  type="button"
                  class="mt-7 rounded-md bg-accent hover:bg-accent/90 px-5 py-2.5 text-sm font-semibold text-accent-on shadow-lg shadow-accent/15"
                  @click="goToStep('llm')"
                >
                  Connect AI
                </button>
              </div>

            </div>

            <footer class="flex h-[78px] shrink-0 items-center justify-end gap-3 border-t border-edge px-7">
              <button
                v-if="step !== 'welcome'"
                type="button"
                class="rounded-lg px-4 py-2.5 text-sm font-medium text-content-tertiary hover:bg-overlay-subtle hover:text-content"
                @click="goBack"
              >
                Back
              </button>
              <button
                v-if="!inConnectionPage"
                type="button"
                data-testid="readiness-primary"
                :disabled="primaryBusy"
                class="rounded-lg px-5 py-2.5 text-sm font-semibold disabled:cursor-wait disabled:opacity-70"
                :class="step === 'complete' && llmReady
                  ? 'text-white bg-gradient-to-r from-teal-600 via-cyan-500 to-indigo-500 shadow-lg shadow-cyan-500/15 hover:from-teal-500 hover:via-cyan-400 hover:to-indigo-400'
                  : 'bg-accent text-accent-on hover:bg-accent/90 shadow-lg shadow-accent/15'"
                @click="handlePrimaryAction"
              >
                {{ primaryActionLabel }}
              </button>
            </footer>
          </template>
        </section>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup>
import { computed, defineComponent, h, onMounted, onUnmounted, ref, watch } from 'vue'
import GlowCanvas from './ui/GlowCanvas.vue'
import { useReadiness } from '../composables/useReadiness'
import { useSettingsApi } from '../composables/useSettingsApi'
import { useWebSocket } from '../composables/useWebSocket'
import { addToast, reportActionError } from '../composables/useToasts'
import Spinner from './ui/Spinner.vue'
import AIConnectionsSection from './settings/connections/AIConnectionsSection.vue'
import ToolProvidersSection from './settings/sections/ToolProvidersSection.vue'
import FoldersSection from './settings/sections/FoldersSection.vue'
import { preserveConnectingToolProviderStatuses, toolProviderUpdateStartsConnection } from '../utils/toolProviderBrands'
import { sanitizeSvg } from '../utils/sanitizeHtml'
import { MODEL_MARK_SVGS } from './tools/modelMarks'
import { MODEL_VENDORS } from '../utils/modelVendors'
import { useTelemetry } from '../composables/useTelemetry'
import { useAIConnections } from '../composables/useAIConnections'
import { useAvailableModels } from '../composables/useAvailableModels'
import { hasUsableLlmModel } from '../utils/settingsReadiness'
import { GOOGLE_GEMINI_SVG } from '../utils/modelVendorSvgs'

const { readiness, shouldShowPanel, dismissPanel, markWizardSeen, refreshReadiness } = useReadiness()
const { track } = useTelemetry()
const { fetchSettings, updateToolProvider, createToolProvider, deleteToolProvider, updateFolders, rescanFolders } = useSettingsApi()
const { on, off } = useWebSocket()
const { anyConnected: anyPlanConnected } = useAIConnections()
const { models: availableModels, fetchModels } = useAvailableModels()

const TEAL = [13, 148, 136]
const INDIGO = [99, 102, 241]
const WELCOME_GLOW = [
  { x: 0.23, y: 0.6, rx: 0.26, ry: 0.4, color: TEAL, alpha: 0.16 },
  { x: 0.77, y: 0.6, rx: 0.26, ry: 0.4, color: INDIGO, alpha: 0.16 },
]
const END_GLOW = [
  { x: 0.23, y: 0.6, rx: 0.26, ry: 0.4, color: TEAL, alpha: 0.12 },
  { x: 0.77, y: 0.6, rx: 0.26, ry: 0.4, color: INDIGO, alpha: 0.12 },
]

// ── Welcome infographic chips ────────────────────────────────────────────
// Brand marks come from the same registries the rest of the app renders
// (modelMarks / modelVendors / modelVendorSvgs); labels are display-only.
const chatChips = [
  { label: 'ChatGPT', svg: MODEL_MARK_SVGS.openai },
  { label: 'Claude', svg: MODEL_VENDORS.anthropic.svg, color: '#D97757' },
  { label: 'Antigravity', svg: GOOGLE_GEMINI_SVG, color: '#8ab4f8' },
  { label: 'Ollama', text: '🦙', tileClass: 'bg-white text-xs' },
  { label: 'LM Studio', text: 'LM', tileClass: 'bg-[#6C4EE6] text-[9px] font-extrabold text-white' },
  { label: 'vLLM', text: 'v', tileClass: 'bg-[#fdb515] text-[10px] font-extrabold text-black' },
  { label: '+ API keys', more: true },
]
const genChips = [
  { label: 'FLUX', svg: MODEL_MARK_SVGS.bfl },
  { label: 'Nano Banana', svg: MODEL_MARK_SVGS['nano-banana'], color: '#f9d13a' },
  { label: 'Kling', text: 'K', tileClass: 'border border-edge-strong bg-black text-[10px] font-extrabold text-[#00e676]' },
  { label: 'Veo', svg: GOOGLE_GEMINI_SVG, color: '#8ab4f8' },
  { label: 'Seedream', svg: MODEL_MARK_SVGS.bytedance, color: '#4b64f4' },
  { label: 'Qwen-Image', svg: MODEL_MARK_SVGS.qwen, color: '#8b5cf6' },
  { label: 'GPT Image', svg: MODEL_MARK_SVGS.openai },
  { label: 'Ideogram', svg: MODEL_MARK_SVGS.ideogram },
  { label: 'Wan', svg: MODEL_MARK_SVGS.qwen, color: '#22c55e' },
  { label: 'Krea', svg: MODEL_MARK_SVGS.krea },
  { label: 'LTX', svg: MODEL_MARK_SVGS.lightricks },
  { label: 'Stable Diffusion', svg: MODEL_MARK_SVGS.stability },
  { label: 'Grok Imagine', svg: MODEL_MARK_SVGS.grok },
  { label: '+ dozens more', more: true },
]

const WizardBrandChip = defineComponent({
  props: { chip: { type: Object, required: true }, side: { type: String, default: 'chat' } },
  setup(props) {
    return () => {
      if (props.chip.more) {
        return h('span', { class: 'rounded-lg border border-dashed border-edge px-2.5 py-1 text-[11px] text-content-tertiary' }, props.chip.label)
      }
      const tile = props.chip.svg
        ? h('span', {
            class: 'flex h-5 w-5 shrink-0 items-center justify-center overflow-hidden rounded-[5px] bg-overlay-subtle [&_svg]:h-[13px] [&_svg]:w-[13px]',
            style: props.chip.color ? { color: props.chip.color } : { color: '#e8eaf0' },
            innerHTML: sanitizeSvg(props.chip.svg),
          })
        : h('span', {
            class: ['flex h-5 w-5 shrink-0 items-center justify-center overflow-hidden rounded-[5px]', props.chip.tileClass],
          }, props.chip.text)
      return h('span', {
        class: [
          'inline-flex items-center gap-1.5 rounded-lg border py-1 pl-1 pr-2 backdrop-blur-[3px]',
          props.side === 'chat' ? 'border-cyan-500/15 bg-surface-raised/60' : 'border-indigo-500/20 bg-surface-raised/60',
        ],
      }, [tile, h('span', { class: 'whitespace-nowrap text-[11px] font-medium text-content-secondary' }, props.chip.label)])
    }
  },
})

// ── Wizard state ─────────────────────────────────────────────────────────
const STEPS = ['welcome', 'llm', 'generation', 'folders', 'complete']

const step = ref('welcome')
const settings = ref(null)
const loading = ref(false)
const loadError = ref('')
const panelVisible = ref(false)
const primaryBusy = ref(false)
const aiServicesSection = ref(null)
const toolProvidersSection = ref(null)
const pendingToolProviderWrites = new Set()
// A plan or a local model that's on counts as soon as it's connected; the
// server's readiness flag only knows Stimma Cloud and the older endpoint.
const llmReady = computed(() => Boolean(readiness.value?.has_agent_llm)
  || anyPlanConnected()
  || hasUsableLlmModel(availableModels.value, { stimmaCloudUsable: false }))
const inConnectionPage = computed(() => step.value === 'llm' && Boolean(aiServicesSection.value?.page))
const generationReady = computed(() => Boolean(readiness.value?.has_generation))
const allReady = computed(() => llmReady.value && generationReady.value)
const primaryActionLabel = computed(() => {
  if (primaryBusy.value) return 'Saving…'
  if (step.value === 'welcome') return 'Get started'
  if (step.value === 'llm') return llmReady.value ? 'Continue' : 'Skip for now'
  if (step.value === 'generation' || step.value === 'folders') return 'Continue'
  return 'Start creating'
})

async function loadWizardSettings() {
  loading.value = true
  loadError.value = ''
  try {
    settings.value = await fetchSettings()
  } catch (error) {
    console.error('Failed to load AI setup:', error)
    loadError.value = 'Could not load AI setup.'
  } finally {
    loading.value = false
  }
}

async function refreshWizardState() {
  const [freshSettings] = await Promise.all([
    fetchSettings().catch(() => null),
    refreshReadiness(),
    fetchModels(null, true).catch(() => null),
  ])
  if (freshSettings) {
    if (settings.value) {
      freshSettings.tool_providers = preserveConnectingToolProviderStatuses(
        settings.value.tool_providers,
        freshSettings.tool_providers,
      )
    }
    settings.value = freshSettings
  }
}

// Telemetry: the wizard is where new installs fall off between onboarding
// and their first generation, so each step is an event. Properties are the
// closed step name plus readiness booleans — never provider names or keys.
function wizardProps(extra = {}) {
  return {
    step: step.value,
    stepIndex: STEPS.indexOf(step.value),
    llmReady: llmReady.value,
    generationReady: generationReady.value,
    ...extra,
  }
}

async function goToStep(nextStep) {
  step.value = nextStep
  track('setup_wizard_step_viewed', wizardProps(), 'onboarding')
  await refreshWizardState()
}

function goBack() {
  if (inConnectionPage.value) {
    aiServicesSection.value?.back?.()
    return
  }
  const index = STEPS.indexOf(step.value)
  if (index > 0) goToStep(STEPS[index - 1])
}

async function handlePrimaryAction() {
  if (primaryBusy.value) return
  primaryBusy.value = true
  try {
    if (step.value === 'welcome') return await goToStep('llm')
    if (step.value === 'llm') {
      const saved = await aiServicesSection.value?.commitWizardStep?.()
      if (saved === false) return
      return await goToStep('generation')
    }
    if (step.value === 'generation') {
      await toolProvidersSection.value?.commitWizardStep?.()
      if (pendingToolProviderWrites.size) {
        const saved = await Promise.all([...pendingToolProviderWrites])
        if (saved.includes(false)) return
      }
      return await goToStep('folders')
    }
    if (step.value === 'folders') return await goToStep('complete')
    dismissWizard('completed')
  } finally {
    primaryBusy.value = false
  }
}

function dismissWizard(reason = 'dismissed') {
  // Any exit marks the current wizard version seen (backend-persisted);
  // the wizard returns only when SETUP_WIZARD_VERSION is bumped, or via
  // Settings → Developer → Run Setup Wizard.
  // `reason`: completed (Start creating / Start anyway) | dismissed (close
  // button on any step) — where the close happened is in `step`.
  track(reason === 'completed' ? 'setup_wizard_completed' : 'setup_wizard_dismissed', wizardProps(), 'onboarding')
  markWizardSeen()
  panelVisible.value = false
  dismissPanel()
}

async function handleFoldersUpdate(folders, relocation = null) {
  const previousFolders = settings.value?.folders || []
  if (settings.value) {
    settings.value = { ...settings.value, folders }
  }
  try {
    const response = await updateFolders(folders, relocation)
    if (response.relocation) {
      const count = response.relocation.media_items_updated
      addToast(`Relocated folder without reprocessing ${count.toLocaleString()} media item${count === 1 ? '' : 's'}`, 'success')
    }
  } catch (error) {
    console.error('Failed to persist folders:', error)
    if (settings.value) {
      settings.value = { ...settings.value, folders: previousFolders }
    }
    addToast(error.response?.data?.detail || 'Could not save folders', 'error')
  }
}

async function handleFolderRescan() {
  try {
    await rescanFolders()
  } catch (error) {
    reportActionError("Couldn't rescan.", error)
  }
}

function trackToolProviderWrite(operation) {
  pendingToolProviderWrites.add(operation)
  operation.finally(() => pendingToolProviderWrites.delete(operation))
  return operation
}

function handleToolProviderUpdate(payload) {
  return trackToolProviderWrite(persistToolProviderUpdate(payload))
}

async function persistToolProviderUpdate({ providerId, data }) {
  const originalProvider = settings.value?.tool_providers.find(provider => provider.id === providerId)
  const startsConnection = toolProviderUpdateStartsConnection(data)
  const { auth_token: _authToken, ...visibleData } = data
  if (Object.prototype.hasOwnProperty.call(data, 'auth_token')) {
    visibleData.has_auth_token = Boolean(data.auth_token)
  }
  if (settings.value) {
    settings.value = {
      ...settings.value,
      tool_providers: settings.value.tool_providers.map(provider => provider.id === providerId
        ? { ...provider, ...visibleData, ...(startsConnection ? { status: 'connecting', error_message: null } : {}) }
        : provider),
    }
  }
  try {
    await updateToolProvider(providerId, data)
    await refreshReadiness()
    return true
  } catch (error) {
    reportActionError("Couldn't save provider.", error)
    if (settings.value && originalProvider) {
      settings.value = {
        ...settings.value,
        tool_providers: settings.value.tool_providers.map(provider => provider.id === providerId ? originalProvider : provider),
      }
    }
    return false
  }
}

function handleToolProviderCreate(providerConfig) {
  return trackToolProviderWrite(persistToolProviderCreate(providerConfig))
}

async function persistToolProviderCreate(providerConfig) {
  const temporaryProvider = {
    id: providerConfig.id,
    name: providerConfig.name || providerConfig.id,
    type: providerConfig.type,
    enabled: true,
    status: 'connecting',
    command: providerConfig.command,
    args: providerConfig.args,
    url: providerConfig.url,
    has_auth_token: Boolean(providerConfig.auth_token),
    sidecar: providerConfig.sidecar,
  }
  if (settings.value) {
    settings.value = { ...settings.value, tool_providers: [...settings.value.tool_providers, temporaryProvider] }
  }
  try {
    await createToolProvider(providerConfig)
    await refreshWizardState()
    return true
  } catch (error) {
    if (settings.value) {
      settings.value = { ...settings.value, tool_providers: settings.value.tool_providers.filter(provider => provider.id !== providerConfig.id) }
    }
    addToast(error.message || 'Could not add provider', 'error')
    return false
  }
}

async function handleToolProviderDelete(providerId) {
  const originalProviders = settings.value?.tool_providers || []
  if (settings.value) {
    settings.value = { ...settings.value, tool_providers: originalProviders.filter(provider => provider.id !== providerId) }
  }
  try {
    await deleteToolProvider(providerId)
    await refreshReadiness()
  } catch (error) {
    if (settings.value) settings.value = { ...settings.value, tool_providers: originalProviders }
    addToast(error.message || 'Could not remove provider', 'error')
  }
}

function handleProviderStatusChanged(data) {
  if (!settings.value || !data?.provider_id || !data?.status) return
  const freshProviders = settings.value.tool_providers.map(provider =>
    provider.id === data.provider_id ? { ...provider, status: data.status } : provider
  )
  settings.value = {
    ...settings.value,
    tool_providers: preserveConnectingToolProviderStatuses(settings.value.tool_providers, freshProviders),
  }
}

async function handleToolsUpdated() {
  if (!panelVisible.value) return
  await refreshWizardState()
}

watch(shouldShowPanel, async visible => {
  if (!visible || panelVisible.value) return
  panelVisible.value = true
  step.value = 'welcome'
  track('setup_wizard_shown', wizardProps({ wizardVersion: readiness.value?.wizard_version ?? 0 }), 'onboarding')
  await loadWizardSettings()
}, { immediate: true })

onMounted(() => {
  on('provider_status_changed', handleProviderStatusChanged)
  on('tools_updated', handleToolsUpdated)
})

onUnmounted(() => {
  off('provider_status_changed', handleProviderStatusChanged)
  off('tools_updated', handleToolsUpdated)
})
</script>
