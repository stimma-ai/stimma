<template>
  <div class="relative min-w-0" ref="container">
    <button
      type="button"
      :disabled="triggerDisabled"
      @click="toggle"
      aria-haspopup="dialog"
      :aria-expanded="isOpen"
      class="flex items-center gap-1.5 px-2 py-1 rounded-md text-xs transition-colors min-w-0 coarse:min-h-11 coarse:min-w-11"
      :class="triggerDisabled
        ? 'text-content-muted opacity-60 cursor-not-allowed'
        : currentUnavailable
        ? 'text-content-muted opacity-70 hover:text-content-secondary hover:bg-overlay-subtle'
        : 'text-content-muted hover:text-content-secondary hover:bg-overlay-subtle'"
      :title="currentTitle"
    >
      <!-- Spinner until the model list is ready, to avoid the 'auto' -> resolved
           name flicker (label, icon and color all settle at once) -->
      <svg v-if="!modelReady" class="w-3.5 h-3.5 flex-shrink-0 animate-spin text-content-muted" viewBox="0 0 24 24" fill="none">
        <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="3" />
        <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 0 1 8-8V0C5.373 0 0 5.373 0 12h4z" />
      </svg>
      <ModelVendorIcon v-else-if="currentIconModel" :model="currentIconModel" size="sm" />
      <span v-if="modelReady" class="truncate [@container_inputbar_(max-width:24rem)]:hidden">
        {{ currentDisplayName }}<span v-if="currentReasoningLabel" class="text-content-muted"> · {{ currentReasoningLabel }}</span>
      </span>
      <svg
        v-if="!triggerDisabled && modelReady"
        class="w-2.5 h-2.5 text-content-muted transition-transform flex-shrink-0"
        :class="{ 'rotate-180': isOpen }"
        viewBox="0 0 12 12"
        fill="currentColor"
      >
        <path d="M3 4.5L6 8l3-3.5H3z"/>
      </svg>
    </button>

    <Teleport to="body">
      <!-- Backdrop -->
      <div
        v-if="isOpen"
        class="fixed inset-0 z-menu"
        @click="close"
      />
      <!-- Dropdown -->
      <div
        v-if="isOpen"
        ref="dropdown" data-escape-layer
        class="fixed z-menu flex w-96 max-w-[calc(100vw-2rem)] flex-col overflow-hidden rounded-lg border border-edge bg-surface shadow-xl"
        :style="dropdownStyle"
        tabindex="-1"
        role="dialog"
        aria-label="Choose a model"
        @keydown="handleKeydown"
      >
        <div v-if="showSearch" class="flex-shrink-0 border-b border-edge p-2">
          <div class="relative">
            <svg class="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-content-muted" fill="none" viewBox="0 0 24 24" stroke-width="1.75" stroke="currentColor" aria-hidden="true">
              <path stroke-linecap="round" stroke-linejoin="round" d="m21 21-4.35-4.35m1.35-5.4a6.75 6.75 0 1 1-13.5 0 6.75 6.75 0 0 1 13.5 0Z" />
            </svg>
            <input
              ref="searchInput"
              v-model="searchQuery"
              type="search"
              autocomplete="off"
              aria-label="Search models"
              placeholder="Search models…"
              class="w-full rounded-md border border-transparent bg-overlay-subtle py-2 pl-9 pr-3 text-sm text-content placeholder:text-content-muted focus:border-accent focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
            />
          </div>
        </div>

        <!-- Loading state (only when nothing is cached yet; otherwise show the
             cached list and let any refresh happen silently in the background) -->
        <div v-if="loading && models.length === 0" class="px-3 py-3 text-xs text-content-muted">
          Loading models...
        </div>

        <template v-else>
          <div data-model-list class="min-h-0 flex-1 overflow-y-auto overscroll-contain py-1">
            <template v-if="filteredAutoModels.length > 0">
              <button
                v-for="model in filteredAutoModels"
                :key="model.slug"
                @click="selectModel(model)"
                class="w-full px-3 py-1.5 text-left flex items-center gap-2 transition-colors"
                :class="modelButtonClass(model)"
                :data-selected="isSelectedModel(model) || undefined"
              >
                <div class="flex-1 min-w-0">
                  <div class="text-sm text-content">{{ model.name }}</div>
                  <div v-if="model.description" class="text-[11px] leading-snug text-content-muted whitespace-normal break-words">{{ model.description }}</div>
                </div>
                <svg v-if="isSelectedModel(model)" class="w-4 h-4 text-selection flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m4.5 12.75 6 6 9-13.5" />
                </svg>
              </button>
            </template>

            <!-- One group per connection: local servers first, Stimma Cloud last. -->
            <div
              v-for="(group, index) in filteredGroups"
              :key="group.id"
              :data-model-group="group.id"
              :class="index || filteredAutoModels.length ? 'mt-1 border-t border-edge-subtle pt-1' : ''"
            >
              <div class="flex items-center gap-2 px-3 pb-1 pt-2">
                <span v-if="group.icon === 'stimma'" class="block h-4 w-4 shrink-0 bg-current text-cyan-500 [mask-image:url('/logo.svg')] [mask-position:center] [mask-repeat:no-repeat] [mask-size:contain] [-webkit-mask-image:url('/logo.svg')] [-webkit-mask-position:center] [-webkit-mask-repeat:no-repeat] [-webkit-mask-size:contain]" aria-hidden="true" />
                <ProviderBrandIcon v-else :provider="group.icon" size="sm" />
                <span class="text-xs font-semibold text-content-secondary">{{ group.name }}</span>
                <Tag v-if="group.tag">{{ group.tag }}</Tag>
                <span v-if="group.sub" class="ml-auto truncate text-[11px]" :class="group.warn ? 'text-amber-400' : 'text-content-muted'">{{ group.sub }}</span>
              </div>
              <button
                v-for="model in group.models"
                :key="model.slug"
                type="button"
                @click="selectModel(model)"
                class="flex w-full items-center gap-2 py-2 pl-9 pr-3 text-left transition-colors"
                :class="modelButtonClass(model)"
                :data-selected="isSelectedModel(model) || undefined"
              >
                <span class="min-w-0 flex-1 truncate text-sm" :class="group.warn ? 'text-content-tertiary' : 'text-content'">{{ model.name }}</span>
                <Tag v-for="slot in slotTags[model.slug] || []" :key="slot" data-slot-tag>{{ slot }}</Tag>
                <svg v-if="isSelectedModel(model)" class="h-4 w-4 shrink-0 text-selection" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m4.5 12.75 6 6 9-13.5" />
                </svg>
              </button>
            </div>

            <!-- Empty state -->
            <div v-if="!hasModelResults" class="px-3 py-8 text-center text-xs text-content-muted">
              {{ hasSearch ? `No models match “${searchQuery.trim()}”` : 'No models available' }}
            </div>
          </div>

          <div class="flex-shrink-0 border-t border-edge px-3 py-2">
            <div v-if="onChatGPTPlan" class="mb-2 flex items-center gap-2 text-[11px]" data-testid="chatgpt-plan-usage">
              <span class="min-w-0 flex-1 truncate text-content-muted">Using ChatGPT plan</span>
              <Button v-if="manageUsageUrl('chatgpt')" variant="link" @click="manageUsage">Manage usage</Button>
            </div>
            <div class="flex items-end gap-2">
              <div v-if="reasoningOptions.length" class="min-w-0">
                <div class="mb-1.5 text-[11px] font-medium text-content-muted">Reasoning</div>
                <div class="flex flex-wrap gap-1">
                  <button
                    v-for="level in reasoningOptions"
                    :key="level"
                    @click="selectReasoning(level)"
                    class="rounded-md border px-2 py-1 text-[11px] capitalize"
                    :class="level === currentReasoningLevel ? 'border-blue-500/50 bg-blue-500/15 text-blue-400' : 'border-edge-subtle bg-overlay-light text-content-secondary hover:text-content'"
                  >{{ reasoningLabel(level) }}</button>
                </div>
              </div>
              <button
                type="button"
                class="ml-auto flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-content-tertiary transition-colors duration-150 hover:bg-overlay-subtle hover:text-content focus-visible:outline-none focus-visible:ring-2 ring-accent/60 coarse:min-h-11 coarse:min-w-11"
                title="AI connections"
                aria-label="AI connections"
                @click="openConnections"
              >
                <svg class="h-icon-nav w-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="1.75" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M10.5 6h9.75M10.5 6a1.5 1.5 0 1 1-3 0m3 0a1.5 1.5 0 1 0-3 0M3.75 6H7.5m3 12h9.75m-9.75 0a1.5 1.5 0 0 1-3 0m3 0a1.5 1.5 0 0 0-3 0m-3.75 0H7.5m9-6h3.75m-3.75 0a1.5 1.5 0 0 1-3 0m3 0a1.5 1.5 0 0 0-3 0m-9.75 0h9.75" /></svg>
              </button>
            </div>
          </div>
        </template>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { reportActionError } from '../../composables/useToasts'
import { consumeEscape, isTopmostEscapeLayer } from '../../utils/escapeLayers'
import { useViewport } from '../../composables/useViewport'
import { useLightDismiss } from '../../composables/useLightDismiss'
import { ref, computed, nextTick, onMounted, onBeforeUnmount, watch } from 'vue'
import axios from 'axios'
import { getApiBase } from '../../apiConfig'
import { normalizeModelSlug, useAvailableModels } from '../../composables/useAvailableModels'
import ModelVendorIcon from '../models/ModelVendorIcon.vue'
import ProviderBrandIcon from '../models/ProviderBrandIcon.vue'
import Tag from '../ui/Tag.vue'
import Button from '../ui/Button.vue'
import { getModelVendorInfo, sortModelsByBrand } from '../../utils/modelVendors'
import { modelSourceLine, usesChatGPTPlan } from '../../utils/modelFunding'
import { manageUsageUrl, openManageUsage, useAIConnections } from '../../composables/useAIConnections'
import { PLAN_VENDORS, formatResetTime } from '../settings/connections/planVendors'

const { allowsAutofocus } = useViewport()

// The menu lists what you connected; a search field appears only once
// there's enough of it to need one.
const SEARCH_THRESHOLD = 14
const PLAN_ORDER = ['claude', 'chatgpt', 'antigravity']

const props = defineProps({
  modelSlug: { type: String, default: null },
  /** What the chat's next message runs on, as the server resolves it (null until known). */
  runModelSlug: { type: String, default: null },
  /** This chat's pinned reasoning effort, or null to inherit. */
  reasoningEffort: { type: String, default: null },
  chatId: { type: Number, default: null },
  projectId: { type: Number, default: null },
  disabled: { type: Boolean, default: false },
  disabledLabel: { type: String, default: 'Model unavailable' },
})

const emit = defineEmits(['update:modelSlug', 'update:reasoningEffort'])

const { models, selectableModels, globalDefault, reasoningLevels, roleDefaults, loading, hasFetched, fetchModels, getModelDisplayName, getSelectableModel } = useAvailableModels()

const container = ref(null)
const dropdown = ref(null)
const searchInput = ref(null)
const isOpen = ref(false)
const searchQuery = ref('')
const dropdownStyle = ref({})
const { store: plans } = useAIConnections()

// The effective slug (what's actually being used): the server's answer once known,
// so a choice that can't run now shows the model standing in for it.
const effectiveSlug = computed(() => normalizeModelSlug(props.runModelSlug || props.modelSlug || (props.projectId ? roleDefaults.value?.chat?.project : null) || globalDefault.value))

const currentDisplayName = computed(() => {
  if (catalogReady.value && selectableModels.value.length === 0) return 'No models available'
  if (props.disabled) return props.disabledLabel
  if (currentUnavailable.value) return 'Choose a model'
  return getModelDisplayName(effectiveSlug.value)
})

// The trigger shows a spinner until the model list resolves, so the label
// doesn't flicker from the raw 'auto' slug to its resolved name. Once the
// in-memory cache is warm (subsequent mounts) models are present immediately,
// so there's no spinner and no hop.
const catalogReady = computed(() => hasFetched.value || models.value.length > 0)
const modelReady = computed(() => props.disabled || catalogReady.value)
const triggerDisabled = computed(() => props.disabled || (
  catalogReady.value && selectableModels.value.length === 0
))

const selectedModel = computed(() => selectableModels.value.find(m => m.slug === effectiveSlug.value))
const resolvedModel = computed(() => getSelectableModel(effectiveSlug.value))
const currentIconModel = computed(() => resolvedModel.value || selectedModel.value)
const resolvedEffectiveSlug = computed(() => selectedModel.value?.resolved_slug || effectiveSlug.value)
const reasoningModel = computed(() => resolvedModel.value || selectedModel.value)
const reasoningOptions = computed(() => reasoningModel.value?.reasoning?.levels || [])
const currentReasoningLevel = computed(() => {
  const model = reasoningModel.value
  if (!model) return null
  // This chat's own effort first, then what a new chat would start on (the
  // "LLM for new Chats" row). `reasoningLevels` is the older global per-model
  // map, kept as a fallback for chats saved before effort moved onto the chat.
  const stored = props.reasoningEffort
    || reasoningLevels.value[model.slug]
    || roleDefaults.value?.chat?.resolved?.effort
    || model.reasoning?.default
    || null
  // The stored level belongs to whichever model the chat was on when it was
  // set, and models don't share a level vocabulary — a chat carrying 'medium'
  // from Sonnet lands on a model offering only off/high. The request never
  // uses the stale value: the cloud's selectReasoning falls back to the
  // model's default, then its first level. Mirror that exactly so the label
  // reports what actually goes on the wire, and so the matching toggle
  // button reads as selected. The stored value is deliberately left alone —
  // switching back to a model that offers 'medium' should restore it.
  const levels = reasoningOptions.value
  if (!levels.length || stored === null) return stored
  if (levels.includes(stored)) return stored
  return levels.includes(model.reasoning?.default) ? model.reasoning.default : levels[0]
})
// What the next message runs on, `auto` included: on a ChatGPT plan the menu says so (OpenAI's rules).
const onChatGPTPlan = computed(() => usesChatGPTPlan(getSelectableModel(resolvedEffectiveSlug.value) || reasoningModel.value))
const currentReasoningLabel = computed(() => currentReasoningLevel.value ? reasoningLabel(currentReasoningLevel.value) : '')

const currentUnavailable = computed(() => {
  if (!catalogReady.value || loading.value && !hasFetched.value) return false
  return Boolean(effectiveSlug.value && !selectedModel.value)
})

const currentTitle = computed(() => {
  const model = selectedModel.value
  const display = currentDisplayName.value
  if (!model) return display
  const description = model.description
  return description ? `${display}: ${description}` : display
})

const autoModels = computed(() => selectableModels.value.filter(m => m.source === 'auto'))
const visibleAutoModels = computed(() => autoModels.value.filter(m => !m.resolved_slug))
const connectedModels = computed(() => selectableModels.value.filter(m => m.source !== 'auto'))

/** One group per connection: local servers, plans, API keys, then Stimma Cloud. */
const groups = computed(() => {
  const byId = new Map()
  const add = (id, rank, make, model) => {
    if (!byId.has(id)) byId.set(id, { id, rank, models: [], ...make() })
    byId.get(id).models.push(model)
  }
  for (const model of connectedModels.value) {
    if (model.source === 'stimma_cloud') {
      add('stimma_cloud', 4, () => ({ name: 'Stimma Cloud', icon: 'stimma', tag: 'Legacy' }), model)
    } else if (model.source === 'endpoint' || model.provider_kind === 'local') {
      const id = model.provider_id || 'endpoint'
      add(`local:${id}`, 0, () => ({ name: model.provider_name || 'Local models', icon: 'local' }), model)
    } else if (PLAN_ORDER.includes(model.provider_kind)) {
      const kind = model.provider_kind
      const status = plans.connections[kind]
      const limit = status?.limit
      add(kind, 1 + PLAN_ORDER.indexOf(kind) / 10, () => ({
        name: PLAN_VENDORS[kind].name,
        icon: PLAN_VENDORS[kind].icon,
        sub: limit ? `Limit reached${limit.resets_at ? ` · resets at ${formatResetTime(limit.resets_at)}` : ''}` : status?.plan ? `${status.plan} plan` : '',
        warn: Boolean(limit),
      }), model)
    } else {
      add(`provider:${model.provider_id || model.provider_kind}`, 2, () => ({ name: model.provider_name || 'Models', icon: model.provider_kind }), model)
    }
  }
  return [...byId.values()]
    .sort((a, b) => a.rank - b.rank)
    .map(group => ({ ...group, models: group.rank === 1 ? group.models : sortModelsByBrand(group.models) }))
})
/** Which models this profile runs as Agent and Fast, named beside them. */
const slotTags = computed(() => {
  const tags = {}
  for (const [slot, label] of [['agent', 'Agent'], ['fast', 'Fast']]) {
    const slug = roleDefaults.value?.[slot]?.resolved?.model
    if (slug) (tags[slug] ||= []).push(label)
  }
  return tags
})
const modelCount = computed(() => connectedModels.value.length)
const showSearch = computed(() => modelCount.value > SEARCH_THRESHOLD)
const searchTokens = computed(() => searchQuery.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean))
const hasSearch = computed(() => searchTokens.value.length > 0)
const filteredAutoModels = computed(() => visibleAutoModels.value.filter(modelMatchesSearch))
const filteredGroups = computed(() => groups.value
  .map(group => ({ ...group, models: group.models.filter(modelMatchesSearch) }))
  .filter(group => group.models.length))
const hasModelResults = computed(() => filteredAutoModels.value.length > 0 || filteredGroups.value.length > 0)

function manageUsage() {
  close()
  void openManageUsage('chatgpt')
}

function openConnections() {
  close()
  window.dispatchEvent(new CustomEvent('open-settings', { detail: 'ai-services' }))
}

onMounted(() => {
  // Use the in-memory cache if it's fresh; only the first open of a run hits
  // the server. A stale cache refreshes silently without flipping the loading UI.
  fetchModels(props.projectId)
  window.addEventListener('resize', positionDropdown)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', positionDropdown)
  document.removeEventListener('keydown', handleKeydown)
})

function toggle() {
  if (isOpen.value) {
    close()
  } else {
    open()
  }
}

function open() {
  if (triggerDisabled.value) return
  fetchModels(props.projectId)
  isOpen.value = true
  document.addEventListener('keydown', handleKeydown)
  nextTick(() => {
    positionDropdown()
    // After the height the dropdown just got is laid out.
    revealPending = true
    nextTick(revealSelected)
    if (allowsAutofocus.value) searchInput.value?.focus()
  })
}

// The chat's model (and its Agent or Fast tag) may sit below the fold, under
// the plans: open with it in view.
let revealPending = false

function revealSelected() {
  if (!revealPending) return
  const row = dropdown.value?.querySelector('[data-selected]')
  const list = row?.closest('[data-model-list]')
  if (!row || !list) return
  revealPending = false
  const r = row.getBoundingClientRect()
  const l = list.getBoundingClientRect()
  if (r.top >= l.top && r.bottom <= l.bottom) return
  list.scrollTop += r.top - l.top - (l.height - r.height) / 2
}

// The models, or the model this chat falls back to, may arrive after the menu
// opens: reveal the row once it renders.
watch(filteredGroups, () => { if (isOpen.value) nextTick(revealSelected) })
watch([effectiveSlug, resolvedEffectiveSlug], () => {
  if (!isOpen.value) return
  revealPending = true
  nextTick(revealSelected)
})

function close() {
  revealPending = false
  document.removeEventListener('keydown', handleKeydown)
  isOpen.value = false
  searchQuery.value = ''
}

useLightDismiss({
  isOpen: () => isOpen.value,
  inside: () => [dropdown.value],
  close: () => close(),
})

async function selectModel(model) {
  if (!getSelectableModel(model.slug)) return
  close()
  const slug = model.slug
  const newSlug = slug
  emit('update:modelSlug', newSlug)

  // Persist to this chat only. Picking a model here used to also rewrite the
  // profile-wide default for new chats, so one experiment silently retargeted
  // every future chat in every profile. That default now changes only from
  // Settings > Agent (or a project override).
  try {
    if (props.chatId != null) {
      await axios.patch(`${getApiBase()}/chats/${props.chatId}`, {
        model_slug: newSlug,
      })
    }
    await fetchModels(props.projectId, true)
  } catch (err) {
    reportActionError("Couldn't save model.", err)
  }
}

function reasoningLabel(level) {
  return level === 'off' ? 'Off' : level === 'xhigh' ? 'XHigh' : level
}

async function selectReasoning(level) {
  // Effort belongs to THIS chat. It used to be written per-model and globally,
  // so turning one chat up to Max turned every chat on that model up with it.
  emit('update:reasoningEffort', level)
  if (props.chatId == null) return
  try {
    await axios.patch(`${getApiBase()}/chats/${props.chatId}`, {
      reasoning_effort: level,
    })
  } catch (err) {
    reportActionError("Couldn't save reasoning effort.", err)
  }
}

function isSelectedModel(model) {
  return model.slug === effectiveSlug.value || (
    effectiveSlug.value === 'auto' && model.slug === resolvedEffectiveSlug.value
  )
}

function modelButtonClass(model) {
  if (isSelectedModel(model)) return 'bg-selection/10'
  return 'hover:bg-overlay-subtle'
}

function modelVendorLabel(model) {
  return getModelVendorInfo(model)?.label || ''
}

function modelMatchesSearch(model) {
  if (!searchTokens.value.length) return true
  const text = [
    model.name,
    model.slug,
    model.description,
    model.endpoint_model,
    model.endpoint_url,
    model.provider,
    model.provider_name,
    model.provider_kind,
    model.model_vendor,
    model.model_id,
    model.canonical_model_id,
    model.cost_tier,
    model.shadowed_by_provider,
    modelVendorLabel(model),
    modelSourceLine(model),
  ].filter(Boolean).join(' ').toLocaleLowerCase()
  return searchTokens.value.every(token => text.includes(token))
}

function handleKeydown(e) {
  if (!e.defaultPrevented && e.key === 'Escape' && isTopmostEscapeLayer(dropdown.value)) {
    consumeEscape(e)
    close()
  }
}

function positionDropdown() {
  if (!container.value) return
  const rect = container.value.getBoundingClientRect()
  const dropdownWidth = Math.min(384, window.innerWidth - 32)
  const left = Math.max(16, Math.min(rect.left, window.innerWidth - dropdownWidth - 16))
  const spaceAbove = Math.max(0, rect.top - 16)
  const spaceBelow = Math.max(0, window.innerHeight - rect.bottom - 16)
  const positionAbove = spaceAbove >= spaceBelow
  const availableHeight = Math.min(640, positionAbove ? spaceAbove : spaceBelow)

  dropdownStyle.value = {
    left: `${left}px`,
    maxHeight: `${availableHeight}px`,
    ...(positionAbove
      ? { bottom: `${window.innerHeight - rect.top + 4}px` }
      : { top: `${rect.bottom + 4}px` }),
  }
}
</script>
