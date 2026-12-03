<script setup lang="ts">
// Settings → AI connections, and step 1 of the setup wizard (wizard mode).
// Four first-class choices at one level: Claude, ChatGPT, Antigravity and
// local models. Per-use API keys sit behind one row.
import { computed, onMounted, ref, watch } from 'vue'
import { useAIConnections, PLAN_KINDS, type PlanKind } from '../../../composables/useAIConnections'
import { useLocalModels, serverHost, type LocalProvider } from '../../../composables/useLocalModels'
import ProviderRow from '../ProviderRow.vue'
import ProviderBrandIcon from '../../models/ProviderBrandIcon.vue'
import Tag from '../../ui/Tag.vue'
import PlanConnectionPage from './PlanConnectionPage.vue'
import ChatGPTConnectionPage from './ChatGPTConnectionPage.vue'
import LocalServerAddPage from './LocalServerAddPage.vue'
import LocalServerPage from './LocalServerPage.vue'
import ApiKeyProviders from './ApiKeyProviders.vue'
import { PLAN_VENDORS, accountLine, formatResetTime, programFound } from './planVendors'

const props = withDefaults(defineProps<{
  wizard?: boolean
  llmSettings?: any[]
  setupRequired?: boolean
  /** Stimma Cloud chat models kept on (legacy); shown only then. */
  cloudChatEnabled?: boolean
  initialPage?: string
}>(), { wizard: false, llmSettings: () => [], setupRequired: false, cloudChatEnabled: false, initialPage: '' })
const emit = defineEmits<{ navigate: [section: string] }>()

const page = ref(props.initialPage)
const apiKeys = ref<InstanceType<typeof ApiKeyProviders> | null>(null)
const localPage = ref<InstanceType<typeof LocalServerPage> | null>(null)

const { store: plans, refresh: refreshPlans } = useAIConnections()
const { store: local, loadProviders } = useLocalModels()

const servers = computed<LocalProvider[]>(() => local.providers.filter(provider => provider.enabled !== false))

function planDescription(kind: PlanKind) {
  const status = plans.connections[kind]
  const vendor = PLAN_VENDORS[kind]
  if (status?.state === 'connected') {
    if (status.limit) return status.limit.resets_at ? `Resets at ${formatResetTime(status.limit.resets_at)}.` : 'Limit reached'
    return accountLine(status) || vendor.description
  }
  if (programFound(status) && vendor.program) return `${vendor.program} found on this computer.`
  return vendor.description
}
function planVerb(kind: PlanKind) {
  const status = plans.connections[kind]
  if (status?.state === 'connected') return ''
  return programFound(status) ? 'Use' : 'Connect'
}
function planError(kind: PlanKind) {
  const status = plans.connections[kind]
  return status?.state === 'error' ? status.error || '' : ''
}

function onModels(server: LocalProvider) {
  return server.models.filter(model => model.enabled && model.last_test_passed && model.served !== false)
}
function serverLabel(server: LocalProvider) {
  const host = serverHost(server.base_url)
  return server.name && server.name !== host ? { name: server.name, host } : { name: host, host: '' }
}

function back() {
  if (page.value.startsWith('local:') && localPage.value) {
    localPage.value.back()
    return
  }
  page.value = ''
}

/** Escape steps back one level; false when already at the list. */
function handleEscape() {
  if (!page.value) return false
  if (page.value === 'api-keys' && apiKeys.value?.handleEscape?.()) return true
  back()
  return true
}

async function commitWizardStep() {
  if (page.value === 'api-keys') return (await apiKeys.value?.commitWizardStep?.()) ?? true
  return true
}

defineExpose({ page, back, handleEscape, commitWizardStep })

watch(page, (next) => {
  if (!next) {
    void refreshPlans()
    void loadProviders().catch(() => {})
  }
})
onMounted(() => {
  void refreshPlans()
  void loadProviders().catch(() => {})
})
</script>

<template>
  <div data-testid="ai-connections">
    <PlanConnectionPage v-if="page === 'claude' || page === 'antigravity'" :key="page" :kind="page" @back="page = ''" />
    <ChatGPTConnectionPage v-else-if="page === 'chatgpt'" @back="page = ''" />
    <LocalServerAddPage v-else-if="page === 'local-add'" @back="page = ''" @open="page = `local:${$event}`" />
    <LocalServerPage v-else-if="page.startsWith('local:')" ref="localPage" :key="page" :provider-id="page.slice(6)" @back="page = ''" />
    <ApiKeyProviders
      v-else-if="page === 'api-keys'"
      ref="apiKeys"
      :llm-settings="llmSettings"
      :wizard="wizard"
      @back="page = ''"
      @open-local="page = `local:${$event}`"
    />

    <section v-else>
      <div v-if="!wizard" class="mb-4">
        <h3 class="font-brand text-xl font-semibold leading-tight text-content compact:hidden">AI connections</h3>
        <p class="mt-1 text-xs text-content-tertiary">Runs chat, the agent, and prompt enhancement.</p>
      </div>

      <div v-if="!wizard && setupRequired" class="mb-5 flex w-full items-center gap-3 border-b border-edge-subtle px-1 py-2">
        <span class="h-2 w-2 shrink-0 rounded-full bg-amber-400"></span>
        <p class="text-[13px] text-content-secondary">Connect one to use chat and the agent.</p>
      </div>

      <div class="divide-y divide-edge-subtle">
        <ProviderRow
          v-for="kind in PLAN_KINDS"
          :key="kind"
          :data-testid="`connection-row-${kind}`"
          :name="PLAN_VENDORS[kind].name"
          :description="planDescription(kind)"
          :description-class="plans.connections[kind]?.limit ? 'text-amber-400' : 'text-content-tertiary'"
          :error="planError(kind)"
          :verb="planVerb(kind)"
          @click="page = kind"
        >
          <template #icon><ProviderBrandIcon :provider="PLAN_VENDORS[kind].icon" size="md" /></template>
          <template v-if="plans.connections[kind]?.state === 'connected'" #status>
            <span class="h-2 w-2 shrink-0 rounded-full" :class="plans.connections[kind]?.limit ? 'bg-amber-400' : 'bg-green-500'"></span>
            {{ plans.connections[kind]?.limit ? 'Limit reached' : 'Connected' }}
          </template>
        </ProviderRow>

        <!-- Local models: a peer of the plans. Servers indent under it. -->
        <div>
          <ProviderRow
            data-testid="connection-row-local"
            name="Local models"
            description="Models on your own hardware."
            :verb="servers.length ? 'Add server' : 'Connect'"
            @click="page = 'local-add'"
          >
            <template #icon><ProviderBrandIcon provider="local" size="md" /></template>
          </ProviderRow>
          <div v-if="servers.length" class="mb-2 ml-12">
            <button
              v-for="server in servers"
              :key="server.id"
              type="button"
              :data-testid="`local-server-row-${server.id}`"
              class="-mx-2 flex w-[calc(100%+1rem)] items-center gap-3 rounded-md px-2 py-2 text-left transition-colors duration-150 hover:bg-overlay-subtle focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
              @click="page = `local:${server.id}`"
            >
              <span class="min-w-0 flex-1">
                <span class="block truncate text-[13px] text-content">{{ serverLabel(server).name }}<span v-if="serverLabel(server).host" class="text-content-tertiary"> · {{ serverLabel(server).host }}</span></span>
                <span v-if="onModels(server).length" class="block truncate text-xs text-content-tertiary">{{ onModels(server).map(model => model.name).join(', ') }}</span>
              </span>
              <span class="flex shrink-0 items-center gap-1.5 whitespace-nowrap text-xs text-content-tertiary">
                <span class="h-2 w-2 rounded-full" :class="server.last_test_passed === false ? 'bg-red-500' : onModels(server).length ? 'bg-green-500' : 'bg-content-muted'" />
                <span class="font-mono tabular-nums">{{ onModels(server).length }}</span> in menu
              </span>
              <span class="w-24 shrink-0 rounded-md bg-surface-raised px-3 py-1.5 text-center text-xs font-medium text-content">Manage</span>
            </button>
          </div>
        </div>

        <ProviderRow
          v-if="cloudChatEnabled"
          name="Stimma Cloud chat models"
          description="Older chat models on your Stimma credits."
          @click="emit('navigate', 'account')"
        >
          <template #icon>
            <div class="h-6 w-6 bg-current text-cyan-500 [mask-image:url('/logo.svg')] [mask-position:center] [mask-repeat:no-repeat] [mask-size:contain] [-webkit-mask-image:url('/logo.svg')] [-webkit-mask-position:center] [-webkit-mask-repeat:no-repeat] [-webkit-mask-size:contain]" aria-hidden="true"></div>
          </template>
          <template #name><span class="inline-flex items-center gap-2">Stimma Cloud chat models <Tag>Legacy</Tag></span></template>
          <template #status><span class="h-2 w-2 shrink-0 rounded-full bg-green-500"></span>On</template>
        </ProviderRow>

        <ProviderRow
          data-testid="connection-row-api-keys"
          name="Use an API key"
          description="OpenRouter, OpenAI, Anthropic, and more."
          verb="Open"
          @click="page = 'api-keys'"
        >
          <template #icon>
            <svg class="h-icon-nav w-icon-nav" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path stroke-linecap="round" d="M12 5v14M5 12h14" /></svg>
          </template>
        </ProviderRow>
      </div>
    </section>
  </div>
</template>
