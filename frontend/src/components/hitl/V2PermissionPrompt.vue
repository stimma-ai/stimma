<template>
  <!-- Compact completed state -->
  <div v-if="completed" class="flex items-start gap-2 py-0.5 min-w-0">
    <svg v-if="response?.approved && !response?.stopped" class="w-4 h-4 text-green-500 flex-shrink-0 mt-0.5" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
      <path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75L11.25 15 15 9.75M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
    </svg>
    <svg v-else class="w-4 h-4 text-red-500/70 flex-shrink-0 mt-0.5" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
      <path stroke-linecap="round" stroke-linejoin="round" d="m9.75 9.75 4.5 4.5m0-4.5-4.5 4.5M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z" />
    </svg>
    <div class="min-w-0">
      <div class="text-sm leading-snug truncate">
        <span class="text-content-muted">{{ response?.stopped ? 'Not run' : response?.approved ? 'Allowed' : response?.interrupted ? 'Canceled' : 'Denied' }}{{ ' ' }}</span>
        <span class="text-content">{{ response?.approved && !response?.stopped && response?.scope === 'provider' ? `all ${providerName} tools` : displayName }}</span>
      </div>
      <div
        v-if="providerName"
        class="text-[11px] leading-tight truncate mt-0.5"
        :class="isStimmaCloud ? 'stimma-cloud-text' : 'text-content-muted'"
      >via {{ providerName }}</div>
    </div>
  </div>

  <!-- Active interactive state -->
  <div v-else class="space-y-3">
    <!-- Header -->
    <div v-if="providerGrantable" class="flex items-center gap-2">
      <svg class="w-4 h-4 text-content-muted flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor">
        <path stroke-linecap="round" stroke-linejoin="round" d="M9 17.25v1.007a3 3 0 0 1-.879 2.122L7.5 21h9l-.621-.621A3 3 0 0 1 15 18.257V17.25m6-12V15a2.25 2.25 0 0 1-2.25 2.25H5.25A2.25 2.25 0 0 1 3 15V5.25m18 0A2.25 2.25 0 0 0 18.75 3H5.25A2.25 2.25 0 0 0 3 5.25m18 0V12a2.25 2.25 0 0 1-2.25 2.25H5.25A2.25 2.25 0 0 1 3 12V5.25" />
      </svg>
      <span class="text-sm font-medium text-content-secondary">First time using {{ providerName }}</span>
    </div>
    <div v-else class="flex items-center gap-2">
      <svg class="w-4 h-4 text-amber-500 flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor">
        <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m0-10.036A11.959 11.959 0 013.598 6 11.99 11.99 0 003 9.749c0 5.592 3.824 10.29 9 11.623 5.176-1.332 9-6.03 9-11.622 0-1.31-.21-2.571-.598-3.751h-.152c-3.196 0-6.1-1.248-8.25-3.285zm0 13.036h.008v.008H12v-.008z" />
      </svg>
      <span class="text-sm font-medium text-amber-500">Approval Required</span>
    </div>

    <!-- Tool name + provider + task chip -->
    <div class="min-w-0 space-y-1">
      <div class="flex items-center gap-2">
        <div class="text-sm text-content leading-snug">{{ displayName }}</div>
        <div v-if="taskTypeLabel" class="inline-flex items-center rounded-full border border-edge-subtle bg-surface-raised px-2 py-0.5 text-[11px] leading-none text-content-muted">
          <span>{{ taskTypeLabel }}</span>
        </div>
        <button v-if="hasCodeReview" @click="reviewModalOpen = true" class="text-[11px] text-accent hover:text-accent/80 transition-colors">
          Review
        </button>
      </div>
      <div
        v-if="providerName"
        class="text-[11px] leading-tight"
        :class="isStimmaCloud ? 'stimma-cloud-text' : 'text-content-muted'"
      >
        <template v-if="isMcp">MCP server · </template>{{ providerName }}<span v-if="isCallTool" class="text-content-muted">{{ isStimmaCloud ? ' · uses credits' : providerGrantable ? ' · runs on your computer' : '' }}</span>
      </div>
    </div>

    <!-- Content: call_tool gets rich display -->
    <div v-if="isCallTool" class="space-y-2 max-h-[30vh] overflow-y-auto [overflow-wrap:anywhere]">
      <!-- Input image thumbnails -->
      <div v-if="inputMediaIds.length" class="space-y-2">
        <div class="text-xs font-semibold text-content-secondary">Input images</div>
        <div class="flex flex-wrap gap-2">
        <MediaImage
          v-for="mediaId in inputMediaIds"
          :key="mediaId"
          :media-id="mediaId"
          :thumbnail="true"
          :thumbnail-size="128"
          :draggable="false"
          :enable-context-menu="false"
          container-class="w-16 h-16 rounded-lg overflow-hidden border border-edge-subtle"
          img-class="w-full h-full object-cover"
        />
        </div>
      </div>
      <!-- Prompt text -->
      <div v-if="promptText" class="text-sm text-content-muted leading-relaxed">{{ promptText }}</div>
    </div>

    <div v-else-if="!hasCodeReview && toolArgsPreview" class="bg-surface rounded-lg px-3 py-2 text-xs font-mono text-content-muted max-h-[30vh] overflow-auto whitespace-pre-wrap break-all">{{ toolArgsPreview }}</div>

    <!-- Actions -->
    <div ref="actions" class="flex flex-wrap justify-end gap-3 scroll-mb-4">
      <button
        @click="handleDeny"
        class="px-4 py-2 text-sm text-content-tertiary hover:text-content transition-colors"
      >
        Deny
      </button>
      <button
        v-if="providerGrantable"
        @click="handleAllow('once')"
        class="px-3 py-2 text-sm text-content border border-edge rounded-md hover:bg-overlay-light transition-colors whitespace-nowrap"
      >
        Allow once
      </button>
      <div class="relative flex min-w-0" ref="allowMenuRef">
        <button
          @click="handleAllow(defaultScope)"
          class="px-4 py-2 bg-accent hover:bg-accent/90 text-accent-on text-sm font-medium rounded-l-md transition-colors whitespace-nowrap"
        >
          {{ providerGrantable ? `Always allow ${providerName}` : 'Allow' }}
        </button>
        <button
          @click.stop="toggleAllowMenu"
          class="px-2 py-2 bg-accent hover:bg-accent/90 text-accent-on rounded-r-md border-l border-overlay-medium transition-colors"
        >
          <svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 8.25l-7.5 7.5-7.5-7.5" />
          </svg>
        </button>
        <!-- Teleported: chat items use content-visibility:auto, which clips
             anything painted outside the card. -->
        <Teleport to="body">
        <div
          v-if="allowMenuOpen"
          ref="allowMenuPanelRef"
          data-escape-layer
          class="fixed w-60 bg-surface border border-edge-subtle rounded-lg shadow-lg overflow-hidden z-menu"
          :style="allowMenuStyle"
        >
          <button
            v-if="providerGrantable"
            @click="handleAllow('provider')"
            class="w-full px-3 py-2 text-left text-sm text-content bg-accent/20 hover:bg-accent/30 transition-colors flex items-center justify-between gap-3"
          >
            <span class="truncate">Always allow {{ providerName }}</span>
            <span class="text-[10px] text-accent flex-none">Default</span>
          </button>
          <button
            v-if="providerGrantable"
            @click="handleAllow('always')"
            class="w-full px-3 py-2 text-left text-sm text-content hover:bg-overlay-light transition-colors"
          >
            Always allow this tool
          </button>
          <button
            v-if="!providerGrantable"
            @click="handleAllow('once')"
            class="w-full px-3 py-2 text-left text-sm text-content transition-colors flex items-center justify-between"
            :class="defaultScope === 'once' ? 'bg-accent/20 hover:bg-accent/30' : 'hover:bg-overlay-light'"
          >
            Allow Once
            <span v-if="defaultScope === 'once'" class="text-[10px] text-accent">Default</span>
          </button>
          <button
            @click="handleAllow('chat')"
            class="w-full px-3 py-2 text-left text-sm text-content transition-colors flex items-center justify-between"
            :class="defaultScope === 'chat' ? 'bg-accent/20 hover:bg-accent/30' : 'hover:bg-overlay-light'"
          >
            For this Chat
            <span v-if="defaultScope === 'chat'" class="text-[10px] text-accent">Default</span>
          </button>
          <button
            v-if="allowGlobal && !providerGrantable"
            @click="handleAllow('always')"
            class="w-full px-3 py-2 text-left text-sm text-content transition-colors flex items-center justify-between"
            :class="defaultScope === 'always' ? 'bg-accent/20 hover:bg-accent/30' : 'hover:bg-overlay-light'"
          >
            Always allow this tool
            <span v-if="defaultScope === 'always'" class="text-[10px] text-accent">Default</span>
          </button>
        </div>
        </Teleport>
      </div>
    </div>
  </div>

  <Modal
    :show="reviewModalOpen"
    size="custom"
    custom-class="max-w-5xl w-full max-h-[85vh] flex flex-col overflow-hidden"
    @close="reviewModalOpen = false"
  >
    <template #header>
      <div class="flex items-center justify-between">
        <h3 class="truncate text-sm font-medium text-content">{{ displayName }}</h3>
        <IconButton @click="reviewModalOpen = false">
          <svg class="h-icon-nav w-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12" />
          </svg>
        </IconButton>
      </div>
    </template>

    <div class="flex-1 min-h-0 overflow-auto px-5 py-4">
      <pre class="min-w-max rounded-lg border p-4 text-sm leading-6 select-text" :class="codeBlockClass"><code v-html="highlightedCodeHtml" /></pre>
    </div>

    <template #footer>
      <button
        @click="reviewModalOpen = false"
        class="rounded-md bg-accent px-4 py-2 text-sm font-medium text-accent-on transition-colors hover:bg-accent/90"
      >
        Close
      </button>
    </template>
  </Modal>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { formatTaskTypeLabel } from '../../utils/taskTypeIcons'
import { useLightDismiss } from '../../composables/useLightDismiss'
import { isStimmaCloudTool, toolProviderDisplayName } from '../../utils/stimmaCloud'
import { MediaImage } from '../media'
import Modal from '../ui/Modal.vue'
import IconButton from '../ui/IconButton.vue'
import { useTheme } from '../../composables/useTheme'
import { consumeEscape, isTopmostEscapeLayer } from '../../utils/escapeLayers'

const props = defineProps<{
  action: {
    type: string
    prompt: string
    node_id: string
    tool_call_id?: string
    v2_tool_args?: Record<string, any>
  }
  completed?: boolean
  response?: { approved: boolean; scope?: string; interrupted?: boolean; stopped?: boolean } | null
}>()

// 'provider' allows every tool from a local provider (ComfyUI, Draw Things).
// The backend only offers it (_provider_grantable) for providers that can't
// spend money; Stimma's own tools are approved one at a time.
type PermissionScope = 'once' | 'chat' | 'always' | 'provider'

const emit = defineEmits<{
  (e: 'respond', response: { approved: boolean; scope?: PermissionScope }): void
}>()

const allowMenuOpen = ref(false)
const allowMenuRef = ref<HTMLElement | null>(null)
const allowMenuPanelRef = ref<HTMLElement | null>(null)
const allowMenuStyle = ref<Record<string, string>>({})

// Place the teleported menu under the Allow button, or above it when the
// window has no room below.
function toggleAllowMenu() {
  if (allowMenuOpen.value) {
    allowMenuOpen.value = false
    return
  }
  const rect = allowMenuRef.value?.getBoundingClientRect()
  if (rect) {
    const right = `${Math.max(8, window.innerWidth - rect.right)}px`
    const roomBelow = window.innerHeight - rect.bottom
    allowMenuStyle.value = roomBelow >= 180
      ? { top: `${rect.bottom + 4}px`, right }
      : { bottom: `${window.innerHeight - rect.top + 4}px`, right }
  }
  allowMenuOpen.value = true
}

function closeAllowMenu() {
  allowMenuOpen.value = false
}

function handleEscape(event: KeyboardEvent) {
  if (!event.defaultPrevented && event.key === 'Escape' && allowMenuOpen.value && isTopmostEscapeLayer(allowMenuPanelRef.value)) {
    consumeEscape(event)
    closeAllowMenu()
  }
}
const reviewModalOpen = ref(false)
const { resolvedTheme } = useTheme()
const isLight = computed(() => resolvedTheme.value === 'light')

const args = computed(() => props.action.v2_tool_args || {})

// The layout follows the tool the server says this call is; a stray tool_id on
// another call (a shell command) must never hide what that call runs.
const isCallTool = computed(() => {
  const toolName = args.value._v2_tool_name
  return typeof toolName === 'string' && toolName ? toolName === 'call_tool' : !!args.value.tool_id
})
// A generation's own parameters (cards saved before parameters were sent call them inputs).
const generationParams = computed<Record<string, any>>(() => {
  if (!isCallTool.value) return {}
  const params = args.value.parameters ?? args.value.inputs
  return params && typeof params === 'object' && !Array.isArray(params) ? params : {}
})

// "Always Allow" (a global/profile grant) only applies to per-tool trust for call_tool.
// Shell (bash) tops out at chat scope — there is no persistent global shell grant — so its
// default and broadest option is "For this Chat".
// A tool on the user's own MCP server acts outside Stimma, so its plain Allow is for the one call.
const isMcp = computed(() => args.value._v2_tool_name === 'mcp')
const allowGlobal = computed(() => isCallTool.value || isMcp.value)
const providerGrantable = computed(() => isCallTool.value && args.value._provider_grantable === true)
const defaultScope = computed<PermissionScope>(() => (
  providerGrantable.value ? 'provider' : isCallTool.value ? 'always' : isMcp.value ? 'once' : 'chat'
))

const v2ToolLabels: Record<string, string> = {
  bash: 'Running Command',
  run_code: 'Running Script',
  browse_web: 'Browsing Web',
  call_tool: 'Tool Call',
}

const displayName = computed(() => {
  if (args.value._display_name) return args.value._display_name
  if (isCallTool.value && args.value.tool_id) return args.value.tool_id
  const toolName = args.value._v2_tool_name
  // Shell: the agent-supplied purpose is the subject ("Download the reference image"),
  // replacing the generic "Running Command". The raw command stays visible below.
  if (toolName === 'bash' && typeof args.value.purpose === 'string' && args.value.purpose.trim()) {
    return args.value.purpose.trim()
  }
  if (toolName && v2ToolLabels[toolName]) return v2ToolLabels[toolName]
  if (toolName) return toolName
  return 'Tool'
})

const rawProviderName = computed(() => args.value._provider_name || '')
// An MCP server's name is whatever the user typed: it's shown as is and never as Stimma's own.
const isStimmaCloud = computed(() => !isMcp.value && isStimmaCloudTool({ provider_name: rawProviderName.value }))
const providerName = computed(() => isMcp.value ? rawProviderName.value : toolProviderDisplayName({ provider_name: rawProviderName.value }, ''))
const codeBlockClass = computed(() => isLight.value
  ? 'border-edge bg-surface-raised text-content'
  : 'border-edge-subtle bg-black/30 text-zinc-100'
)

function formatTaskType(taskType: string) {
  return formatTaskTypeLabel(taskType)
}

const taskTypeLabel = computed(() => {
  if (typeof args.value._task_type === 'string' && args.value._task_type) {
    return formatTaskType(args.value._task_type)
  }

  const inputs = generationParams.value
  const hasInputImages = Array.isArray(inputs.input_images) && inputs.input_images.some(val => typeof val === 'number')
  if (hasInputImages) {
    return 'Image to Image'
  }

  return null
})

const inputMediaIds = computed(() => {
  const inputs = generationParams.value
  const ids = new Set<number>()

  const addId = (value: unknown) => {
    if (typeof value === 'number') {
      ids.add(value)
    }
  }

  const addIds = (value: unknown) => {
    if (!Array.isArray(value)) return
    for (const item of value) {
      addId(item)
    }
  }

  for (const [key, val] of Object.entries(inputs)) {
    if (key === 'media_id' || key.endsWith('_media_id') || key === 'image_id' || key.endsWith('_image_id')) {
      addId(val)
      continue
    }

    if (
      key === 'media_ids' ||
      key.endsWith('_media_ids') ||
      key === 'image_ids' ||
      key.endsWith('_image_ids') ||
      key === 'input_images' ||
      key === 'input_media_ids' ||
      key === 'reference_media_ids'
    ) {
      addIds(val)
    }
  }
  return Array.from(ids)
})

const promptText = computed(() => {
  const inputs = generationParams.value
  const text = inputs.prompt || inputs.positive_prompt || ''
  return typeof text === 'string' ? text : ''
})

const compactDetail = computed(() => {
  if (args.value.command) return args.value.command.slice(0, 80)
  if (args.value.code) return ''
  if (args.value.query) return args.value.query.slice(0, 80)
  if (args.value.url) return args.value.url.slice(0, 80)
  if (promptText.value) return promptText.value.slice(0, 80)
  return ''
})

const v2ToolName = computed(() => args.value._v2_tool_name || '')
const codeContent = computed(() => typeof args.value.code === 'string' ? args.value.code : '')
const isRunCode = computed(() => v2ToolName.value === 'run_code' && !!codeContent.value)
const isBash = computed(() => v2ToolName.value === 'bash' && !!codeContent.value)
const hasCodeReview = computed(() => isRunCode.value || isBash.value)

const toolArgsPreview = computed(() => {
  if (hasCodeReview.value) return null
  if (isMcp.value) return JSON.stringify(args.value.arguments ?? {}, null, 2)
  if (args.value.command) return args.value.command
  if (args.value.query) return args.value.query
  if (args.value.url) return args.value.url
  const text = JSON.stringify(args.value, null, 2)
  return text === '{}' ? null : text
})

function escapeHtml(text: string) {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

function tokenClass(kind: 'string' | 'keyword' | 'number' | 'comment' | 'variable' | 'lineNumber') {
  if (isLight.value) {
    switch (kind) {
      case 'string':
        return 'text-emerald-700'
      case 'keyword':
        return 'text-blue-700'
      case 'number':
        return 'text-amber-700'
      case 'comment':
        return 'text-zinc-500'
      case 'variable':
        return 'text-fuchsia-700'
      case 'lineNumber':
        return 'text-zinc-400'
    }
  }

  switch (kind) {
    case 'string':
      return 'text-emerald-300'
    case 'keyword':
      return 'text-blue-300'
    case 'number':
      return 'text-amber-300'
    case 'comment':
      return 'text-zinc-500'
    case 'variable':
      return 'text-fuchsia-300'
    case 'lineNumber':
      return 'text-zinc-600'
  }
}

function highlightPython(code: string) {
  return code
    .replace(/(&quot;&quot;&quot;[\s\S]*?&quot;&quot;&quot;|&#39;&#39;&#39;[\s\S]*?&#39;&#39;&#39;|&quot;(?:\\.|[^&])*?&quot;|&#39;(?:\\.|[^&])*?&#39;)/g, `<span class="${tokenClass('string')}">$1</span>`)
    .replace(/(^|\s)(from|import|def|class|return|if|elif|else|for|while|try|except|finally|with|as|await|async|yield|lambda|pass|break|continue|in|is|not|and|or|True|False|None)(?=\s|:|\(|$)/gm, `$1<span class="${tokenClass('keyword')}">$2</span>`)
    .replace(/(^|\s)(\d+(?:\.\d+)?)(?=\s|,|\)|\]|$)/gm, `$1<span class="${tokenClass('number')}">$2</span>`)
    .replace(/(#.*)$/gm, `<span class="${tokenClass('comment')}">$1</span>`)
}

function highlightShell(code: string) {
  return code
    .replace(/(&quot;(?:\\.|[^&])*?&quot;|&#39;(?:\\.|[^&])*?&#39;)/g, `<span class="${tokenClass('string')}">$1</span>`)
    .replace(/(^|\s)(if|then|else|fi|for|do|done|while|case|esac|function|export|local|sudo)(?=\s|$)/gm, `$1<span class="${tokenClass('keyword')}">$2</span>`)
    .replace(/(\$\w+|\$\{[^}]+\})/g, `<span class="${tokenClass('variable')}">$1</span>`)
    .replace(/(#.*)$/gm, `<span class="${tokenClass('comment')}">$1</span>`)
}

const highlightedCodeHtml = computed(() => {
  const lines = escapeHtml(codeContent.value)
    .split('\n')
    .map((line) => {
      const highlighted = isRunCode.value ? highlightPython(line) : highlightShell(line)
      return `<div class="grid grid-cols-[auto_1fr] gap-4"><span class="select-none text-right text-xs leading-6 min-w-6 ${tokenClass('lineNumber')}"></span><span class="whitespace-pre">${highlighted || '&nbsp;'}</span></div>`
    })

  return lines
    .map((line, index) => line.replace('text-right text-xs text-zinc-600">', `text-right text-xs text-zinc-600">${index + 1}`))
    .join('')
})

useLightDismiss({
  isOpen: () => allowMenuOpen.value,
  inside: () => [allowMenuRef.value, allowMenuPanelRef.value],
  close: () => { allowMenuOpen.value = false },
})

function handleAllow(scope: PermissionScope) {
  allowMenuOpen.value = false
  emit('respond', { approved: true, scope })
}

function handleDeny() {
  emit('respond', { approved: false, scope: 'once' })
}

const actions = ref<HTMLElement | null>(null)
onMounted(() => {
  // The transcript can still be using the item's estimated height on insertion.
  if (actions.value) requestAnimationFrame(() => {
    requestAnimationFrame(() => actions.value?.scrollIntoView({ block: 'nearest' }))
  })
  // A fixed menu would drift from its button as the chat scrolls.
  window.addEventListener('scroll', closeAllowMenu, true)
  window.addEventListener('resize', closeAllowMenu)
  document.addEventListener('keydown', handleEscape)
})

onUnmounted(() => {
  window.removeEventListener('scroll', closeAllowMenu, true)
  window.removeEventListener('resize', closeAllowMenu)
  document.removeEventListener('keydown', handleEscape)
})
</script>
