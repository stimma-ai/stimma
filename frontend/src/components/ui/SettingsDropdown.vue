<template>
  <div class="relative inline-block max-w-full" ref="container">
    <button
      type="button"
      :disabled="disabled"
      @click="toggle"
      @keydown="handleButtonKeydown"
      class="relative flex items-center gap-1.5 text-content-secondary text-sm cursor-pointer hover:text-content transition-colors disabled:opacity-40 disabled:cursor-not-allowed disabled:hover:text-content-secondary"
      :class="[
        control ? 'max-w-[min(28rem,calc(100vw-2rem))] justify-between rounded-md border border-edge bg-surface-raised py-2 text-left hover:border-accent/50' : 'max-w-full',
        control ? (compact ? 'px-2' : 'px-3') : '',
        control && !compact ? 'min-w-52' : '',
        fill ? 'w-full' : '',
      ]"
      aria-haspopup="listbox"
      :aria-expanded="isOpen"
    >
      <ModelVendorIcon v-if="showVendorIcons && selectedOption" :model="selectedOption.vendor" size="sm" />
      <span class="flex min-w-0 flex-1 items-baseline gap-1.5">
        <span :class="['truncate', quiet ? 'text-xs font-mono tabular-nums' : secondary ? 'text-content-secondary' : 'font-medium text-content']">{{ selectedOption?.triggerLabel || selectedOption?.label || placeholder || modelValue }}</span>
        <span
          v-if="!hideTriggerDetails && selectedOption?.description"
          class="shrink-0 text-[11px]"
          :class="selectedOption.tone === 'cloud' ? 'stimma-cloud-text font-medium' : 'text-content-muted'"
        >{{ selectedOption.description }}</span>
      </span>
      <!-- Status dot: this value was set here rather than inherited or chosen
           automatically. Sits right after the name, and is the only thing in
           the trigger that appears conditionally. -->
      <span
        v-if="marked"
        class="h-1.5 w-1.5 shrink-0 rounded-full bg-blue-500"
        aria-hidden="true"
      />
      <span v-if="!hideTriggerDetails && selectedOption?.meta" class="shrink-0 text-[11px] font-mono tabular-nums text-content-muted">{{ selectedOption.meta }}</span>
      <Caret :open="isOpen" class="text-content-muted" />
    </button>

    <Teleport to="body">
      <div
        v-if="isOpen"
        class="fixed inset-0 z-menu"
        data-settings-dropdown
        @click="close"
      />
      <Transition name="menu">
      <div
        v-if="isOpen"
        ref="dropdown" data-escape-layer data-settings-dropdown
        class="fixed z-menu flex max-w-[calc(100vw-1rem)] flex-col overflow-hidden rounded-lg border border-edge bg-surface py-1 shadow-lg"
        :style="dropdownStyle"
        role="listbox"
      >
        <div
          v-if="searchable"
          class="shrink-0 border-b border-edge"
          :class="spacious ? 'px-3 py-2' : 'px-2 pt-1 pb-1.5'"
        >
          <input
            ref="searchInput"
            v-model="searchQuery"
            type="text"
            placeholder="Search..."
            class="w-full rounded border border-edge-subtle bg-overlay-faint text-sm text-content placeholder:text-content-muted focus:border-accent/50 focus:outline-none"
            :class="spacious ? 'px-3 py-2' : 'px-2 py-1'"
            @keydown="handleDropdownKeydown"
          />
        </div>
        <div
          ref="optionsList"
          class="flex-1 min-h-0 overflow-y-auto"
          :class="spacious ? 'max-h-80' : 'max-h-64'"
          tabindex="-1"
          @keydown="handleDropdownKeydown"
        >
          <template
            v-for="(option, index) in visibleOptions"
            :key="option.value"
          >
            <div
              v-if="showSecondaryDividerAt(index)"
              class="my-1 border-t border-edge-subtle"
              role="separator"
            />
            <div
              :ref="el => setOptionRef(el, index)"
              @click="option.disabled ? undefined : select(option.value)"
              @mouseenter="option.disabled ? null : highlightedIndex = index"
              class="flex w-full items-center text-left text-sm transition-colors"
              :class="[
                spacious ? 'gap-3 px-4' : 'gap-2 px-3',
                option.description || option.meta
                  ? spacious ? 'py-3' : 'py-2'
                  : spacious ? 'py-2.5' : 'py-1.5',
                option.disabled
                  ? 'cursor-not-allowed text-content-muted opacity-60'
                  : index === highlightedIndex
                    ? 'bg-overlay-hover'
                    : option.value === modelValue
                      ? 'bg-selection/15'
                      : 'hover:bg-surface-raised',
              ]"
              role="option"
              :aria-selected="option.value === modelValue"
              :aria-disabled="option.disabled || undefined"
            >
              <ModelVendorIcon v-if="showVendorIcons" :model="option.vendor" size="sm" />
              <span class="min-w-0 flex-1">
                <span class="flex items-baseline justify-between gap-3">
                  <span class="flex min-w-0 items-center gap-1.5">
                    <span class="truncate font-medium" :class="option.disabled ? 'text-content-muted' : 'text-content'">{{ option.label }}</span>
                    <span
                      v-if="option.tag"
                      class="shrink-0 rounded border border-edge-subtle px-1 text-[9.5px] uppercase tracking-wide text-content-muted"
                    >{{ option.tag }}</span>
                  </span>
                  <span v-if="option.meta" class="shrink-0 text-[11px] font-mono tabular-nums text-content-muted">{{ option.meta }}</span>
                </span>
                <span
                  v-if="option.description"
                  class="mt-0.5 block truncate text-[11px]"
                  :class="option.tone === 'cloud' ? 'stimma-cloud-text font-medium' : 'text-content-muted'"
                >{{ option.description }}</span>
              </span>
              <button
                v-if="option.previewUrl && !option.disabled"
                type="button"
                class="flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-content-muted transition-colors duration-150 hover:bg-overlay-subtle hover:text-content focus-visible:outline-none focus-visible:ring-2 ring-accent/60"
                :class="previewingValue === option.value ? 'text-accent-hi' : ''"
                :aria-label="previewingValue === option.value ? `Stop ${option.label} preview` : `Preview ${option.label}`"
                @click.stop="togglePreview(option)"
              >
                <svg v-if="previewingValue === option.value" class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                  <path d="M7 6.75A.75.75 0 0 1 7.75 6h2.5a.75.75 0 0 1 .75.75v10.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1-.75-.75V6.75Zm6 0a.75.75 0 0 1 .75-.75h2.5a.75.75 0 0 1 .75.75v10.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1-.75-.75V6.75Z" />
                </svg>
                <svg v-else class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                  <path d="M8.25 5.824v12.352a.75.75 0 0 0 1.125.65l10.696-6.176a.75.75 0 0 0 0-1.3L9.375 5.175a.75.75 0 0 0-1.125.65Z" />
                </svg>
              </button>
              <svg v-if="option.value === modelValue" class="h-3.5 w-3.5 shrink-0 text-accent-hi" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75">
                <path stroke-linecap="round" stroke-linejoin="round" d="m4.5 12.75 6 6 9-13.5" />
              </svg>
            </div>
          </template>
          <button
            v-if="hasHiddenSecondary"
            type="button"
            data-dropdown-more
            class="mt-1 flex w-full items-center justify-between border-t border-edge-subtle px-3 py-2 text-left text-xs text-content-muted transition-colors hover:bg-surface-raised hover:text-content"
            @click.stop="expandSecondary"
          >
            <span>{{ moreLabel || 'More options' }}</span>
            <span class="text-[11px] tabular-nums">{{ hiddenSecondaryCount }}</span>
          </button>
          <div v-if="isSearching" class="px-3 py-1.5 text-sm text-content-muted">
            Searching…
          </div>
          <div v-if="visibleOptions.length === 0 && !hasHiddenSecondary && !isSearching" class="px-3 py-1.5 text-sm text-content-muted">
            No matches
          </div>
        </div>
      </div>
      </Transition>
    </Teleport>
  </div>
</template>

<script setup lang="ts">
import { consumeEscape, isTopmostEscapeLayer } from '../../utils/escapeLayers'
import { useViewport } from '../../composables/useViewport'
import { useLightDismiss } from '../../composables/useLightDismiss'
import { ref, computed, watch, nextTick, onUnmounted } from 'vue'
import ModelVendorIcon from '../models/ModelVendorIcon.vue'
import Caret from './Caret.vue'
import type { ModelVendorId } from '../../utils/modelVendors'

const { allowsAutofocus } = useViewport()

interface Option {
  value: string
  label: string
  triggerLabel?: string
  description?: string
  meta?: string
  /** Small pill beside the label, e.g. marking which option is the default. */
  tag?: string
  tone?: 'cloud'
  vendor?: ModelVendorId
  disabled?: boolean
  previewUrl?: string
  /** Tucked under the collapsible "More" cut until expanded or searched. */
  secondary?: boolean
}

const props = defineProps<{
  modelValue: string
  options: Option[]
  disabled?: boolean
  control?: boolean
  fill?: boolean
  compact?: boolean
  /** Value-row variant (§3.3 parameters grammar): the trigger label renders
      as a quiet small value that inherits the secondary/hover color instead
      of the bold bright settings-page treatment. */
  quiet?: boolean
  /** Secondary-weight label for a toolbar value (a sort order): regular weight, secondary color. */
  secondary?: boolean
  hideTriggerDetails?: boolean
  /** Show a status dot: this value was set on this screen, not inherited. */
  marked?: boolean
  /** More generous search and option spacing for rich option catalogs. */
  spacious?: boolean
  menuWidth?: number
  placeholder?: string
  /** Label for the disclosure row when some options are marked `secondary`. */
  moreLabel?: string
  /** Server-backed catalog search used when an enum is too large for the schema. */
  searchOptions?: (query: string) => Promise<Option[]>
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
}>()

// Large catalogs (e.g. MiniMax Speech's 332 voices) are unusable as a plain
// scroll list — auto-enable a search box once the option count crosses this.
const SEARCH_THRESHOLD = 12

const container = ref<HTMLElement | null>(null)
const dropdown = ref<HTMLElement | null>(null)
const optionsList = ref<HTMLElement | null>(null)
const searchInput = ref<HTMLInputElement | null>(null)
const isOpen = ref(false)
const showSecondary = ref(false)
const dropdownStyle = ref<Record<string, string>>({})
const highlightedIndex = ref(0)
const searchQuery = ref('')
const optionRefs = ref<(HTMLElement | null)[]>([])
const remoteOptions = ref<Option[]>([])
const selectedRemoteOption = ref<Option | null>(null)
const isSearching = ref(false)
const previewingValue = ref<string | null>(null)
let searchTimer: ReturnType<typeof setTimeout> | null = null
let searchGeneration = 0
let previewAudio: HTMLAudioElement | null = null

const allOptions = computed(() => {
  const seen = new Set<string>()
  return [
    ...(selectedRemoteOption.value ? [selectedRemoteOption.value] : []),
    ...remoteOptions.value,
    ...props.options,
  ].filter((option) => {
    if (seen.has(option.value)) return false
    seen.add(option.value)
    return true
  })
})

const searchable = computed(() => !!props.searchOptions || allOptions.value.length > SEARCH_THRESHOLD)

const hasSearchQuery = computed(() => searchable.value && searchQuery.value.trim().length > 0)

const filteredOptions = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!searchable.value || !q) return allOptions.value
  return allOptions.value.filter(o => [o.label, o.description, o.meta, o.value].some(value => value?.toLowerCase().includes(q)))
})

const secondaryOptions = computed(() => filteredOptions.value.filter(o => o.secondary))
const hasHiddenSecondary = computed(() => !hasSearchQuery.value && !showSecondary.value && secondaryOptions.value.length > 0)
const hiddenSecondaryCount = computed(() => secondaryOptions.value.length)

const visibleOptions = computed(() => {
  if (hasSearchQuery.value || showSecondary.value) return filteredOptions.value
  return filteredOptions.value.filter(o => !o.secondary)
})

function showSecondaryDividerAt(index: number): boolean {
  if (hasSearchQuery.value || !showSecondary.value || index <= 0) return false
  return Boolean(visibleOptions.value[index]?.secondary && !visibleOptions.value[index - 1]?.secondary)
}

let pendingHighlightIndex: number | null = null

function expandSecondary() {
  const firstSecondaryIdx = filteredOptions.value.findIndex(o => o.secondary && !o.disabled)
  pendingHighlightIndex = firstSecondaryIdx >= 0 ? firstSecondaryIdx : null
  showSecondary.value = true
}

function setOptionRef(el: any, index: number) {
  optionRefs.value[index] = el
}

const selectedOption = computed(() => allOptions.value.find(o => o.value === props.modelValue))
const showVendorIcons = computed(() => allOptions.value.some(option => option.vendor))

function toggle() {
  if (isOpen.value) {
    close()
  } else {
    open()
  }
}

function open() {
  searchQuery.value = ''
  optionRefs.value = []
  // Keep secondary options under the cut unless the current selection lives there.
  showSecondary.value = Boolean(allOptions.value.find(o => o.value === props.modelValue)?.secondary)
  // Set highlighted index to current selection
  const currentIndex = visibleOptions.value.findIndex(o => o.value === props.modelValue && !o.disabled)
  const firstEnabled = visibleOptions.value.findIndex(o => !o.disabled)
  highlightedIndex.value = currentIndex >= 0 ? currentIndex : Math.max(0, firstEnabled)
  isOpen.value = true
  scheduleRemoteSearch('')
  nextTick(() => {
    positionDropdown()
    // Focus the search box if present, otherwise the options list for keyboard events
    if (searchable.value && allowsAutofocus.value) {
      searchInput.value?.focus()
    } else {
      optionsList.value?.focus()
    }
    // Scroll highlighted item into view
    scrollToHighlighted()
  })
}

function close() {
  isOpen.value = false
  stopPreview()
}

// The dropdown and its backdrop carry data-settings-dropdown so a menu that
// hosts this one can count them as its own (insideSelector).
useLightDismiss({
  isOpen: () => isOpen.value,
  inside: () => [dropdown.value],
  close: () => close(),
})

function select(value: string) {
  const option = allOptions.value.find(candidate => candidate.value === value)
  if (option?.disabled) return
  if (option && !props.options.some(candidate => candidate.value === value)) selectedRemoteOption.value = option
  emit('update:modelValue', value)
  close()
}

function scheduleRemoteSearch(query: string) {
  if (!props.searchOptions) return
  if (searchTimer) clearTimeout(searchTimer)
  const generation = ++searchGeneration
  searchTimer = setTimeout(async () => {
    isSearching.value = true
    try {
      const options = await props.searchOptions!(query)
      if (generation === searchGeneration) remoteOptions.value = options
    } catch {
      if (generation === searchGeneration) remoteOptions.value = []
    } finally {
      if (generation === searchGeneration) isSearching.value = false
    }
  }, query ? 220 : 0)
}

function stopPreview() {
  previewAudio?.pause()
  previewAudio = null
  previewingValue.value = null
}

function togglePreview(option: Option) {
  if (!option.previewUrl) return
  if (previewingValue.value === option.value) {
    stopPreview()
    return
  }
  stopPreview()
  const audio = new Audio(option.previewUrl)
  previewAudio = audio
  previewingValue.value = option.value
  audio.addEventListener('ended', stopPreview, { once: true })
  audio.addEventListener('error', stopPreview, { once: true })
  void audio.play().catch(stopPreview)
}

function moveHighlight(direction: 1 | -1) {
  let index = highlightedIndex.value
  for (let attempts = 0; attempts < visibleOptions.value.length; attempts += 1) {
    index = Math.max(0, Math.min(index + direction, visibleOptions.value.length - 1))
    if (!visibleOptions.value[index]?.disabled) {
      highlightedIndex.value = index
      scrollToHighlighted()
      return
    }
    if (index === 0 || index === visibleOptions.value.length - 1) return
  }
}

function scrollToHighlighted() {
  const el = optionRefs.value[highlightedIndex.value]
  el?.scrollIntoView({ block: 'nearest' })
}

function handleButtonKeydown(e: KeyboardEvent) {
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    e.preventDefault()
    if (!isOpen.value) {
      open()
    }
  }
}

function handleDropdownKeydown(e: KeyboardEvent) {
  switch (e.key) {
    case 'ArrowDown':
      e.preventDefault()
      moveHighlight(1)
      break
    case 'ArrowUp':
      e.preventDefault()
      moveHighlight(-1)
      break
    case 'Enter':
      e.preventDefault()
      if (visibleOptions.value[highlightedIndex.value]) {
        select(visibleOptions.value[highlightedIndex.value].value)
      }
      break
    case 'Escape':
      handleGlobalKeydown(e)
      break
  }
}

// Re-anchor the highlight and scroll position whenever the visible list
// changes shape (typing narrows/widens it, or expanding More) so arrow-key nav stays in range.
watch(visibleOptions, () => {
  optionRefs.value = []
  const target = pendingHighlightIndex
  pendingHighlightIndex = null
  if (target !== null && target >= 0 && target < visibleOptions.value.length && !visibleOptions.value[target]?.disabled) {
    highlightedIndex.value = target
  } else {
    highlightedIndex.value = Math.max(0, visibleOptions.value.findIndex(option => !option.disabled))
  }
  nextTick(() => {
    scrollToHighlighted()
    if (isOpen.value) positionDropdown()
  })
})

watch(searchQuery, (query) => {
  if (isOpen.value) scheduleRemoteSearch(query)
})

// Cap how wide the menu is allowed to grow to fit its content. Wide enough to
// spell out long option labels (film stocks, voices) without truncating, but
// not so wide it sprawls across a large window.
const MENU_MAX_CONTENT_WIDTH = 560

function positionDropdown() {
  if (!container.value || !dropdown.value) return

  const rect = container.value.getBoundingClientRect()
  const viewportHeight = window.innerHeight
  const viewportWidth = window.innerWidth

  // Menu is at least as wide as the trigger (or an explicit menuWidth), and is
  // allowed to grow up to the cap / viewport to fit long labels.
  const minWidth = Math.min(
    props.menuWidth || Math.max(rect.width, props.compact ? 176 : 208),
    viewportWidth - 16,
  )
  const maxWidth = Math.min(viewportWidth - 16, Math.max(minWidth, MENU_MAX_CONTENT_WIDTH))

  // Measure the menu's natural (shrink-to-fit) width within [minWidth, maxWidth]
  // so it expands to fit content instead of pinning to the trigger's width.
  // Reset width to auto first so re-positioning (e.g. while filtering) re-measures
  // instead of locking to the previously applied width.
  const el = dropdown.value
  el.style.width = 'auto'
  el.style.minWidth = `${minWidth}px`
  el.style.maxWidth = `${maxWidth}px`
  const menuWidth = Math.min(Math.max(el.offsetWidth, minWidth), maxWidth)
  const menuHeight = el.offsetHeight

  // Right-aligned to the button, but keep the left edge on-screen
  const right = Math.max(8, Math.min(viewportWidth - rect.right, viewportWidth - menuWidth - 8))

  const spaceBelow = viewportHeight - rect.bottom - 12
  const spaceAbove = rect.top - 12

  const base = {
    right: `${right}px`,
    width: `${menuWidth}px`,
    minWidth: `${minWidth}px`,
    maxWidth: `${maxWidth}px`,
  }

  if (menuHeight <= spaceBelow) {
    // Show below
    dropdownStyle.value = { ...base, top: `${rect.bottom + 4}px` }
  } else if (menuHeight <= spaceAbove) {
    // Show above
    dropdownStyle.value = { ...base, bottom: `${viewportHeight - rect.top + 4}px` }
  } else {
    // Doesn't fit either side — open on the roomier side and cap height
    const below = spaceBelow >= spaceAbove
    const space = Math.max(Math.floor(below ? spaceBelow : spaceAbove), 40)
    dropdownStyle.value = below
      ? { ...base, top: `${rect.bottom + 4}px`, maxHeight: `${space}px` }
      : { ...base, bottom: `${viewportHeight - rect.top + 4}px`, maxHeight: `${space}px` }
  }
}

// Global keydown handler for escape when open
function handleGlobalKeydown(e: KeyboardEvent) {
  if (!e.defaultPrevented && e.key === 'Escape' && isOpen.value && isTopmostEscapeLayer(dropdown.value)) {
    consumeEscape(e)
    close()
  }
}

watch(isOpen, (open) => {
  if (open) {
    document.addEventListener('keydown', handleGlobalKeydown)
  } else {
    document.removeEventListener('keydown', handleGlobalKeydown)
  }
})

onUnmounted(() => {
  document.removeEventListener('keydown', handleGlobalKeydown)
  if (searchTimer) clearTimeout(searchTimer)
  stopPreview()
})
</script>
