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
        data-escape-layer
        class="fixed inset-0 z-top flex flex-col overflow-hidden bg-base"
      >
        <div class="absolute inset-x-0 top-0 h-10" data-window-drag-region />

        <div class="relative flex min-h-0 flex-1 flex-col overflow-y-auto pt-safe">
          <div class="m-auto w-[600px] max-w-full px-6 py-12 compact:px-4 compact:py-8">
            <Transition
              mode="out-in"
              enter-active-class="transition duration-200 ease-out"
              leave-active-class="transition duration-150 ease-in"
              enter-from-class="translate-y-1.5 opacity-0"
              leave-to-class="-translate-y-1 opacity-0"
            >
              <ConnectAIStep v-if="step === 'ai'" key="ai" @changed="connectionsChanged" />
              <GenerationStep v-else-if="step === 'generation'" key="generation" :ai-name="aiName" :pending-adds="pendingAdds" @changed="connectionsChanged" />
              <div v-else key="no-ai" class="text-center" data-testid="setup-no-ai">
                <h1 class="font-brand text-[34px] font-semibold leading-[1.15] tracking-tight text-content compact:text-[28px]">Continue without AI?</h1>
                <p class="mx-auto mt-2.5 max-w-[440px] text-[14px] leading-relaxed text-content-secondary">You can connect it anytime in Settings.</p>
              </div>
            </Transition>

            <div class="mt-9 flex items-center justify-center gap-2">
              <template v-if="step === 'ai'">
                <button v-if="!aiName" type="button" data-testid="setup-skip" :class="QUIET" @click="goToStep('generation')">Skip for now</button>
                <button v-else type="button" data-testid="setup-continue" :class="VIVID" @click="goToStep('generation')">Continue</button>
              </template>
              <template v-else-if="step === 'generation'">
                <button type="button" data-testid="setup-back" :class="QUIET" @click="goToStep('ai')">Back</button>
                <button v-if="aiName" type="button" data-testid="setup-start" :class="VIVID" @click="finish">Start creating</button>
                <button v-else type="button" data-testid="setup-continue" :class="PLAIN" @click="goToStep('no-ai')">Continue</button>
              </template>
              <template v-else>
                <button type="button" data-testid="setup-without-ai" :class="QUIET" @click="finish">Continue without AI</button>
                <button type="button" data-testid="setup-connect-ai" :class="VIVID" @click="goToStep('ai')">Connect your AI</button>
              </template>
            </div>
          </div>
        </div>

        <div class="flex shrink-0 justify-center gap-1.5 pb-[calc(1.75rem+var(--safe-bottom))] pt-3" aria-hidden="true">
          <span v-for="index in 2" :key="index" class="h-1.5 rounded-full transition-all duration-200" :class="index - 1 === stepIndex ? 'w-5 bg-content-secondary' : 'w-1.5 bg-overlay-strong'" />
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup>
/**
 * Setup, right after the "Get started" page: connect your AI, then (if you
 * like) image and video generation, then home, where one coach mark offers
 * to bring in your image folders. Finishing with no AI asks once more.
 *
 * Shown by the readiness gate (useReadiness): whenever this install has not
 * seen the current setup version. Finishing marks it seen.
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useReadiness } from '../composables/useReadiness'
import { useWebSocket } from '../composables/useWebSocket'
import { useTelemetry } from '../composables/useTelemetry'
import { PLAN_KINDS, useAIConnections } from '../composables/useAIConnections'
import { useLocalModels } from '../composables/useLocalModels'
import { apiKeyKind, isKeyConnected, useApiKeyModels } from '../composables/useApiKeyModels'
import { markFoldersCoachmarkDue } from '../composables/useFoldersCoachmark'
import { PLAN_VENDORS } from './settings/connections/planVendors'
import { makeGlobalKey } from '../utils/storageKeys'
import { syncedStorage } from '../utils/workspaceStore'
import ConnectAIStep from './onboarding/ConnectAIStep.vue'
import GenerationStep from './onboarding/GenerationStep.vue'

const VIVID = 'rounded-lg bg-accent px-5 py-2.5 text-sm font-semibold text-accent-on transition-colors duration-150 hover:bg-accent/90 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 ring-offset-2 ring-offset-base'
const QUIET = 'rounded-lg px-4 py-2.5 text-sm font-medium text-content-tertiary transition-colors duration-150 hover:bg-overlay-subtle hover:text-content focus-visible:outline-none focus-visible:ring-2 ring-accent/60'
const PLAIN = 'rounded-lg bg-surface-raised px-5 py-2.5 text-sm font-semibold text-content transition-colors duration-150 hover:bg-surface-hover focus-visible:outline-none focus-visible:ring-2 ring-accent/60'

// Telemetry step names (a closed set): ai | generation | no_ai.
const STEPS = ['ai', 'generation', 'no-ai']

const { readiness, shouldShowPanel, dismissPanel, markWizardSeen, refreshReadiness } = useReadiness()
const { track } = useTelemetry()
const { on, off } = useWebSocket()
const { store: plans } = useAIConnections()
const { store: local } = useLocalModels()
const { store: keyed } = useApiKeyModels()

const step = ref('ai')
const panelVisible = ref(false)
// Keep saves across Back until the config watcher catches up.
const pendingAdds = new Map()
const stepIndex = computed(() => (step.value === 'ai' ? 0 : 1))

/**
 * The AI that's connected, by the name step 2 gives it: the plan, the AI an
 * API key runs ("Claude" for an Anthropic key), or "Your AI" for local models
 * and keys to services that offer many AIs. '' when none.
 */
const aiName = computed(() => {
  const plan = PLAN_KINDS.find(kind => plans.connections[kind]?.state === 'connected')
  if (plan) return PLAN_VENDORS[plan].name
  const key = keyed.providers.find(isKeyConnected)
  if (key) return apiKeyKind(key.kind)?.ai || 'Your AI'
  const localReady = local.providers.some(server => server.enabled !== false && server.models.some(model => model.enabled && model.last_test_passed && model.served !== false))
  if (localReady || readiness.value?.has_agent_llm) return 'Your AI'
  return ''
})

function stepProps(extra = {}) {
  return {
    step: step.value.replace('-', '_'),
    stepIndex: STEPS.indexOf(step.value),
    llmReady: Boolean(aiName.value),
    generationReady: Boolean(readiness.value?.has_generation),
    ...extra,
  }
}

function goToStep(next) {
  step.value = next
  track('setup_wizard_step_viewed', stepProps(), 'onboarding')
  void refreshReadiness()
}

function finish() {
  track('setup_wizard_completed', stepProps(), 'onboarding')
  void markWizardSeen()
  // "Get started" already wrote this; setup reached any other way (a later
  // setup version) finishes onboarding too. Both copies, as there.
  const flag = makeGlobalKey('onboarding_completed')
  localStorage.setItem(flag, '1')
  syncedStorage.setItem(flag, '1')
  markFoldersCoachmarkDue()
  panelVisible.value = false
  dismissPanel()
}

function connectionsChanged() {
  if (panelVisible.value) void refreshReadiness()
}
watch(() => PLAN_KINDS.map(kind => plans.connections[kind]?.state).join(), connectionsChanged)

watch(shouldShowPanel, visible => {
  if (!visible || panelVisible.value) return
  pendingAdds.clear()
  panelVisible.value = true
  step.value = 'ai'
  track('setup_wizard_shown', stepProps({ wizardVersion: readiness.value?.wizard_version ?? 0 }), 'onboarding')
}, { immediate: true })

onMounted(() => on('llm_providers_updated', connectionsChanged))
onUnmounted(() => off('llm_providers_updated', connectionsChanged))
</script>
